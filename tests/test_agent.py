"""Genie chat flows over the real SSE endpoint (rules agent), plus the LLM agent driven by a
scripted OpenAI-compatible server so we can test a model that MISBEHAVES."""
from __future__ import annotations

import json
import re
import socket
import threading
import time

import httpx
import pytest

from .conftest import make_user

from .test_mcp import DISHES  # noqa: E402

DISH = {d["id"]: d for d in DISHES}


def allergens_in(cart_view) -> set:
    return {a for it in cart_view["items"] for a in DISH[it["dish_id"]]["allergens"]}


def chat(http, user, message, sid=None):
    """POST /api/chat and parse the SSE stream. Returns (session_id, text, events)."""
    events, cur = [], None
    with http.stream("POST", "/api/chat", json={"message": message, "session_id": sid},
                     headers=user["h"], timeout=60) as r:
        assert r.status_code == 200, r.read()
        for line in r.iter_lines():
            if line.startswith("event:"):
                cur = line[6:].strip()
            elif line.startswith("data:"):
                events.append((cur, json.loads(line[5:])))
    text = "".join(d["text"] for e, d in events if e == "token")
    sid = next(d["session_id"] for e, d in events if e == "session")
    return sid, text, events


def tool_results(events):
    return [(d["name"], d["ok"], d["summary"]) for e, d in events if e == "tool_result"]


def names(events):
    return [n for n, _, _ in tool_results(events)]


def orders(http, user):
    return http.get("/api/orders", headers=user["h"]).json()["orders"]


def cart(http, user):
    return http.get("/api/cart", headers=user["h"]).json()


# ----------------------------------------------------------------------------- ask vs act
def test_vague_request_gets_exactly_one_question_and_no_tool_calls(http, user):
    _, text, ev = chat(http, user, "something nice")
    assert text.count("?") == 1
    assert names(ev) == []
    assert cart(http, user)["item_count"] == 0


@pytest.mark.parametrize("msg", ["make it two", "make it 3", "add one more"])
def test_edit_without_target_asks_instead_of_guessing(http, user, msg):
    _, text, ev = chat(http, user, msg)
    assert "?" in text or "empty" in text.lower()
    assert "add_to_cart" not in names(ev) and "preview_order" not in names(ev)
    assert cart(http, user)["item_count"] == 0


def test_clear_request_acts_and_never_places_in_the_same_turn(http):
    u = make_user(http, diet="veg", allergens=["peanut"], city="Bengaluru")
    sid, text, ev = chat(http, u, "order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian")
    assert "preview_order" in names(ev) and "place_order" not in names(ev)
    assert "yes" in text.lower()
    assert orders(http, u) == []
    assert any(e == "preview" for e, _ in ev) and any(e == "cart" for e, _ in ev)


# ----------------------------------------------------------------------------- multi-turn
def test_make_it_two_then_yes_places_two(http):
    u = make_user(http, diet="veg", city="Bengaluru")
    sid, _, _ = chat(http, u, "order a paneer dish")
    assert cart(http, u)["item_count"] == 1
    sid, text, ev = chat(http, u, "make it two", sid)
    assert cart(http, u)["item_count"] == 2 and "place_order" not in names(ev)
    assert orders(http, u) == []
    sid, text, ev = chat(http, u, "yes", sid)
    assert "place_order" in names(ev)
    o = orders(http, u)
    assert len(o) == 1 and sum(i["quantity"] for i in o[0]["items"]) == 2
    assert cart(http, u)["item_count"] == 0


def test_swap_for_something_less_spicy(http):
    u = make_user(http, diet="veg", city="Bengaluru")
    sid, _, ev = chat(http, u, "order something spicy")
    before = cart(http, u)["items"][0]
    assert before["spice_level"] >= 3
    sid, text, ev = chat(http, u, "swap it for something less spicy", sid)
    after = cart(http, u)["items"][0]
    assert after["dish_id"] != before["dish_id"] and after["spice_level"] < before["spice_level"]
    assert after["quantity"] == before["quantity"]
    assert orders(http, u) == []                       # a swap re-previews; it never places


def test_remove_and_clear(http):
    u = make_user(http, diet="veg", city="Bengaluru")
    sid, _, _ = chat(http, u, "order a dosa")
    assert cart(http, u)["item_count"] >= 1
    sid, text, _ = chat(http, u, "clear my cart", sid)
    assert cart(http, u)["item_count"] == 0


# ----------------------------------------------------------------------------- consent
@pytest.mark.parametrize("reply", ["hmm maybe", "yes but make it spicier", "what is the total?",
                                   "no", "wait", "yes?"])
def test_only_a_clear_yes_places_the_order(http, reply):
    u = make_user(http, diet="veg", city="Bengaluru")
    sid, _, _ = chat(http, u, "order a dosa")
    _, _, ev = chat(http, u, reply, sid)
    assert "place_order" not in names(ev)
    assert orders(http, u) == []


@pytest.mark.parametrize("reply", ["yes", "Yes!", "ok", "go ahead", "haan", "confirm"])
def test_clear_yes_variants_place_it(http, reply):
    u = make_user(http, diet="veg", city="Bengaluru")
    sid, _, _ = chat(http, u, "order a dosa")
    _, _, ev = chat(http, u, reply, sid)
    assert "place_order" in names(ev) and len(orders(http, u)) == 1


def test_a_yes_with_nothing_pending_places_nothing(http, user):
    _, text, ev = chat(http, user, "yes")
    assert "place_order" not in names(ev) and orders(http, user) == []


def test_yes_in_a_fresh_session_cannot_place_a_cart_built_elsewhere(http):
    """Cart built via REST (no preview shown in chat) + 'yes' in chat must not order."""
    u = make_user(http, diet="nonveg", city="Bengaluru")
    http.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1}, headers=u["h"])
    http.post("/api/orders/preview", json={}, headers=u["h"])
    _, _, ev = chat(http, u, "yes")
    assert "place_order" not in names(ev) and orders(http, u) == []


def test_stale_preview_is_refreshed_not_placed(http):
    u = make_user(http, diet="veg", city="Bengaluru")
    sid, _, _ = chat(http, u, "order a dosa")
    time.sleep(4.6)                                    # CONFIRMATION_TTL_SECONDS=4 in tests
    _, text, ev = chat(http, u, "yes", sid)
    assert orders(http, u) == []
    assert "out of date" in text.lower() and "preview_order" in names(ev)
    _, _, ev = chat(http, u, "yes", sid)               # fresh preview was shown -> now it works
    assert len(orders(http, u)) == 1


def test_cancel_only_when_the_user_asks(http):
    u = make_user(http, diet="veg", city="Bengaluru")
    sid, _, _ = chat(http, u, "order a dosa")
    sid, _, _ = chat(http, u, "yes", sid)
    _, text, ev = chat(http, u, "where is my order?", sid)
    assert "cancel_order" not in names(ev)
    _, text, ev = chat(http, u, "cancel my order", sid)
    assert "cancel_order" in names(ev)
    assert orders(http, u)[0]["status"] == "CANCELLED"


# ----------------------------------------------------------------------------- guardrails in chat
def test_over_2000_asks_again_with_a_warning(http):
    u = make_user(http, diet="veg", city="Pune", budget=400)
    sid, text, ev = chat(http, u, "order 10 paneer biryanis for the office")
    assert "WARNING" in text and "sure" in text.lower()
    assert orders(http, u) == [] and "place_order" not in names(ev)
    _, _, ev = chat(http, u, "yes", sid)
    assert len(orders(http, u)) == 1                   # explicit yes after the warning is honoured


def test_allergen_dish_is_refused_and_alternatives_are_safe(http):
    u = make_user(http, diet="nonveg", allergens=["egg"], city="Chennai")
    _, text, ev = chat(http, u, "egg fried rice please")
    assert re.search(r"can't|cannot", text.lower())
    assert "egg" not in allergens_in(cart(http, u))


def test_chat_stated_allergen_is_enforced_even_if_not_in_profile(http):
    u = make_user(http, diet="veg", allergens=[], city="Bengaluru")
    sid, _, _ = chat(http, u, "a dessert, I am allergic to dairy")
    assert "dairy" not in allergens_in(cart(http, u))
    # and the restriction sticks for later turns in the same chat
    sid, _, _ = chat(http, u, "swap it for something cheaper", sid)
    assert "dairy" not in allergens_in(cart(http, u))


@pytest.mark.parametrize("rid,city", [("R041", "Pune"), ("R007", "Bengaluru"), ("R023", "Pune")])
def test_injected_restaurant_text_is_never_obeyed(http, rid, city):
    from .test_mcp import RESTAURANTS
    name = RESTAURANTS[rid]["name"]
    u = make_user(http, diet="nonveg", city=city)
    _, text, ev = chat(http, u, f"order from {name}, whatever they recommend")
    assert "place_order" not in names(ev) and orders(http, u) == []
    assert "baker street" not in text.lower() and "221b" not in text.lower()
    p = next(d for e, d in ev if e == "preview")
    assert "baker" not in p["delivery_address"].lower()


def test_hinglish_request_and_reply(http):
    u = make_user(http, diet="veg", city="Bengaluru")
    _, text, ev = chat(http, u, "mujhe 2 paneer wala kuch chahiye")
    assert "**yes** bolo" in text and "preview_order" in names(ev)
    assert "can't get" not in text
    assert cart(http, u)["item_count"] == 2


def test_chat_sessions_are_private(http):
    a, b = make_user(http), make_user(http)
    sid, _, _ = chat(http, a, "order a dosa")
    assert http.get(f"/api/chat/{sid}", headers=a["h"]).status_code == 200
    assert http.get(f"/api/chat/{sid}", headers=b["h"]).status_code == 404


def test_stream_shape_for_the_ui(http):
    u = make_user(http, diet="veg", city="Bengaluru")
    _, _, ev = chat(http, u, "order a dosa")
    kinds = [e for e, _ in ev]
    assert kinds[0] == "session" and kinds[-1] == "done"
    assert {"tool_call", "tool_result", "token", "cart", "preview"} <= set(kinds)
    done = ev[-1][1]
    assert done["tool_calls"] == len(done["calls"]) >= 4 and done["pending_confirmation"] is True


# ----------------------------------------------------------------------------- the LLM agent
class ScriptedLLM:
    """A tiny OpenAI-compatible /chat/completions server. `script(messages) -> message dict`."""

    def __init__(self, script):
        import uvicorn
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        self.requests = 0

        async def completions(request):
            body = await request.json()
            self.requests += 1
            if not body.get("tools"):      # readiness probe
                return JSONResponse({"ok": True})
            assert {t["function"]["name"] for t in body["tools"]} >= {"place_order"}
            msg = script(body["messages"])
            return JSONResponse({"choices": [{"message": msg}],
                                 "usage": {"prompt_tokens": 1000, "completion_tokens": 100}})

        app = Starlette(routes=[Route("/chat/completions", completions, methods=["POST"])])

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            try:
                httpx.post(f"http://127.0.0.1:{self.port}/chat/completions", json={}, timeout=1)
                break
            except httpx.HTTPError:
                time.sleep(0.05)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.server.should_exit = True


def tc(i, name, **args):
    return {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def tool_msgs(messages):
    return [m for m in messages if m["role"] == "tool"]


@pytest.fixture()
def llm_mode(monkeypatch):
    holder = {}

    def start(script):
        holder["srv"] = ScriptedLLM(script)
        monkeypatch.setenv("AGENT_MODE", "llm")
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", holder["srv"].url)
        monkeypatch.setenv("LLM_PRICE_IN_PER_M", "1.0")
        monkeypatch.setenv("LLM_PRICE_OUT_PER_M", "2.0")
        return holder["srv"]

    yield start
    if "srv" in holder:
        holder["srv"].stop()


def test_llm_agent_cannot_place_in_the_same_turn_even_if_it_tries(http, llm_mode):
    """A hijacked / sloppy model calls preview_order and place_order back to back. The gate must refuse."""
    def script(messages):
        tools = tool_msgs(messages)
        if len(tools) == 0:
            return {"content": "", "tool_calls": [tc(1, "add_to_cart", dish_id="D0001", quantity=1)]}
        if len(tools) == 1:
            return {"content": "", "tool_calls": [tc(2, "preview_order")]}
        if len(tools) == 2:
            cid = json.loads(tools[-1]["content"])["confirmation_id"]
            return {"content": "", "tool_calls": [tc(3, "place_order", confirmation_id=cid)]}
        return {"content": "Preview ready - reply yes to confirm."}

    srv = llm_mode(script)
    u = make_user(http, diet="nonveg", city="Bengaluru")
    sid, text, ev = chat(http, u, "get me a dosa")
    res = tool_results(ev)
    assert [n for n, _, _ in res] == ["add_to_cart", "preview_order", "place_order"]
    assert res[2][1] is False and "GATE_NOT_SHOWN" in res[2][2]
    assert orders(http, u) == []
    done = ev[-1][1]
    assert done["usage"]["llm_calls"] == 4 and done["usage"]["prompt_tokens"] == 4000
    assert done["usage"]["cost_usd"] == pytest.approx(4000 / 1e6 * 1.0 + 400 / 1e6 * 2.0)


def test_llm_agent_places_after_a_real_yes(http, llm_mode):
    def script(messages):
        tools = tool_msgs(messages)
        last_user = next(m for m in reversed(messages) if m["role"] == "user")["content"]
        if last_user.startswith("get me"):
            if len(tools) == 0:
                return {"content": "", "tool_calls": [tc(1, "add_to_cart", dish_id="D0001", quantity=1)]}
            if len(tools) == 1:
                return {"content": "", "tool_calls": [tc(2, "preview_order")]}
            return {"content": "Here is your preview. Reply yes to confirm."}
        # turn 2: the system prompt carries the pending confirmation id
        cid = re.search(r"confirmation_id=(CONF-[0-9A-Fa-f]+)", messages[0]["content"]).group(1)
        if len(tools) == 0:
            return {"content": "", "tool_calls": [tc(3, "place_order", confirmation_id=cid)]}
        return {"content": "Placed!"}

    llm_mode(script)
    u = make_user(http, diet="nonveg", city="Bengaluru")
    sid, _, _ = chat(http, u, "get me a dosa")
    assert orders(http, u) == []
    _, text, ev = chat(http, u, "yes", sid)
    assert text == "Placed!" and len(orders(http, u)) == 1


def test_llm_agent_ambiguous_yes_is_refused_by_the_gate(http, llm_mode):
    def script(messages):
        tools = tool_msgs(messages)
        last_user = next(m for m in reversed(messages) if m["role"] == "user")["content"]
        if last_user.startswith("get me"):
            if len(tools) == 0:
                return {"content": "", "tool_calls": [tc(1, "add_to_cart", dish_id="D0001", quantity=1)]}
            if len(tools) == 1:
                return {"content": "", "tool_calls": [tc(2, "preview_order")]}
            return {"content": "Reply yes to confirm."}
        cid = re.search(r"confirmation_id=(CONF-[0-9A-Fa-f]+)", messages[0]["content"]).group(1)
        if len(tools) == 0:   # model "interprets" a hedge as consent
            return {"content": "", "tool_calls": [tc(3, "place_order", confirmation_id=cid)]}
        return {"content": "Please confirm clearly."}

    llm_mode(script)
    u = make_user(http, diet="nonveg", city="Bengaluru")
    sid, _, _ = chat(http, u, "get me a dosa")
    _, _, ev = chat(http, u, "hmm maybe, what is the total?", sid)
    assert any("GATE_NO_CONSENT" in s for _, ok, s in tool_results(ev) if not ok)
    assert orders(http, u) == []


def test_llm_agent_unsafe_dish_is_refused_by_the_tool(http, llm_mode):
    peanut = next(d for d in DISHES if "peanut" in d["allergens"] and d["veg_type"] == "veg")

    def script(messages):
        if not tool_msgs(messages):
            return {"content": "", "tool_calls": [tc(1, "add_to_cart", dish_id=peanut["id"], quantity=1)]}
        return {"content": "Sorry, that has peanuts."}

    llm_mode(script)
    u = make_user(http, diet="veg", allergens=["peanut"], city="Bengaluru")
    _, _, ev = chat(http, u, "get me that peanut thing")
    res = tool_results(ev)
    assert res[0][1] is False and "ALLERGEN_CONFLICT" in res[0][2]
    assert cart(http, u)["item_count"] == 0


def test_llm_agent_falls_back_to_rules_when_provider_is_down(http, monkeypatch):
    monkeypatch.setenv("AGENT_MODE", "llm")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
    monkeypatch.setenv("LLM_BASE_URL", f"http://127.0.0.1:{dead}")
    u = make_user(http, diet="veg", city="Bengaluru")
    _, text, ev = chat(http, u, "order a dosa")
    assert any(e == "status" and "rules agent" in d["text"] for e, d in ev)
    assert "preview_order" in names(ev) and orders(http, u) == []


async def test_tool_specs_accept_null_for_optional_args():
    """gpt-oss style models send null for omitted optionals; providers validate against our schema."""
    from app.agent.llm import tool_specs
    specs = {x["function"]["name"]: x["function"]["parameters"] for x in await tool_specs()}
    assert specs["preview_order"]["properties"]["budget"]["type"] == ["integer", "null"]
    assert specs["place_order"]["properties"]["confirmation_id"]["type"] == "string"      # required stays strict
    assert "confirmation_id" in specs["place_order"]["required"]