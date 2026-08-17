import hashlib
import hmac
import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

DB_PATH = os.path.join(os.path.dirname(__file__), "../data/memory.db")


def get_connection():
    global DB_PATH
    try:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        test_file = os.path.join(os.path.dirname(DB_PATH), ".write_test")
        with open(test_file, "w") as f:
            f.write("test")
        os.remove(test_file)
    except PermissionError:
        DB_PATH = "/tmp/memory.db"
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _resolve_history_models(model: str) -> tuple[str, ...]:
    """Return model query targets, aliasing gemini-flash-lite-latest and gemini-3.5-flash-lite."""
    if model in ("gemini-3.5-flash-lite", "gemini-flash-lite-latest"):
        return ("gemini-3.5-flash-lite", "gemini-flash-lite-latest")
    return (model,)


def _hash_token(token: str) -> str:
    """Return SHA-256 hex digest for a session ownership token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def init_db():
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            model TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            owner_token_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    try:
        conn.execute("ALTER TABLE chat_history ADD COLUMN rating INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    # Migrate legacy gemini-flash-lite-latest records to gemini-3.5-flash-lite
    conn.execute(
        "UPDATE chat_history SET model='gemini-3.5-flash-lite' WHERE model='gemini-flash-lite-latest'"
    )
    conn.commit()
    conn.close()


def get_session_owner_hash(session_id: str) -> Optional[str]:
    """Return stored owner token hash for session_id, or None if unclaimed."""
    conn = get_connection()
    row = conn.execute(
        "SELECT owner_token_hash FROM sessions WHERE session_id=?",
        (session_id,),
    ).fetchone()
    conn.close()
    return str(row["owner_token_hash"]) if row else None


def session_has_history(session_id: str) -> bool:
    """Return True if any chat messages exist for session_id."""
    conn = get_connection()
    row = conn.execute(
        "SELECT 1 FROM chat_history WHERE session_id=? LIMIT 1",
        (session_id,),
    ).fetchone()
    conn.close()
    return row is not None


def claim_session(session_id: str, session_token: str) -> bool:
    """Claim ownership of an unclaimed session_id; return True if caller is owner."""
    token_hash = _hash_token(session_token)
    conn = get_connection()
    conn.execute(
        "INSERT OR IGNORE INTO sessions (session_id, owner_token_hash, created_at) VALUES (?, ?, ?)",
        (session_id, token_hash, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT owner_token_hash FROM sessions WHERE session_id=?",
        (session_id,),
    ).fetchone()
    conn.close()
    return row is not None and hmac.compare_digest(str(row["owner_token_hash"]), token_hash)


def verify_session_token(session_id: str, session_token: str) -> bool:
    """Verify whether session_token matches the recorded owner of session_id."""
    owner_hash = get_session_owner_hash(session_id)
    if owner_hash is None:
        return False
    return hmac.compare_digest(owner_hash, _hash_token(session_token))


def get_message_session_id(message_id: int) -> Optional[str]:
    """Return the session_id owning a given chat_history message ID, if found."""
    conn = get_connection()
    row = conn.execute(
        "SELECT session_id FROM chat_history WHERE id=?",
        (message_id,),
    ).fetchone()
    conn.close()
    return str(row["session_id"]) if row else None


def save_message(session_id: str, model: str, role: str, content: str) -> int:
    conn = get_connection()
    canonical_model = "gemini-3.5-flash-lite" if model in ("gemini-3.5-flash-lite", "gemini-flash-lite-latest") else model
    cursor = conn.execute(
        "INSERT INTO chat_history (session_id, model, role, content, timestamp, rating) VALUES (?, ?, ?, ?, ?, 0)",
        (session_id, canonical_model, role, content, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    inserted_id = cursor.lastrowid
    conn.close()
    return inserted_id


def count_history(session_id: str, model: str) -> int:
    conn = get_connection()
    targets = _resolve_history_models(model)
    placeholders = ",".join("?" for _ in targets)
    row = conn.execute(
        f"SELECT COUNT(*) as total FROM chat_history WHERE session_id=? AND model IN ({placeholders})",
        (session_id, *targets),
    ).fetchone()
    conn.close()
    return int(row["total"]) if row else 0


def get_history(session_id: str, model: str, limit: int = 20, offset: int = 0) -> list[dict]:
    conn = get_connection()
    targets = _resolve_history_models(model)
    placeholders = ",".join("?" for _ in targets)
    rows = conn.execute(
        f"SELECT id, role, content, rating FROM chat_history WHERE session_id=? AND model IN ({placeholders}) ORDER BY id DESC LIMIT ? OFFSET ?",
        (session_id, *targets, limit, offset),
    ).fetchall()
    conn.close()
    return [
        {"id": r["id"], "role": r["role"], "content": r["content"], "rating": r["rating"] or 0}
        for r in reversed(rows)
    ]


def clear_history(session_id: str, model: str):
    conn = get_connection()
    targets = _resolve_history_models(model)
    placeholders = ",".join("?" for _ in targets)
    conn.execute(
        f"DELETE FROM chat_history WHERE session_id=? AND model IN ({placeholders})",
        (session_id, *targets),
    )
    conn.commit()
    conn.close()


def rate_message(message_id: int, rating: int):
    conn = get_connection()
    conn.execute(
        "UPDATE chat_history SET rating=? WHERE id=?",
        (rating, message_id),
    )
    conn.commit()
    conn.close()
