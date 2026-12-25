"""The REST Commerce API over real HTTP: accounts, filters, cart, confirm flow, SSE tracking."""
import json

import httpx
import pytest


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def c(server):
    with httpx.Client(base_url=server.url, timeout=30) as client:
        yield client


def signup(c, **kw):
    body = {"email": f"{kw.pop('tag', 'a')}@example.com", "password": "password123", "diet": "nonveg", "city": "Mumbai"} | kw
    r = c.post("/api/auth/signup", json=body)
    assert r.status_code == 201, r.text
    return r.json()["token"]


def test_signup_login_profile_roundtrip(c):
    tok = signup(c, allergens=["peanuts"], budget=450)
    me = c.get("/api/me", headers=H(tok)).json()
    assert me["allergens"] == ["peanut"] and me["budget"] == 450 and "pw_hash" not in me
    assert c.post("/api/auth/login", json={"email": "a@example.com", "password": "password123"}).status_code == 200
    assert c.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong-one!"}).status_code == 401
    r = c.put("/api/me", headers=H(tok), json={"diet": "jain", "budget": 700})
    assert r.json()["diet"] == "jain" and r.json()["budget"] == 700


def test_everything_requires_auth(c):
    for path in ("/api/me", "/api/cart", "/api/orders", "/api/restaurants"):
        assert c.get(path).status_code == 401


def test_restaurant_filters(c):
    tok = signup(c, diet="nonveg", city="Chennai")
    r = c.get("/api/restaurants", headers=H(tok), params={"cuisine": "Biryani", "min_rating": 4.0, "limit": 50}).json()
    assert r["restaurants"] and all(x["cuisine"] == "Biryani" and x["rating"] >= 4.0 for x in r["restaurants"])
    r = c.get("/api/restaurants", headers=H(tok), params={"veg": True, "max_price": 200, "limit": 50}).json()
    assert all(d["veg_type"] == "veg" and d["price"] <= 200 for x in r["restaurants"] for d in x["matching_dishes"])
    assert c.get("/api/restaurants/R999/menu", headers=H(tok)).status_code == 404


def test_error_body_is_machine_readable(c):
    tok = signup(c, tag="err", diet="veg", city="Delhi")
    r = c.post("/api/cart/items", headers=H(tok), json={"dish_id": "D0002"})     # D0002 = Chettinad Chicken, non-veg
    assert r.status_code == 409 and r.json()["error"]["code"] == "DIET_CONFLICT" and r.json()["error"]["hint"]


def test_rest_cannot_skip_the_confirmation_either(c):
    tok = signup(c, tag="skip", diet="nonveg", city="Bengaluru")
    assert c.post("/api/cart/items", headers=H(tok), json={"dish_id": "D0001"}).status_code == 200    # R001 / D0001 from the brief
    assert c.post("/api/orders", headers=H(tok), json={"confirmation_id": "cnf_x"}).status_code == 409
    prev = c.post("/api/orders/preview", headers=H(tok), json={}).json()
    r = c.post("/api/orders", headers=H(tok), json={"confirmation_id": prev["confirmation_id"]})
    assert r.status_code == 201 and r.json()["status"] == "PLACED"


def test_sse_stream_ends_when_order_is_cancelled(c):
    tok = signup(c, tag="sse", diet="nonveg", city="Bengaluru")
    c.post("/api/cart/items", headers=H(tok), json={"dish_id": "D0001"})
    prev = c.post("/api/orders/preview", headers=H(tok), json={}).json()
    oid = c.post("/api/orders", headers=H(tok), json={"confirmation_id": prev["confirmation_id"]}).json()["order_id"]
    c.post(f"/api/orders/{oid}/cancel", headers=H(tok))
    with c.stream("GET", f"/api/orders/{oid}/stream", headers=H(tok)) as r:
        text = "".join(r.iter_text())
    assert "event: order" in text and json.loads(text.split("data: ")[1].split("\n")[0])["status"] == "CANCELLED"


def test_eval_token_validates_input_and_token_works_on_mcp(c, monkeypatch):
    from app import config
    assert c.post("/api/eval/token", json={"diet": "martian", "city": "Pune"}).status_code == 422
    assert c.post("/api/eval/token", json={"diet": "veg", "city": "Atlantis"}).status_code == 422
    ok = c.post("/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Pune", "budget": 500})
    assert ok.status_code == 200 and ok.json()["token"].startswith("tg_")
    # the token also works against /mcp
    assert httpx.post(str(c.base_url) + "/mcp", headers=H(ok.json()["token"]) | {"Accept": "application/json, text/event-stream"},
                      json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                          "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).status_code == 200
