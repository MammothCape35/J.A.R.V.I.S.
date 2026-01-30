import json
from typing import AsyncIterator, Optional

import httpx

from settings import GEMINI_API_KEY, OPENAI_API_KEY, XAI_API_KEY

_client: Optional[httpx.AsyncClient] = None


def set_http_client(client: httpx.AsyncClient):
    global _client
    _client = client


def choose_provider(text: str, *, force: Optional[str] = None) -> str:
    if force:
        forced = force.lower()
        if forced in {"openai", "gemini", "grok"}:
            return forced
    t = (text or "").lower()
    if any(w in t for w in ["image", "photo", "picture", "vision"]):
        return "gemini" if GEMINI_API_KEY else "openai"
    if any(w in t for w in [" tweet", "twitter", "x.com", "elon"]):
        return "grok" if XAI_API_KEY else "openai"
    if OPENAI_API_KEY:
        return "openai"
    if GEMINI_API_KEY:
        return "gemini"
    if XAI_API_KEY:
        return "grok"
    return "openai"


async def gemini_stream(messages) -> AsyncIterator[str]:
    if not GEMINI_API_KEY:
        yield "[Gemini unavailable: missing GEMINI_API_KEY]"
        return
    if not _client:
        raise RuntimeError("HTTP client not initialized")

    def to_gemini_parts(msgs):
        parts = []
        for m in msgs:
            role = m.get("role")
            content = m.get("content", "")
            if role == "system":
                parts.append({"role": "user", "parts": [{"text": f"[system]\n{content}"}]})
            elif role in ("user", "assistant"):
                parts.append({"role": "user" if role == "user" else "model", "parts": [{"text": content}]})
        return parts

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro-latest:streamGenerateContent?key={GEMINI_API_KEY}"
    headers = {"Content-Type": "application/json"}
    payload = {"contents": to_gemini_parts(messages)}
    async with _client.stream("POST", url, headers=headers, json=payload) as r:
        async for line in r.aiter_lines():
            if not line:
                continue
            try:
                data = json.loads(line)
            except Exception:
                continue
            cands = data.get("candidates") or []
            if not cands:
                continue
            parts = cands[0].get("content", {}).get("parts", [])
            for p in parts:
                txt = p.get("text")
                if txt:
                    yield txt


async def grok_stream(messages) -> AsyncIterator[str]:
    if not XAI_API_KEY:
        yield "[Grok unavailable: missing XAI_API_KEY]"
        return
    if not _client:
        raise RuntimeError("HTTP client not initialized")
    url = "https://api.x.ai/v1/chat/completions"
    headers = {"Authorization": f"Bearer {XAI_API_KEY}"}
    payload = {"model": "grok-2-latest", "messages": messages, "stream": True}
    async with _client.stream("POST", url, headers=headers, json=payload) as r:
        async for line in r.aiter_lines():
            if not line or not line.startswith("data: "):
                continue
            data = line[6:]
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
                delta = chunk["choices"][0]["delta"].get("content")
                if delta:
                    yield delta
            except Exception:
                continue


async def openai_stream(messages) -> AsyncIterator[str]:
    if not OPENAI_API_KEY:
        yield "[OpenAI unavailable: missing OPENAI_API_KEY]"
        return
    if not _client:
        raise RuntimeError("HTTP client not initialized")
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}"}
    payload = {"model": "gpt-4.1-mini", "messages": messages, "stream": True}
    async with _client.stream("POST", url, headers=headers, json=payload) as r:
        async for line in r.aiter_lines():
            if not line or not line.startswith("data: "):
                continue
            data = line[6:]
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            delta = chunk["choices"][0]["delta"].get("content")
            if delta:
                yield delta


async def llm_stream_router(messages, provider: str) -> AsyncIterator[str]:
    p = (provider or "openai").lower()
    if p == "gemini":
        async for t in gemini_stream(messages):
            yield t
        return
    if p == "grok":
        async for t in grok_stream(messages):
            yield t
        return
    async for t in openai_stream(messages):
        yield t
