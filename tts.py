import re
from typing import Optional

import httpx

from db import ensure_session, get_user_by_session
from settings import (
    DEFAULT_USER_NAME,
    DEFAULT_USER_PRONOUNCE,
    ELEVEN_API_KEY,
    ELEVEN_VOICE_ID,
)

_client: Optional[httpx.AsyncClient] = None


def set_http_client(client: httpx.AsyncClient):
    global _client
    _client = client


def _apply_pronunciation(text: str, session_id: Optional[str]) -> str:
    session_id = (session_id or "").strip()
    if not session_id:
        return text
    ensure_session(session_id, DEFAULT_USER_NAME, DEFAULT_USER_PRONOUNCE)
    prof = get_user_by_session(session_id)
    if not prof:
        return text
    name = prof.get("name")
    say_as = prof.get("pronounce")
    if not (name and say_as):
        return text
    variants = {name, name.lower(), name.upper(), name.title()}
    if name.lower() in ("jesus", "jesús"):
        variants.update({"Jesus", "JESUS", "Jesús", "jesus", "jes\u00fas"})
    pattern = r"\b(" + "|".join(re.escape(v) for v in variants) + r")\b"
    return re.sub(pattern, say_as, text)


async def request_tts_audio(text: str, session_id: Optional[str]):
    if not _client:
        raise RuntimeError("HTTP client not initialized")
    processed = _apply_pronunciation(text, session_id)
    tts_url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVEN_VOICE_ID}"
    headers = {
        "xi-api-key": ELEVEN_API_KEY,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    payload = {"text": processed, "model_id": "eleven_multilingual_v2", "voice_settings": {"stability": 0.4, "similarity_boost": 0.85}}
    return await _client.post(tts_url, headers=headers, json=payload)
