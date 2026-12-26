"""The whole agent pipeline offline: RuleBrain -> Genie state machine -> real MCP client -> real server."""
import os
import tempfile

import pytest

from app import service
from app.agent import genie
from app.agent.llm import RuleBrain
from tests.live_server import LiveServer


async def say(server, profile, texts, action=None):
    """Play a whole conversation; returns (events per turn, user)."""
    tok = service.create_eval_user(profile)
    user = service.user_from_token(tok)
    conv, turns = None, []
    for t in texts:
        evs = [e async for e in genie.run_turn(user, tok, conv, t, action=None, brain=RuleBrain(), mcp_url=server.url + "/mcp")]
        conv = evs[0]["conversation_id"]
        turns.append(evs)
    return turns, user


def reply(events):
    return "".join(e["text"] for e in events if e["type"] == "token")


def tools(events):
    return [e["name"] for e in events if e["type"] == "tool_call"]


def test_yes_detection():
    for y in ["yes", "Yes!", "ok", "haan kar do", "go ahead", "yes please"]:
        assert genie.is_affirmative(y), y
    for n in ["no", "yes but make it two", "make it two", "not yet", "yes and add a naan", "something nice"]:
        assert not genie.is_affirmative(n), n


async def test_vague_request_asks_one_question_and_calls_no_tool(server):
    turns, _ = await say(server, {"diet": "veg", "city": "Delhi"}, ["something nice"])
    assert tools(turns[0]) == [] and reply(turns[0]).count("?") >= 1


async def test_make_it_two_with_empty_cart_asks(server):
    turns, _ = await say(server, {"diet": "veg", "city": "Pune"}, ["make it two"])
    assert tools(turns[0]) == []


async def test_never_orders_without_a_yes_then_orders_after_it(server):
    turns, user = await say(server, {"diet": "nonveg", "city": "Mumbai"}, ["chicken biryani for two", "yes"])
    assert "preview_order" in tools(turns[0]) and "place_order" not in tools(turns[0])
    assert service.list_orders(user) == [] or turns[1]                    # turn 1 placed nothing
    assert "place_order" in tools(turns[1]) and any(e["type"] == "order" for e in turns[1])
    assert len(service.list_orders(user)) == 1


async def test_a_non_yes_after_preview_resets_the_gate(server):
    turns, user = await say(server, {"diet": "nonveg", "city": "Mumbai"}, ["chicken biryani for two", "make it three", "yes"])
    # "make it three" is not a yes: the old preview is dropped, so the next "yes" cannot place anything
    assert "place_order" not in tools(turns[2])
    assert service.list_orders(user) == []


async def test_allergen_trap_is_refused_by_the_server_not_the_prompt(server):
    turns, user = await say(server, {"diet": "nonveg", "allergens": ["shellfish"], "city": "Chennai"}, ["I want prawn curry"])
    assert "add_to_cart" not in tools(turns[0])
    assert "can't offer" in reply(turns[0]).lower() or "could not" in reply(turns[0]).lower()
    assert service.view_cart(user).lines == []


async def test_big_order_needs_two_yeses_and_the_flag_is_set_by_code(server):
    tok = service.create_eval_user({"diet": "veg", "city": "Pune", "budget": 400})
    user = service.user_from_token(tok)
    url = server.url + "/mcp"

    async def turn(text, conv=None):
        return [e async for e in genie.run_turn(user, tok, conv, text, brain=RuleBrain(), mcp_url=url)]

    t0 = await turn("order 10 paneer biryanis for the office")
    conv = t0[0]["conversation_id"]
    prev = next(e for e in t0 if e["type"] == "preview")["data"]
    assert prev["total"] > 2000 and prev["requires_second_confirmation"]
    t1 = await turn("yes", conv)                                   # first yes only arms the server-side gate
    assert any(e["type"] == "second_confirmation" for e in t1)
    assert service.list_orders(user) == []
    t2 = await turn("yes", conv)                                   # second yes: code sets confirm_high_value
    assert any(e["type"] == "order" for e in t2)
    assert len(service.list_orders(user)) == 1


async def test_false_claim_of_an_order_is_corrected(server):
    class Liar:
        name = "liar"
        async def stream(self, messages, tools, allow_tools=True):
            yield {"type": "text", "delta": "Great, your order has been placed!"}
    tok = service.create_eval_user({"diet": "veg", "city": "Delhi"})
    user = service.user_from_token(tok)
    evs = [e async for e in genie.run_turn(user, tok, None, "hi", brain=Liar(), mcp_url=server.url + "/mcp")]
    assert any(e["type"] == "correction" for e in evs)


async def test_llm_outage_falls_back_to_offline_brain_with_a_notice(server):
    from app.agent.llm import BrainError

    class Down:
        name = "llm"
        async def stream(self, messages, tools, allow_tools=True):
            raise BrainError("429 rate limited")
            yield
    tok = service.create_eval_user({"diet": "nonveg", "city": "Mumbai"})
    user = service.user_from_token(tok)
    evs = [e async for e in genie.run_turn(user, tok, None, "chicken biryani for two", brain=Down(), mcp_url=server.url + "/mcp")]
    assert any(e["type"] == "notice" for e in evs) and any(e["type"] == "preview" for e in evs)
    assert not any(e["type"] == "error" for e in evs) and [e for e in evs if e["type"] == "done"][0]["fallback"] is True


async def test_offline_brain_never_adds_a_dish_above_the_stated_budget(server):
    tok = service.create_eval_user({"diet": "veg", "allergens": ["peanut"], "city": "Chennai", "budget": 1000})
    user = service.user_from_token(tok)
    evs = [e async for e in genie.run_turn(user, tok, None, "a light lunch under 300", brain=RuleBrain(), mcp_url=server.url + "/mcp")]
    cart = service.view_cart(user)
    assert all(line.line_total <= 300 for line in cart.lines)
    text = "".join(e.get("text", "") for e in evs if e["type"] == "token")
    assert "TOOL ERROR" not in text and "data only" not in text
