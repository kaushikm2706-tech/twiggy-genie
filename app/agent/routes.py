"""HTTP face of Genie: a streaming chat endpoint (Server-Sent Events) and a small context endpoint."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Header
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .. import config, service
from ..api import bearer_token, current_user
from . import genie
from .llm import default_brain

router = APIRouter(prefix="/api")


class ChatBody(BaseModel):
    message: str = ""
    conversation_id: str | None = None
    action: str | None = None        # "confirm" = the user pressed the Confirm button on the order card


@router.post("/chat")
async def chat(body: ChatBody, user: dict = Depends(current_user), authorization: str | None = Header(default=None)):
    token = bearer_token(authorization)

    async def stream():
        async for ev in genie.run_turn(user, token, body.conversation_id, body.message[:1000], body.action):
            yield f"data: {json.dumps(ev, default=str)}\n\n"
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/genie/context")
def context(user: dict = Depends(current_user)):
    """What the UI needs to greet the user: meal time, their usual order (G2) and which brain is active."""
    meal = genie.meal_time()
    return {"meal_time": meal, "suggestions": service.suggestions(user, meal), "usual": genie.usual_order(user), "brain": default_brain().name,
            "model": config.LLM_MODEL if config.LLM_API_KEY else None}


_llm_check_cache: dict = {"at": 0.0, "value": None}


@router.get("/llm/health")
async def llm_health():
    """Tells the owner WHY the language model is or is not answering. Never returns the key; cached for 60 s."""
    import time

    import httpx
    if _llm_check_cache["value"] and time.time() - _llm_check_cache["at"] < 60:
        return {**_llm_check_cache["value"], "last_chat_failure": dict(genie.LAST_LLM_FAILURE)}
    out = {"configured": bool(config.LLM_API_KEY), "model": config.LLM_MODEL,
           "provider_host": config.LLM_BASE_URL.split("//")[-1].split("/")[0],
           "key_length": len(config.LLM_API_KEY), "key_has_whitespace": config.LLM_API_KEY != config.LLM_API_KEY.strip()}
    if config.LLM_API_KEY:
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.post(config.LLM_BASE_URL.rstrip("/") + "/chat/completions",
                                 headers={"Authorization": f"Bearer {config.LLM_API_KEY.strip()}"},
                                 json={"model": config.LLM_MODEL, "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
            out["status"] = r.status_code
            out["ok"] = r.status_code == 200
            if r.status_code != 200:
                out["error"] = r.text.replace(config.LLM_API_KEY, "***")[:300]
        except Exception as e:                                       # noqa: BLE001
            out.update(ok=False, status=None, error=f"{type(e).__name__}: {e}"[:300])
    else:
        out.update(ok=False, error="LLM_API_KEY is not set on the server")
    out["last_chat_failure"] = dict(genie.LAST_LLM_FAILURE)
    _llm_check_cache.update(at=time.time(), value=out)
    return out
