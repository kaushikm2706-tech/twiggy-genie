"""OpenAICompatBrain against a fake OpenAI-style server: text streaming, fragmented tool-call arguments, usage, 429 retry."""
import json
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.agent.llm import BrainError, OpenAICompatBrain
from tests.live_server import free_port

calls = {"n": 0}
fake = FastAPI()


def sse(*chunks):
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


@fake.post("/v1/chat/completions")
async def completions(req: Request):
    body = await req.json()
    calls["n"] += 1
    mode = body["messages"][-1]["content"]
    if mode == "ratelimit_once" and calls["n"] == 1:
        return JSONResponse({"error": "slow down"}, status_code=429)
    if mode == "always_500":
        return JSONResponse({"error": "boom"}, status_code=500)
    if mode == "tool":
        chunks = [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "search_rest", "arguments": ""}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "aurants", "arguments": '{"dish": "pan'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'eer", "max_price": 300}'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_b", "function": {"name": "view_cart", "arguments": "{}"}}]}}]},
            {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 15}},
        ]
    else:
        chunks = [{"choices": [{"delta": {"content": "Hel"}}]}, {"choices": [{"delta": {"content": "lo!"}}]},
                  {"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 3}}]
    return StreamingResponse(iter([sse(*chunks)]), media_type="text/event-stream")


@pytest.fixture(scope="module")
def brain():
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(fake, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.05)
    yield OpenAICompatBrain(f"http://127.0.0.1:{port}/v1", "k", "m")
    server.should_exit = True


async def collect(brain, text):
    return [e async for e in brain.stream([{"role": "user", "content": text}], [], allow_tools=True)]


async def test_text_is_streamed_in_pieces_with_usage(brain):
    evs = await collect(brain, "hi")
    assert "".join(e["delta"] for e in evs if e["type"] == "text") == "Hello!"
    assert [e for e in evs if e["type"] == "usage"][0] == {"type": "usage", "prompt": 50, "completion": 3}


async def test_fragmented_tool_call_arguments_are_reassembled(brain):
    evs = await collect(brain, "tool")
    tc = next(e for e in evs if e["type"] == "tool_calls")["calls"]
    assert [c["name"] for c in tc] == ["search_restaurants", "view_cart"]
    assert json.loads(tc[0]["arguments"]) == {"dish": "paneer", "max_price": 300} and tc[0]["id"] == "call_a"


async def test_429_is_retried_then_succeeds(brain):
    calls["n"] = 0
    evs = await collect(brain, "ratelimit_once")
    assert any(e["type"] == "text" for e in evs) and calls["n"] == 2


async def test_server_error_raises_brain_error(brain):
    with pytest.raises(BrainError):
        await collect(brain, "always_500")


async def test_llm_health_reports_missing_key_without_leaking_anything(server, monkeypatch):
    import httpx
    from app import config
    monkeypatch.setattr(config, "LLM_API_KEY", "")
    async with httpx.AsyncClient(base_url=server.url) as c:
        j = (await c.get("/api/llm/health")).json()
    assert j["configured"] is False and j["ok"] is False and "LLM_API_KEY" in j["error"]
