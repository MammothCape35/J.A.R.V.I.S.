import os, json, anyio, sqlite3, datetime
import uuid
from typing import AsyncIterator
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse, HTMLResponse
from dotenv import load_dotenv
import httpx
import re
from contextlib import asynccontextmanager

load_dotenv()
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
XAI_API_KEY = os.environ.get("XAI_API_KEY", "")  # Grok

ELEVEN_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
ELEVEN_VOICE_ID = os.environ.get("ELEVENLABS_VOICE_ID", "DHdk2Lb9RcFmnvadCSLY")  # default: JARVIS
DEFAULT_USER_NAME = os.environ.get("DEFAULT_USER_NAME", None)
DEFAULT_USER_PRONOUNCE = os.environ.get("DEFAULT_USER_PRONOUNCE", None)
HA_URL = os.environ.get("HA_URL", "")
HA_TOKEN = os.environ.get("HA_TOKEN", "")

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "memory.db"))

# --- SQLite helpers ---
def db_connect():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # Speed up local SQLite for chat-style writes
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-20000;")  # ~20MB page cache
    except Exception:
        pass
    return conn

DB = db_connect()

def db_exec(sql: str, params: tuple = ()):
    cur = DB.cursor()
    cur.execute(sql, params)
    DB.commit()
    return cur

def db_query_one(sql: str, params: tuple = ()):
    cur = DB.cursor()
    cur.execute(sql, params)
    row = cur.fetchone()
    return row

def db_query_all(sql: str, params: tuple = ()):
    cur = DB.cursor()
    cur.execute(sql, params)
    return cur.fetchall()

# --- Create tables if they don't exist ---
db_exec("""
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    name TEXT,
    pronounce TEXT,
    created_at TEXT
)""")
db_exec("""
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT,
    created_at TEXT,
    last_seen_at TEXT
)""")
db_exec("""
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    role TEXT,
    content TEXT,
    created_at TEXT
)""")
db_exec("""
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    name TEXT,
    room TEXT,
    default_user_id TEXT
)""")

# --- HA entity cache table for Home Assistant integration ---
db_exec("""
CREATE TABLE IF NOT EXISTS ha_entities (
    entity_id TEXT PRIMARY KEY,
    friendly_name TEXT,
    domain TEXT,
    area TEXT
)""")
# --- Optional: add indices to speed up common queries
db_exec("CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, id)")
db_exec("CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)")

# --- DB-backed memory helpers ---
def now_iso():
    return datetime.datetime.utcnow().isoformat()

def ensure_user(name: str | None, pronounce: str | None) -> str:
    # If a default user exists with same name/pronounce, reuse; else create a new one
    uid = None
    if name:
        row = db_query_one("SELECT id FROM users WHERE name = ? LIMIT 1", (name,))
        if row:
            uid = row["id"]
    if not uid:
        uid = str(uuid.uuid4())
        db_exec("INSERT INTO users (id, name, pronounce, created_at) VALUES (?,?,?,?)",
                (uid, name, pronounce, now_iso()))
    else:
        # keep pronounce up to date if provided
        if pronounce is not None:
            db_exec("UPDATE users SET pronounce = ? WHERE id = ?", (pronounce, uid))
    return uid

def ensure_session(session_id: str, default_name: str | None, default_pronounce: str | None) -> str:
    row = db_query_one("SELECT id FROM sessions WHERE id = ? LIMIT 1", (session_id,))
    if row:
        db_exec("UPDATE sessions SET last_seen_at = ? WHERE id = ?", (now_iso(), session_id))
        return session_id
    # Create session with a default user (if provided)
    user_id = None
    if default_name or default_pronounce:
        user_id = ensure_user(default_name, default_pronounce)
    db_exec("INSERT INTO sessions (id, user_id, created_at, last_seen_at) VALUES (?,?,?,?)",
            (session_id, user_id, now_iso(), now_iso()))
    return session_id

def get_user_by_session(session_id: str):
    row = db_query_one("SELECT u.id as uid, u.name, u.pronounce FROM sessions s LEFT JOIN users u ON s.user_id = u.id WHERE s.id = ? LIMIT 1", (session_id,))
    if not row:
        return None
    return {"id": row["uid"], "name": row["name"], "pronounce": row["pronounce"]}

def set_session_user(session_id: str, name: str | None, pronounce: str | None):
    uid = ensure_user(name, pronounce)
    db_exec("UPDATE sessions SET user_id = ? WHERE id = ?", (uid, session_id))
    return uid

def get_history(session_id: str, max_pairs: int = 8) -> list[dict]:
    rows = db_query_all("SELECT role, content FROM turns WHERE session_id = ? ORDER BY id ASC", (session_id,))
    msgs = [{"role": r["role"], "content": r["content"]} for r in rows]
    # trim to last N pairs (2 messages per pair)
    if len(msgs) > max_pairs * 2:
        msgs = msgs[-(max_pairs * 2):]
    return msgs

def append_turns(session_id: str, user_text: str, assistant_text: str):
    ts = now_iso()
    db_exec("INSERT INTO turns (session_id, role, content, created_at) VALUES (?,?,?,?)", (session_id, "user", user_text, ts))
    db_exec("INSERT INTO turns (session_id, role, content, created_at) VALUES (?,?,?,?)", (session_id, "assistant", assistant_text, ts))

def clear_history(session_id: str):
    db_exec("DELETE FROM turns WHERE session_id = ?", (session_id,))



# --- Home Assistant integration helpers ---
async def _ha_request(path: str, method: str = "GET", json_body: dict | None = None):
    if not HA_URL or not HA_TOKEN:
        raise RuntimeError("Home Assistant is not configured (set HA_URL and HA_TOKEN in .env)")
    url = HA_URL.rstrip("/") + path
    headers = {"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"}
    timeout = httpx.Timeout(20.0, read=40.0)
    client = _client
    if method == "GET":
        resp = await client.get(url, headers=headers)
    elif method == "POST":
        resp = await client.post(url, headers=headers, json=json_body or {})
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

async def ha_get_areas():
    # Area registry (if available)
    try:
        return await _ha_request("/api/areas", method="GET")
    except Exception:
        return []

async def ha_get_entity_registry():
    # Entity registry (if available)
    try:
        return await _ha_request("/api/entity_registry/list", method="GET")
    except Exception:
        return []

async def call_ha_service(domain: str, service: str, data: dict | None = None):
    return await _ha_request(f"/api/services/{domain}/{service}", method="POST", json_body=data or {})

def ha_cache_upsert(entity_id: str, friendly_name: str, domain: str, area: str | None):
    db_exec(
        "INSERT INTO ha_entities(entity_id, friendly_name, domain, area) VALUES(?,?,?,?) "
        "ON CONFLICT(entity_id) DO UPDATE SET friendly_name=excluded.friendly_name, domain=excluded.domain, area=excluded.area",
        (entity_id, friendly_name, domain, area)
    )

async def ha_sync_entities():
    """
    Populate ha_entities by merging /api/states with (optional) /api/areas + entity_registry
    to map entity_id -> area name.
    """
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
        domain = (ent_id.split(".")[0] if ent_id else "unknown")
        area = area_by_entity.get(ent_id)
        # Some installs expose area in attributes; fall back to that
        if not area:
            area = attrs.get("area_id") or attrs.get("room") or None
            if isinstance(area, str) and area in area_by_id:
                area = area_by_id[area]
        ha_cache_upsert(ent_id, friendly, domain, area or None)

def ha_resolve_from_cache(name_like: str, prefer_domains: list[str] | None = None, room: str | None = None) -> str | None:
    name = (name_like or "").strip().lower()
    room_l = (room or "").strip().lower()
    rows = db_query_all("SELECT entity_id, friendly_name, domain, area FROM ha_entities", ())
    best = None
    best_score = -1
    for r in rows:
        ent = r["entity_id"]
        friendly = (r["friendly_name"] or "").lower()
        domain = (r["domain"] or "")
        area = (r["area"] or "")
        score = -1
        if friendly == name:
            score = 100
        elif friendly.startswith(name):
            score = 85
        elif name in friendly:
            score = 70
        # Domain bias
        if prefer_domains and domain in prefer_domains:
            score += 5
        # Room bias
        if room_l and area and area.lower() == room_l:
            score += 10
        if score > best_score:
            best_score = score
            best = ent
    return best

async def resolve_entity_id(name_like: str, prefer_domains: list[str] | None = None, room: str | None = None) -> str | None:
    # Try cache first
    ent = ha_resolve_from_cache(name_like, prefer_domains, room)
    if ent:
        return ent
    # If cache empty, sync once then try again
    await ha_sync_entities()
    return ha_resolve_from_cache(name_like, prefer_domains, room)

async def maybe_ha_command(user_text: str, device_room: str | None = None) -> str | None:
    if not HA_URL or not HA_TOKEN:
        return None
    t = (user_text or "").strip().lower()
    if not t:
        return None

    # turn on/off the <device>
    m = re.match(r"^(?:please\s+)?(turn|switch)\s+(on|off)\s+(?:the\s+)?(.+)$", t)
    if m:
        action = m.group(2)
        name = m.group(3)
        ent = await resolve_entity_id(name, ["light","switch","scene","fan","script"], room=device_room)
        if not ent:
            return f"I couldn't find a device named “{name}”."
        domain = ent.split(".")[0]
        service = "turn_on" if action == "on" else "turn_off"
        await call_ha_service(domain, service, {"entity_id": ent})
        where = f" in the {device_room}" if device_room else ""
        return f"Done. I turned {action} {name}{where}."

    # set <light> to NN%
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

    # set thermostat to NN degrees
    m = re.match(r"^set\s+(?:the\s+)?(?:thermostat|temperature|heat|cool)\s+(?:to\s+)?(\d{2,3})\s*(?:degrees|degree)?", t)
    if m:
        temp = int(m.group(1))
        # Prefer climate device in the same room if present
        ent = None
        if device_room:
            ent = ha_resolve_from_cache("", ["climate"], room=device_room)
        if not ent:
            # fallback: any climate device
            rows = db_query_all("SELECT entity_id FROM ha_entities WHERE domain = 'climate' LIMIT 1")
            ent = rows[0]["entity_id"] if rows else None
        if not ent:
            return "I couldn't find a thermostat."
        await call_ha_service("climate", "set_temperature", {"entity_id": ent, "temperature": temp})
        where = f" in the {device_room}" if device_room else ""
        return f"Thermostat set to {temp}°{where}."
    return None


#
# Reuse one pooled HTTP client for all outbound calls (OpenAI, HA, ElevenLabs)
_client: httpx.AsyncClient | None = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _client
    _client = httpx.AsyncClient(
        http2=True,
        timeout=httpx.Timeout(30.0, read=120.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        headers={"Connection": "keep-alive"}
    )
    try:
        yield
    finally:
        try:
            await _client.aclose()
        except Exception:
            pass

app = FastAPI(lifespan=lifespan)


@app.get("/health")
def health():
    return {"ok": True}



# --- Memory management endpoints ---
@app.get("/memory")
async def memory_get(session_id: str):
    ensure_session(session_id, DEFAULT_USER_NAME, DEFAULT_USER_PRONOUNCE)
    user = get_user_by_session(session_id) or {"name": DEFAULT_USER_NAME, "pronounce": DEFAULT_USER_PRONOUNCE}
    hist_len = db_query_one("SELECT COUNT(*) as c FROM turns WHERE session_id = ?", (session_id,))["c"]
    return {"profile": {"user_name": user["name"], "user_name_pronounce": user["pronounce"]}, "history_len": hist_len}

@app.post("/memory/clear")
async def memory_clear(req: Request):
    data = await req.json()
    session_id = (data.get("session_id") or "").strip()
    if session_id:
        clear_history(session_id)
    return {"ok": True}

@app.post("/memory/profile")
async def memory_profile(req: Request):
    data = await req.json()
    session_id = (data.get("session_id") or "").strip()
    user_name = (data.get("user_name") or "").strip() or None
    user_name_pronounce = (data.get("user_name_pronounce") or "").strip() or None
    if not session_id:
        session_id = str(uuid.uuid4())
    ensure_session(session_id, DEFAULT_USER_NAME, DEFAULT_USER_PRONOUNCE)
    set_session_user(session_id, user_name, user_name_pronounce)
    user = get_user_by_session(session_id)
    return {"ok": True, "profile": {"user_name": user["name"], "user_name_pronounce": user["pronounce"]}}


# --- Debug endpoint for sessions ---
@app.get("/sessions")
async def sessions_list():
    rows = db_query_all("SELECT s.id, u.name, COUNT(t.id) as turns FROM sessions s LEFT JOIN users u ON s.user_id = u.id LEFT JOIN turns t ON t.session_id = s.id GROUP BY s.id, u.name ORDER BY s.id")
    return [{"session_id": r["id"], "user_name": r["name"], "turns": r["turns"]} for r in rows]


# --- Home Assistant endpoints ---
@app.post("/ha/sync")
async def ha_sync_endpoint():
    await ha_sync_entities()
    count = db_query_one("SELECT COUNT(*) as c FROM ha_entities")["c"]
    return {"ok": True, "entities": count}

@app.get("/ha/ping")
async def ha_ping():
    try:
        info = await _ha_request("/api/", method="GET")
        return {"ok": True, "info": info}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/")
def index():
    return HTMLResponse("""
    <!DOCTYPE html>
    <html lang="en">
    <head>
      <meta charset="utf-8" />
      <meta name="viewport" content="width=device-width, initial-scale=1" />
      <title>My Voice Agent – Test</title>
      <style>
        body { font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif; margin: 2rem; line-height: 1.4; }
        .row { display: flex; gap: 1rem; align-items: stretch; }
        textarea { width: 100%; min-height: 120px; padding: .75rem; font-size: 15px; }
        button { padding: .7rem 1.1rem; font-size: 15px; cursor: pointer; }
        #out { white-space: pre-wrap; border: 1px solid #ddd; padding: 1rem; min-height: 120px; border-radius: 8px; background: #fafafa; }
        .muted { color: #666; font-size: 13px; }
        .status { position: fixed; top: 14px; right: 16px; display: flex; align-items: center; gap: 8px; font-size: 13px; color: #666; user-select: none; }
        .dot { width: 12px; height: 12px; border-radius: 50%; background: #d9534f; box-shadow: 0 0 0 1px rgba(0,0,0,.1) inset; }
        .dot.green { background: #28a745; }
        .dot.yellow { background: #ffc107; }
        .dot.red { background: #dc3545; }
        .mic-wrap { margin-top: .5rem; display: flex; align-items: center; gap: 10px; }
        .mic-btn { width: 56px; height: 56px; border-radius: 50%; border: none; font-size: 22px; }
        .mic-btn.recording { outline: 3px solid rgba(255,0,0,.5); }
        .switch-row { display: flex; align-items: center; gap: 8px; }
        .pill { display:inline-block; padding:.15rem .5rem; border-radius:999px; border:1px solid #ccc; font-size:12px; color:#444; background:#fff; }
      </style>
    </head>
    <body>
      <div class="status" id="status">
        <span id="statusDot" class="dot red" aria-label="Not ready"></span>
        <span id="statusText">Not ready</span>
      </div>
      <h1>My Voice Agent – Local Test</h1>
      <p class="muted">This page sends a POST to <code>/chat</code> and streams the response as it arrives.</p>

      <div class="row">
        <textarea id="in" placeholder="Ask something..."></textarea>
        <div>
          <label class="muted" for="userName">Your name</label><br/>
          <input id="userName" type="text" placeholder="(optional)" style="width: 220px; padding: .4rem;"/>
          <br/><br/>
          <label class="muted" for="userNamePronounce">Name pronunciation (how to say it)</label><br/>
          <input id="userNamePronounce" type="text" placeholder="e.g., hey-SOOS" style="width: 220px; padding: .4rem;"/>
          <br/><br/>
          <label class="muted" for="deviceRoom">This device room</label><br/>
          <input id="deviceRoom" type="text" placeholder="e.g., kitchen, bedroom" style="width: 220px; padding: .4rem;"/>
          <br/><br/>
          <div class="mic-wrap">
            <button id="mic" class="mic-btn" title="Hold to talk (push‑to‑talk)">🎤</button>
            <div>
              <div class="switch-row">
                <input id="autoListen" type="checkbox" />
                <label class="muted" for="autoListen">Auto‑listen after reply</label>
              </div>
              <div class="muted">Tap &amp; hold to speak on Android/Pixel.</div>
            </div>
          </div>
          <div class="switch-row">
            <input id="wakeMode" type="checkbox" />
            <label class="muted" for="wakeMode">Wake word (“Jarvis”)</label>
          </div>
          <div class="muted" style="margin-top:6px;">
            Timeout (sec): <input id="wakeTimeout" type="number" min="2" max="15" value="6" style="width:60px; padding:.2rem;" />
          </div>
          <br/>
          <label class="muted"><input id="remember" type="checkbox" checked/> Remember conversation</label>
          <br/><br/>
          <label class="muted" for="provider">Provider</label><br/>
          <select id="provider">
            <option value="auto" selected>Auto (recommended)</option>
            <option value="openai">OpenAI</option>
            <option value="gemini">Gemini</option>
            <option value="grok">Grok</option>
          </select>
          <br/><br/>
          <button id="send">Send</button><br/><br/>
          <button id="speak">Speak</button><br/><br/>
          <button id="clear">Clear</button>
        </div>
      </div>

      <h3>Response</h3>
      <p class="muted">Active room: <span id="roomInd">(none)</span></p>
      <div id="out" aria-live="polite"></div>
      <p class="muted">Audio</p>
      <audio id="player" controls></audio>

      <script>
        // Create or load a session id (stored in localStorage so the server can keep memory per session)
        let sessionId = localStorage.getItem('sessionId');
        if (!sessionId) {
          sessionId = ([1e7]+-1e3+-4e3+-8e3+-1e11).replace(/[018]/g, c =>
            (c ^ crypto.getRandomValues(new Uint8Array(1))[0] & 15 >> c / 4).toString(16)
          );
          localStorage.setItem('sessionId', sessionId);
        }
        const input = document.getElementById('in');
        const sendBtn = document.getElementById('send');
        const speakBtn = document.getElementById('speak');
        const clearBtn = document.getElementById('clear');
        const out = document.getElementById('out');
        const player = document.getElementById('player');
        const statusDot = document.getElementById('statusDot');
        const statusText = document.getElementById('statusText');
        const providerSel = document.getElementById('provider');
        const rememberCk = document.getElementById('remember');
        const userNameIn = document.getElementById('userName');
        const userNamePronIn = document.getElementById('userNamePronounce');
        const wakeModeCk = document.getElementById('wakeMode');
        const wakeTimeoutIn = document.getElementById('wakeTimeout');

        // Wake-word state
        let wakeArmed = false;         // listening for "jarvis"
        let wakeCapturing = false;     // capturing the command after wake word
        let wakeTimer = null;
        // Generate or load a stable device id for this browser (multi-room identity)
        let deviceId = localStorage.getItem('deviceId');
        if (!deviceId) {
          deviceId = ([1e7]+-1e3+-4e3+-8e3+-1e11).replace(/[018]/g, c =>
            (c ^ crypto.getRandomValues(new Uint8Array(1))[0] & 15 >> c / 4).toString(16)
          );
          localStorage.setItem('deviceId', deviceId);
        }
        const deviceRoomIn = document.getElementById('deviceRoom');
        // Try to remember room locally
        const savedRoom = localStorage.getItem('deviceRoom');
        if (savedRoom) deviceRoomIn.value = savedRoom;
        deviceRoomIn.addEventListener('blur', () => {
          localStorage.setItem('deviceRoom', deviceRoomIn.value.trim());
        });

        // --- Speech recognition / mic ---
        const micBtn = document.getElementById('mic');
        const autoListenCk = document.getElementById('autoListen');

        // Web Speech API (Android Chrome supports webkitSpeechRecognition)
        const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
        let rec = null;
        let isRecording = false;

        function setupRecognition() {
          if (!SR) {
            micBtn.disabled = true;
            micBtn.title = "Speech recognition not supported in this browser";
            return;
          }
          rec = new SR();
          rec.lang = 'en-US';
          rec.interimResults = true;
          rec.continuous = false; // default: push-to-talk. We'll loop when armed for wake.

          rec.onstart = () => {
            isRecording = true;
            micBtn.classList.add('recording');
            setStatus('yellow', wakeCapturing ? 'Listening (command)…' : (wakeArmed ? 'Wake listening…' : 'Listening…'));
          };

          rec.onerror = (e) => {
            isRecording = false;
            micBtn.classList.remove('recording');
            // In wake mode, auto-restart softly
            if (wakeArmed) {
              setTimeout(() => { if (wakeArmed && !isRecording) safeStartRec(); }, 400);
              return;
            }
            out.textContent = '[STT] ' + (e.error || 'error');
            setStatus('red', 'Mic error');
          };

          rec.onend = () => {
            isRecording = false;
            micBtn.classList.remove('recording');
            if (wakeArmed && !wakeCapturing) {
              setTimeout(() => { if (wakeArmed) safeStartRec(); }, 250);
              return;
            }
            if (!input.value.trim()) setStatus('green', 'Ready');
          };

          rec.onresult = (evt) => {
            let finalText = '';
            let interim = '';
            for (let i = evt.resultIndex; i < evt.results.length; i++) {
              const res = evt.results[i];
              if (res.isFinal) finalText += res[0].transcript;
              else interim += res[0].transcript;
            }
            const combined = (finalText || interim).trim();

            if (wakeArmed && !wakeCapturing) {
              const heard = combined.toLowerCase();
              if (heard.includes('jarvis')) {
                try { beep(880, 120); } catch(_){}
                wakeCapturing = true;
                rec.stop();
                setTimeout(() => {
                  if (!rec) return;
                  rec.continuous = false; // single final utterance
                  safeStartRec();
                  armWakeTimeout();
                }, 120);
                return;
              }
            } else if (wakeCapturing) {
              if (finalText) {
                clearWakeTimer();
                input.value = finalText.trim();
                wakeCapturing = false;
                // Disarm during TTS; re-arm after audio ends
                const rearm = wakeModeCk.checked;
                wakeArmed = false;
                sendBtn.click();
                if (!rearm) setStatus('green','Ready');
                return;
              }
            } else {
              input.value = combined;
              if (finalText) sendBtn.click();
            }
          };
        }

        function startRec() {
          try {
            if (rec && !isRecording) rec.start();
          } catch (_) {}
        }
        function stopRec() {
          try {
            if (rec && isRecording) rec.stop();
          } catch (_) {}
        }
        function safeStartRec() {
          try { if (rec && !isRecording) rec.start(); } catch (_) {}
        }
        function armWakeTimeout() {
          clearWakeTimer();
          const ms = Math.max(2000, Math.min(15000, (+wakeTimeoutIn.value || 6) * 1000));
          wakeTimer = setTimeout(() => {
            if (wakeCapturing) {
              wakeCapturing = false;
              try { rec.stop(); } catch(_) {}
              setStatus('green', 'Timed out');
              if (wakeModeCk.checked) { wakeArmed = true; safeStartRec(); }
            }
          }, ms);
        }
        function clearWakeTimer() {
          if (wakeTimer) { clearTimeout(wakeTimer); wakeTimer = null; }
        }
        function beep(freq, durMs) {
          try {
            const ctx = new (window.AudioContext || window.webkitAudioContext)();
            const o = ctx.createOscillator(); const g = ctx.createGain();
            o.connect(g); g.connect(ctx.destination);
            o.type = 'sine'; o.frequency.value = freq || 880;
            g.gain.setValueAtTime(0.0001, ctx.currentTime);
            g.gain.exponentialRampToValueAtTime(0.2, ctx.currentTime + 0.02);
            o.start();
            setTimeout(() => {
              g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.02);
              o.stop(); ctx.close();
            }, durMs || 120);
          } catch(_) {}
        }

        function setStatus(state, text) {
          // state: 'green' | 'yellow' | 'red'
          statusDot.className = 'dot ' + state;
          const label = text || (state === 'green' ? 'Ready' : state === 'yellow' ? 'Working…' : 'Error');
          statusDot.setAttribute('aria-label', label);
          statusDot.title = label;
          statusText.textContent = label;
        }

        // Simple page-ready marker (helps confirm latest page loaded)
        out.textContent = 'UI ready. Click Send to test…';
        setStatus('green', 'Ready');

        // Show active room indicator
        const roomInd = document.getElementById('roomInd');
        roomInd.textContent = (deviceRoomIn.value.trim() || '(none)');
        deviceRoomIn.addEventListener('blur', () => {
          roomInd.textContent = (deviceRoomIn.value.trim() || '(none)');
        });

        // Load existing profile name if any (best-effort) and define a saver
        function saveProfileIfChanged() {
          const name = userNameIn.value.trim();
          fetch(`${location.origin}/memory/profile`, {
            method: 'POST',
            headers: {'Content-Type':'application/json'},
            body: JSON.stringify({
              session_id: sessionId,
              user_name: name || null,
              user_name_pronounce: (userNamePronIn.value.trim() || null)
            })
          }).catch(()=>{});
        }

        fetch(`${location.origin}/memory?session_id=${encodeURIComponent(sessionId)}`)
          .then(r => r.ok ? r.json() : null)
          .then(data => {
            if (data && data.profile && data.profile.user_name) {
              userNameIn.value = data.profile.user_name;
            }
            if (data && data.profile && data.profile.user_name_pronounce) {
              userNamePronIn.value = data.profile.user_name_pronounce;
            }
          })
          .catch(() => {});
        userNameIn.addEventListener('blur', saveProfileIfChanged);
        userNamePronIn.addEventListener('blur', saveProfileIfChanged);
        userNameIn.addEventListener('keydown', (e) => {
          if (e.key === 'Enter') { e.preventDefault(); saveProfileIfChanged(); }
        });

        window.addEventListener('error', (e) => {
          try { out.textContent = '[JS Error] ' + e.message; setStatus('red', 'Error'); } catch {}
        });
        window.addEventListener('unhandledrejection', (e) => {
          try { out.textContent = '[Promise Rejection] ' + (e.reason && e.reason.message ? e.reason.message : e.reason); setStatus('red', 'Error'); } catch {}
        });

        clearBtn.addEventListener('click', () => { out.textContent = ''; });

        sendBtn.addEventListener('click', async () => {
          const text = input.value.trim();
          if (!text) { out.textContent = 'Type something first.'; return; }
          out.textContent = '';
          setStatus('yellow', 'Sending…');
          const prov = (providerSel?.value || 'auto');
          statusText.textContent = (prov === 'auto' ? 'Sending… (Auto)' : `Sending… (${prov})`);

          try {
            const resp = await fetch(`${location.origin}/chat`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                text,
                provider: (providerSel?.value || 'auto'),
                session_id: sessionId,
                remember: !!rememberCk.checked,
                device_id: deviceId,
                device_room: deviceRoomIn.value.trim() || null
              })
            });

            if (!resp.ok) {
              setStatus('red', 'Chat error');
              out.textContent = 'Request failed: ' + resp.status + ' ' + resp.statusText;
              return;
            }

            // Stream when available, otherwise fallback to full-text read (Safari, older browsers)
            if (resp.body && resp.body.getReader) {
              const reader = resp.body.getReader();
              const decoder = new TextDecoder();
              while (true) {
                const { value, done } = await reader.read();
                if (done) break;
                out.textContent += decoder.decode(value, { stream: true });
                console.debug('[stream]', decoder.decode(value, { stream: true }).slice(0, 24));
                out.scrollTop = out.scrollHeight;
              }
            } else {
              const full = await resp.text();
              out.textContent += full;
              out.scrollTop = out.scrollHeight;
            }
            setStatus('yellow', 'Speaking…');
            // Auto-speak after the text finishes streaming
            try {
              const spokenText = out.textContent.trim();
              if (spokenText) {
                const tts = await fetch(`${location.origin}/speak`, {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ text: spokenText, session_id: sessionId })
                });
                if (tts.ok) {
                  const blob = await tts.blob(); // audio/mpeg
                  const url = URL.createObjectURL(blob);
                  player.src = url;
                  await player.play().catch(() => {}); // ignore autoplay issues
                  // --- auto-listen after reply
                  if (autoListenCk.checked) {
                    player.onended = () => { startRec(); };
                  } else {
                    player.onended = null;
                  }
                  if (wakeModeCk.checked) {
                    const prev = player.onended;
                    player.onended = () => { if (typeof prev === 'function') prev(); wakeArmed = true; wakeCapturing = false; safeStartRec(); };
                  }
                  setStatus('green', 'Ready');
                  statusText.textContent = 'Ready';
                } else {
                  setStatus('red', 'TTS error');
                  let extra = '';
                  try { extra = ' — ' + (await tts.text()); } catch (_) {}
                  out.textContent += '\\n[TTS] ' + tts.status + ' ' + tts.statusText + extra;
                }
              }
            } catch (e) {
              out.textContent += '\\n[TTS] Error: ' + e;
              setStatus('red', 'TTS error');
            }
          } catch (err) {
            out.textContent = 'Error: ' + err;
            setStatus('red', 'Network error');
          }
        });

        // Speak the current response using ElevenLabs via /speak
        speakBtn.addEventListener('click', async () => {
          const text = out.textContent.trim() || document.getElementById('in').value.trim();
          if (!text) { out.textContent = 'Nothing to speak yet.'; return; }
          try {
            setStatus('yellow', 'Speaking…');
            const resp = await fetch(`${location.origin}/speak`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ text, session_id: sessionId })
            });
            if (!resp.ok) {
              setStatus('red', 'TTS error');
              let extra = '';
              try { extra = ' — ' + (await resp.text()); } catch (_) {}
              out.textContent = 'TTS failed: ' + resp.status + ' ' + resp.statusText + extra;
              return;
            }
            const blob = await resp.blob(); // audio/mpeg
            const url = URL.createObjectURL(blob);
            player.src = url;
            await player.play();
            // --- auto-listen after reply
            if (autoListenCk.checked) {
              player.onended = () => { startRec(); };
            } else {
              player.onended = null;
            }
            if (wakeModeCk.checked) {
              const prev = player.onended;
              player.onended = () => { if (typeof prev === 'function') prev(); wakeArmed = true; wakeCapturing = false; safeStartRec(); };
            }
            setStatus('green', 'Ready');
          } catch (e) {
            out.textContent = 'Audio error: ' + e;
            setStatus('red', 'TTS error');
          }
        });


        // --- Push‑to‑talk UX: press & hold on mobile, click toggles on desktop
        micBtn.addEventListener('mousedown', startRec);
        micBtn.addEventListener('touchstart', (e) => { e.preventDefault(); startRec(); }, {passive:false});
        const endPress = () => stopRec();
        micBtn.addEventListener('mouseup', endPress);
        micBtn.addEventListener('mouseleave', endPress);
        micBtn.addEventListener('touchend', (e) => { e.preventDefault(); endPress(); }, {passive:false});
        micBtn.addEventListener('click', () => {
          if (!isRecording) {
            const wasWake = wakeArmed;
            wakeArmed = false;
            startRec();
            const rearm = () => { micBtn.removeEventListener('blur', rearm); if (wakeModeCk.checked) { wakeArmed = wasWake || true; safeStartRec(); } };
            micBtn.addEventListener('blur', rearm);
          } else {
            stopRec();
          }
        });

        // Allow Cmd+Enter / Ctrl+Enter to send
        input.addEventListener('keydown', (e) => {
          if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
            sendBtn.click();
          }
        });

        // Initial backend readiness check
        document.addEventListener('DOMContentLoaded', () => {
          try { setStatus('yellow', 'Checking…'); } catch (_) {}
          fetch(`${location.origin}/health`, { cache: 'no-store' })
            .then(r => r.ok ? setStatus('green', 'Ready') : setStatus('red', 'Error'))
            .catch(() => setStatus('red', 'Error'));
        });

        // Wake mode toggles
        wakeModeCk.addEventListener('change', () => {
          if (!SR) return;
          if (wakeModeCk.checked) {
            wakeArmed = true;
            wakeCapturing = false;
            try { rec.continuous = true; } catch(_) {}
            safeStartRec();
            setStatus('yellow', 'Wake listening…');
          } else {
            wakeArmed = false;
            wakeCapturing = false;
            clearWakeTimer();
            try { rec.stop(); } catch(_) {}
            setStatus('green', 'Ready');
          }
        });

        // Initialize speech recognition (if available)
        setupRecognition();
      </script>
    </body>
    </html>
    """, headers={"Cache-Control": "no-store"})

def choose_provider_auto(text: str) -> str:
    """
    Very simple heuristic:
    - image/vision-ish requests -> gemini
    - 'tweet'/'x.com' -> grok
    - otherwise -> openai
    """
    t = (text or "").lower()
    if any(w in t for w in ["image", "photo", "picture", "vision"]):
        return "gemini" if GEMINI_API_KEY else "openai"
    if any(w in t for w in [" tweet", "twitter", "x.com", "elon"]):
        return "grok" if XAI_API_KEY else "openai"
    return "openai"

async def gemini_stream(messages) -> AsyncIterator[str]:
    """
    Streams from Google's Gemini if GEMINI_API_KEY is present.
    Falls back to yielding an informative message if unset.
    """
    if not GEMINI_API_KEY:
        yield "[Gemini unavailable: missing GEMINI_API_KEY]"
        return
    # Convert OpenAI-style messages to Gemini format (simple)
    def to_gemini_parts(msgs):
        parts = []
        for m in msgs:
            role = m.get("role")
            content = m.get("content", "")
            if role == "system":
                # prepend system to first user message for simplicity
                parts.append({"role": "user", "parts":[{"text": f"[system]\n{content}"}]})
            elif role in ("user","assistant"):
                parts.append({"role": "user" if role=="user" else "model", "parts":[{"text": content}]})
        return parts

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-pro-latest:streamGenerateContent?key={GEMINI_API_KEY}"
    headers = {"Content-Type":"application/json"}
    payload = {"contents": to_gemini_parts(messages)}
    timeout = httpx.Timeout(30.0, read=60.0)
    client = _client
    async with client.stream("POST", url, headers=headers, json=payload) as r:
        async for line in r.aiter_lines():
            if not line:
                continue
            # Streamed responses may arrive as JSON lines; try to parse tokens safely
            try:
                data = json.loads(line)
            except Exception:
                continue
            # Gemini stream payloads have candidates[0].content.parts[].text
            cands = data.get("candidates") or []
            if not cands:
                continue
            parts = cands[0].get("content", {}).get("parts", [])
            for p in parts:
                txt = p.get("text")
                if txt:
                    yield txt

async def grok_stream(messages) -> AsyncIterator[str]:
    """
    Streams from xAI Grok if XAI_API_KEY is present.
    """
    if not XAI_API_KEY:
        yield "[Grok unavailable: missing XAI_API_KEY]"
        return
    url = "https://api.x.ai/v1/chat/completions"
    headers = {"Authorization": f"Bearer {XAI_API_KEY}"}
    payload = {"model": "grok-2-latest", "messages": messages, "stream": True}
    timeout = httpx.Timeout(30.0, read=60.0)
    client = _client
    async with client.stream("POST", url, headers=headers, json=payload) as r:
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

async def llm_stream_router(messages, provider: str) -> AsyncIterator[str]:
    """
    Streams from the chosen provider.
    provider in {'auto','openai','gemini','grok'}
    """
    p = (provider or "auto").lower()
    if p == "auto":
        # choose based on last user text
        last_user = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                last_user = m.get("content","")
                break
        p = choose_provider_auto(last_user)

    if p == "gemini":
        async for t in gemini_stream(messages):
            yield t
        return
    if p == "grok":
        async for t in grok_stream(messages):
            yield t
        return
    # default to openai
    async for t in openai_stream(messages):
        yield t

async def openai_stream(messages) -> AsyncIterator[str]:
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}"}
    payload = {
        "model": "gpt-4.1-mini",     # pick your default
        "messages": messages,
        "stream": True
    }
    timeout = httpx.Timeout(30.0, read=60.0)
    client = _client  # use shared pool
    async with client.stream("POST", url, headers=headers, json=payload) as r:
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

@app.post("/speak")
async def speak(req: Request):
    """
    POST /speak
    Body: {"text": "..."}
    Returns: audio/mpeg (MP3) generated by ElevenLabs for the given text.
    """
    if not ELEVEN_API_KEY:
        # Fail fast if no key provided
        return StreamingResponse(iter([b"Missing ELEVENLABS_API_KEY on server"]), media_type="text/plain", status_code=400)

    data = await req.json()
    text = (data.get("text") or "").strip()
    if not text:
        return StreamingResponse(iter([b"Missing 'text'"]), media_type="text/plain", status_code=400)

    # Apply per-session name pronunciation if available
    session_id = (data.get("session_id") or "").strip()
    name = None
    say_as = None
    if session_id:
        ensure_session(session_id, DEFAULT_USER_NAME, DEFAULT_USER_PRONOUNCE)
        prof = get_user_by_session(session_id)
        if prof:
            name = prof.get("name")
            say_as = prof.get("pronounce")
    if name and say_as:
        # Build a set of common variants to catch case/accents
        variants = {name, name.lower(), name.upper(), name.title()}
        if name.lower() in ("jesus", "jesús"):
            variants.update({"Jesus", "JESUS", "Jesús", "jesus", "jes\u00fas"})
        pattern = r"\b(" + "|".join(re.escape(v) for v in variants) + r")\b"
        text = re.sub(pattern, say_as, text)

    tts_url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVEN_VOICE_ID}"
    headers = {
        "xi-api-key": ELEVEN_API_KEY,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    payload = {
        "text": text,
        "model_id": "eleven_multilingual_v2",
        "voice_settings": {"stability": 0.4, "similarity_boost": 0.85}
    }

    client = _client
    resp = await client.post(tts_url, headers=headers, json=payload)

    if resp.status_code != 200:
        # Bubble up the error body for debugging
        return StreamingResponse(iter([resp.text.encode()]), media_type="text/plain", status_code=resp.status_code)

    # Stream the MP3 back to the browser
    return StreamingResponse(iter([resp.content]), media_type="audio/mpeg")



@app.post("/chat")
async def chat(req: Request):
    body = await req.json()
    user_text = body.get("text", "")
    provider = (body.get("provider") or "auto").lower()
    session_id = (body.get("session_id") or "").strip() or str(uuid.uuid4())
    remember = bool(body.get("remember", False))
    device_id = (body.get("device_id") or "").strip() or None
    device_room = (body.get("device_room") or "").strip() or None

    # Ensure session exists and fetch profile
    ensure_session(session_id, DEFAULT_USER_NAME, DEFAULT_USER_PRONOUNCE)
    user = get_user_by_session(session_id) or {"name": DEFAULT_USER_NAME, "pronounce": DEFAULT_USER_PRONOUNCE}
    user_name = user["name"] or "there"

    # If we got a device_id/room from the client, remember it
    if device_id:
        # upsert device
        db_exec(
            "INSERT INTO devices(id, name, room, default_user_id) VALUES(?,?,?,COALESCE((SELECT user_id FROM sessions WHERE id=?), NULL)) "
            "ON CONFLICT(id) DO UPDATE SET room=excluded.room",
            (device_id, device_id, device_room, session_id)
        )

    # Fetch short history
    history = get_history(session_id, max_pairs=8)

    system_prompt = (
        "You are JARVIS — Just A Rather Very Intelligent System.\n"
        "Style: concise, friendly, helpful; lightly witty when appropriate.\n"
        "You can call external tools via the server; if you need to act, explain clearly.\n"
        f"User is {user_name}.\n"
    )

    # Build messages with short history
    messages = [{"role": "system", "content": system_prompt}] + history + [
        {"role": "user", "content": user_text}
    ]

    async def gen():
        # Home Assistant fast-path: try to handle as HA command if possible
        handled_text = await maybe_ha_command(user_text, device_room=device_room)
        if handled_text is not None:
            yield handled_text
            if remember:
                append_turns(session_id, user_text, handled_text)
            return
        # stream and also buffer for memory + TTS later
        buf = []
        async for token in llm_stream_router(messages, provider):
            buf.append(token)
            yield token
        # After streaming completes, update memory if requested
        if remember:
            append_turns(session_id, user_text, "".join(buf))

    return StreamingResponse(gen(), media_type="text/plain")
