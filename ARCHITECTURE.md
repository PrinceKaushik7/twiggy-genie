# Architecture

## Overview

One ASGI process (FastAPI + the official Python MCP SDK, `mcp` 1.x) and one SQLite file.

```mermaid
flowchart LR
  subgraph Clients
    W[Genie web app<br/>web/index.html]
    C[Claude / Cursor / MCP Inspector]
    T[Hidden tests / curl]
  end
  W -- "REST + SSE  /api" --> API
  C -- "Streamable HTTP  /mcp  (Bearer)" --> AUTHMW[McpAuthMiddleware]
  T --> API
  T --> AUTHMW
  AUTHMW --> MCP[FastMCP tools<br/>app/mcp_server.py]
  subgraph Server["FastAPI process"]
    API[app/api.py] --> SVC
    MCP --> SVC
    API -- "/api/chat" --> AG[Genie agent<br/>rules or LLM]
    AG --> TB[Toolbox + Gate<br/>app/agent]
    TB -- "in-process call_tool" --> MCP
    SVC[service.py<br/>domain logic + simulator] --> GR[guardrails.py]
    SVC --> DB[(SQLite WAL)]
  end
  AG -. "OpenAI-compatible /chat/completions" .-> LLM[(LLM provider, optional)]
```

**Key idea:** there is exactly one implementation of every action (`app/service.py`). REST, MCP and Genie are thin adapters over it, so a rule enforced there (allergen, diet, confirmation id) holds for every client.

## Data model (SQLite, `app/db.py`)

| Table | Purpose |
|---|---|
| `users` | profile: email/password hash (nullable for eval users), name, address, lat/lng, city, diet, allergens (JSON), budget |
| `tokens` | SHA-256 hash of bearer token, user, kind (`session` 30 d / `eval` 72 h), expiry. Raw tokens are never stored |
| `restaurants`, `dishes` | dataset as given (ids unchanged); upserted idempotently at startup; raw descriptions stored verbatim, sanitised on output |
| `carts`, `cart_items` | one cart per user, single restaurant, quantity per dish |
| `confirmations` | `CONF-…` id, user, restaurant, **cart hash**, expiry, `used_at` |
| `orders`, `order_events` | immutable order snapshot (items, prices, address) + status history |
| `chats` | Genie session: messages + agent state (pending preview, last added item, stated budget) |

Every row that matters carries `user_id`; every query filters by the authenticated user.

## The confirmation flow (why the id lives in code)

```
preview_order  ──►  validate cart (open? diet? allergens?)  ──►  INSERT confirmations(id, user, restaurant, cart_hash, expires)
                                                                   (older unused previews of the user are deleted)
place_order(id) ─►  BEGIN IMMEDIATE
                     1 unknown id / other user's id      → INVALID_CONFIRMATION
                     2 already used                      → CONFIRMATION_ALREADY_USED
                     3 expired (10 min)                  → CONFIRMATION_EXPIRED
                     4 cart hash changed                 → CART_CHANGED
                     5 warnings and no acknowledge flag  → ACKNOWLEDGEMENT_REQUIRED
                     6 re-check open + diet + allergens
                     7 create order, mark id used, clear cart
                    COMMIT
```

The cart hash covers restaurant, dish ids, quantities, prices **and the user's diet/allergens**, so changing the cart or profile after the preview invalidates it. A model cannot invent an id, reuse one, or use a stale one; the database says no. The prompt is not a security boundary.

## Genie agent

`POST /api/chat` streams SSE events: `session, tool_call, tool_result, token, cart, preview, order, status, error, done`.

* **Toolbox:** both agents call tools only through `Toolbox`, which calls the MCP tool functions in-process (same schemas, same errors) with the user bound via a contextvar.
* **Gate (`gate.py`)**, conversation-aware and independent of the model:
  * `place_order` only if a matching pending preview exists, it was **shown in an earlier turn**, and the user's latest message is a conservative affirmative (short, no "but/what/?" style blockers);
  * `cancel_order` only if the user's message talks about cancelling;
  * allergens/diet stated in chat are enforced on `add_to_cart` and can only *tighten* the profile.
* **RulesAgent** (default without a key): deterministic parser and planner. *Ask vs act:* it acts when the message names a dish, cuisine, meal or constraint; it asks exactly one question when the request is vague ("something nice") or an edit has no target ("make it two" with an empty cart). If the exact dish is unavailable or unsafe it says so and offers the closest safe alternative, still behind a preview.
* **LLMAgent:** OpenAI-compatible tool calling (max 8 steps, retries on 429/5xx, token + cost accounting). Tool specs come from `mcp.list_tools()`. On provider failure the turn falls back to the rules agent.

## Order simulator

Lazy and restart-safe: status is a pure function of `placed_at` and a stored timeline (sim minutes: ACCEPTED 1, PREPARING 2, OUT_FOR_DELIVERY max(prep, 3), DELIVERED = ETA). Real seconds = sim minutes × `SIM_SECONDS_PER_MIN`. Reads advance and persist the state. No background threads. `/api/orders/{id}/stream` polls this function and pushes each change over SSE.

ETA = prep minutes + travel; travel = max(5, ceil(haversine km / 24 km/h × 60)); user coordinates default to the centroid of the user's city.

## Security notes

* scrypt password hashes; 256-bit random bearer tokens stored hashed; per-IP rate limit on `/api/eval/token`.
* Restaurant text is data: sanitised on output, rendered with `textContent` in the UI.
* MCP DNS-rebinding protection is off because the server sits behind a public hostname; auth is the bearer token.

## Trade-offs and decisions

| Decision | Why | Cost |
|---|---|---|
| SQLite, re-seeded at start | zero-ops, deterministic for graders, transactions via `BEGIN IMMEDIATE` | free-tier disks reset accounts; single writer |
| Official `mcp` v1 pinned `<2` | v2 renamed `FastMCP`; avoid breaking on a fresh install | must upgrade deliberately |
| Stateless Streamable HTTP | works behind proxies/serverless, no session affinity | no server-initiated messages |
| Confirmation id server-side, cart-bound, single-use | safety must not depend on model behaviour | one more round trip per order |
| `get_menu` returns unsafe dishes flagged, not hidden | the assistant can explain *why* it will not order a dish | client must respect `safe_for_you` (server still refuses) |
| Rules agent as default | demo and eval work with no key and no cost | tuned to the sample phrasings; LLM mode generalises better |
| Gate in code on top of tool checks | covers consent (a conversation property) that tools alone cannot see | conservative: some real "yes" variants may need a repeat |
| Closed = dataset `is_open` only | matches the brief; `open_hours` are inconsistent for "now" | no time-based closing |
| Delivery fee ₹0 | dataset gives none | total = sum of dishes |
| Search lists closed restaurants last (`open_only` to hide) | transparency | clients may need the filter |
| No group orders / weather | out of time budget | bonus points not claimed |
