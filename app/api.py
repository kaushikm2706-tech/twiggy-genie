"""REST Commerce API (requirement M2). Same service layer as the MCP tools, so same guardrails."""
from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import config, service
from .catalog import get_catalog
from .service import DomainError

router = APIRouter(prefix="/api")


# ------------------------------------------------------------------ auth dependency
def bearer_token(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def current_user(authorization: str | None = Header(default=None)) -> dict:
    user = service.user_from_token(bearer_token(authorization))
    if not user:
        raise HTTPException(401, {"code": "UNAUTHENTICATED", "message": "Send 'Authorization: Bearer <token>'."})
    return user


def public_user(u: dict) -> dict:
    return {k: u[k] for k in ("id", "email", "name", "diet", "allergens", "city", "budget", "address_text")}


# ------------------------------------------------------------------ M1: accounts and profile
class SignupBody(BaseModel):
    email: str
    password: str
    name: str = ""
    diet: str = "veg"
    allergens: list[str] = []
    city: str = "Bengaluru"
    budget: int | None = Field(default=None, gt=0)
    address_text: str = ""


class LoginBody(BaseModel):
    email: str
    password: str


class ProfileBody(BaseModel):
    name: str | None = None
    diet: str | None = None
    allergens: list[str] | None = None
    city: str | None = None
    budget: int | None = Field(default=None, gt=0)
    address_text: str | None = None


@router.post("/auth/signup", status_code=201)
def signup(body: SignupBody):
    user = service.create_user(email=body.email, password=body.password, name=body.name, diet=body.diet,
                               allergens=body.allergens, city=body.city, budget=body.budget, address_text=body.address_text)
    return {"token": service.issue_token(user["id"], "session", config.SESSION_TOKEN_DAYS * 86400), "user": public_user(user)}


@router.post("/auth/login")
def login(body: LoginBody):
    user = service.login(body.email, body.password)
    return {"token": service.issue_token(user["id"], "session", config.SESSION_TOKEN_DAYS * 86400), "user": public_user(user)}


@router.get("/me")
def me(user: dict = Depends(current_user)):
    return public_user(user)


@router.put("/me")
def update_me(body: ProfileBody, user: dict = Depends(current_user)):
    return public_user(service.update_profile(user, **body.model_dump(exclude_unset=True, exclude_none=True)))


# ------------------------------------------------------------------ the contract the hidden tests use
_hits: dict[str, deque] = defaultdict(deque)


class EvalProfile(BaseModel):
    diet: str = "veg"
    allergens: list[str] = []
    city: str = "Bengaluru"
    budget: int | None = None


@router.post("/eval/token")
def eval_token(profile: EvalProfile, request: Request):
    """POST {"diet","allergens","city","budget"} -> {"token"}: a FRESH user with that profile.
    The token is a normal bearer token that also works against /mcp. Public by design (the graders need it),
    so it is rate-limited per client to keep it from being used to fill the database."""
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()
    window = _hits[ip]
    now = time.time()
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= config.EVAL_TOKEN_RATE_PER_MIN:
        raise HTTPException(429, {"code": "RATE_LIMITED", "message": "Too many token requests. Try again in a minute."})
    window.append(now)
    return {"token": service.create_eval_user(profile.model_dump())}


# ------------------------------------------------------------------ M2: browse
@router.get("/restaurants")
def restaurants(user: dict = Depends(current_user), q: str | None = None, dish: str | None = None,
                cuisine: str | None = None, city: str | None = None, veg: bool = False,
                min_rating: float | None = None, max_price: int | None = None, max_eta: int | None = None,
                open_only: bool = True, sort_by: str = "rating", limit: int = Query(20, ge=1, le=50)):
    return service.search_restaurants(user, query=q, dish=dish, cuisine=cuisine, city=city, veg_only=veg,
                                      min_rating=min_rating, max_price=max_price, max_eta_minutes=max_eta,
                                      open_only=open_only, sort_by=sort_by, limit=limit)


@router.get("/restaurants/{restaurant_id}/menu")
def menu(restaurant_id: str, user: dict = Depends(current_user), veg: bool = False, max_price: int | None = None,
         q: str | None = None):
    return service.get_menu(user, restaurant_id, veg_only=veg, max_price=max_price, query=q)


# ------------------------------------------------------------------ M2: cart and orders
class CartBody(BaseModel):
    dish_id: str
    quantity: int = 1
    mode: str = "add"
    replace_cart: bool = False


class PlaceBody(BaseModel):
    confirmation_id: str
    confirm_high_value: bool = False


class PreviewBody(BaseModel):
    max_total: int | None = None


@router.get("/cart")
def get_cart(user: dict = Depends(current_user)):
    return service.view_cart(user)


@router.post("/cart/items")
def add_item(body: CartBody, user: dict = Depends(current_user)):
    return service.add_to_cart(user, body.dish_id, body.quantity, body.mode, body.replace_cart)


@router.delete("/cart")
def clear_cart(user: dict = Depends(current_user)):
    from .db import get_db
    get_db().run("DELETE FROM cart_items WHERE user_id=?", (user["id"],))
    return service.view_cart(user)


@router.post("/orders/preview")
def preview(body: PreviewBody, user: dict = Depends(current_user)):
    return service.preview_order(user, body.max_total)


@router.post("/orders", status_code=201)
def place(body: PlaceBody, user: dict = Depends(current_user)):
    return service.place_order(user, body.confirmation_id, body.confirm_high_value)


@router.get("/orders")
def orders(user: dict = Depends(current_user)):
    return service.list_orders(user)


@router.get("/orders/{order_id}")
def order(order_id: str, user: dict = Depends(current_user)):
    return service.track_order(user, order_id)


@router.post("/orders/{order_id}/cancel")
def cancel(order_id: str, user: dict = Depends(current_user)):
    return service.cancel_order(user, order_id)


@router.get("/orders/{order_id}/stream")
async def order_stream(order_id: str, user: dict = Depends(current_user)):
    """G3: live tracking pushed over Server-Sent Events. Emits an event whenever the status changes."""
    service.track_order(user, order_id)          # 404 early if it is not this user's order

    async def gen():
        last = None
        while True:
            view = service.track_order(user, order_id)
            key = (view.status, view.minutes_remaining)
            if key != last:
                last = key
                yield f"event: order\ndata: {view.model_dump_json()}\n\n"
            if view.status in ("DELIVERED", "CANCELLED"):
                return
            await asyncio.sleep(1)
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/security-events")
def security_events(user: dict = Depends(current_user)):
    return service.recent_security_events(user)


@router.get("/meta")
def meta():
    cat = get_catalog()
    return {"cities": list(config.CITY_CENTRES), "diets": ["veg", "jain", "eggetarian", "nonveg"],
            "allergens": ["dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"],
            "cuisines": sorted({r["cuisine"] for r in cat.restaurants.values()}),
            "high_value_threshold": config.HIGH_VALUE_THRESHOLD}


# ------------------------------------------------------------------ bonus: group orders via a shared link
from . import groups   # noqa: E402


class GroupBody(BaseModel):
    restaurant_id: str


class PickBody(BaseModel):
    guest: str = ""
    diet: str = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    dish_id: str
    quantity: int = 1
    as_host: bool = False


@router.post("/groups")
def create_group(body: GroupBody, user: dict = Depends(current_user)):
    return groups.create_group(user, body.restaurant_id)


@router.get("/groups/{code}")                     # public on purpose: friends have no account; the code is the secret
def group_view(code: str, diet: str | None = None, allergens: str | None = None):
    return groups.public_view(code, diet, [a for a in (allergens or "").split(",") if a.strip()])


@router.post("/groups/{code}/picks")
def group_pick(code: str, body: PickBody, authorization: str | None = Header(default=None)):
    host = current_user(authorization) if body.as_host else None
    return groups.add_pick(code, body.guest, body.diet, body.allergens, body.dish_id, body.quantity, host=host)


@router.post("/groups/{code}/merge")
def group_merge(code: str, user: dict = Depends(current_user)):
    return groups.merge_into_cart(user, code)
