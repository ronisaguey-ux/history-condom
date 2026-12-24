"""Query engine: FTS5 match, combined ranking, paging."""
from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

SOURCE_WEIGHTS = {"note": 1.5, "comment": 1.5, "telegram": 1.2, "tool_call": 1.0}
ERROR_STATUSES = {"error", "timeout", "failed"}
RECENCY_HALF_DAYS = 30.0
MAX_PER_SESSION = 2
STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "had", "was",
    "were", "what", "when", "where", "which", "how", "did", "does", "not", "but",
    "you", "your", "are", "can", "could", "would", "should", "about", "into", "last",
    "time", "then", "than", "them", "they", "there", "here", "all", "any", "some",
    "did", "doing", "done", "use", "used", "using", "get", "got", "one", "two", "new",
    "out", "our", "its", "it's", "is", "of", "to", "in", "on", "at", "by", "or", "an",
    "as", "be", "we", "he", "she", "his", "her", "my", "me", "i", "a",
}


def iso(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def parse_ts(value, end: bool = False) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    for fmt, frac in (("%Y-%m-%dT%H:%M:%S%z", False), ("%Y-%m-%dT%H:%M:%SZ", True),
                      ("%Y-%m-%dT%H:%M:%S", False), ("%Y-%m-%d %H:%M:%S", False),
                      ("%Y-%m-%d", True)):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if end and fmt == "%Y-%m-%d":
                dt = dt.replace(hour=23, minute=59, second=59, microsecond=0)
            return dt.timestamp()
        except ValueError:
            continue
    raise ValueError(f"bad date/time: {value!r}")


def parse_query(query: str) -> tuple[list[str], list[str], list[str]]:
    terms: list[str] = []
    phrases: list[str] = []
    neg: list[str] = []
    for m in re.finditer(r'"([^"]+)"|(\S+)', query or ""):
        if m.group(1):
            p = m.group(1).strip()
            if p:
                phrases.append(p)
        else:
            tok = m.group(2)
            if tok.startswith("-") and len(tok) > 1:
                neg.extend(re.findall(r"\w+", tok[1:], re.UNICODE))
            else:
                terms.extend(re.findall(r"\w+", tok, re.UNICODE))
    seen: set[str] = set()
    terms = [t for t in terms if not (t in seen or seen.add(t))][:16]
    return terms, phrases, neg[:8]


def _atom(column: str, text: str) -> str:
    return column + ':"' + text.replace('"', '""') + '"'


def build_match(query: str, column: str = "content") -> str:
    terms, phrases, neg = parse_query(query)
    pos = [_atom(column, t) for t in terms] + [_atom(column, p) for p in phrases]
    if not pos:
        raise ValueError("query has no searchable terms")
    out = "(" + " OR ".join(dict.fromkeys(pos)) + ")"
    for n in neg:
        out += " NOT " + _atom(column, n)
    return out


def _doc_item(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "kind": "document",
        "source_type": row["source_type"],
        "agent": row["agent"],
        "session_id": row["session_id"],
        "ts": iso(row["ts"]),
        "epoch": row["ts"],
        "tool_name": row["tool_name"],
        "status": row["status"],
        "direction": row["direction"],
        "speaker": row["speaker"],
        "snippet": row["content"],
        "truncated": bool(row["is_truncated"]),
        "raw_path": row["raw_path"],
        "raw_ref": row["raw_ref"],
    }


def _comment_item(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "kind": "comment",
        "doc_id": row["doc_id"],
        "source_type": "note",
        "agent": row["agent"],
        "session_id": "",
        "ts": iso(row["ts"]),
        "epoch": row["ts"],
        "tool_name": "",
        "status": "",
        "direction": "",
        "speaker": "",
        "snippet": row["text"],
        "truncated": bool(row["is_truncated"]),
        "raw_path": "",
        "raw_ref": "comment:" + str(row["id"]),
    }


def search(
    conn: sqlite3.Connection,
    query: str,
    *,
    agent: str | None = None,
    since=None,
    until=None,
    source_type: str | None = None,
    tool_name: str | None = None,
    status: str | None = None,
    limit: int = 5,
    offset: int = 0,
    include_comments: bool = True,
    now: float | None = None,
) -> dict:
    try:
        limit = max(1, min(int(limit), 20))
        offset = max(0, int(offset))
    except (TypeError, ValueError) as exc:
        raise ValueError("limit and offset must be integers") from exc
    if source_type is not None and source_type not in ("tool_call", "telegram", "note"):
        raise ValueError("source_type must be tool_call, telegram or note")
    since_ts = parse_ts(since, end=False)
    until_ts = parse_ts(until, end=True)
    now = time.time() if now is None else float(now)
    pool = min(2000, max(200, (offset + limit) * 6))
    result_meta = {"query": query, "agent": agent, "source_type": source_type,
                   "since": iso(since_ts) if since_ts else None,
                   "until": iso(until_ts) if until_ts else None,
                   "limit": limit, "offset": offset}
    doc_match = build_match(query, "content")
    comment_match = build_match(query, "text")

    ranked: list[tuple[float, dict]] = []

    want_docs = source_type in (None, "tool_call", "telegram")
    if want_docs:
        where = ["d.source_type IN ('tool_call','telegram')"] if source_type is None else ["d.source_type = ?"]
        params: list = [doc_match]
        if source_type is not None:
            params.append(source_type)
        if agent:
            where.append("d.agent = ?")
            params.append(agent)
        if since_ts is not None:
            where.append("d.ts >= ?")
            params.append(since_ts)
        if until_ts is not None:
            where.append("d.ts <= ?")
            params.append(until_ts)
        if tool_name:
            where.append("d.tool_name = ?")
            params.append(tool_name)
        if status:
            where.append("d.status = ?")
            params.append(status)
        sql = (
            "SELECT d.id, d.source_type, d.agent, d.session_id, d.ts, d.tool_name, d.status,"
            " d.direction, d.speaker, d.content, d.is_truncated, d.raw_path, d.raw_ref,"
            " bm25(documents_fts) AS rank FROM documents_fts"
            " JOIN documents d ON d.id = documents_fts.rowid"
            " WHERE documents_fts MATCH ? AND " + " AND ".join(where) +
            " ORDER BY rank LIMIT ?"
        )
        for row in conn.execute(sql, params + [pool]):
            bm = -float(row["rank"] or 0.0)
            if bm <= 0:
                bm = 0.0001
            age_days = max(0.0, (now - float(row["ts"] or 0.0)) / 86400.0)
            rec = math.exp(-age_days / RECENCY_HALF_DAYS)
            weight = SOURCE_WEIGHTS.get(row["source_type"], 1.0)
            boost = 1.3 if (row["status"] or "").lower() in ERROR_STATUSES else 1.0
            ranked.append((bm * rec * weight * boost, _doc_item(row)))

    want_comments = include_comments and source_type in (None, "note") and not tool_name and not status
    if want_comments:
        where = []
        params = [comment_match]
        if agent:
            where.append("c.agent = ?")
            params.append(agent)
        if since_ts is not None:
            where.append("c.ts >= ?")
            params.append(since_ts)
        if until_ts is not None:
            where.append("c.ts <= ?")
            params.append(until_ts)
        sql = (
            "SELECT c.id, c.doc_id, c.agent, c.text, c.is_truncated, c.ts,"
            " bm25(comments_fts) AS rank FROM comments_fts"
            " JOIN comments c ON c.id = comments_fts.rowid"
            " WHERE comments_fts MATCH ?" + (" AND " + " AND ".join(where) if where else "") +
            " ORDER BY rank LIMIT ?"
        )
        for row in conn.execute(sql, params + [pool]):
            bm = -float(row["rank"] or 0.0)
            if bm <= 0:
                bm = 0.0001
            age_days = max(0.0, (now - float(row["ts"] or 0.0)) / 86400.0)
            rec = math.exp(-age_days / RECENCY_HALF_DAYS)
            ranked.append((bm * rec * SOURCE_WEIGHTS["comment"], _comment_item(row)))

    ranked.sort(key=lambda pair: pair[0], reverse=True)
    seen: set[tuple[str, str]] = set()
    sess_counts: dict[str, int] = {}
    unique: list[dict] = []
    for score, item in ranked:
        digest = hashlib.sha1(item["snippet"].encode("utf-8", "ignore")).hexdigest()[:16]
        if item["kind"] == "comment":
            key = ("comment", item["agent"], digest)
        else:
            scope = item.get("session_id") or ("agent:" + (item.get("agent") or ""))
            key = ("document", item["source_type"], scope, digest)
        if key in seen:
            continue
        seen.add(key)
        sid = item.get("session_id") or ""
        if sid and item["kind"] == "document":
            if sess_counts.get(sid, 0) >= MAX_PER_SESSION:
                continue
            sess_counts[sid] = sess_counts.get(sid, 0) + 1
        item["score"] = round(score, 6)
        unique.append(item)

    page = unique[offset:offset + limit]
    has_more = len(unique) > offset + limit or (len(ranked) >= pool and offset + limit >= len(unique))
    return {
        **result_meta,
        "count": len(page),
        "results": page,
        "has_more": bool(has_more),
        "next_offset": (offset + len(page)) if has_more else None,
    }


def recall(conn: sqlite3.Connection, task: str, *, agent: str | None = None, limit: int = 6) -> dict:
    words = re.findall(r"[A-Za-z0-9_]+", task or "")
    terms: list[str] = []
    for w in words:
        lw = w.lower()
        if len(lw) < 3 or lw in STOPWORDS:
            continue
        if lw not in terms:
            terms.append(lw)
    if not terms:
        return {"task": task, "query": "", "count": 0, "results": [], "has_more": False, "next_offset": None}
    q = " OR ".join(terms[:8])
    res = search(conn, q, agent=agent, limit=limit)
    return {"task": task, "query": q, **{k: v for k, v in res.items() if k not in ("query",)}}


def read_entry(conn: sqlite3.Connection, entry_id: int, kind: str = "document") -> dict:
    kind = (kind or "document").lower()
    if kind == "comment":
        row = conn.execute(
            "SELECT id, doc_id, agent, text, is_truncated, ts FROM comments WHERE id = ?",
            (int(entry_id),),
        ).fetchone()
        if row is None:
            raise LookupError(f"comment {entry_id} not found")
        return {
            "kind": "comment",
            "id": row["id"],
            "doc_id": row["doc_id"],
            "agent": row["agent"],
            "ts": iso(row["ts"]),
            "text": row["text"],
            "truncated": bool(row["is_truncated"]),
        }
    if kind != "document":
        raise ValueError("kind must be document or comment")
    row = conn.execute(
        """SELECT id, source_type, agent, session_id, ts, tool_name, status, direction,
                  speaker, content, is_truncated, raw_path, raw_ref
           FROM documents WHERE id = ?""",
        (int(entry_id),),
    ).fetchone()
    if row is None:
        raise LookupError(f"document {entry_id} not found")
    comments = [
        {"id": c["id"], "agent": c["agent"], "ts": iso(c["ts"]), "text": c["text"],
         "truncated": bool(c["is_truncated"])}
        for c in conn.execute(
            "SELECT id, agent, text, is_truncated, ts FROM comments WHERE doc_id = ? ORDER BY ts, id",
            (int(entry_id),),
        )
    ]
    return {
        "kind": "document",
        "id": row["id"],
        "source_type": row["source_type"],
        "agent": row["agent"],
        "session_id": row["session_id"],
        "ts": iso(row["ts"]),
        "tool_name": row["tool_name"],
        "status": row["status"],
        "direction": row["direction"],
        "speaker": row["speaker"],
        "content": row["content"],
        "truncated": bool(row["is_truncated"]),
        "raw_path": row["raw_path"],
        "raw_ref": row["raw_ref"],
        "comments": comments,
    }


def stats(conn: sqlite3.Connection) -> dict:
    one = lambda sql, args=(): conn.execute(sql, args).fetchone()[0]  # noqa: E731
    by_source = {
        r["source_type"]: r["n"]
        for r in conn.execute("SELECT source_type, COUNT(*) AS n FROM documents GROUP BY source_type")
    }
    by_agent = {
        r["agent"]: r["n"]
        for r in conn.execute("SELECT agent, COUNT(*) AS n FROM documents GROUP BY agent ORDER BY n DESC")
    }
    by_status = {
        r["status"]: r["n"]
        for r in conn.execute("SELECT status, COUNT(*) AS n FROM documents WHERE status != '' GROUP BY status")
    }
    lo_hi = conn.execute("SELECT MIN(ts), MAX(ts) FROM documents").fetchone()
    db_path = ""
    try:
        for r in conn.execute("PRAGMA database_list"):
            if r["name"] == "main":
                db_path = r["file"] or ""
    except sqlite3.Error:
        pass
    size = os.path.getsize(db_path) if db_path and os.path.exists(db_path) else 0
    states = [
        {"source": r["source"], "cursor": r["cursor"], "updated_at": iso(r["updated_at"])}
        for r in conn.execute("SELECT source, cursor, updated_at FROM ingest_state ORDER BY source")
    ]
    return {
        "db_path": db_path,
        "db_bytes": size,
        "documents": one("SELECT COUNT(*) FROM documents"),
        "comments": one("SELECT COUNT(*) FROM comments"),
        "by_source_type": by_source,
        "by_agent": by_agent,
        "by_status": by_status,
        "oldest": iso(lo_hi[0]) if lo_hi and lo_hi[0] else None,
        "newest": iso(lo_hi[1]) if lo_hi and lo_hi[1] else None,
        "ingest_state": states,
    }
