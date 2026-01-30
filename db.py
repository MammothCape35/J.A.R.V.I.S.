import datetime
import sqlite3
import uuid
from typing import Any, Iterable, Optional

from settings import DB_PATH


def db_connect():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-20000;")
    except Exception:
        pass
    return conn


DB = db_connect()


def db_exec(sql: str, params: Iterable[Any] = ()):
    cur = DB.cursor()
    cur.execute(sql, tuple(params))
    DB.commit()
    return cur


def db_query_one(sql: str, params: Iterable[Any] = ()):
    cur = DB.cursor()
    cur.execute(sql, tuple(params))
    return cur.fetchone()


def db_query_all(sql: str, params: Iterable[Any] = ()):
    cur = DB.cursor()
    cur.execute(sql, tuple(params))
    return cur.fetchall()


db_exec(
    """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    name TEXT,
    pronounce TEXT,
    created_at TEXT
)"""
)
db_exec(
    """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT,
    created_at TEXT,
    last_seen_at TEXT
)"""
)
db_exec(
    """
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    role TEXT,
    content TEXT,
    created_at TEXT
)"""
)
db_exec(
    """
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    name TEXT,
    room TEXT,
    default_user_id TEXT
)"""
)
db_exec(
    """
CREATE TABLE IF NOT EXISTS ha_entities (
    entity_id TEXT PRIMARY KEY,
    friendly_name TEXT,
    domain TEXT,
    area TEXT
)"""
)
db_exec("CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, id)")
db_exec("CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)")


def now_iso():
    return datetime.datetime.utcnow().isoformat()


def ensure_user(name: Optional[str], pronounce: Optional[str]) -> str:
    uid = None
    if name:
        row = db_query_one("SELECT id FROM users WHERE name = ? LIMIT 1", (name,))
        if row:
            uid = row["id"]
    if not uid:
        uid = str(uuid.uuid4())
        db_exec(
            "INSERT INTO users (id, name, pronounce, created_at) VALUES (?,?,?,?)",
            (uid, name, pronounce, now_iso()),
        )
    else:
        if pronounce is not None:
            db_exec("UPDATE users SET pronounce = ? WHERE id = ?", (pronounce, uid))
    return uid


def ensure_session(session_id: str, default_name: Optional[str], default_pronounce: Optional[str]) -> str:
    row = db_query_one("SELECT id FROM sessions WHERE id = ? LIMIT 1", (session_id,))
    if row:
        db_exec("UPDATE sessions SET last_seen_at = ? WHERE id = ?", (now_iso(), session_id))
        return session_id
    user_id = None
    if default_name or default_pronounce:
        user_id = ensure_user(default_name, default_pronounce)
    db_exec(
        "INSERT INTO sessions (id, user_id, created_at, last_seen_at) VALUES (?,?,?,?)",
        (session_id, user_id, now_iso(), now_iso()),
    )
    return session_id


def get_user_by_session(session_id: str):
    row = db_query_one(
        "SELECT u.id as uid, u.name, u.pronounce FROM sessions s LEFT JOIN users u ON s.user_id = u.id WHERE s.id = ? LIMIT 1",
        (session_id,),
    )
    if not row:
        return None
    return {"id": row["uid"], "name": row["name"], "pronounce": row["pronounce"]}


def set_session_user(session_id: str, name: Optional[str], pronounce: Optional[str]):
    uid = ensure_user(name, pronounce)
    db_exec("UPDATE sessions SET user_id = ? WHERE id = ?", (uid, session_id))
    return uid


def get_history(session_id: str, max_pairs: int = 8):
    rows = db_query_all("SELECT role, content FROM turns WHERE session_id = ? ORDER BY id ASC", (session_id,))
    msgs = [{"role": r["role"], "content": r["content"]} for r in rows]
    if len(msgs) > max_pairs * 2:
        msgs = msgs[-(max_pairs * 2) :]
    return msgs


def append_turns(session_id: str, user_text: str, assistant_text: str):
    ts = now_iso()
    db_exec(
        "INSERT INTO turns (session_id, role, content, created_at) VALUES (?,?,?,?)",
        (session_id, "user", user_text, ts),
    )
    db_exec(
        "INSERT INTO turns (session_id, role, content, created_at) VALUES (?,?,?,?)",
        (session_id, "assistant", assistant_text, ts),
    )


def clear_history(session_id: str):
    db_exec("DELETE FROM turns WHERE session_id = ?", (session_id,))
