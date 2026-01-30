import logging
import time
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, StreamingResponse

from db import (
    append_turns,
    clear_history,
    db_exec,
    db_query_all,
    db_query_one,
    ensure_session,
    get_history,
    get_user_by_session,
    set_session_user,
)
from ha import (
    ha_get_info,
    ha_sync_entities,
    maybe_ha_command,
    set_http_client as set_ha_http_client,
)
from providers import (
    choose_provider,
    llm_stream_router,
    set_http_client as set_provider_http_client,
)
from settings import CAPABILITIES, DEFAULT_USER_NAME, DEFAULT_USER_PRONOUNCE, ELEVEN_API_KEY
from tts import request_tts_audio, set_http_client as set_tts_http_client

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("jarvis")


@asynccontextmanager
async def lifespan(app: FastAPI):
    client = httpx.AsyncClient(
        http2=True,
        timeout=httpx.Timeout(30.0, read=120.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        headers={"Connection": "keep-alive"},
    )
    set_provider_http_client(client)
    set_ha_http_client(client)
    set_tts_http_client(client)
    try:
        yield
    finally:
        try:
            await client.aclose()
        except Exception:
            pass


app = FastAPI(lifespan=lifespan)


def _request_id(req: Request) -> str:
    return req.headers.get("X-Request-ID") or str(uuid.uuid4())


@app.get("/health")
def health():
    return {"ok": True, "capabilities": CAPABILITIES}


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


@app.get("/sessions")
async def sessions_list():
    rows = db_query_all(
        "SELECT s.id, u.name, COUNT(t.id) as turns FROM sessions s LEFT JOIN users u ON s.user_id = u.id LEFT JOIN turns t ON t.session_id = s.id GROUP BY s.id, u.name ORDER BY s.id"
    )
    return [{"session_id": r["id"], "user_name": r["name"], "turns": r["turns"]} for r in rows]


@app.post("/ha/sync")
async def ha_sync_endpoint():
    await ha_sync_entities()
    count = db_query_one("SELECT COUNT(*) as c FROM ha_entities")["c"]
    return {"ok": True, "entities": count}


@app.get("/ha/ping")
async def ha_ping():
    try:
        info = await ha_get_info()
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

@app.post("/chat")
async def chat(req: Request):
    request_id = _request_id(req)
    request_start = time.perf_counter()
    body = await req.json()
    user_text = body.get("text", "")
    provider_raw = (body.get("provider") or "auto").lower()
    forced_provider = provider_raw if provider_raw in {"openai", "gemini", "grok"} else None
    session_id = (body.get("session_id") or "").strip() or str(uuid.uuid4())
    remember = bool(body.get("remember", False))
    device_id = (body.get("device_id") or "").strip() or None
    device_room = (body.get("device_room") or "").strip() or None

    ensure_session(session_id, DEFAULT_USER_NAME, DEFAULT_USER_PRONOUNCE)
    user = get_user_by_session(session_id) or {"name": DEFAULT_USER_NAME, "pronounce": DEFAULT_USER_PRONOUNCE}
    user_name = user["name"] or "there"

    if device_id:
        db_exec(
            "INSERT INTO devices(id, name, room, default_user_id) VALUES(?,?,?,COALESCE((SELECT user_id FROM sessions WHERE id=?), NULL)) "
            "ON CONFLICT(id) DO UPDATE SET room=excluded.room",
            (device_id, device_id, device_room, session_id),
        )

    history = get_history(session_id, max_pairs=8)
    system_prompt = (
        "You are JARVIS — Just A Rather Very Intelligent System.\n"
        "Style: concise, friendly, helpful; lightly witty when appropriate.\n"
        "You can call external tools via the server; if you need to act, explain clearly.\n"
        f"User is {user_name}.\n"
    )
    messages = [{"role": "system", "content": system_prompt}] + history + [{"role": "user", "content": user_text}]

    ha_short_circuit = False
    provider_chosen = None
    provider_latency_ms = None
    error_info = None

    async def gen():
        nonlocal provider_chosen, provider_latency_ms, ha_short_circuit, error_info
        buf = []
        try:
            handled_text = await maybe_ha_command(user_text, device_room=device_room)
            if handled_text is not None:
                ha_short_circuit = True
                yield handled_text
                if remember:
                    append_turns(session_id, user_text, handled_text)
                return
            provider_chosen = choose_provider(user_text, force=forced_provider)
            provider_start = time.perf_counter()
            async for token in llm_stream_router(messages, provider_chosen):
                buf.append(token)
                yield token
            provider_latency_ms = (time.perf_counter() - provider_start) * 1000
            if remember:
                append_turns(session_id, user_text, "".join(buf))
        except Exception as exc:
            error_info = {"type": exc.__class__.__name__, "message": str(exc)}
            logger.exception(
                "chat_stream_error | %s",
                {
                    "request_id": request_id,
                    "session_id": session_id,
                    "provider_chosen": provider_chosen,
                },
            )
            raise
        finally:
            total_latency = (time.perf_counter() - request_start) * 1000
            log_payload = {
                "event": "chat_request_complete",
                "request_id": request_id,
                "session_id": session_id,
                "provider_chosen": provider_chosen,
                "ha_short_circuit": ha_short_circuit,
                "latency_ms_total": round(total_latency, 2),
                "latency_ms_provider_call": round(provider_latency_ms, 2) if provider_latency_ms is not None else None,
                "remember": remember,
                "error_type": error_info["type"] if error_info else None,
                "error_message": error_info["message"] if error_info else None,
            }
            logger.info(log_payload)

    return StreamingResponse(gen(), media_type="text/plain")


@app.post("/speak")
async def speak(req: Request):
    request_id = _request_id(req)
    request_start = time.perf_counter()
    response = None
    error_info = None
    session_id = None

    try:
        if not ELEVEN_API_KEY:
            response = StreamingResponse(
                iter([b"Missing ELEVENLABS_API_KEY on server"]),
                media_type="text/plain",
                status_code=400,
            )
            return response

        data = await req.json()
        text = (data.get("text") or "").strip()
        if not text:
            response = StreamingResponse(iter([b"Missing 'text'"]), media_type="text/plain", status_code=400)
            return response

        session_id = (data.get("session_id") or "").strip()
        try:
            tts_resp = await request_tts_audio(text, session_id)
        except Exception as exc:
            error_info = {"type": exc.__class__.__name__, "message": str(exc)}
            logger.exception(
                "speak_error | %s",
                {"request_id": request_id, "session_id": session_id or None},
            )
            raise

        if tts_resp.status_code != 200:
            error_info = {"type": "ElevenLabsError", "message": tts_resp.text}
            response = StreamingResponse(
                iter([tts_resp.text.encode()]),
                media_type="text/plain",
                status_code=tts_resp.status_code,
            )
            return response

        response = StreamingResponse(iter([tts_resp.content]), media_type="audio/mpeg")
        return response
    finally:
        total_latency = (time.perf_counter() - request_start) * 1000
        log_payload = {
            "event": "speak_request_complete",
            "request_id": request_id,
            "session_id": session_id or None,
            "latency_ms_total": round(total_latency, 2),
            "error_type": error_info["type"] if error_info else None,
            "error_message": error_info["message"] if error_info else None,
            "status_code": getattr(response, "status_code", None),
        }
        logger.info(log_payload)
