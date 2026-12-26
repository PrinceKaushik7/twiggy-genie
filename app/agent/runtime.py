"""Genie runtime: conversation persistence, the gated toolbox, and event streaming.

Both agents (LLM and rules) are written against `Toolbox`, so they cannot reach
the tools except through the gate, and everything they do shows up in the UI as
a readable tool-call trace (G1).
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, AsyncIterator

from .. import service
from ..config import settings
from ..db import connect, transaction
from ..mcp_server import AGENT_USER, mcp
from mcp.server.fastmcp.exceptions import ToolError
from .gate import Gate, GateRefusal, parse_extra_restrictions, stricter_diet

MAX_HISTORY = 24
SENTINEL = object()


# ----------------------------------------------------------------------------
# persistence
# ----------------------------------------------------------------------------
def _load(user: dict, session_id: str) -> tuple[list[dict], dict] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM chats WHERE id=? AND user_id=?",
                           (session_id, user["id"])).fetchone()
    if not row:
        return None
    return json.loads(row["messages"]), json.loads(row["state"])


def _save(user: dict, session_id: str, messages: list[dict], state: dict) -> None:
    with transaction() as conn:
        conn.execute(
            """INSERT INTO chats(id,user_id,messages,state,updated_at) VALUES (?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET messages=excluded.messages, state=excluded.state,
               updated_at=excluded.updated_at""",
            (session_id, user["id"], json.dumps(messages[-80:]), json.dumps(state), time.time()))


def load_history(user: dict, session_id: str) -> dict:
    loaded = _load(user, session_id)
    if not loaded:
        raise service.TwiggyError("NOT_FOUND", "Chat session not found.", 404)
    messages, state = loaded
    return {"session_id": session_id, "messages": messages, "pending": state.get("pending"),
            "cart": service.view_cart(user)}


# ----------------------------------------------------------------------------
# toolbox
# ----------------------------------------------------------------------------
def _summ(name: str, args: dict, data: Any, ok: bool) -> str:
    if not ok:
        return str(data)[:300]
    try:
        if name == "search_restaurants":
            return f"{data['count']} restaurants" + (
                ": " + ", ".join(f"{r['name']} ({r['eta_minutes']} min)" for r in data["restaurants"][:3])
                if data["restaurants"] else "")
        if name == "get_menu":
            safe = sum(1 for d in data["dishes"] if d["safe_for_you"])
            return f"{data['restaurant']['name']}: {data['dish_count']} dishes, {safe} safe for you"
        if name in ("add_to_cart", "view_cart"):
            return f"cart: {data['item_count']} item(s), total ₹{data['total']}"
        if name == "preview_order":
            return f"confirmation {data['confirmation_id']} · total ₹{data['total']} · ETA {data['eta_minutes']} min"
        if name in ("place_order", "track_order", "cancel_order"):
            return f"{data['order_id']} → {data['status']}"
    except Exception:
        pass
    return json.dumps(data, ensure_ascii=False)[:160]


def _normalise(res: Any) -> Any:
    """FastMCP returns (content, structured) or a dict depending on version."""
    if isinstance(res, tuple) and len(res) == 2:
        res = res[1]
    if isinstance(res, dict):
        return res.get("result", res) if set(res) == {"result"} else res
    if isinstance(res, (list, tuple)) and res and hasattr(res[0], "text"):
        try:
            return json.loads(res[0].text)
        except Exception:
            return {"text": res[0].text}
    return res


class Toolbox:
    def __init__(self, user: dict, gate: Gate, queue: asyncio.Queue):
        self.user, self.gate, self.q = user, gate, queue
        self.n_calls = 0
        self.calls: list[dict] = []

    async def emit(self, event: str, data: dict) -> None:
        await self.q.put({"event": event, "data": data})

    async def call(self, name: str, args: dict | None = None) -> tuple[bool, Any]:
        args = {k: v for k, v in (args or {}).items() if v is not None}
        self.n_calls += 1
        cid = f"call{self.n_calls}"
        await self.emit("tool_call", {"id": cid, "name": name, "args": args})
        ok, data = True, None
        try:
            self.gate.check(name, args)
            tok = AGENT_USER.set(self.user)
            try:
                data = _normalise(await mcp.call_tool(name, args))
            finally:
                AGENT_USER.reset(tok)
        except GateRefusal as e:
            ok, data = False, str(e)
        except ToolError as e:
            ok, data = False, str(e).replace("Error executing tool " + name + ": ", "")
        except Exception as e:  # argument validation errors etc.
            ok, data = False, f"BAD_ARGUMENTS: {str(e)[:300]}"
        self.gate.after(name, args, data if ok else None, ok)
        self.calls.append({"name": name, "args": args, "ok": ok,
                           "error": None if ok else str(data)[:200]})
        await self.emit("tool_result", {"id": cid, "name": name, "ok": ok,
                                        "summary": _summ(name, args, data, ok)})
        # structured UI updates
        if ok and name in ("add_to_cart", "view_cart", "place_order"):
            await self.emit("cart", await asyncio.to_thread(service.view_cart, self.user))
        if ok and name == "preview_order":
            await self.emit("preview", data)
        if ok and name in ("place_order", "cancel_order", "track_order"):
            await self.emit("order", data)
        return ok, data

    async def say(self, text: str, pace: float = 0.0) -> None:
        """Stream text to the client in small chunks."""
        words = text.split(" ")
        for i in range(0, len(words), 3):
            chunk = " ".join(words[i:i + 3]) + (" " if i + 3 < len(words) else "")
            await self.emit("token", {"text": chunk})
            if pace:
                await asyncio.sleep(pace)


# ----------------------------------------------------------------------------
# one conversational turn
# ----------------------------------------------------------------------------
async def stream_turn(user: dict, message: str, session_id: str | None) -> AsyncIterator[dict]:
    from .llm import LLMAgent
    from .rules import RulesAgent

    sid = session_id or uuid.uuid4().hex[:16]
    loaded = _load(user, sid) if session_id else None
    messages, state = loaded if loaded else ([], {})
    turn = state.get("turn", 0) + 1
    state["turn"] = turn

    # chat remarks can tighten (never loosen) restrictions for this session
    extra_allergens, extra_diet = parse_extra_restrictions(message)
    if extra_allergens:
        state["extra_allergens"] = sorted(set(state.get("extra_allergens", [])) | set(extra_allergens))
    if extra_diet:
        state["extra_diet"] = stricter_diet(state.get("extra_diet"), extra_diet)

    q: asyncio.Queue = asyncio.Queue()
    gate = Gate(user, state, turn, message)
    tools = Toolbox(user, gate, q)
    messages.append({"role": "user", "content": message, "ts": time.time()})
    result: dict = {}

    async def run():
        t0 = time.time()
        try:
            await q.put({"event": "session", "data": {"session_id": sid}})
            agent = LLMAgent() if settings.agent_mode == "llm" else RulesAgent()
            result["text"] = await agent.respond(user, message, messages, state, tools)
            result["usage"] = getattr(agent, "usage", None)
            result["mode"] = settings.agent_mode
        except Exception as e:  # pragma: no cover - last-resort safety net
            result["text"] = ("Sorry, I hit a problem and did not change your order. "
                              "Please try again.")
            await tools.emit("error", {"message": f"{type(e).__name__}: {str(e)[:200]}"})
            await tools.say(result["text"])
        finally:
            gate.note_assistant_message()
            result["latency"] = round(time.time() - t0, 3)
            await q.put(SENTINEL)

    task = asyncio.create_task(run())
    while True:
        ev = await q.get()
        if ev is SENTINEL:
            break
        yield ev
    await task
    messages.append({"role": "assistant", "content": result.get("text", ""), "ts": time.time()})
    await asyncio.to_thread(_save, user, sid, messages[-MAX_HISTORY * 2:], state)
    yield {"event": "done", "data": {"session_id": sid, "tool_calls": tools.n_calls,
                                     "latency_s": result.get("latency"),
                                     "pending_confirmation": bool(state.get("pending")),
                                     "usage": result.get("usage"), "mode": result.get("mode"),
                                     "calls": tools.calls}}
