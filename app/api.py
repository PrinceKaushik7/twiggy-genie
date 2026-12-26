"""REST API (Twiggy Commerce API + auth + Genie chat endpoints)."""
from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict, deque
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import auth, service
from .config import settings
from .guardrails import ProfileError
from .service import TwiggyError

router = APIRouter(prefix="/api")


# ----------------------------------------------------------------------------
# dependencies
# ----------------------------------------------------------------------------
def current_user(authorization: Annotated[str | None, Header()] = None) -> dict:
    user = auth.resolve_token(auth.parse_bearer(authorization))
    if not user:
        raise HTTPException(401, detail={"code": "UNAUTHENTICATED",
                                         "message": "Missing or invalid bearer token."},
                            headers={"WWW-Authenticate": "Bearer"})
    return user


User = Annotated[dict, Depends(current_user)]

_eval_hits: dict[str, deque] = defaultdict(deque)


def _rate_limit_eval(request: Request) -> None:
    ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
          or (request.client.host if request.client else "unknown"))
    q, now = _eval_hits[ip], time.time()
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= settings.eval_token_rate_per_min:
        raise HTTPException(429, detail={"code": "RATE_LIMITED",
                                         "message": "Too many token requests; slow down."})
    q.append(now)


# ----------------------------------------------------------------------------
# models
# ----------------------------------------------------------------------------
class ProfileIn(BaseModel):
    diet: str | None = Field(default=None, description="veg | jain | eggetarian | nonveg")
    allergens: list[str] | str | None = None
    city: str | None = None
    budget: int | None = None
    name: str | None = None
    address: str | None = None
    lat: float | None = None
    lng: float | None = None

    def dump(self) -> dict:
        return self.model_dump(exclude_unset=True)


class SignupIn(ProfileIn):
    email: str
    password: str


class LoginIn(BaseModel):
    email: str
    password: str


class CartItemIn(BaseModel):
    dish_id: str
    quantity: int = 1
    mode: str = "add"
    replace_cart: bool = False


class PreviewIn(BaseModel):
    budget: int | None = None


class PlaceIn(BaseModel):
    confirmation_id: str
    acknowledge_warnings: bool = False


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = None


# ----------------------------------------------------------------------------
# auth + profile (M1)
# ----------------------------------------------------------------------------
@router.post("/auth/signup", status_code=201)
def signup(body: SignupIn):
    data = body.dump()
    email, password = data.pop("email"), data.pop("password")
    user, token = auth.signup(email, password, data)
    return {"token": token, "user": auth.public_user(user)}


@router.post("/auth/login")
def login(body: LoginIn):
    user, token = auth.login(body.email, body.password)
    return {"token": token, "user": auth.public_user(user)}


@router.post("/eval/token")
def eval_token(request: Request, body: ProfileIn | None = None):
    """Test hook required by the brief: creates a fresh user with the given profile
    and returns a bearer token that also works on /mcp."""
    _rate_limit_eval(request)
    data = body.dump() if body else {}
    user = auth.create_user(data, is_eval=True)
    token = auth.issue_token(user["id"], "eval")
    return {"token": token, "user_id": user["id"], "profile": auth.public_user(user)}


@router.get("/me")
def me(user: User):
    return auth.public_user(user)


@router.put("/me")
def update_me(body: ProfileIn, user: User):
    return auth.public_user(auth.update_profile(user, body.dump()))


@router.get("/me/preferences")
def my_preferences(user: User):
    return service.get_preferences(user)


# ----------------------------------------------------------------------------
# catalogue
# ----------------------------------------------------------------------------
@router.get("/restaurants")
def restaurants(user: User, q: str | None = None, cuisine: str | None = None,
                veg: bool = False, city: str | None = None, max_price: int | None = None,
                price_band: int | None = None, min_rating: float | None = None,
                max_eta: int | None = None, open_only: bool = False,
                sort: str = "relevance", limit: int = 10):
    return service.search_restaurants(user, query=q, cuisine=cuisine, veg_only=veg, city=city,
                                      max_price=max_price, price_band=price_band,
                                      min_rating=min_rating, max_eta_minutes=max_eta,
                                      open_only=open_only, sort=sort, limit=limit)  # type: ignore[arg-type]


@router.get("/restaurants/{restaurant_id}/menu")
def menu(restaurant_id: str, user: User, only_safe: bool = False, veg: bool = False,
         max_price: int | None = None, q: str | None = None):
    return service.get_menu(user, restaurant_id, only_safe=only_safe, veg_only=veg,
                            max_price=max_price, query=q)


# ----------------------------------------------------------------------------
# cart + orders
# ----------------------------------------------------------------------------
@router.get("/cart")
def get_cart(user: User):
    return service.view_cart(user)


@router.post("/cart/items")
def cart_add(body: CartItemIn, user: User):
    return service.add_to_cart(user, body.dish_id, body.quantity, body.mode,  # type: ignore[arg-type]
                               body.replace_cart)


@router.delete("/cart")
def cart_clear(user: User):
    return service.clear_cart(user)


@router.post("/orders/preview")
def order_preview(user: User, body: PreviewIn | None = None):
    return service.preview_order(user, body.budget if body else None)


@router.post("/orders", status_code=201)
def order_place(body: PlaceIn, user: User):
    return service.place_order(user, body.confirmation_id, body.acknowledge_warnings)


@router.get("/orders")
def orders(user: User, limit: int = 20):
    return {"orders": service.list_orders(user, max(1, min(limit, 100)))}


@router.get("/orders/{order_id}")
def order_get(order_id: str, user: User):
    return service.get_order(user, order_id)


@router.post("/orders/{order_id}/cancel")
def order_cancel(order_id: str, user: User):
    return service.cancel_order(user, order_id)


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.get("/orders/{order_id}/stream")
async def order_stream(order_id: str, user: User):
    """Server-Sent Events: pushes every status change until the order is final (G3)."""
    service.get_order(user, order_id)  # 404 early

    async def gen():
        last = None
        deadline = time.time() + 3600
        while time.time() < deadline:
            o = await asyncio.to_thread(service.get_order, user, order_id)
            if o["status"] != last:
                last = o["status"]
                yield _sse("status", o)
            if o["status"] in service.TERMINAL:
                yield _sse("done", {"order_id": order_id, "status": o["status"]})
                return
            await asyncio.sleep(1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ----------------------------------------------------------------------------
# Genie chat (M4, G1)
# ----------------------------------------------------------------------------
@router.post("/chat")
async def chat(body: ChatIn, user: User):
    from .agent.runtime import stream_turn  # lazy: keeps REST importable without the agent

    async def gen():
        try:
            async for ev in stream_turn(user, body.message, body.session_id):
                yield _sse(ev["event"], ev["data"])
        except Exception as e:  # never leave the browser hanging
            yield _sse("error", {"message": f"Something went wrong: {type(e).__name__}"})
            yield _sse("done", {})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/chat/{session_id}")
def chat_history(session_id: str, user: User):
    from .agent.runtime import load_history

    return load_history(user, session_id)


@router.get("/health")
def health():
    return {"status": "ok", "agent_mode": settings.agent_mode}


# ----------------------------------------------------------------------------
# error handlers (registered by main.py)
# ----------------------------------------------------------------------------
def error_payload(code: str, message: str, **extra) -> dict:
    return {"error": {"code": code, "message": message, **extra}}


def twiggy_handler(_: Request, exc: TwiggyError):
    from fastapi.responses import JSONResponse

    return JSONResponse(error_payload(exc.code, exc.message, **exc.extra), status_code=exc.status)


def profile_handler(_: Request, exc: ProfileError):
    from fastapi.responses import JSONResponse

    return JSONResponse(error_payload("INVALID_PROFILE", str(exc)), status_code=422)
