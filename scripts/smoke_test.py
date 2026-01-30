import asyncio
import os
import time

import httpx

BASE_URL = os.environ.get("SMOKE_BASE_URL", "http://127.0.0.1:8787")


async def run_check(name, coro):
    start = time.perf_counter()
    try:
        status, detail = await coro
        ok = 200 <= status < 300
    except Exception as exc:
        duration = (time.perf_counter() - start) * 1000
        print(f"[FAIL] {name} in {duration:.1f}ms — {exc}")
        return False
    duration = (time.perf_counter() - start) * 1000
    label = "PASS" if ok else "FAIL"
    info = f" {detail}" if detail else ""
    print(f"[{label}] {name} in {duration:.1f}ms — status {status}{info}")
    return ok


async def check_health(client):
    resp = await client.get("/health")
    detail = resp.text.strip()
    return resp.status_code, detail


async def check_chat(client):
    payload = {
        "text": "Hello from smoke test",
        "provider": "openai",
        "session_id": "smoke-test",
        "remember": False,
    }
    resp = await client.post("/chat", json=payload)
    detail = resp.text[:80].replace("\n", " ")
    return resp.status_code, detail


async def check_speak(client):
    payload = {"text": "Hello there", "session_id": "smoke-test"}
    resp = await client.post("/speak", json=payload)
    detail = resp.headers.get("content-type", "")
    return resp.status_code, detail


async def main():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=15.0) as client:
        overall = True
        overall &= await run_check("/health", check_health(client))
        overall &= await run_check("/chat", check_chat(client))
        overall &= await run_check("/speak", check_speak(client))
    if not overall:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
