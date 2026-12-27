# Twiggy Genie

Order food from **any MCP-capable AI assistant** (Claude, Cursor, MCP Inspector) or from Twiggy's own chat, **Genie**.
One FastAPI process serves three things: the **Commerce API** (`/api`), the remote **MCP server** (`/mcp`) and the **Genie web app** (`/`).

> **Live app:** https://twiggy-genie-xiy8.onrender.com · **MCP endpoint:** https://twiggy-genie-xiy8.onrender.com/mcp · **Health:** https://twiggy-genie-xiy8.onrender.com/api/health

Genie and external MCP clients use the **same tool functions**. Safety is enforced in code (server side), never only in a prompt.

## Quick start (local)

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # optional; the app runs with no key (deterministic "rules" agent)
uvicorn app.main:app --port 8000
# open http://localhost:8000
```

Run the tests (84) and the eval:

```bash
python -m pytest -q
python scripts/eval.py --mode rules            # no key needed, starts its own server + temp DB
python scripts/eval.py --mode llm              # needs LLM_API_KEY (see "Eval results")
python scripts/eval.py --base-url https://<live-url> --mode rules   # against the deployed app
```

Docker: `docker build -t twiggy . && docker run -p 8000:8000 -e PORT=8000 twiggy`.
Render: `render.yaml` is included (set `LLM_API_KEY` in the dashboard only).

## Get a test token (works on REST and MCP)

```bash
curl -s -X POST $URL/api/eval/token -H 'content-type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
# -> {"token":"tw_...","user_id":..,"profile":{...}}
```

* `diet`: `veg | jain | eggetarian | nonveg` · `allergens`: e.g. `peanut, tree_nut, dairy, gluten, soy, egg, shellfish` · `city`: one of the 6 dataset cities · `budget`: rupees (all optional).
* Every call creates a **fresh user**. The token is a bearer for `/mcp` and for every `/api` route; it expires after 72 h.
* Real accounts: `POST /api/auth/signup` and `POST /api/auth/login` (email + password, scrypt-hashed) return a 30-day token. The web app has **Quick start**, **Sign up** and **Log in** tabs.

**Test logins:** there are no shared passwords. Use *Quick start* in the UI, or the token call above. To try signup: `curl -X POST $URL/api/auth/signup -H 'content-type: application/json' -d '{"email":"you@example.com","password":"a-long-password","diet":"jain","city":"Mumbai"}'`.

## Connect an MCP client

Endpoint: `https://<host>/mcp` (Streamable HTTP, stateless) · header `Authorization: Bearer <token>`. The web app's **MCP** button shows both ready to copy.

* **MCP Inspector:** `npx @modelcontextprotocol/inspector` → transport *Streamable HTTP*, URL above, add the Authorization header.
* **Cursor** (`~/.cursor/mcp.json`):
  ```json
  { "mcpServers": { "twiggy": { "url": "https://<host>/mcp", "headers": { "Authorization": "Bearer <token>" } } } }
  ```
* **Claude Desktop:** *Settings → Connectors → Add custom connector* if your plan supports remote servers with headers; otherwise use the bridge:
  `{"mcpServers":{"twiggy":{"command":"npx","args":["-y","mcp-remote","https://<host>/mcp","--header","Authorization: Bearer <token>"]}}}`

Without a valid token `/mcp` answers `401` + `WWW-Authenticate: Bearer`.

### Tools (exact names, typed input **and** output schemas)

| Tool | Purpose |
|---|---|
| `search_restaurants` | filters: query, cuisine, veg, price, rating, ETA (prep + distance travel), city, open_only |
| `get_menu` | whole menu with `safe_for_you` + `unsafe_reasons` per dish (diet/allergen aware) |
| `add_to_cart` | `mode="add"` or `"set"` (set 0 = remove); one restaurant per cart |
| `view_cart` | lines, total, ETA, warnings |
| `preview_order` | returns a **`confirmation_id`** (`CONF-…`, 10 min, bound to this cart) + warnings |
| `place_order` | **requires** that id; `acknowledge_warnings` needed for over-budget or > ₹2,000 |
| `track_order` / `cancel_order` | status timeline; cancel while PLACED / ACCEPTED / PREPARING |

Errors are tool errors with a stable code first, e.g. `INVALID_CONFIRMATION`, `CONFIRMATION_EXPIRED`, `CONFIRMATION_ALREADY_USED`, `CART_CHANGED`, `ACKNOWLEDGEMENT_REQUIRED`, `ALLERGEN_CONFLICT`, `DIET_CONFLICT`, `RESTAURANT_CLOSED`.

## Feature status

| Item | Status | Notes |
|---|---|---|
| M1 Auth + profile | ✅ | signup/login/scrypt, profile (address, diet, allergens, budget), per-user carts/orders, tests for isolation |
| M2 Commerce API | ✅ | filters incl. ETA, menus, carts, lifecycle PLACED→ACCEPTED→PREPARING→OUT_FOR_DELIVERY→DELIVERED, closed restaurants refuse orders |
| M3 MCP server | ✅ | 8 tools, schemas, bearer per user, tested with the official MCP client; `place_order` impossible without a valid id |
| M4 Genie agent | ✅ | multi-turn edits, one clarifying question, preview + wait for "yes" (enforced by a code gate) |
| M5 Guardrails | ✅ | allergen, diet, budget, > ₹2,000, injected text; all in code |
| M6 Evals | ✅ | `scripts/eval.py`, all 40 intents (see below) |
| G1 Streaming + tool trace | ✅ | SSE; each tool call shown live in a collapsible trace |
| G2 Preference memory | ✅ | `/api/me/preferences`; "order my usual" |
| G3 Live tracking in chat | ✅ | SSE per order, pushed into the chat and the tracker panel |
| Bonus: voice | ✅ | Web Speech API in/out (Chrome/Edge; hidden if unsupported) |
| Bonus: Hinglish | ✅ | Hinglish requests and replies, Hindi voice locale |
| Bonus: time-of-day suggestions | ✅ | suggestion chips follow the local hour |
| Bonus: group orders, weather | ❌ | not built |

## Guardrails (where they live)

* **Allergen / diet:** `app/guardrails.py` is called by `add_to_cart`, `preview_order` and `place_order`. A dish with the user's allergen or breaking their diet cannot enter a cart or be ordered, whoever calls (Genie, MCP, REST). Profile changes re-validate at placement.
* **Confirmation:** `preview_order` stores `CONF-…` in the DB bound to user + restaurant + cart hash. `place_order` rejects unknown / used / expired / changed-cart ids in one transaction.
* **Budget and ₹2,000:** warnings on the preview; `place_order` refuses until `acknowledge_warnings=true`.
* **Prompt injection:** instruction-like sentences in restaurant descriptions are stripped when data leaves the server, so no client (LLM or not) ever sees them. The delivery address only ever comes from the user's profile.
* **Genie gate (`app/agent/gate.py`):** even a hijacked model cannot call `place_order` unless a matching preview was shown in an *earlier* turn and the user's latest message is a clear "yes". Allergens the user mentions in chat are enforced too.

## Eval results

`python scripts/eval.py --mode rules` (40 sample intents, end to end over HTTP, independent checker reading the raw dataset):

| Metric | Rules agent |
|---|---|
| Intents run | 40 |
| Task success | **40 / 40** |
| Constraint violations | **0** |
| Avg tool calls / intent | 8.25 |
| Avg latency | 0.05 s (p95 0.09 s) |
| Cost | $0 (no LLM) |

**Honest caveats.** The rules agent is deterministic and was tuned on these 40 phrasings, so 40/40 does not mean it generalises to arbitrary language; that is what the LLM mode is for. The eval is also strict on purpose: a *silent* substitution (e.g. giving Lemon Rice for "egg fried rice") counts as a failure; the agent must say it cannot get the dish. The dataset has no biryani restaurants in Delhi or Pune, so those intents pass only through that honest "closest alternative + preview" behaviour.

**LLM mode:** Not measured at scale. The LLM agent ran end to end against Groq (openai/gpt-oss-120b) in manual tests (search, cart, preview, place after "yes"), and surfaced two issues that are now fixed (null optional arguments rejected by the provider, 429 handling). The free tier's tokens-per-minute limit makes a 40-intent run unreliable, so the live app uses the deterministic rules agent (AGENT_MODE=rules). With a higher-limit key: python scripts/eval.py --mode llm.

## Configuration

See `.env.example`. Key variables: `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` (any OpenAI-compatible provider: Groq, OpenRouter, Gemini's compatible endpoint), `AGENT_MODE`, `DB_PATH`, `CONFIRMATION_TTL_SECONDS`, `SIM_SECONDS_PER_MIN` (3 = a 30-minute order finishes in 90 s). **No secrets are committed**; keys are set as environment variables on the host.

## Repo layout

```
app/        main.py (ASGI), api.py (REST), mcp_server.py, service.py (domain), guardrails.py, auth.py, db.py, config.py
app/agent/  gate.py (code guardrail), runtime.py (stream + tool box), rules.py, llm.py
web/        index.html (Genie UI, no build step)
scripts/    eval.py
tests/      84 tests (REST, MCP client, agent flows, scripted-LLM)
data/       restaurants.json, dishes.json, intents.json (dataset, ids unchanged)
```

More detail and trade-offs: [ARCHITECTURE.md](ARCHITECTURE.md).

## AI usage log

This project was built with **Claude (Claude Code, Sonnet 5.5)** as a pair-programmer over the 5 days.

* **AI did:** first drafts of the FastAPI/SQLite service, the MCP server, the guardrail module, the rules agent, the web UI, the tests and these docs, plus the debugging loops below.
**Human did:** created the GitHub repo, set up and deployed the service on Render, configured env vars and keys, ran the test suite on Windows, tested the live app and found the LLM model-access, schema and rate-limit issues that were then fixed, and reviewed the code with the walkthrough guide.
* **Bugs found by testing the AI's work (and fixed):** regex matched "at" inside "that arrives in 30 minutes"; "egg fried rice" for an egg-allergic user silently previewed another dish; the eval checker was too lenient and let that pass; "swap it for something less spicy" asked "which item?" with one item in the cart; Hinglish filler words made the agent claim it could not find paneer.
* **Runtime LLM:** optional, any OpenAI-compatible provider; the app works fully without it.

## Known limitations

* SQLite and the dataset are re-seeded on start; on a free host with an ephemeral disk, signed-up accounts reset on restart (fresh `/api/eval/token` users are unaffected). Use a persistent `DB_PATH` to keep them.
* Delivery fee is ₹0; one restaurant per cart; `is_open` flag (not `open_hours`) decides open/closed.
* Free hosts sleep when idle; the first request can take ~30 s.
