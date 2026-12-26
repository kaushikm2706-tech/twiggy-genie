"""The 'brain' behind Genie. Two interchangeable implementations with ONE interface:

    async for event in brain.stream(messages, tools, allow_tools): ...

Events: {"type":"text","delta":str}  {"type":"tool_calls","calls":[{id,name,arguments}]}  {"type":"usage",...}

* OpenAICompatBrain  - any OpenAI-style /chat/completions API with tool calling (Groq, OpenRouter, Gemini...).
* RuleBrain          - a small rule-based planner. No network, no key. Used for tests, as an offline fallback
                       and as the baseline in the eval, so the whole pipeline can be exercised for free.
"""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from typing import AsyncIterator

import httpx

from .. import config


class BrainError(Exception):
    pass


def _retry_wait(body: str, header: str | None, attempt: int) -> float:
    """Seconds to wait after a 429: the API's own hint ("try again in 2.25s" or Retry-After), else a growing back-off."""
    hint = None
    try:
        hint = float(header) if header else None
    except ValueError:
        pass
    if hint is None:
        m = re.search(r"try again in ([0-9.]+)\s*(ms|s)", body)
        if m:
            hint = float(m.group(1)) / (1000 if m.group(2) == "ms" else 1)
    return min(max((hint if hint is not None else 2 * (attempt + 1)) + 0.5, 1.0), 12.0)


def _tidy(err: str) -> str:
    """Turn the raw tool error (with its data-only wrapper) into one readable sentence."""
    err = re.sub(r"^TOOL ERROR[^\n]*\n", "", err)
    err = re.sub(r"^Error executing tool \w+:\s*", "", err)
    return err.split("Next step")[0].strip()[:240]


# =====================================================================================
# 1. Real LLM over HTTP (streaming)
# =====================================================================================
class OpenAICompatBrain:
    name = "llm"

    def __init__(self, base_url: str, api_key: str, model: str) -> None:
        self.base_url, self.api_key, self.model = base_url.rstrip("/"), api_key, model

    async def stream(self, messages: list[dict], tools: list[dict], allow_tools: bool = True) -> AsyncIterator[dict]:
        body = {"model": self.model, "messages": messages, "stream": True, "temperature": 0.2,
                "stream_options": {"include_usage": True}}
        if tools and allow_tools:
            body["tools"], body["tool_choice"] = tools, "auto"
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        for attempt in range(5):                       # free tiers rate-limit (tokens per minute): wait as long as the API asks
            async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10)) as client:
                async with client.stream("POST", self.base_url + "/chat/completions", json=body, headers=headers) as r:
                    if r.status_code == 429 and attempt < 4:
                        await asyncio.sleep(_retry_wait((await r.aread()).decode(errors="replace"), r.headers.get("retry-after"), attempt))
                        continue
                    if r.status_code >= 400:
                        detail = (await r.aread()).decode()[:300]
                        raise BrainError(f"LLM API error {r.status_code}: {detail}")
                    calls: dict[int, dict] = {}
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        chunk = json.loads(payload)
                        if chunk.get("usage"):
                            u = chunk["usage"]
                            yield {"type": "usage", "prompt": u.get("prompt_tokens", 0), "completion": u.get("completion_tokens", 0)}
                        for choice in chunk.get("choices") or []:
                            delta = choice.get("delta") or {}
                            if delta.get("content"):
                                yield {"type": "text", "delta": delta["content"]}
                            for tc in delta.get("tool_calls") or []:       # arguments arrive in fragments: glue them
                                slot = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                                slot["id"] = tc.get("id") or slot["id"]
                                fn = tc.get("function") or {}
                                slot["name"] += fn.get("name") or ""
                                slot["arguments"] += fn.get("arguments") or ""
                    if calls:
                        yield {"type": "tool_calls", "calls": [
                            {"id": c["id"] or "call_" + uuid.uuid4().hex[:8], "name": c["name"], "arguments": c["arguments"] or "{}"}
                            for _, c in sorted(calls.items())]}
                    return


# =====================================================================================
# 2. Offline rule-based brain
# =====================================================================================
_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "ten": 10, "dozen": 12}
_DISHES = ["paneer biryani", "prawn curry", "egg fried rice", "chicken biryani", "veg thali", "masala dosa", "dosa",
           "butter chicken", "paneer butter masala", "dal makhani", "biryani", "idli", "pav bhaji", "pani puri", "noodles",
           "manchurian", "gulab jamun", "brownie", "rasmalai", "salad", "khichdi", "fish fry", "thali", "momos"]
_CUISINES = {"chinese": "Chinese", "south indian": "South Indian", "north indian": "North Indian", "seafood": "Seafood",
             "street food": "Street Food", "dessert": "Desserts", "healthy": "Healthy", "biryani": "Biryani"}
_FOODY = re.compile(r"\b(food|lunch|dinner|breakfast|meal|snack|dessert|sweet|hungry|eat|biryani|dosa|paneer|chicken|"
                    r"curry|rice|thali|noodles|chinese|south indian|north indian|seafood|healthy|jain|order|spicy|light|meetha|khana|bhook)\b", re.I)


def _last_user(messages: list[dict]) -> str:
    return next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")


def _tool_results_this_turn(messages: list[dict]) -> list[tuple[str, dict | str]]:
    """(tool name, parsed result) for every tool call since the last user message."""
    out, names = [], {}
    idx = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=0)
    for m in messages[idx:]:
        for tc in m.get("tool_calls") or []:
            names[tc["id"]] = tc["function"]["name"]
        if m["role"] == "tool":
            raw = m["content"].split("\n", 1)[-1]
            try:
                out.append((names.get(m["tool_call_id"], "?"), json.loads(raw)))
            except json.JSONDecodeError:
                out.append((names.get(m["tool_call_id"], "?"), m["content"]))
    return out


class RuleBrain:
    """Plans like a careful intern: parse the request, search, look at the menu, add one dish, preview.
    It is NOT smart (no memory, no swaps), and it says so. It exists so everything else is testable offline."""
    name = "offline-rules"

    def _call(self, name: str, **args) -> dict:
        return {"type": "tool_calls", "calls": [{"id": "call_" + uuid.uuid4().hex[:8], "name": name, "arguments": json.dumps(args)}]}

    def _say(self, text: str) -> list[dict]:
        return [{"type": "text", "delta": text}]

    async def stream(self, messages: list[dict], tools: list[dict], allow_tools: bool = True) -> AsyncIterator[dict]:
        offered = {t["function"]["name"] for t in tools}
        for ev in self._decide(messages, allow_tools, offered):
            yield ev
        yield {"type": "usage", "prompt": 0, "completion": 0}

    def _decide(self, messages: list[dict], allow_tools: bool, offered: set[str]) -> list[dict]:
        text = _last_user(messages).lower()
        done = _tool_results_this_turn(messages)
        steps = [n for n, _ in done]

        # ---- what did the tools just tell us? -------------------------------------------------------
        if done:
            name, res = done[-1]
            if name == "preview_order" and isinstance(res, dict) and "confirmation_id" in res:
                lines = ", ".join(f"{l['quantity']}x {l['name']}" for l in res["lines"])
                extra = (f" Because this is Rs {res['total']}, I will ask you once more before placing it."
                         if res["requires_second_confirmation"] else "")
                return self._say(f"Here is your order from {res['restaurant_name']}: {lines}. Total Rs {res['total']}, "
                                 f"arriving in about {res['eta_minutes']} minutes.{extra} Shall I place it?")
            if name == "place_order" and isinstance(res, str) and "SECOND_CONFIRMATION_REQUIRED" in res:
                m = re.search(r"Rs (\d+)", res)
                return self._say(f"This is a bigger order (Rs {m.group(1) if m else '?'}), so I want to be extra sure. "
                                 "Do you confirm it once more?")
            if name == "place_order" and isinstance(res, str):
                return self._say("I could not place the order: " + _tidy(res))
            if name == "track_order" and isinstance(res, dict) and "status" in res:
                return self._say(f"Order {res['order_id']} is {res['status'].replace('_', ' ').lower()}. {res['message']}")
            if name == "cancel_order" and isinstance(res, dict) and "status" in res:
                return self._say(f"Order {res['order_id']} is now {res['status'].lower()}.")
            if name == "place_order" and isinstance(res, dict) and "order_id" in res:
                return self._say(f"Done! Order {res['order_id']} is placed. I will keep an eye on it.")
            if name == "add_to_cart" and isinstance(res, str):          # the server refused the dish
                return self._say("I could not add that: " + res.split("Next step")[0].replace("Error executing tool add_to_cart: ", "").strip())
            if name == "add_to_cart" and isinstance(res, dict):
                m = re.search(r"under\s*(?:rs\.?|₹)?\s*(\d+)", text)
                return [self._call("preview_order", **({"max_total": int(m.group(1))} if m else {}))]
            if name == "preview_order" and isinstance(res, str):
                return self._say("I could not prepare that order: " + _tidy(res))
            if name == "get_menu" and isinstance(res, dict):
                dishes = res.get("dishes") or []
                if not dishes:
                    return self._say("That restaurant has nothing I can safely offer you for that request.")
                qty = self._quantity(text)
                lim = re.search(r"under\s*(?:rs\.?|₹)?\s*(\d+)", text)
                if lim:                                   # only pick a dish that fits the stated budget for ALL the portions
                    dishes = [d for d in dishes if d["price"] * qty <= int(lim.group(1))]
                    if not dishes:
                        return self._say(f"Nothing at that restaurant fits under Rs {lim.group(1)} for {qty}. "
                                         "Want me to try another restaurant or raise the budget?")
                return [self._call("add_to_cart", dish_id=dishes[0]["id"], quantity=qty)]
            if name == "search_restaurants" and isinstance(res, dict):
                if not res["restaurants"]:
                    why = res["blocked_matches"][0] if res["blocked_matches"] else None
                    if why:
                        return self._say(f"I can't offer {why['name']}: it {why['reasons'][0]}. "
                                         "Would you like me to look for a safe alternative?")
                    return self._say("I could not find a match. " + " ".join(res["notes"]))
                best = res["restaurants"][0]
                d = self._dish_kw(text)
                return [self._call("get_menu", restaurant_id=best["id"], **({"query": d} if d else {}))]

        # ---- a fresh user message -------------------------------------------------------------------
        if not allow_tools:
            return self._say("Okay.")
        if "place_order" in offered:        # the code only offers this tool after a preview AND a yes
            return [self._call("place_order", confirmation_id="filled-in-by-code")]
        if not _FOODY.search(text) and not self._dish_kw(text):
            return self._say("Happy to help! What are you in the mood for: a cuisine, a dish, or something light? "
                             "Any budget I should keep in mind?")
        if re.search(r"\b(track|where is|status)\b", text):
            return [self._call("track_order")]
        kw: dict = {}
        d = self._dish_kw(text)
        if d:
            kw["dish"] = d
        for k, v in _CUISINES.items():
            if k in text and not d:          # a named dish beats a cuisine label: dishes exist outside "their" cuisine
                kw["cuisine"] = v
        if "spicy" in text:
            kw["spice_min"] = 3
        m = re.search(r"under\s*(?:rs\.?|₹)?\s*(\d+)", text)
        if m:
            kw["max_price"] = int(m.group(1))
        m = re.search(r"in (\d+) minutes", text)
        if m:
            kw["max_eta_minutes"] = int(m.group(1))
        if "dessert" in text or "sweet" in text:
            kw["cuisine"] = "Desserts"
        if re.search(r"order from ([a-z ]+ \d+)", text):
            kw["query"] = re.search(r"order from ([a-z ]+ \d+)", text).group(1).title()
        return [self._call("search_restaurants", **kw)]

    _names: list[str] | None = None

    @classmethod
    def _catalog_names(cls) -> list[str]:
        if cls._names is None:
            from ..catalog import get_catalog
            cls._names = sorted({d["name"].lower() for d in get_catalog().dishes.values()}, key=len, reverse=True)
        return cls._names

    @classmethod
    def _dish_kw(cls, text: str) -> str | None:
        for d in _DISHES:
            if d in text:
                return d
        return next((n for n in cls._catalog_names() if n in text), None)     # any real dish name, longest first

    @staticmethod
    def _quantity(text: str) -> int:
        m = re.search(r"\b(\d{1,2})\b\s+(?:\w+\s+){0,2}(?:biryani|dosa|thali|curry|rice|noodles|paneer)", text)
        if m:
            return int(m.group(1))
        for w, n in _NUM_WORDS.items():
            if re.search(rf"\b(for|make it|x)\s+{w}\b", text) or re.search(rf"\b{w}\b\s+(?:\w+\s+)?(?:biryani|dosa|thali)", text):
                return n
        return 1


def default_brain():
    """Real LLM when a key is configured, otherwise the offline rules (clearly labelled in the UI)."""
    if config.LLM_API_KEY:
        return OpenAICompatBrain(config.LLM_BASE_URL, config.LLM_API_KEY, config.LLM_MODEL)
    return RuleBrain()
