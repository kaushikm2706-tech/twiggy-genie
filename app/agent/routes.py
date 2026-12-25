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
