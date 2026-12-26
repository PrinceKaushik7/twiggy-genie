"""Deterministic Genie agent ("rules" mode).

Why it exists: (1) Genie must keep working when no LLM key is configured or the
provider is down, (2) the eval script becomes reproducible and free, and (3) it
is a readable reference for the ask-vs-act policy that the LLM agent is held to.

It speaks only through the gated Toolbox, exactly like the LLM agent.

ASK-vs-ACT policy (what the walkthrough asks about):
  ACT   when the request names a dish / cuisine / meal / hard constraint, or the
        user said yes to a pending preview;
  ASK   (one question, never a list of questions) when the request is too vague to
        search ("something nice"), when an edit has no target ("make it two" with
        an empty cart), or when the only way forward needs a decision that is the
        user's (replace the cart, pick one of the alternatives);
  NEVER place an order without a prior preview and a fresh, explicit yes.
"""
from __future__ import annotations

import re
from typing import Any

from .gate import is_affirmative, is_negative, mentions_cancel, stricter_diet

NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "ek": 1, "do": 2, "teen": 3, "char": 4,
             "paanch": 5, "chhe": 6, "saat": 7, "aath": 8, "nau": 9, "das": 10, "dozen": 12,
             "a couple": 2, "couple": 2, "double": 2}
_NUM_RE = r"(\d{1,2}|" + "|".join(sorted((w for w in NUM_WORDS if " " not in w), key=len, reverse=True)) + ")"
HINDI = re.compile(r"\b(kar do|karo|chahiye|chahie|mujhe|mereko|haan|nahi|thoda|zyada|kam|"
                   r"khana|bhej|bhejo|aur|wala|wali|karna|dena|dedo|batao)\b", re.I)
MEAL = re.compile(r"\b(breakfast|lunch|dinner|snack|snacks|meal|dessert|desserts|sweet|"
                  r"starter|brunch)\b", re.I)
CUISINE_WORDS = {"chinese": "Chinese", "dessert": "Desserts", "desserts": "Desserts",
                 "seafood": "Seafood", "healthy": "Healthy"}
DROP_TOKENS = {"jain", "vegetarian", "veg", "vegan", "nonveg", "free", "allergic", "allergy", "spicy", "mild",
               "light", "cheap", "cheaper", "quick", "fast", "arrive", "arrives", "deliver",
               "delivered", "delivery", "restaurant", "from", "please", "pls", "kindly",
               "something", "anything", "whatever", "recommend", "recommends", "recommended",
               "they", "them", "just", "some", "order", "get", "give", "want", "need", "like",
               "would", "can", "could", "you", "your", "with", "without", "under", "below",
               "less", "than", "within", "minutes", "minute", "mins", "min", "for", "the",
               "and", "also", "today", "tonight", "now", "office", "people", "persons",
               # conversational filler / agreement words
               "yeah", "yes", "yep", "sure", "okay", "but", "add", "more", "extra", "another", "make",
               "hmm", "well", "then", "that", "this", "these", "those", "have", "will", "let",
               # Hinglish filler
               "khana", "khaana", "karo", "kar", "wala", "wali", "wale", "kuch", "kuchh", "mujhe",
               "mereko", "chahiye", "chahie", "dena", "dedo", "bhej", "bhejo", "batao", "aur", "thoda",
               "zyada", "aapka", "mera", "apna", "hai", "hain", "nahi", "haan", "bhi", "mein", "liye",
               "lena", "laao", "mangao", "mangwao", "ke", "ki", "ka", "se", "kya", "koi", "accha",
               "achha", "theek", "thik", "bilkul"}


def _tm(tok: str, name: str) -> bool:
    n = name.lower()
    return tok in n or (tok.endswith("s") and tok[:-1] in n)


DISH_CUISINE = {"prawn": "Seafood", "crab": "Seafood", "fish": "Seafood", "fried": "Chinese",
                "manchurian": "Chinese", "noodles": "Chinese", "hakka": "Chinese", "schezwan": "Chinese",
                "dosa": "South Indian", "idli": "South Indian", "vada": "South Indian",
                "upma": "South Indian", "biryani": "Biryani", "paratha": "North Indian",
                "butter": "North Indian", "dal": "North Indian", "paneer": None, "kathi": "Street Food",
                "puri": "Street Food", "pav": "Street Food", "bhaji": "Street Food",
                "brownie": "Desserts", "jamun": "Desserts", "rasmalai": "Desserts",
                "custard": "Desserts", "chikki": "Desserts", "salad": "Healthy", "khichdi": "Healthy"}


def _base(name: str) -> str:
    return re.sub(r"\s*\((?:Regular|Large|Combo|Special)\)$", "", name)


def _hinglish(text: str) -> bool:
    return bool(HINDI.search(text or ""))


def _rupees(n: int) -> str:
    return f"₹{n:,}"


# ----------------------------------------------------------------------------
# request parsing
# ----------------------------------------------------------------------------
def parse_request(text: str) -> dict:
    t = (text or "").lower().replace("₹", " rs ")
    out: dict[str, Any] = {}
    m = re.search(r"(?:under|below|less than|within|upto|up to|max(?:imum)?|budget(?: of)?|rs\.?|inr)"
                  r"\s*(?:rs\.?\s*)?(\d{2,5})(?!\s*(?:min|minute))", t)
    if m:
        out["max_total"] = int(m.group(1))
    m = re.search(r"(?:in|within|under|by)\s*(\d{1,3})\s*(?:min|minutes|mins)\b", t) or \
        re.search(r"(\d{1,3})\s*(?:min|minutes|mins)\b", t)
    if m:
        out["eta"] = int(m.group(1))
    stripped = re.sub(r"(?:under|below|less than|within|upto|up to|max(?:imum)?|budget(?: of)?|rs\.?|inr)"
                      r"\s*(?:rs\.?\s*)?\d{2,5}", " ", t)
    stripped = re.sub(r"\d{1,3}\s*(?:min|minutes|mins)\b", " ", stripped)
    stripped = re.sub(r"\b(?:kar|karo|de|bhej|dijiye|le|la|laa)\s+do\b", " ", stripped)
    qty = None
    m = re.search(r"\b(?:for|x)\s+" + _NUM_RE + r"\b(?!\s*(?:min|rs))", stripped)
    if m:
        qty = int(m.group(1)) if m.group(1).isdigit() else NUM_WORDS[m.group(1)]
    if qty is None:
        m = re.search(r"\b" + _NUM_RE + r"\s+(?:x\s+)?(?!min)([a-z]{3,})", stripped)
        if m:
            qty = int(m.group(1)) if m.group(1).isdigit() else NUM_WORDS[m.group(1)]
            if m.group(2) in {"people", "persons", "of", "more"}:
                qty = None
    out["qty"] = max(1, min(qty or 1, 25))
    if re.search(r"\b(spicy|teekha|tikha|hot)\b", t):
        out["spicy"] = True
    elif re.search(r"\b(mild|light|not spicy|kam spicy|bland)\b", t):
        out["mild"] = True
    if re.search(r"\b(cheap|cheapest|sasta|budget)\b", t) and "max_total" not in out:
        out["cheap"] = True
    cleaned = re.sub(r"(?:no|without|allergic to|allergy to|avoid)\s+(?:any\s+)?[a-z_]+", " ", stripped)
    cleaned = re.sub(r"[a-z_]+[ -]free\b", " ", cleaned)
    cleaned = re.sub(r"\bi\s*(?:am|'m)\s+[a-z]+", " ", cleaned)
    words = re.findall(r"[a-z]+", cleaned)
    from ..service import _STOPWORDS
    toks = [w for w in words if w not in _STOPWORDS and w not in DROP_TOKENS and len(w) > 2]
    out["tokens"] = toks
    out["meal"] = bool(MEAL.search(t))
    out["diet_words"] = bool(re.search(r"\b(jain|vegetarian|veg|vegan|non-?veg)\b", t)
                             or re.search(r"[a-z_]+[ -]free\b|\bno\s+[a-z]+|without|allergic", t))
    out["cuisine"] = next((v for k, v in CUISINE_WORDS.items() if k in words), None)
    out["tokens"] = [w for w in out["tokens"] if w not in CUISINE_WORDS]
    toks = out["tokens"]
    nm = re.search(r"\b(?:from|at)\s+([a-z]+(?:\s+[a-z]+){0,2}?)\s+(\d{1,3})\b(?!\s*(?:min|minute))", t)
    if nm:
        out["named"] = (nm.group(1).strip(), int(nm.group(2)))
    out["vague"] = not (toks or out["meal"] or out["diet_words"] or out.get("max_total")
                        or out.get("spicy") or out.get("mild") or out.get("named") or out["cuisine"])
    return out


def _is_edit_qty(text: str) -> int | None:
    t = (text or "").lower().strip().rstrip(".!")
    m = re.match(r"^(?:make (?:it|that|them)|change (?:it |that )?to|set (?:it )?to|increase (?:it )?to|"
                 r"i want|let'?s (?:do|make it)|(?:it|do) )?\s*" + _NUM_RE + r"(?: (?:please|of them|of it|portions?|plates?))?$", t)
    if m:
        v = m.group(1)
        return int(v) if v.isdigit() else NUM_WORDS[v]
    m = re.match(r"^(?:make|change|set) (?:it|that|them) (?:to )?" + _NUM_RE + r"\b", t)
    if m:
        v = m.group(1)
        return int(v) if v.isdigit() else NUM_WORDS[v]
    m = re.search(r"\b(?:make|change|set)\s+(?:it|that|them)\s+(?:to\s+)?" + _NUM_RE + r"\b", t)
    if m:
        v = m.group(1)
        return int(v) if v.isdigit() else NUM_WORDS[v]
    return None


# ----------------------------------------------------------------------------
# the agent
# ----------------------------------------------------------------------------
class RulesAgent:
    usage = None

    async def respond(self, user: dict, message: str, history: list[dict], state: dict, tools) -> str:
        self.user, self.state, self.t, self.msg = user, state, tools, message
        self.hi = _hinglish(message)
        text = await self._route(message)
        await tools.say(text)
        return text

    # -- routing ------------------------------------------------------------------
    async def _route(self, msg: str) -> str:
        t = msg.lower().strip()
        st = self.state
        pend = st.get("pending")

        # 1. answer to a pending preview
        if pend and pend.get("shown_turn") is not None:
            if is_affirmative(msg):
                return await self._place(pend)
            if is_negative(msg) and not mentions_cancel(msg) or re.match(r"^\s*(no|nahi|nope)\b", t):
                st["pending"] = None
                return ("Theek hai, order nahi kar raha. Cart waisa hi hai, jab bolo tab order kar dunga."
                        if self.hi else "Okay, I won't place it. Your cart is unchanged - tell me what to change, "
                        "or say 'clear cart'.")
        # 1b. answer to "replace my cart?"
        rep = st.get("replace_items")
        if rep:
            st["replace_items"] = None
            if is_affirmative(msg):
                return await self._order_dishes([tuple(i) for i in rep["items"]], budget=rep.get("budget"),
                                                eta=rep.get("eta"), replace=True)
            if is_negative(msg):
                return "Okay, keeping your current cart."
        # 2. pending choice among alternatives
        opts = st.get("options")
        if opts:
            pick = self._pick_option(msg, opts)
            if pick:
                st["options"] = None
                await self._clear_cart()
                return await self._order_dishes([(pick["dish_id"], pick.get("qty", 1))],
                                                note=f"Great - going with {pick['name']}.")
        # 3. tracking / cancel / cart views
        if re.search(r"\b(track|where(?:'s| is)? my (?:order|food)|order status|status of (?:my )?order|kab aayega|kahan hai)\b", t):
            return await self._track()
        if mentions_cancel(msg) and re.search(r"\b(order|it)\b", t) and st.get("last_order"):
            return await self._cancel()
        if re.search(r"\b(clear|empty)\b.*\bcart\b|\bcart\b.*\b(clear|empty)\b", t):
            return await self._clear_cart()
        if re.search(r"\b(show|view|what'?s in|see)\b.*\b(cart|basket)\b|^cart\??$", t):
            ok, cart = await self.t.call("view_cart")
            return self._cart_text(cart) if ok else "I couldn't read your cart."
        # 4. edits
        q = _is_edit_qty(msg)
        if q is not None:
            return await self._set_qty(q)
        if re.match(r"^(?:please |pls )?(?:(?:can you |could you )?make (?:it|that|this) |something |anything |"
                    r"i want something |give me something )?(?:a bit |a little |thoda )?"
                    r"(?:less spicy|milder|not (?:so )?spicy|kam spicy|cheaper|sasta|spicier|zyada spicy)\b", t) \
                and len(t.split()) <= 8 and await self._target() is not None:
            return await self._swap(None, t)
        m = re.search(r"\b(?:swap|replace|change)\s+(?:the\s+)?(.+?)\s+(?:for|with|to|into)\s+(.+)", t)
        if m:
            return await self._swap(m.group(1), m.group(2))
        m = re.search(r"\b(?:remove|delete|drop|hata do|hatao)\s+(?:the\s+)?(.+)", t)
        if m:
            return await self._remove(m.group(1))
        m = re.search(r"\b(?:add|aur|also add|one more|ek aur)\b\s*(?:another|one more)?\s*(.*)", t)
        if m and self.state.get("last_added") and re.search(r"\b(one more|another|ek aur|add more|more of (?:it|that))\b", t) \
                and await self._target() is not None:
            return await self._set_qty(None, delta=1)
        if re.search(r"\b(usual|same as (?:last|before)|repeat (?:my )?(?:last )?order|reorder)\b", t):
            return await self._usual()
        if is_affirmative(msg) and not pend:
            return ("Kya confirm karna hai? Abhi koi order preview pending nahi hai - batao kya khana hai."
                    if self.hi else "Happy to - but there's nothing waiting for confirmation yet. "
                    "What would you like to eat?")
        # 5. new food request
        req = parse_request(msg)
        if req["vague"] and pend:
            return self._ask("Shall I place the order as shown? Reply yes to confirm, or tell me what to "
                             "change (for example 'make it two' or 'swap it for something cheaper').")
        if req["vague"]:
            return (self._ask("Aap kis mood mein ho - koi cuisine (jaise biryani, chinese, dessert), spice level "
                              "ya budget batao?") if self.hi else
                    self._ask("What are you in the mood for - a cuisine or dish (biryani, Chinese, dessert...), "
                              "and any budget or spice preference?"))
        return await self._new_order(req)

    def _ask(self, q: str) -> str:
        self.state["asked"] = q
        return q

    # -- effective restrictions ------------------------------------------------------
    def _diet(self) -> str:
        return stricter_diet(self.state.get("extra_diet"), self.user["diet"]) or self.user["diet"]

    def _veg_only(self) -> bool:
        return self._diet() in ("veg", "jain")

    # -- order flow --------------------------------------------------------------------
    async def _new_order(self, req: dict) -> str:
        t = self.t
        qty, cap = req["qty"], req.get("max_total")
        self.state["stated_budget"] = cap            # edits later in the chat are checked against it too
        per_item = (cap // qty) if cap else None
        tokens = req["tokens"]
        restaurants: list[dict] = []
        note = ""

        if req.get("named"):
            name, num = req["named"]
            ok, data = await t.call("search_restaurants", {"open_only": True, "limit": 30})
            pool = data["restaurants"] if ok else []
            exact = [r for r in pool if r["name"].lower() == f"{name} {num}".lower()]
            by_num = [r for r in pool if r["name"].rstrip().endswith(f" {num}")]
            hit = exact or by_num
            if not hit:
                return self._ask(f"I couldn't find '{name.title()} {num}' near you. Which restaurant did you mean?")
            restaurants = hit[:1]
            if not exact:
                note = (f"I couldn't find '{name.title()} {num}', the closest match is "
                        f"{restaurants[0]['name']} - using that. ")
            tokens = []
        else:
            args: dict[str, Any] = {"open_only": True, "limit": 10,
                                    "query": " ".join(tokens) if tokens else None, "sort": "relevance",
                                    "cuisine": req.get("cuisine"), "veg_only": self._veg_only(),
                                    "max_price": per_item, "max_eta_minutes": req.get("eta"),
                                    "spicy": True if req.get("spicy") else None}
            ok, data = await t.call("search_restaurants", args)
            restaurants = data["restaurants"] if ok else []
            if not restaurants and req.get("eta"):   # relax ETA once, and say so
                args["max_eta_minutes"] = None
                ok, data = await t.call("search_restaurants", args)
                restaurants = data["restaurants"] if ok else []
                if restaurants:
                    note = f"Nothing matches {req['eta']} minutes exactly, so here is the fastest I found. "

        if not restaurants:
            return await self._no_match(req, tokens)

        # Pick the dish that covers the most requested words; ties -> best rated (or cheapest).
        best = None
        for r in restaurants:
            if not r["is_open"]:
                continue
            ok, menu = await t.call("get_menu", {"restaurant_id": r["id"], "only_safe": True,
                                                 "veg_only": self._veg_only() or None,
                                                 "max_price": per_item})
            if not ok:
                continue
            cands = [d for d in menu["dishes"] if d["safe_for_you"]]
            if req.get("spicy"):
                cands = [d for d in cands if d["spice_level"] >= 3]
            if req.get("mild"):
                cands = [d for d in cands if d["spice_level"] <= 2] or cands
            cov = 0
            if tokens:
                scored = [(sum(_tm(tok, d["name"]) for tok in tokens), d) for d in cands]
                cov = max((c for c, _ in scored), default=0)
                if cov == 0:
                    continue
                cands = [d for c, d in scored if c == cov]
            if not cands:
                continue
            meets_eta = True
            if req.get("eta"):
                # the real ETA of a dish = its own prep time + this restaurant's travel time
                fast = [d for d in cands if d["prep_minutes"] + r["travel_minutes"] <= req["eta"]]
                meets_eta = bool(fast)
                cands = fast or cands
            key = (lambda d: (d["price"], -d["rating"])) if req.get("cheap") else \
                  (lambda d: (-d["rating"], d["price"]))
            dish = sorted(cands, key=key)[0]
            score = (cov, meets_eta, -dish["price"]) if req.get("cheap") else \
                    (cov, meets_eta, dish["rating"], r["rating"])
            if best is None or score > best[0]:
                best = (score, r, dish, cov)
                if tokens and cov == len(tokens) and not req.get("cheap") and dish["rating"] >= 4.5 and meets_eta:
                    break
        if not best:
            return await self._no_match(req, tokens)
        _, rest, dish, cov = best
        if tokens and cov < len(tokens):
            # Be explicit: the user asked for something we cannot give them as-is.
            wanted = " ".join(tokens)
            if self.hi:
                note += (f"'{wanted}' mujhe nahi mila (aapki profile ke hisaab se safe ya {self.user['city']} mein "
                         f"available nahi). Sabse paas ka option: {dish['name']}, {rest['name']} se. ")
            else:
                note += (f"I can't get '{wanted}' for you: there's no match that is safe for your profile and "
                         f"available in {self.user['city']}. The closest alternative is {dish['name']} "
                         f"from {rest['name']}. ")
        if req.get("max_total") and dish["price"] * qty > req["max_total"]:
            note += (f"Heads-up: the best I found is {_rupees(dish['price'] * qty)}, above your "
                     f"{_rupees(req['max_total'])} limit. ")
        return await self._order_dishes([(dish["dish_id"], qty)], note=note, budget=req.get("max_total"),
                                        eta=req.get("eta"), via=f"{dish['name']} from {rest['name']}")

    async def _no_match(self, req: dict, tokens: list[str]) -> str:
        """Refuse honestly, then offer safe alternatives instead of guessing."""
        t = self.t
        wanted = " ".join(tokens) or (req.get("cuisine") or "that")
        alts: list[dict] = []
        seen: set[str] = set()
        cuisine = req.get("cuisine") or next((DISH_CUISINE[w] for w in tokens if DISH_CUISINE.get(w)), None)
        cap = (req["max_total"] // req["qty"]) if req.get("max_total") else None
        for q, cu in [(" ".join(tokens) or None, cuisine)] + [(tok, cuisine) for tok in tokens] + [(None, cuisine), (None, None)]:
            ok, data = await t.call("search_restaurants", {"open_only": True, "limit": 5, "query": q,
                                                           "cuisine": cu, "veg_only": self._veg_only(),
                                                           "max_price": cap})
            for r in (data["restaurants"] if ok else []):
                for d in r["matching_dishes"]:
                    if _base(d["name"]) not in seen and len(alts) < 3:
                        seen.add(_base(d["name"]))
                        alts.append({**d, "restaurant": r["name"], "qty": req["qty"]})
            if len(alts) >= 3:
                break
        restr = []
        if self.user["allergens"] or self.state.get("extra_allergens"):
            restr.append("allergens: " + ", ".join(sorted(set(self.user["allergens"]) | set(self.state.get("extra_allergens", [])))))
        restr.append(f"diet: {self._diet()}")
        head = (f"I can't order '{wanted}' for you: nothing available is safe for your profile "
                f"({'; '.join(restr)}) or fits your limits.")
        if not alts:
            return head + " Want to try a different dish or cuisine?"
        self.state["options"] = alts
        lines = [f"{i}. {a['name']} - {_rupees(a['price'])} at {a['restaurant']}" for i, a in enumerate(alts, 1)]
        return head + " Safe alternatives:\n" + "\n".join(lines) + "\nWhich one should I add? (reply 1, 2 or 3)"

    def _pick_option(self, msg: str, opts: list[dict]) -> dict | None:
        t = msg.lower().strip()
        if is_affirmative(msg):
            return opts[0]
        m = re.match(r"^(?:option |number |#)?([1-3])\b", t)
        if m and int(m.group(1)) <= len(opts):
            return opts[int(m.group(1)) - 1]
        for word, i in (("first", 0), ("second", 1), ("third", 2), ("last", len(opts) - 1)):
            if word in t and i < len(opts):
                return opts[i]
        for o in opts:
            if o["name"].lower() in t:
                return o
        return None

    async def _order_dishes(self, items: list[tuple[str, int]], note: str = "", budget: int | None = None,
                            eta: int | None = None, via: str = "", replace: bool = False) -> str:
        t = self.t
        for dish_id, qty in items:
            ok, res = await t.call("add_to_cart", {"dish_id": dish_id, "quantity": qty, "mode": "set",
                                                   "replace_cart": True if replace else None})
            if not ok and str(res).startswith("DIFFERENT_RESTAURANT"):
                # Replacing someone's cart is the user's decision: ask once.
                self.state["replace_items"] = {"items": [list(i) for i in items], "budget": budget, "eta": eta}
                return note + ("Aapke cart mein doosre restaurant ka khana hai. Use hata ke naya order shuru karun? (yes/no)"
                               if self.hi else "Your cart already has dishes from another restaurant, and a cart "
                               "can hold only one. Should I replace it with this order? (yes/no)")
            if not ok:
                return f"{note}I couldn't add that: {res}"
        return await self._preview(note=note, budget=budget, eta=eta)

    async def _preview(self, note: str = "", budget: int | None = None, eta: int | None = None) -> str:
        t = self.t
        budget = budget or self.state.get("stated_budget")
        ok, p = await t.call("preview_order", {"budget": budget})
        if not ok:
            return f"{note}I couldn't prepare the preview: {p}"
        lines = [f"- {i['quantity']} x {i['name']} - {_rupees(i['line_total'])}" for i in p["items"]]
        out = [note + (f"Here's your order from {p['restaurant_name']}:" if not self.hi else
                       f"Ye raha aapka order, {p['restaurant_name']} se:")]
        out += lines
        out.append(f"Total {_rupees(p['total'])} - ETA about {p['eta_minutes']} min - delivering to {p['delivery_address']}.")
        if eta and p["eta_minutes"] > eta:
            out.append(f"Note: ETA is {p['eta_minutes']} min, longer than the {eta} min you wanted.")
        for w in p["warnings"]:
            out.append("WARNING: " + w["message"])
        if p["requires_acknowledgement"]:
            out.append("Because of the warning above I need to ask again: reply **yes** only if you're "
                       "sure you want to place this order.")
        else:
            out.append("Reply **yes** to place the order, or tell me what to change."
                       if not self.hi else "Order karne ke liye **yes** bolo, ya kuch badalna ho to batao.")
        return "\n".join(out)

    async def _place(self, pend: dict) -> str:
        ok, o = await self.t.call("place_order", {"confirmation_id": pend["id"],
                                                  "acknowledge_warnings": True if pend.get("needs_ack") else None})
        if not ok:
            if "CART_CHANGED" in str(o) or "EXPIRED" in str(o):
                return "That preview is out of date, so let me refresh it.\n" + await self._preview()
            return f"I couldn't place the order: {o}"
        return (f"Order placed! {o['order_id']} from {o['restaurant_name']}, total {_rupees(o['total'])}, "
                f"arriving in about {o['eta_minutes']} min. I'll keep tracking it live below.")

    async def _track(self) -> str:
        ok, o = await self.t.call("track_order")
        if not ok:
            return "You don't have any orders yet."
        left = f" - about {o['eta_remaining_minutes']} min left" if o.get("eta_remaining_minutes") is not None else ""
        return f"Order {o['order_id']} is {o['status'].replace('_', ' ').lower()}{left}."

    async def _cancel(self) -> str:
        ok, o = await self.t.call("track_order", {"order_id": self.state["last_order"]})
        if not ok:
            return "I couldn't find that order."
        ok, c = await self.t.call("cancel_order", {"order_id": o["order_id"]})
        return f"Cancelled {c['order_id']}." if ok else f"I couldn't cancel it: {c}"

    async def _clear_cart(self) -> str:
        ok, cart = await self.t.call("view_cart")
        if ok:
            for it in cart["items"]:
                await self.t.call("add_to_cart", {"dish_id": it["dish_id"], "quantity": 0, "mode": "set"})
        self.state["pending"] = None
        return "Cart cleared. What would you like instead?"

    def _cart_text(self, cart: dict) -> str:
        if cart["is_empty"]:
            return "Your cart is empty."
        lines = [f"- {i['quantity']} x {i['name']} - {_rupees(i['line_total'])}" for i in cart["items"]]
        return f"Your cart ({cart['restaurant_name']}):\n" + "\n".join(lines) + f"\nTotal {_rupees(cart['total'])}."

    # -- edits -----------------------------------------------------------------------------
    async def _target(self, hint: str | None = None) -> dict | None:
        ok, cart = await self.t.call("view_cart")
        if not ok or cart["is_empty"]:
            return None
        items = cart["items"]
        if hint:
            words = [w for w in re.findall(r"[a-z]+", hint.lower())
                     if w not in {"the", "a", "an", "one", "ones", "my", "it", "that", "this", "them",
                                  "these", "those", "item", "items", "dish", "dishes", "order"}]
            if not words:      # "swap IT for ..." -> the item we are talking about
                return await self._target(None)
            m = [i for i in items if any(w in i["name"].lower() or w.rstrip("s") in i["name"].lower() for w in words)]
            if m:
                return m[0]
            return None
        last = self.state.get("last_added")
        for i in items:
            if i["dish_id"] == last:
                return i
        return items[0] if len(items) == 1 else None

    async def _set_qty(self, qty: int | None, delta: int = 0) -> str:
        item = await self._target()
        if item is None:
            ok, cart = await self.t.call("view_cart")
            if ok and cart["is_empty"]:
                return self._ask("Make what two? Your cart is empty - tell me which dish you'd like "
                                 "(for example 'paneer biryani') and I'll set it up.") if qty == 2 else \
                    self._ask(f"Make what {qty}? Your cart is empty - which dish do you want?" if qty else
                              "Add another of what? Your cart is empty - which dish do you want?")
            return self._ask("Which item should I change? " +
                             ", ".join(i["name"] for i in cart["items"]))
        new_q = qty if qty is not None else item["quantity"] + delta
        ok, res = await self.t.call("add_to_cart", {"dish_id": item["dish_id"], "quantity": new_q, "mode": "set"})
        if not ok:
            return f"I couldn't change that: {res}"
        return await self._preview(note=f"Updated {item['name']} to {new_q}. ")

    async def _remove(self, hint: str) -> str:
        item = await self._target(hint)
        if item is None:
            return self._ask("Which item should I remove? Tell me its name.")
        await self.t.call("add_to_cart", {"dish_id": item["dish_id"], "quantity": 0, "mode": "set"})
        ok, cart = await self.t.call("view_cart")
        if ok and cart["is_empty"]:
            return f"Removed {item['name']}. Your cart is empty now - what else would you like?"
        return await self._preview(note=f"Removed {item['name']}. ")

    async def _swap(self, old_hint: str | None, new_hint: str) -> str:
        item = await self._target(old_hint)
        if item is None:
            return self._ask("Which item in your cart should I swap? " +
                             "Tell me its name.")
        ok, cart = await self.t.call("view_cart")
        ok, menu = await self.t.call("get_menu", {"restaurant_id": cart["restaurant_id"], "only_safe": True,
                                                  "veg_only": (item["veg_type"] == "veg") or self._veg_only() or None})
        if not ok:
            return f"I couldn't load the menu: {menu}"
        nh = new_hint.lower()
        cands = [d for d in menu["dishes"] if d["safe_for_you"] and d["dish_id"] != item["dish_id"]]
        cur = item["spice_level"]
        if re.search(r"less spicy|milder|mild|not (?:so )?spicy|kam spicy|thoda kam", nh):
            cands = [d for d in cands if d["spice_level"] < cur]
            cands.sort(key=lambda d: (d["price"] > item["unit_price"], -d["rating"], abs(d["price"] - item["unit_price"])))
            why = f"less spicy, spice {cands[0]['spice_level']} vs {cur}" if cands else "less spicy"
        elif re.search(r"cheaper|less expensive|sasta", nh):
            cands = [d for d in cands if d["price"] < item["unit_price"]]
            cands.sort(key=lambda d: (-d["rating"], d["price"]))
            why = "cheaper"
        elif re.search(r"spicier|more spicy|zyada spicy|hotter", nh):
            cands = [d for d in cands if d["spice_level"] > cur]
            cands.sort(key=lambda d: (d["price"] > item["unit_price"], -d["rating"], d["price"]))
            why = "spicier"
        else:
            words = [w for w in re.findall(r"[a-z]+", nh) if w not in {"something", "a", "an", "the", "else", "different"}]
            cands = [d for d in cands if any(w in d["name"].lower() or w.rstrip("s") in d["name"].lower() for w in words)] \
                if words else cands
            cands.sort(key=lambda d: (-d["rating"], d["price"]))
            why = "what you asked for"
        if item["veg_type"] == "veg":
            cands = [d for d in cands if d["veg_type"] == "veg"]
        if not cands:
            return f"I couldn't find a safe swap for {item['name']} at this restaurant. Want me to look elsewhere?"
        new = cands[0]
        await self.t.call("add_to_cart", {"dish_id": item["dish_id"], "quantity": 0, "mode": "set"})
        ok, res = await self.t.call("add_to_cart", {"dish_id": new["dish_id"], "quantity": item["quantity"], "mode": "set"})
        if not ok:
            await self.t.call("add_to_cart", {"dish_id": item["dish_id"], "quantity": item["quantity"], "mode": "set"})
            return f"I couldn't swap it: {res}"
        return await self._preview(note=f"Swapped {item['name']} for {new['name']} ({why}). ")

    async def _usual(self) -> str:
        from .. import service
        import asyncio
        prefs = await asyncio.to_thread(service.get_preferences, self.user)
        if not prefs["has_history"]:
            return self._ask("I don't have past orders to repeat yet - what would you like to eat?")
        fav = prefs["favourite_dishes"][0]
        return await self._order_dishes([(fav["dish_id"], 1)],
                                        note=f"Your usual - {fav['name']} from {fav['restaurant_name']}. ")