import re
from typing import Iterable, Optional

import httpx

from db import db_exec, db_query_all, db_query_one
from settings import HA_TOKEN, HA_URL

_client: Optional[httpx.AsyncClient] = None


def set_http_client(client: httpx.AsyncClient):
    global _client
    _client = client


async def _ha_request(path: str, method: str = "GET", json_body: Optional[dict] = None):
    if not HA_URL or not HA_TOKEN:
        raise RuntimeError("Home Assistant is not configured (set HA_URL and HA_TOKEN in .env)")
    if not _client:
        raise RuntimeError("HTTP client not initialized")
    url = HA_URL.rstrip("/") + path
    headers = {"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"}
    if method == "GET":
        resp = await _client.get(url, headers=headers)
    elif method == "POST":
        resp = await _client.post(url, headers=headers, json=json_body or {})
    else:
        raise ValueError("Unsupported HA method")
    if resp.status_code >= 400:
        try:
            detail = resp.json()
        except Exception:
            detail = resp.text
        raise RuntimeError(f"HA {method} {path} failed {resp.status_code}: {detail}")
    try:
        return resp.json()
    except Exception:
        return None


async def ha_get_states():
    return await _ha_request("/api/states", method="GET")


async def ha_get_info():
    return await _ha_request("/api/", method="GET")


async def ha_get_areas():
    try:
        return await _ha_request("/api/areas", method="GET")
    except Exception:
        return []


async def ha_get_entity_registry():
    try:
        return await _ha_request("/api/entity_registry/list", method="GET")
    except Exception:
        return []


async def call_ha_service(domain: str, service: str, data: Optional[dict] = None):
    return await _ha_request(f"/api/services/{domain}/{service}", method="POST", json_body=data or {})


def ha_cache_upsert(entity_id: str, friendly_name: str, domain: str, area: Optional[str]):
    db_exec(
        "INSERT INTO ha_entities(entity_id, friendly_name, domain, area) VALUES(?,?,?,?) "
        "ON CONFLICT(entity_id) DO UPDATE SET friendly_name=excluded.friendly_name, domain=excluded.domain, area=excluded.area",
        (entity_id, friendly_name, domain, area),
    )


async def ha_sync_entities():
    states = await ha_get_states() or []
    areas = await ha_get_areas() or []
    entreg = await ha_get_entity_registry() or []

    area_by_id = {a.get("area_id"): a.get("name") for a in areas if a.get("area_id")}
    area_by_entity = {}
    for e in entreg:
        ent_id = e.get("entity_id")
        area_id = e.get("area_id")
        if ent_id and area_id:
            area_by_entity[ent_id] = area_by_id.get(area_id)

    for st in states:
        ent_id = st.get("entity_id")
        attrs = st.get("attributes", {}) or {}
        friendly = attrs.get("friendly_name") or ent_id
        domain = ent_id.split(".")[0] if ent_id else "unknown"
        area = area_by_entity.get(ent_id)
        if not area:
            area = attrs.get("area_id") or attrs.get("room") or None
            if isinstance(area, str) and area in area_by_id:
                area = area_by_id[area]
        ha_cache_upsert(ent_id, friendly, domain, area or None)


def ha_resolve_from_cache(name_like: str, prefer_domains: Optional[Iterable[str]] = None, room: Optional[str] = None) -> Optional[str]:
    name = (name_like or "").strip().lower()
    room_l = (room or "").strip().lower()
    rows = db_query_all("SELECT entity_id, friendly_name, domain, area FROM ha_entities", ())
    best = None
    best_score = -1
    for r in rows:
        ent = r["entity_id"]
        friendly = (r["friendly_name"] or "").lower()
        domain = r["domain"] or ""
        area = r["area"] or ""
        score = -1
        if friendly == name:
            score = 100
        elif friendly.startswith(name):
            score = 85
        elif name in friendly:
            score = 70
        if prefer_domains and domain in prefer_domains:
            score += 5
        if room_l and area and area.lower() == room_l:
            score += 10
        if score > best_score:
            best_score = score
            best = ent
    return best


async def resolve_entity_id(name_like: str, prefer_domains: Optional[Iterable[str]] = None, room: Optional[str] = None) -> Optional[str]:
    ent = ha_resolve_from_cache(name_like, prefer_domains, room)
    if ent:
        return ent
    await ha_sync_entities()
    return ha_resolve_from_cache(name_like, prefer_domains, room)


async def maybe_ha_command(user_text: str, device_room: Optional[str] = None) -> Optional[str]:
    if not HA_URL or not HA_TOKEN:
        return None
    t = (user_text or "").strip().lower()
    if not t:
        return None

    m = re.match(r"^(?:please\s+)?(turn|switch)\s+(on|off)\s+(?:the\s+)?(.+)$", t)
    if m:
        action = m.group(2)
        name = m.group(3)
        ent = await resolve_entity_id(name, ["light", "switch", "scene", "fan", "script"], room=device_room)
        if not ent:
            return f"I couldn't find a device named “{name}”."
        domain = ent.split(".")[0]
        service = "turn_on" if action == "on" else "turn_off"
        await call_ha_service(domain, service, {"entity_id": ent})
        where = f" in the {device_room}" if device_room else ""
        return f"Done. I turned {action} {name}{where}."

    m = re.match(r"^set\s+(.+?)\s+to\s+(\d{1,3})\s*%$", t)
    if m:
        name = m.group(1)
        pct = max(0, min(100, int(m.group(2))))
        ent = await resolve_entity_id(name, ["light"], room=device_room)
        if not ent:
            return f"I couldn't find a light named “{name}”."
        bri = round(pct * 255 / 100)
        await call_ha_service("light", "turn_on", {"entity_id": ent, "brightness": bri})
        where = f" in the {device_room}" if device_room else ""
        return f"OK, set {name}{where} to {pct}%."

    m = re.match(r"^set\s+(?:the\s+)?(?:thermostat|temperature|heat|cool)\s+(?:to\s+)?(\d{2,3})\s*(?:degrees|degree)?", t)
    if m:
        temp = int(m.group(1))
        ent = None
        if device_room:
            ent = ha_resolve_from_cache("", ["climate"], room=device_room)
        if not ent:
            rows = db_query_all("SELECT entity_id FROM ha_entities WHERE domain = 'climate' LIMIT 1")
            ent = rows[0]["entity_id"] if rows else None
        if not ent:
            return "I couldn't find a thermostat."
        await call_ha_service("climate", "set_temperature", {"entity_id": ent, "temperature": temp})
        where = f" in the {device_room}" if device_room else ""
        return f"Thermostat set to {temp}°{where}."
    return None
