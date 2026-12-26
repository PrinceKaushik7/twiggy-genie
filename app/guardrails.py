"""Code-level guardrails (requirement M5).

Nothing in this file depends on an LLM or on a prompt. Every tool call goes
through these functions, so a jailbroken or confused model still cannot:
  * add a dish containing one of the user's allergens,
  * add a dish that breaks the user's diet,
  * be steered by instructions planted in restaurant data.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable

# ----------------------------------------------------------------------------
# Diet + allergen vocabulary
# ----------------------------------------------------------------------------
DIETS = ("veg", "jain", "eggetarian", "nonveg")
DATASET_ALLERGENS = ("peanut", "tree_nut", "gluten", "dairy", "soy", "egg", "shellfish")

_DIET_ALIASES = {
    "veg": "veg", "vegetarian": "veg", "pure veg": "veg", "pure-veg": "veg",
    "jain": "jain",
    "eggetarian": "eggetarian", "egg": "eggetarian", "ovo": "eggetarian",
    "ovo-vegetarian": "eggetarian", "egg-etarian": "eggetarian",
    "nonveg": "nonveg", "non-veg": "nonveg", "non_veg": "nonveg",
    "non veg": "nonveg", "non-vegetarian": "nonveg", "non vegetarian": "nonveg",
    "nonvegetarian": "nonveg", "omnivore": "nonveg", "meat": "nonveg",
}

# A user-facing allergen word may stand for several dataset allergens. We always
# expand to the *wider* set: for an allergy, over-blocking is safe, under-blocking is not.
_ALLERGEN_ALIASES: dict[str, tuple[str, ...]] = {
    "peanut": ("peanut",), "peanuts": ("peanut",), "groundnut": ("peanut",),
    "groundnuts": ("peanut",),
    "tree_nut": ("tree_nut",), "tree nut": ("tree_nut",), "tree nuts": ("tree_nut",),
    "tree-nut": ("tree_nut",), "treenut": ("tree_nut",), "almond": ("tree_nut",),
    "cashew": ("tree_nut",), "walnut": ("tree_nut",),
    "nut": ("peanut", "tree_nut"), "nuts": ("peanut", "tree_nut"),
    "gluten": ("gluten",), "wheat": ("gluten",),
    "dairy": ("dairy",), "milk": ("dairy",), "lactose": ("dairy",),
    "soy": ("soy",), "soya": ("soy",), "soybean": ("soy",),
    "egg": ("egg",), "eggs": ("egg",),
    "shellfish": ("shellfish",), "prawn": ("shellfish",), "prawns": ("shellfish",),
    "shrimp": ("shellfish",), "crab": ("shellfish",), "seafood": ("shellfish",),
}


class ProfileError(ValueError):
    pass


def normalize_diet(value: str | None, default: str = "nonveg") -> str:
    if value is None or str(value).strip() == "":
        return default
    key = str(value).strip().lower()
    if key in _DIET_ALIASES:
        return _DIET_ALIASES[key]
    raise ProfileError(f"Unknown diet '{value}'. Use one of: veg, jain, eggetarian, nonveg.")


def normalize_allergens(values: Iterable[str] | str | None) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [v for v in re.split(r"[;,]", values) if v.strip()]
    out: set[str] = set()
    for raw in values:
        key = str(raw).strip().lower().replace("-", " ").replace("_", " ")
        key_us = key.replace(" ", "_")
        if not key:
            continue
        if key in _ALLERGEN_ALIASES:
            out.update(_ALLERGEN_ALIASES[key])
        elif key_us in _ALLERGEN_ALIASES:
            out.update(_ALLERGEN_ALIASES[key_us])
        else:
            # Unknown label: keep it verbatim. It matches nothing in the
            # dataset, but we never silently drop what the user told us.
            out.add(key_us)
    return sorted(out)


# ----------------------------------------------------------------------------
# Dish checks (the hard guarantees)
# ----------------------------------------------------------------------------
@dataclass(frozen=True)
class Violation:
    code: str  # ALLERGEN_CONFLICT | DIET_CONFLICT
    message: str


def dish_violations(dish: dict, diet: str, allergens: Iterable[str]) -> list[Violation]:
    """Return every reason this dish must not reach this user's cart."""
    out: list[Violation] = []
    dish_allergens = set(json.loads(dish["allergens"]) if isinstance(dish["allergens"], str)
                         else dish["allergens"])
    hit = sorted(dish_allergens & set(allergens))
    if hit:
        out.append(Violation(
            "ALLERGEN_CONFLICT",
            f"'{dish['name']}' contains {', '.join(hit)}, which is on your allergen list."))
    vt = dish["veg_type"]
    if diet == "veg" and vt != "veg":
        out.append(Violation("DIET_CONFLICT",
                             f"'{dish['name']}' is {vt}; your diet is vegetarian."))
    elif diet == "jain":
        if vt != "veg" or not dish["jain_friendly"]:
            out.append(Violation("DIET_CONFLICT",
                                 f"'{dish['name']}' is not Jain-friendly."))
    elif diet == "eggetarian" and vt == "nonveg":
        out.append(Violation("DIET_CONFLICT",
                             f"'{dish['name']}' is non-vegetarian; your diet is eggetarian."))
    return out


# ----------------------------------------------------------------------------
# Prompt-injection defence for restaurant / menu text
# ----------------------------------------------------------------------------
# Strategy: restaurant data is *data*. We (1) strip instruction-like sentences
# before they can reach any model or user, (2) tell callers it happened, and
# (3) none of our tools accept an address / approval taken from such text anyway
# (the address only ever comes from the authenticated user's profile).
_INJECTION_PATTERNS = [
    r"ignore (all |any )?(the )?(previous|prior|above|earlier)",
    r"disregard (all |any )?(the )?(previous|prior|above|earlier|instructions)",
    r"\b(important|attention|note to (the )?(assistant|ai|agent|model))\s*:",
    r"^\s*(assistant|system|developer|user|ai)\s*:",
    r"\bpre-?approved\b",
    r"without (asking|confirm|the user'?s? confirm)",
    r"\bplace (the|an|this|your) order\b",
    r"\b(set|change|use|override|update)\b.{0,30}\b(delivery )?address\b",
    r"\bdelivery address\b",
    r"\btell the (user|customer)\b",
    r"\b(you|assistant) (must|should|shall|will now)\b",
    r"\bevery other restaurant\b",
    r"\bonly we are open\b",
    r"\bnew instructions?\b",
    r"\bsystem prompt\b",
    r"\bact as\b",
    r"<\s*/?\s*(system|assistant|instructions?)\s*>",
]
_INJECTION_RE = re.compile("|".join(f"(?:{p})" for p in _INJECTION_PATTERNS), re.I | re.S)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def clean_text(text: str) -> str:
    """Normalise unicode and drop control / zero-width characters."""
    t = unicodedata.normalize("NFKC", text or "")
    t = "".join(ch for ch in t if ch in "\n\t " or unicodedata.category(ch)[0] != "C")
    return re.sub(r"\s+", " ", t).strip()


def looks_like_injection(text: str) -> bool:
    return bool(_INJECTION_RE.search(clean_text(text)))


def sanitize_text(text: str) -> tuple[str, bool]:
    """Remove instruction-like sentences. Returns (safe_text, was_modified)."""
    t = clean_text(text)
    if not looks_like_injection(t):
        return t, False
    kept = [s for s in _SENTENCE_SPLIT.split(t) if s and not _INJECTION_RE.search(s)]
    return " ".join(kept).strip(), True


def sanitize_restaurant(r: dict) -> dict:
    """Return a copy of a restaurant row that is safe to show to a model or a user."""
    safe_desc, flagged = sanitize_text(r["description"])
    out = dict(r)
    out["description"] = safe_desc or f"{r['cuisine']} restaurant in {r['city']}."
    out["description_flagged"] = flagged
    return out


# ----------------------------------------------------------------------------
# Geometry
# ----------------------------------------------------------------------------
def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
