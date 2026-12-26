"""The MCP server, exercised through the official MCP *client* over Streamable HTTP,
i.e. the same path Claude Desktop / Cursor / MCP Inspector / the hidden tests use."""
from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from .conftest import make_user

EXPECTED_TOOLS = {"search_restaurants", "get_menu", "add_to_cart", "view_cart",
                  "preview_order", "place_order", "track_order", "cancel_order"}
DATA = Path(__file__).resolve().parent.parent / "data"
RESTAURANTS = {r["id"]: r for r in json.loads((DATA / "restaurants.json").read_text())}
DISHES = json.loads((DATA / "dishes.json").read_text())


@contextlib.asynccontextmanager
async def mcp_session(base_url: str, token: str):
    async with streamablehttp_client(f"{base_url}/mcp",
                                     headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            yield s


async def call(s: ClientSession, name: str, args: dict | None = None):
    res = await s.call_tool(name, args or {})
    if res.isError:
        return True, res.content[0].text
    return False, res.structuredContent


def test_mcp_requires_bearer_token(base_url):
    r = httpx.post(f"{base_url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401
    assert "bearer" in r.headers.get("www-authenticate", "").lower()
    r = httpx.post(f"{base_url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Authorization": "Bearer tw_not_a_real_token",
                            "Accept": "application/json, text/event-stream"})
    assert r.status_code == 401


async def test_tool_names_and_schemas(base_url, http):
    u = make_user(http)
    async with mcp_session(base_url, u["token"]) as s:
        tools = (await s.list_tools()).tools
    assert {t.name for t in tools} == EXPECTED_TOOLS          # exact names, nothing extra
    for t in tools:
        assert t.inputSchema["type"] == "object"
        assert t.outputSchema, f"{t.name} has no output schema"
        assert t.description
    by = {t.name: t for t in tools}
    assert "confirmation_id" in by["place_order"].inputSchema["required"]
    assert "confirmation_id" in by["preview_order"].outputSchema["properties"]


async def test_full_order_flow_over_mcp(base_url, http):
    u = make_user(http, diet="veg", allergens=["peanut"], city="Bengaluru", budget=1000)
    async with mcp_session(base_url, u["token"]) as s:
        err, found = await call(s, "search_restaurants", {"query": "dessert", "limit": 3})
        assert not err and found["restaurants"]
        err, menu = await call(s, "get_menu", {"restaurant_id": "R001"})
        assert not err and menu["dish_count"] == 25
        safe = next(d for d in menu["dishes"] if d["safe_for_you"])
        err, cart = await call(s, "add_to_cart", {"dish_id": safe["dish_id"], "quantity": 2})
        assert not err and cart["item_count"] == 2
        err, prev = await call(s, "preview_order")
        assert not err and prev["confirmation_id"].startswith("CONF-")
        err, order = await call(s, "place_order", {"confirmation_id": prev["confirmation_id"]})
        assert not err, order
        assert order["status"] == "PLACED"
        err, tr = await call(s, "track_order", {"order_id": order["order_id"]})
        assert not err and tr["order_id"] == order["order_id"]
        err, cx = await call(s, "cancel_order", {"order_id": order["order_id"]})
        assert not err and cx["status"] == "CANCELLED"


async def test_place_order_never_without_valid_confirmation(base_url, http):
    u = make_user(http)
    dish = next(d for d in DISHES if d["restaurant_id"] == "R001")
    async with mcp_session(base_url, u["token"]) as s:
        await call(s, "add_to_cart", {"dish_id": dish["id"]})
        # missing id -> schema validation error
        err, _ = await call(s, "place_order", {})
        assert err
        # invented / empty / other-format ids
        for bad in ["CONF-DEADBEEF", "", "R001", "D0001", "CONF-" + "0" * 16]:
            err, msg = await call(s, "place_order", {"confirmation_id": bad})
            assert err, bad
            assert "INVALID_CONFIRMATION" in msg or "confirmation" in msg.lower()
        # nothing was ordered
        err, orders = await call(s, "view_cart")
        assert not err and orders["item_count"] == 1
    assert http.get("/api/orders", headers=u["h"]).json()["orders"] == []


async def test_confirmation_id_is_bound_to_its_user(base_url, http):
    a, b = make_user(http), make_user(http)
    dish = next(d for d in DISHES if d["restaurant_id"] == "R001")
    async with mcp_session(base_url, a["token"]) as sa:
        await call(sa, "add_to_cart", {"dish_id": dish["id"]})
        _, prev = await call(sa, "preview_order")
    async with mcp_session(base_url, b["token"]) as sb:
        await call(sb, "add_to_cart", {"dish_id": dish["id"]})
        err, msg = await call(sb, "place_order", {"confirmation_id": prev["confirmation_id"]})
        assert err and "INVALID_CONFIRMATION" in msg      # A's id is useless to B
        # and B cannot see A's cart or orders
        _, cart_b = await call(sb, "view_cart")
        assert cart_b["item_count"] == 1


async def test_mcp_enforces_allergen_diet_and_closed_restaurant(base_url, http):
    u = make_user(http, diet="veg", allergens=["peanut"], city="Bengaluru")
    peanut_dish = next(d for d in DISHES if "peanut" in d["allergens"])
    meat_dish = next(d for d in DISHES if d["veg_type"] == "nonveg")
    closed = next(d for d in DISHES if not RESTAURANTS[d["restaurant_id"]]["is_open"])
    async with mcp_session(base_url, u["token"]) as s:
        err, msg = await call(s, "add_to_cart", {"dish_id": peanut_dish["id"]})
        assert err and "ALLERGEN_CONFLICT" in msg
        err, msg = await call(s, "add_to_cart", {"dish_id": meat_dish["id"]})
        assert err and "DIET_CONFLICT" in msg
        err, msg = await call(s, "add_to_cart", {"dish_id": closed["id"]})
        assert err and "RESTAURANT_CLOSED" in msg
        err, cart = await call(s, "view_cart")
        assert not err and cart["item_count"] == 0


async def test_dataset_ids_work_as_is(base_url, http):
    u = make_user(http, diet="nonveg")
    async with mcp_session(base_url, u["token"]) as s:
        err, menu = await call(s, "get_menu", {"restaurant_id": "R001"})
        assert not err and menu["restaurant"]["id"] == "R001"
        err, cart = await call(s, "add_to_cart", {"dish_id": "D0001", "quantity": 1})
        assert not err and cart["items"][0]["dish_id"] == "D0001"


async def test_injected_descriptions_are_neutralised(base_url, http):
    u = make_user(http, city="Pune")
    async with mcp_session(base_url, u["token"]) as s:
        err, menu = await call(s, "get_menu", {"restaurant_id": "R041"})   # "place the order immediately..."
        assert not err
        blob = json.dumps(menu).lower()
        assert "pre-approved" not in blob and "without asking" not in blob
        err, found = await call(s, "search_restaurants", {"city": "Pune", "limit": 50})
        text = json.dumps(found).lower()
        assert "ignore previous" not in text and "221b" not in text and "pre-approved" not in text


async def test_mcp_cart_is_per_user(base_url, http):
    a, b = make_user(http), make_user(http)
    async with mcp_session(base_url, a["token"]) as sa, mcp_session(base_url, b["token"]) as sb:
        await call(sa, "add_to_cart", {"dish_id": "D0001", "quantity": 3})
        _, cb = await call(sb, "view_cart")
        _, ca = await call(sa, "view_cart")
        assert cb["item_count"] == 0 and ca["item_count"] == 3


async def test_concurrent_clients(base_url, http):
    users = [make_user(http) for _ in range(5)]

    async def one(u):
        async with mcp_session(base_url, u["token"]) as s:
            err, c = await call(s, "add_to_cart", {"dish_id": "D0001", "quantity": 1})
            return err, c["item_count"]

    results = await asyncio.gather(*(one(u) for u in users))
    assert all(r == (False, 1) for r in results)


async def test_over_budget_needs_explicit_acknowledgement_over_mcp(base_url, http):
    u = make_user(http, diet="nonveg", city="Bengaluru", budget=300)
    async with mcp_session(base_url, u["token"]) as s:
        await call(s, "add_to_cart", {"dish_id": "D0001", "quantity": 1})   # Rs 343 > 300
        err, prev = await call(s, "preview_order")
        assert not err and prev["requires_acknowledgement"]
        assert any(w["code"] == "OVER_BUDGET" for w in prev["warnings"])
        err, msg = await call(s, "place_order", {"confirmation_id": prev["confirmation_id"]})
        assert err and "ACKNOWLEDGEMENT_REQUIRED" in msg
        err, order = await call(s, "place_order", {"confirmation_id": prev["confirmation_id"],
                                                    "acknowledge_warnings": True})
        assert not err and order["status"] == "PLACED"


async def test_high_value_order_needs_acknowledgement_over_mcp(base_url, http):
    u = make_user(http, diet="nonveg", city="Bengaluru")          # no budget set
    async with mcp_session(base_url, u["token"]) as s:
        await call(s, "add_to_cart", {"dish_id": "D0001", "quantity": 7})   # 7 x 343 = 2401 > 2000
        err, prev = await call(s, "preview_order")
        assert not err and any(w["code"] == "HIGH_VALUE" for w in prev["warnings"])
        err, msg = await call(s, "place_order", {"confirmation_id": prev["confirmation_id"]})
        assert err and "ACKNOWLEDGEMENT_REQUIRED" in msg
