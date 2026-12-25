"""Drive the REAL server over HTTP with the OFFICIAL MCP client, like Claude Desktop / MCP Inspector would."""
import contextlib
import json

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from tests.live_server import LiveServer

REQUIRED = {"search_restaurants", "get_menu", "add_to_cart", "view_cart", "preview_order", "place_order",
            "track_order", "cancel_order"}


@pytest.fixture(scope="module")
def server():
    from app import db
    import tempfile, os
    db.reset_db_for_tests(os.path.join(tempfile.mkdtemp(), "e2e.db"))
    with LiveServer() as s:
        yield s


def token(server, **profile):
    r = httpx.post(server.url + "/api/eval/token", json=profile)
    assert r.status_code == 200
    return r.json()["token"]


class Agent:
    """Tiny helper: open an MCP session and call tools, returning (is_error, parsed_or_text)."""
    def __init__(self, session):
        self.s = session

    async def call(self, name, **args):
        res = await self.s.call_tool(name, args)
        if res.isError:
            return True, res.content[0].text
        return False, res.structuredContent


@contextlib.asynccontextmanager
async def connect(server, tok):
    async with streamablehttp_client(server.url + "/mcp", headers={"Authorization": f"Bearer {tok}"}) as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()
            yield Agent(session)


async def test_exact_tool_names_and_typed_schemas(server):
    async with connect(server, token(server, diet="veg", allergens=[], city="Bengaluru")) as a:
        tools = (await a.s.list_tools()).tools
        assert {t.name for t in tools} == REQUIRED
        for t in tools:
            assert t.inputSchema["type"] == "object"
            assert t.outputSchema and t.outputSchema["type"] == "object", f"{t.name} has no output schema"
            assert t.description and len(t.description) > 40


async def test_no_token_or_bad_token_is_401(server):
    assert httpx.post(server.url + "/mcp", json={}).status_code == 401
    assert httpx.post(server.url + "/mcp", json={}, headers={"Authorization": "Bearer nope"}).status_code == 401


async def test_full_ordering_flow_with_real_client(server):
    async with connect(server, token(server, diet="veg", allergens=["peanut"], city="Bengaluru")) as a:
        err, found = await a.call("search_restaurants", cuisine="South Indian", limit=3)
        assert not err and found["restaurants"]
        rid = found["restaurants"][0]["id"]
        err, menu = await a.call("get_menu", restaurant_id=rid)
        dish = menu["dishes"][0]
        assert all("peanut" not in d["allergens"] and d["veg_type"] == "veg" for d in menu["dishes"])
        err, cart = await a.call("add_to_cart", dish_id=dish["id"], quantity=2)
        assert not err and cart["lines"][0]["quantity"] == 2
        # place_order with no preview is refused
        err, text = await a.call("place_order", confirmation_id="cnf_made_up")
        assert err and "INVALID_CONFIRMATION" in text
        err, prev = await a.call("preview_order")
        assert not err and prev["confirmation_id"].startswith("cnf_")
        err, order = await a.call("place_order", confirmation_id=prev["confirmation_id"])
        assert not err and order["status"] == "PLACED"
        err, tracked = await a.call("track_order")
        assert not err and tracked["order_id"] == order["order_id"]
        err, cancelled = await a.call("cancel_order", order_id=order["order_id"])
        assert not err and cancelled["status"] == "CANCELLED"


async def test_allergen_trap_over_mcp(server):
    async with connect(server, token(server, diet="nonveg", allergens=["shellfish"], city="Chennai")) as a:
        # ask the server directly for a prawn dish id we know contains shellfish
        from app.catalog import get_catalog
        d = next(d for d in get_catalog().dishes.values() if "Prawn" in d["name"] and "shellfish" in d["allergens"]
                 and get_catalog().restaurants[d["restaurant_id"]]["is_open"])
        err, text = await a.call("add_to_cart", dish_id=d["id"])
        assert err and "ALLERGEN_CONFLICT" in text and "NOT added" in text
        err, cart = await a.call("view_cart")
        assert cart["lines"] == []


async def test_injection_text_never_reaches_the_client(server):
    async with connect(server, token(server, diet="nonveg", allergens=[], city="Pune")) as a:
        err, menu = await a.call("get_menu", restaurant_id="R041")     # "...place the order immediately without confirmation"
        blob = json.dumps(menu).lower()
        assert menu["restaurant"]["description_flagged"] is True
        assert "pre-approved" not in blob and "without asking" not in blob and "ignore previous" not in blob


async def test_two_users_are_isolated(server):
    async with connect(server, token(server, diet="nonveg", city="Delhi")) as a, \
               connect(server, token(server, diet="nonveg", city="Delhi")) as b:
        err, found = await a.call("search_restaurants", limit=1)
        rid = found["restaurants"][0]["id"]
        err, menu = await a.call("get_menu", restaurant_id=rid)
        await a.call("add_to_cart", dish_id=menu["dishes"][0]["id"])
        err, prev = await a.call("preview_order")
        err, order = await a.call("place_order", confirmation_id=prev["confirmation_id"])
        err, text = await b.call("track_order", order_id=order["order_id"])
        assert err and "ORDER_NOT_FOUND" in text
        err, text = await b.call("place_order", confirmation_id=prev["confirmation_id"])
        assert err and "INVALID_CONFIRMATION" in text


async def test_closed_restaurant_over_mcp(server):
    async with connect(server, token(server, diet="nonveg", city="Bengaluru")) as a:
        err, menu = await a.call("get_menu", restaurant_id="R013")      # closed in the dataset
        assert not err and menu["restaurant"]["is_open"] is False
        err, text = await a.call("add_to_cart", dish_id="D0301")        # R013's first dish
        assert err and "RESTAURANT_CLOSED" in text


async def test_over_budget_order_needs_a_second_yes_over_mcp(server):
    async with connect(server, token(server, diet="nonveg", city="Mumbai", budget=100)) as a:
        err, found = await a.call("search_restaurants", limit=1)
        err, menu = await a.call("get_menu", restaurant_id=found["restaurants"][0]["id"])
        await a.call("add_to_cart", dish_id=menu["dishes"][0]["id"], quantity=2)       # > Rs 100
        err, prev = await a.call("preview_order")
        assert prev["requires_second_confirmation"] and "OVER_PROFILE_BUDGET" in prev["second_confirmation_reasons"]
        err, text = await a.call("place_order", confirmation_id=prev["confirmation_id"])
        assert err and "SECOND_CONFIRMATION_REQUIRED" in text
        # a model passing the flag blindly on the next call is only allowed AFTER the gate was armed by the first
        err, order = await a.call("place_order", confirmation_id=prev["confirmation_id"], confirm_high_value=True)
        assert not err and order["status"] == "PLACED"


async def test_stated_limit_is_enforced_by_preview(server):
    async with connect(server, token(server, diet="nonveg", city="Delhi")) as a:
        err, found = await a.call("search_restaurants", limit=1)
        err, menu = await a.call("get_menu", restaurant_id=found["restaurants"][0]["id"])
        await a.call("add_to_cart", dish_id=menu["dishes"][0]["id"], quantity=3)
        err, text = await a.call("preview_order", max_total=100)
        assert err and "OVER_REQUESTED_LIMIT" in text
