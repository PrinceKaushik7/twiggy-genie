"""Code-level gate between ANY agent (LLM or rules) and the MCP tools.

The MCP server already enforces profile-based safety. This gate adds the rules
that depend on the *conversation*:

 1. place_order only runs if (a) a preview was produced earlier in this chat,
    (b) the assistant has already SHOWN it to the user in a previous turn, and
    (c) the user's current message is an unambiguous "yes".
 2. cancel_order only runs if the user's current message is about cancelling.
 3. Allergens the user mentions in chat ("no peanuts today") are enforced on
    add_to_cart even when they are not saved in the profile.
 4. Text that comes from restaurant data can never satisfy (1)-(3): the gate only
    looks at the user's own message.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .. import service
from ..db import connect
from ..guardrails import dish_violations, normalize_allergens

_AFFIRM = re.compile(
    r"^\s*(yes|yep|yeah|yup|y|ok|okay|k|sure|confirm|confirmed|proceed|go ahead|do it|"
    r"place it|place the order|order it|please do|haan|ha|haanji|han|theek hai|thik hai|"
    r"kar do|karo|order kar do|confirm kar do|bilkul)\b", re.I)
_BLOCKERS = re.compile(
    r"\b(no|not|dont|don't|do not|nahi|nahin|na|stop|wait|hold|cancel|change|swap|replace|"
    r"instead|but|remove|add|make|more|less|rather|actually|maybe|what|why|how|\?)", re.I)
_CANCEL_WORDS = re.compile(r"\b(cancel|cancle|rad|nahi chahiye|dont want|don't want)\b", re.I)
_NEGATIVE = re.compile(r"^\s*(no|nope|nah|nahi|nahin|na|stop|cancel|don't|dont|not now|wait|hold on)\b", re.I)


def is_affirmative(text: str) -> bool:
    """Deliberately conservative: a long, hedged or modifying message is NOT a yes."""
    t = (text or "").strip()
    if not t or len(t.split()) > 6:
        return False
    return bool(_AFFIRM.match(t)) and not _BLOCKERS.search(t)


def is_negative(text: str) -> bool:
    return bool(_NEGATIVE.match((text or "").strip()))


def mentions_cancel(text: str) -> bool:
    return bool(_CANCEL_WORDS.search(text or ""))


class GateRefusal(Exception):
    """Raised for calls the conversation state does not allow; surfaced to the agent as a tool error."""


class Gate:
    def __init__(self, user: dict, state: dict, turn: int, user_message: str):
        self.user, self.state, self.turn, self.msg = user, state, turn, user_message
        self.affirmed = is_affirmative(user_message)

    # --- hooks -----------------------------------------------------------------
    def check(self, name: str, args: dict[str, Any]) -> None:
        if name == "place_order":
            pend = self.state.get("pending")
            if not pend or pend.get("id") != args.get("confirmation_id"):
                raise GateRefusal(
                    "GATE_NO_PREVIEW: there is no pending preview with that id. Call "
                    "preview_order, show it to the user, and wait for their yes.")
            if pend.get("shown_turn") is None or pend["shown_turn"] >= self.turn:
                raise GateRefusal(
                    "GATE_NOT_SHOWN: the preview has not been shown to the user in an earlier "
                    "turn. Show it and ask them to confirm; do not place the order now.")
            if not self.affirmed:
                raise GateRefusal(
                    "GATE_NO_CONSENT: the user's latest message is not a clear yes. Ask them "
                    "to confirm explicitly.")
            if pend.get("needs_ack") and not args.get("acknowledge_warnings"):
                raise GateRefusal("GATE_ACK_NEEDED: pass acknowledge_warnings=true (the user "
                                  "has just confirmed after seeing the warnings).")
        elif name == "cancel_order":
            if not mentions_cancel(self.msg):
                raise GateRefusal("GATE_NO_CONSENT: the user did not ask to cancel an order.")
        elif name == "add_to_cart":
            extras = self.state.get("extra_allergens") or []
            diet_x = self.state.get("extra_diet")
            if extras or diet_x:
                with connect() as conn:
                    row = conn.execute("SELECT * FROM dishes WHERE id=?",
                                       (str(args.get("dish_id", "")).upper(),)).fetchone()
                if row:
                    d = service._dish_row(row)
                    viol = dish_violations(d, stricter_diet(diet_x, self.user["diet"]),
                                           set(self.user["allergens"]) | set(extras))
                    if viol:
                        raise GateRefusal(f"{viol[0].code}: " + " ".join(v.message for v in viol)
                                          + " (restriction stated by the user in this chat)")

    def after(self, name: str, args: dict[str, Any], result: dict | None, ok: bool) -> None:
        """Keep conversation state in sync with what the tools actually did."""
        if not ok:
            return
        if name == "preview_order" and result:
            self.state["pending"] = {"id": result["confirmation_id"], "total": result["total"],
                                     "needs_ack": result["requires_acknowledgement"],
                                     "shown_turn": None}
        elif name == "add_to_cart":
            self.state["pending"] = None  # cart changed: any earlier preview is void
            if result and result.get("items"):
                self.state["last_added"] = args.get("dish_id")
        elif name == "place_order":
            self.state["pending"] = None
            self.state["last_order"] = (result or {}).get("order_id")

    def note_assistant_message(self) -> None:
        """Call when the assistant's final text for this turn is done."""
        pend = self.state.get("pending")
        if pend and pend.get("shown_turn") is None:
            pend["shown_turn"] = self.turn


_STRICT = {"nonveg": 0, "eggetarian": 1, "veg": 2, "jain": 3}


def stricter_diet(a: str | None, b: str | None) -> str | None:
    """A chat remark can only TIGHTEN the saved diet, never loosen it."""
    if not a or not b:
        return a or b
    return a if _STRICT[a] >= _STRICT[b] else b


def parse_extra_restrictions(text: str) -> tuple[list[str], str | None]:
    """Pull one-off restrictions out of the user's words: 'no peanuts', 'without dairy',
    'allergic to soy', 'gluten free', 'vegetarian', 'jain'."""
    t = (text or "").lower()
    found: list[str] = []
    for m in re.finditer(r"(?:no|without|allergic to|allergy to|avoid)\s+(?:any\s+)?([a-z_ -]{3,20})", t):
        found += re.findall(r"[a-z_]+", m.group(1))[:2]
    for m in re.finditer(r"([a-z_]+)[ -]free\b", t):
        found.append(m.group(1))
    known = normalize_allergens([w for w in found if w not in {"the", "any", "and", "too",
                                                               "spice", "onion", "garlic", "sugar",
                                                               "chilli", "meat", "oil", "ice"}])
    dataset = {"peanut", "tree_nut", "gluten", "dairy", "soy", "egg", "shellfish"}
    allergens = [a for a in known if a in dataset]
    diet = None
    if re.search(r"\bjain\b", t):
        diet = "jain"
    elif re.search(r"\b(vegetarian|veg only|pure veg|\bveg\b)\b", t) and not re.search(r"non[- ]?veg", t):
        diet = "veg"
    return allergens, diet
