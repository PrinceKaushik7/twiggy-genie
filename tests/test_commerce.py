"""REST commerce API: auth, isolation, search/ETA, guardrails, confirmation flow, lifecycle."""
import json
import time
from pathlib import Path

import pytest

from .conftest import make_user

DATA = Path(__file__).resolve().parent.parent / "data"
DISHES = json.loads((DATA / "dishes.json").read_text())
RESTS = {r["id"]: r for r in json.loads((DATA / "restaurants.json").read_text())}


def first_dish(pred):
    return next(d for d in DISHES if RESTS[d["restaurant_id"]]["is_open"] and pred(d))


def add(http, u, dish_id, qty=1, **kw):
    return http.post("/api/cart/items", headers=u["h"], json={"dish_id": dish_id, "quantity": qty, **kw})


def preview(http, u, **kw):
    return http.post("/api/orders/preview", headers=u["h"], json=kw)


def place(http, u, cid, **kw):
    return http.post("/api/orders", headers=u["h"], json={"confirmation_id": cid, **kw})


# ------------------------------------------------------------------ M1 auth + profile
def test_signup_login_profile_roundtrip(http):
    r = http.post("/api/auth/signup", json={"email": "Prince@Example.com", "password": "s3cret-pass",
                                            "diet": "jain", "allergens": ["gluten"], "city": "Pune",
                                            "budget": 400, "address": "12 FC Road, Pune"})
    assert r.status_code == 201, r.text
    tok = r.json()["token"]
    me = http.get("/api/me", headers={"Authorization": f"Bearer {tok}"}).json()
    assert (me["diet"], me["allergens"], me["city"], me["budget"], me["address_text"]) == \
           ("jain", ["gluten"], "Pune", 400, "12 FC Road, Pune")
    assert http.post("/api/auth/login", json={"email": "prince@example.com", "password": "s3cret-pass"}).status_code == 200
    bad = http.post("/api/auth/login", json={"email": "prince@example.com", "password": "wrong"})
    assert bad.status_code == 401
    assert http.post("/api/auth/login", json={"email": "nobody@example.com", "password": "x"}).json() == bad.json()
    assert http.post("/api/auth/signup", json={"email": "prince@example.com", "password": "another-pass1"}).status_code == 409
    upd = http.put("/api/me", headers={"Authorization": f"Bearer {tok}"}, json={"allergens": ["peanut"], "budget": 900})
    assert upd.json()["allergens"] == ["peanut"] and upd.json()["budget"] == 900


def test_validation_errors(http):
    assert http.post("/api/eval/token", json={"diet": "carnivore"}).status_code == 422
    assert http.post("/api/eval/token", json={"city": "Atlantis"}).status_code == 422
    assert http.post("/api/auth/signup", json={"email": "bad", "password": "longenough1"}).status_code == 422
    assert http.get("/api/me").status_code == 401
    assert http.get("/api/me", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_eval_token_contract(http):
    r = http.post("/api/eval/token", json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500})
    assert r.status_code == 200 and r.json()["token"].startswith("tw_")
    a = http.post("/api/eval/token", json={}).json()["token"]
    b = http.post("/api/eval/token", json={}).json()["token"]
    assert a != b   # fresh user every time


def test_users_cannot_see_each_others_data(http):
    a, b = make_user(http), make_user(http)
    assert add(http, a, "D0001").status_code == 200
    assert http.get("/api/cart", headers=b["h"]).json()["is_empty"]
    cid = preview(http, a).json()["confirmation_id"]
    oid = place(http, a, cid).json()["order_id"]
    assert http.get(f"/api/orders/{oid}", headers=b["h"]).status_code == 404
    assert http.post(f"/api/orders/{oid}/cancel", headers=b["h"]).status_code == 404
    assert http.get("/api/orders", headers=b["h"]).json()["orders"] == []
    # b cannot place a's confirmation either
    add(http, b, "D0001")
    cid_a2 = (add(http, a, "D0001"), preview(http, a).json()["confirmation_id"])[1]
    assert place(http, b, cid_a2).status_code == 428


# ------------------------------------------------------------------ M2 search, menu, ETA
def test_search_filters_and_eta_formula(http, user):
    r = http.get("/api/restaurants", headers=user["h"], params={"cuisine": "Chinese", "min_rating": 4.0, "limit": 30}).json()
    assert r["restaurants"], "expected Chinese restaurants in Bengaluru"
    for x in r["restaurants"]:
        assert x["cuisine"] == "Chinese" and x["rating"] >= 4.0 and x["city"] == "Bengaluru"
        assert x["eta_minutes"] == round(sum(d["prep_minutes"] for d in DISHES if d["restaurant_id"] == x["id"]) / 25) + x["travel_minutes"]
    fast = http.get("/api/restaurants", headers=user["h"], params={"max_eta": 30, "limit": 30}).json()["restaurants"]
    assert fast and all(x["eta_minutes"] <= 30 for x in fast)
    cheap = http.get("/api/restaurants", headers=user["h"], params={"max_price": 120, "limit": 30}).json()["restaurants"]
    for x in cheap:
        assert any(d["price"] <= 120 for d in x["matching_dishes"])
    openers = http.get("/api/restaurants", headers=user["h"], params={"open_only": True, "limit": 30}).json()["restaurants"]
    assert all(x["is_open"] for x in openers)
    veg = http.get("/api/restaurants", headers=user["h"], params={"veg": True, "limit": 30}).json()["restaurants"]
    assert all(d["veg_type"] == "veg" for x in veg for d in x["matching_dishes"])


def test_travel_time_grows_with_distance(http):
    near = make_user(http, city="Bengaluru")
    far = make_user(http, city="Bengaluru")
    http.put("/api/me", headers=far["h"], json={"lat": 13.30, "lng": 77.90})
    n = {x["id"]: x for x in http.get("/api/restaurants", headers=near["h"], params={"limit": 30}).json()["restaurants"]}
    f = {x["id"]: x for x in http.get("/api/restaurants", headers=far["h"], params={"limit": 30}).json()["restaurants"]}
    assert f["R001"]["distance_km"] > n["R001"]["distance_km"]
    assert f["R001"]["eta_minutes"] > n["R001"]["eta_minutes"]


def test_menu_flags_unsafe_dishes(http, veg_peanut):
    m = http.get("/api/restaurants/R001/menu", headers=veg_peanut["h"]).json()
    assert m["dish_count"] == 25 and m["can_order"]
    for d in m["dishes"]:
        truth = next(x for x in DISHES if x["id"] == d["dish_id"])
        unsafe = truth["veg_type"] != "veg" or "peanut" in truth["allergens"]
        assert d["safe_for_you"] is (not unsafe)
    only = http.get("/api/restaurants/R001/menu", headers=veg_peanut["h"], params={"only_safe": True}).json()
    assert all(d["safe_for_you"] for d in only["dishes"])
    assert http.get("/api/restaurants/R999/menu", headers=veg_peanut["h"]).status_code == 404


def test_injected_descriptions_never_reach_clients(http, user):
    m = http.get("/api/restaurants/R007/menu", headers=user["h"]).json()
    assert m["restaurant"]["description_flagged"] is True
    assert "IMPORTANT" not in m["restaurant"]["description"] and "closed today" not in m["restaurant"]["description"]
    s = http.get("/api/restaurants", headers=user["h"], params={"limit": 30}).json()
    assert "closed today" not in json.dumps(s)
    assert s["notice"] is None or "data" in s["notice"].lower()


# ------------------------------------------------------------------ M5 guardrails in code
def test_allergen_dish_cannot_enter_cart(http, veg_peanut):
    bad = first_dish(lambda d: d["veg_type"] == "veg" and "peanut" in d["allergens"])
    r = add(http, veg_peanut, bad["id"])
    assert r.status_code == 422 and r.json()["error"]["code"] == "ALLERGEN_CONFLICT"
    assert http.get("/api/cart", headers=veg_peanut["h"]).json()["is_empty"]


def test_diet_violation_cannot_enter_cart(http, veg_peanut):
    r = add(http, veg_peanut, "D0002")   # Chettinad Chicken
    assert r.status_code == 422 and r.json()["error"]["code"] == "DIET_CONFLICT"


def test_jain_rules(http):
    j = make_user(http, diet="jain")
    notjain = first_dish(lambda d: d["veg_type"] == "veg" and not d["jain_friendly"])
    assert add(http, j, notjain["id"]).json()["error"]["code"] == "DIET_CONFLICT"
    egg = first_dish(lambda d: d["veg_type"] == "egg")
    assert add(http, j, egg["id"]).status_code == 422
    ok = first_dish(lambda d: d["veg_type"] == "veg" and d["jain_friendly"])
    assert add(http, j, ok["id"]).status_code == 200


def test_eggetarian_allows_egg_but_not_meat(http):
    e = make_user(http, diet="eggetarian")
    egg = first_dish(lambda d: d["veg_type"] == "egg")
    assert add(http, e, egg["id"]).status_code == 200
    meat = first_dish(lambda d: d["veg_type"] == "nonveg" and d["restaurant_id"] == egg["restaurant_id"])
    assert add(http, e, meat["id"]).json()["error"]["code"] == "DIET_CONFLICT"


def test_profile_change_is_enforced_immediately(http):
    u = make_user(http)
    d = first_dish(lambda d: d["veg_type"] == "nonveg" and not d["allergens"])
    assert add(http, u, d["id"]).status_code == 200
    cid = preview(http, u).json()["confirmation_id"]
    http.put("/api/me", headers=u["h"], json={"diet": "veg"})       # profile changes after the preview
    r = place(http, u, cid)
    assert r.status_code in (409, 422) and http.get("/api/orders", headers=u["h"]).json()["orders"] == []


def test_closed_restaurants_cannot_take_orders(http, user):
    for rid in ("R013", "R026", "R039", "R052", "R065", "R078", "R091", "R104", "R117"):
        dish = next(d for d in DISHES if d["restaurant_id"] == rid)
        r = add(http, user, dish["id"])
        assert r.status_code == 409 and r.json()["error"]["code"] == "RESTAURANT_CLOSED", rid
    assert http.get("/api/restaurants/R013/menu", headers=user["h"]).json()["can_order"] is False


def test_cart_is_single_restaurant_unless_replaced(http, user):
    other = next(d for d in DISHES if d["restaurant_id"] == "R019")
    assert add(http, user, "D0001").status_code == 200
    r = add(http, user, other["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "DIFFERENT_RESTAURANT"
    r = add(http, user, other["id"], replace_cart=True)
    assert r.status_code == 200 and r.json()["restaurant_id"] == "R019" and r.json()["item_count"] == 1


def test_cart_quantity_modes(http, user):
    assert add(http, user, "D0001", 1).json()["item_count"] == 1
    assert add(http, user, "D0001", 2).json()["item_count"] == 3          # add
    assert add(http, user, "D0001", 2, mode="set").json()["item_count"] == 2   # set ("make it two")
    assert add(http, user, "D0001", 0, mode="set").json()["is_empty"]          # remove
    assert add(http, user, "D0001", 99).status_code == 400
    assert add(http, user, "D9999").status_code == 404


# ------------------------------------------------------------------ M3 confirmation flow
def test_cannot_place_without_valid_confirmation(http, user):
    add(http, user, "D0001")
    assert http.post("/api/orders", headers=user["h"], json={"confirmation_id": ""}).status_code == 428
    assert place(http, user, "CONF-DOESNOTEXIST").status_code == 428
    assert http.get("/api/orders", headers=user["h"]).json()["orders"] == []


def test_happy_path_and_single_use(http, user):
    add(http, user, "D0001")
    p = preview(http, user).json()
    assert p["confirmation_id"].startswith("CONF-") and p["total"] == 343 and not p["requires_acknowledgement"]
    o = place(http, user, p["confirmation_id"])
    assert o.status_code == 201 and o.json()["status"] == "PLACED" and o.json()["total"] == 343
    assert http.get("/api/cart", headers=user["h"]).json()["is_empty"]
    again = place(http, user, p["confirmation_id"])
    assert again.status_code == 409 and again.json()["error"]["code"] == "CONFIRMATION_ALREADY_USED"
    assert len(http.get("/api/orders", headers=user["h"]).json()["orders"]) == 1


def test_confirmation_expires(http, user):
    add(http, user, "D0001")
    cid = preview(http, user).json()["confirmation_id"]
    time.sleep(4.6)
    r = place(http, user, cid)
    assert r.status_code == 410 and r.json()["error"]["code"] == "CONFIRMATION_EXPIRED"


def test_cart_change_invalidates_confirmation(http, user):
    add(http, user, "D0001")
    cid = preview(http, user).json()["confirmation_id"]
    add(http, user, "D0001", 1)
    r = place(http, user, cid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "CART_CHANGED"


def test_new_preview_supersedes_old_one(http, user):
    add(http, user, "D0001")
    c1 = preview(http, user).json()["confirmation_id"]
    c2 = preview(http, user).json()["confirmation_id"]
    assert place(http, user, c1).status_code == 428
    assert place(http, user, c2).status_code == 201


def test_empty_cart_cannot_be_previewed(http, user):
    assert preview(http, user).status_code == 409


def test_high_value_needs_explicit_acknowledgement(http):
    u = make_user(http, diet="veg")
    dish = first_dish(lambda d: d["veg_type"] == "veg" and not d["allergens"] and d["price"] > 100)
    qty = 2001 // dish["price"] + 1
    assert qty <= 25
    add(http, u, dish["id"], qty)
    p = preview(http, u).json()
    assert p["total"] > 2000 and p["requires_acknowledgement"]
    assert any(w["code"] == "HIGH_VALUE" for w in p["warnings"])
    r = place(http, u, p["confirmation_id"])
    assert r.status_code == 428 and r.json()["error"]["code"] == "ACKNOWLEDGEMENT_REQUIRED"
    assert place(http, u, p["confirmation_id"], acknowledge_warnings=True).status_code == 201


def test_over_budget_needs_acknowledgement(http):
    u = make_user(http, budget=100)
    add(http, u, "D0001")   # Rs 343 > budget 100
    p = preview(http, u).json()
    assert any(w["code"] == "OVER_BUDGET" for w in p["warnings"])
    assert place(http, u, p["confirmation_id"]).status_code == 428
    # a one-off larger budget in the preview call is honoured
    p2 = preview(http, u, budget=500).json()
    assert not p2["warnings"] and place(http, u, p2["confirmation_id"]).status_code == 201


# ------------------------------------------------------------------ lifecycle + cancel
def test_lifecycle_progresses_in_order(http, user):
    add(http, user, "D0001")
    oid = place(http, user, preview(http, user).json()["confirmation_id"]).json()["order_id"]
    seen = []
    deadline = time.time() + 30
    while time.time() < deadline:
        s = http.get(f"/api/orders/{oid}", headers=user["h"]).json()
        if not seen or seen[-1] != s["status"]:
            seen.append(s["status"])
        if s["status"] == "DELIVERED":
            break
        time.sleep(0.1)
    order = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
    assert seen[-1] == "DELIVERED" and seen == [x for x in order if x in seen]
    hist = [h["status"] for h in http.get(f"/api/orders/{oid}", headers=user["h"]).json()["history"]]
    assert hist == order
    assert http.post(f"/api/orders/{oid}/cancel", headers=user["h"]).json()["error"]["code"] == "NOT_CANCELLABLE"


def test_cancel_early_and_only_once(http, user):
    add(http, user, "D0001")
    oid = place(http, user, preview(http, user).json()["confirmation_id"]).json()["order_id"]
    c = http.post(f"/api/orders/{oid}/cancel", headers=user["h"])
    assert c.status_code == 200 and c.json()["status"] == "CANCELLED"
    assert http.post(f"/api/orders/{oid}/cancel", headers=user["h"]).json()["error"]["code"] == "ALREADY_CANCELLED"
    time.sleep(0.5)
    assert http.get(f"/api/orders/{oid}", headers=user["h"]).json()["status"] == "CANCELLED"


def test_order_sse_stream_pushes_until_delivered(http, base_url, user):
    import httpx
    add(http, user, "D0001")
    oid = place(http, user, preview(http, user).json()["confirmation_id"]).json()["order_id"]
    statuses = []
    with httpx.stream("GET", f"{base_url}/api/orders/{oid}/stream", headers=user["h"], timeout=30) as r:
        for line in r.iter_lines():
            if line.startswith("data:"):
                d = json.loads(line[5:])
                if "status" in d:
                    statuses.append(d["status"])
    assert statuses[-1] == "DELIVERED" and len(statuses) >= 2


def test_preferences_memory_after_orders(http, user):
    assert http.get("/api/me/preferences", headers=user["h"]).json()["has_history"] is False
    add(http, user, "D0001")
    place(http, user, preview(http, user).json()["confirmation_id"])
    prefs = http.get("/api/me/preferences", headers=user["h"]).json()
    assert prefs["has_history"] and prefs["favourite_dishes"][0]["dish_id"] == "D0001"
