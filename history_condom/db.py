"""SQLite/FTS5 schema and row helpers for history-condom."""
from __future__ import annotations

import os
import sqlite3
import time

DEFAULT_DB = os.path.expanduser(
    os.environ.get("HCONDOM_DB") or "~/.local/share/history-condom/vault.db"
)
EXCERPT_LIMIT = 500

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_type TEXT NOT NULL,
  agent TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL DEFAULT '',
  ts REAL NOT NULL,
  tool_name TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '',
  direction TEXT NOT NULL DEFAULT '',
  speaker TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL,
  is_truncated INTEGER NOT NULL DEFAULT 0,
  raw_path TEXT NOT NULL DEFAULT '',
  raw_ref TEXT NOT NULL DEFAULT '',
  external_id TEXT NOT NULL UNIQUE,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_ts ON documents(ts);
CREATE INDEX IF NOT EXISTS idx_documents_agent ON documents(agent);
CREATE INDEX IF NOT EXISTS idx_documents_source ON documents(source_type);
CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id INTEGER NOT NULL REFERENCES documents(id),
  agent TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL,
  is_truncated INTEGER NOT NULL DEFAULT 0,
  ts REAL NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comments_doc ON comments(doc_id);
CREATE TABLE IF NOT EXISTS ingest_state (
  source TEXT PRIMARY KEY,
  cursor TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
  content, tool_name, agent, source_type, status, session_id,
  content='documents', content_rowid='id', tokenize='porter unicode61'
);
CREATE VIRTUAL TABLE IF NOT EXISTS comments_fts USING fts5(
  text, agent, content='comments', content_rowid='id', tokenize='porter unicode61'
);
"""


def truncate_text(text: str, limit: int = EXCERPT_LIMIT) -> tuple[str, bool]:
    """Cut to limit chars (word boundary) and report whether it was cut."""
    if len(text) <= limit:
        return text, False
    cut = text[: limit - 1]
    space = cut.rfind(" ", int(limit * 0.6))
    if space > 0:
        cut = cut[:space]
    return cut.rstrip() + "\u2026", True


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or os.environ.get("HCONDOM_DB") or DEFAULT_DB
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db(path: str | None = None) -> sqlite3.Connection:
    conn = connect(path)
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def add_document(
    conn: sqlite3.Connection,
    *,
    source_type: str,
    content: str,
    external_id: str,
    ts: float,
    agent: str = "",
    session_id: str = "",
    tool_name: str = "",
    status: str = "",
    direction: str = "",
    speaker: str = "",
    raw_path: str = "",
    raw_ref: str = "",
    is_truncated: bool = False,
    created_at: float | None = None,
) -> int | None:
    """Insert a document once (dedupe on external_id); returns row id or None."""
    created_at = time.time() if created_at is None else created_at
    cur = conn.execute(
        """INSERT OR IGNORE INTO documents
           (source_type, agent, session_id, ts, tool_name, status, direction, speaker,
            content, is_truncated, raw_path, raw_ref, external_id, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            source_type, agent, session_id, ts, tool_name, status, direction, speaker,
            content, 1 if is_truncated else 0, raw_path, raw_ref, external_id, created_at,
        ),
    )
    if cur.rowcount == 0:
        return None
    rowid = cur.lastrowid
    conn.execute(
        """INSERT INTO documents_fts
           (rowid, content, tool_name, agent, source_type, status, session_id)
           VALUES (?,?,?,?,?,?,?)""",
        (rowid, content, tool_name, agent, source_type, status, session_id),
    )
    return rowid


def add_comment(
    conn: sqlite3.Connection,
    doc_id: int,
    agent: str,
    text: str,
    ts: float | None = None,
    is_truncated: bool = False,
) -> int:
    ts = time.time() if ts is None else ts
    cur = conn.execute(
        "INSERT INTO comments (doc_id, agent, text, is_truncated, ts, created_at) VALUES (?,?,?,?,?,?)",
        (doc_id, agent, text, 1 if is_truncated else 0, ts, time.time()),
    )
    rowid = cur.lastrowid
    conn.execute(
        "INSERT INTO comments_fts (rowid, text, agent) VALUES (?,?,?)",
        (rowid, text, agent),
    )
    return rowid


def get_cursor(conn: sqlite3.Connection, source: str) -> str | None:
    row = conn.execute("SELECT cursor FROM ingest_state WHERE source = ?", (source,)).fetchone()
    return row["cursor"] if row else None


def set_cursor(conn: sqlite3.Connection, source: str, cursor: str) -> None:
    conn.execute(
        """INSERT INTO ingest_state (source, cursor, updated_at) VALUES (?,?,?)
           ON CONFLICT(source) DO UPDATE SET cursor=excluded.cursor, updated_at=excluded.updated_at""",
        (source, cursor, time.time()),
    )
