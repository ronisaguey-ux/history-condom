"""Incremental ingestion: Telegram history JSONL and OpenCode session database."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

from . import db as dbm
from .redact import redact_batch

TELEGRAM_DIR = "/home/roni/Roni_workspace/infra/telegram/state/history"
OPENCODE_DB = os.path.expanduser("~/.local/share/opencode/opencode.db")
BATCH_SIZE = 400

_STATUS_MAP = {"completed": "success", "error": "error", "failed": "error", "timeout": "timeout"}


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def agent_from_telegram(filename: str) -> str:
    n = filename.lower()
    if n.startswith("bugbounty") or n.startswith("felicity"):
        return "felicity"
    if n.startswith("frank"):
        return "frank"
    if n.startswith("gideon"):
        return "gideon"
    if n.startswith("gary"):
        return "gary"
    if n.startswith("george"):
        return "george"
    if n.startswith("jimmy"):
        return "jimmy"
    if n.startswith("mick"):
        return "mick"
    if n.startswith("mrkrabs") or n.startswith("mr_krabs"):
        return "mrkrabs"
    if n.startswith("roz"):
        return "roz"
    if n.startswith("shrek"):
        return "shrek"
    return (n.split(".")[0].split("_")[0] or "unknown")


def agent_from_session(directory: str, title: str = "") -> str:
    text = ((directory or "") + " " + (title or "")).lower()
    for needle, agent in (
        ("bugbounty", "felicity"), ("felicity", "felicity"), ("frank", "frank"),
        ("gary_green", "gary"), ("gary-", "gary"), ("george_social", "george"),
        ("jimmy_reddit", "jimmy"), ("mick_rory", "mick"), ("mr_krabs", "mrkrabs"),
        ("roz_flipper", "roz"), ("shrek_content", "shrek"),
    ):
        if needle in text:
            return agent
    return "gideon"


def _short_json(value, limit: int = 200) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:
            text = str(value)
    return text[:limit]


def _flush_entries(conn: sqlite3.Connection, entries: list[dict], stats: dict) -> None:
    """Redact a batch of prepared entries, truncate, insert, commit."""
    if not entries:
        return
    redacted = redact_batch([e["text"] for e in entries])
    for entry, clean in zip(entries, redacted):
        content, cut = dbm.truncate_text(clean)
        row_id = dbm.add_document(
            conn,
            source_type=entry["source_type"],
            content=content,
            is_truncated=cut,
            external_id=entry["external_id"],
            ts=entry["ts"],
            agent=entry.get("agent", ""),
            session_id=entry.get("session_id", ""),
            tool_name=entry.get("tool_name", ""),
            status=entry.get("status", ""),
            direction=entry.get("direction", ""),
            speaker=entry.get("speaker", ""),
            raw_path=entry.get("raw_path", ""),
            raw_ref=entry.get("raw_ref", ""),
        )
        if row_id is None:
            stats["skipped"] += 1
        else:
            stats["inserted"] += 1
    conn.commit()


def ingest_telegram(conn: sqlite3.Connection, directory: str = TELEGRAM_DIR) -> dict:
    stats = {"files": 0, "read": 0, "inserted": 0, "skipped": 0}
    root = Path(directory)
    if not root.is_dir():
        return stats
    for path in sorted(root.glob("*.jsonl")):
        stats["files"] += 1
        source = "telegram:" + path.name
        cursor_raw = dbm.get_cursor(conn, source)
        offset, line_no = 0, 1
        if cursor_raw:
            try:
                cur = json.loads(cursor_raw)
                offset = int(cur.get("offset", 0))
                line_no = int(cur.get("line", 1))
            except Exception:
                offset, line_no = 0, 1
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size < offset:
            offset, line_no = 0, 1
        if size == offset:
            continue
        agent = agent_from_telegram(path.name)
        batch: list[dict] = []
        new_offset, new_line = offset, line_no
        with path.open("rb") as fh:
            fh.seek(offset)
            while True:
                raw_line = fh.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n"):
                    # A trailing line without newline may be a partial write; accept it
                    # only if it parses as JSON, otherwise retry next run.
                    try:
                        json.loads(raw_line.decode("utf-8", "replace"))
                    except Exception:
                        break
                pos = fh.tell()
                text_line = raw_line.decode("utf-8", "replace").strip()
                if text_line:
                    try:
                        rec = json.loads(text_line)
                    except Exception:
                        rec = None
                    if isinstance(rec, dict):
                        stats["read"] += 1
                        text = rec.get("text")
                        if text is None:
                            text = ""
                        if not isinstance(text, str):
                            text = str(text)
                        if text.strip():
                            ts = _num(rec.get("ts"))
                            key = rec.get("key")
                            if key:
                                external_id = "tg:" + str(key)
                            else:
                                digest = hashlib.sha1(
                                    (path.name + ":" + str(line_no) + ":" + str(ts) + ":" + text[:80]).encode("utf-8", "replace")
                                ).hexdigest()[:20]
                                external_id = "tg:" + digest
                            batch.append({
                                "source_type": "telegram",
                                "external_id": external_id,
                                "ts": ts,
                                "agent": agent,
                                "direction": str(rec.get("dir") or ""),
                                "speaker": str(rec.get("from") or ""),
                                "text": text,
                                "raw_path": str(path),
                                "raw_ref": str(line_no),
                            })
                            if len(batch) >= BATCH_SIZE:
                                _flush_entries(conn, batch, stats)
                                batch = []
                new_offset, new_line = pos, line_no + 1
                line_no += 1
        _flush_entries(conn, batch, stats)
        dbm.set_cursor(conn, source, json.dumps({"offset": new_offset, "line": new_line}))
        conn.commit()
    return stats


def ingest_opencode(conn: sqlite3.Connection, db_path: str = OPENCODE_DB) -> dict:
    stats = {"parts": 0, "final_parts": 0, "inserted": 0, "skipped": 0}
    if not os.path.exists(db_path):
        return stats
    source = "opencode:" + db_path
    watermark = 0
    cursor_raw = dbm.get_cursor(conn, source)
    if cursor_raw:
        try:
            watermark = int(json.loads(cursor_raw).get("max_time_updated", 0))
        except Exception:
            watermark = 0
    try:
        src = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True, timeout=10)
        src.row_factory = sqlite3.Row
    except sqlite3.Error:
        return stats
    sessions: dict[str, tuple[str, str]] = {}
    try:
        for row in src.execute("SELECT id, title, directory FROM session"):
            sessions[row["id"]] = (row["directory"] or "", row["title"] or "")
    except sqlite3.Error:
        pass
    batch: list[dict] = []
    max_seen = watermark
    try:
        cur = src.execute(
            "SELECT id, session_id, time_created, time_updated, data FROM part"
            " WHERE time_updated > ? ORDER BY time_updated",
            (watermark,),
        )
        for row in cur:
            stats["parts"] += 1
            max_seen = max(max_seen, int(row["time_updated"] or 0))
            try:
                payload = json.loads(row["data"])
            except Exception:
                continue
            if not isinstance(payload, dict) or payload.get("type") != "tool":
                continue
            state = payload.get("state") or {}
            status_raw = str(state.get("status") or "").lower()
            status = _STATUS_MAP.get(status_raw)
            if status is None:
                continue
            tool = str(payload.get("tool") or "")
            inp = _short_json(state.get("input"), 220)
            out_val = state.get("output")
            if out_val is None:
                out_val = state.get("error")
            out_txt = _short_json(out_val, 220)
            text = (tool + " " + inp + " -> " + out_txt).strip()
            if not text:
                continue
            stats["final_parts"] += 1
            session_id = row["session_id"] or ""
            directory, title = sessions.get(session_id, ("", ""))
            ts = _num(row["time_created"]) / 1000.0 or _num(row["time_updated"]) / 1000.0
            batch.append({
                "source_type": "tool_call",
                "external_id": "oc:" + str(row["id"]),
                "ts": ts,
                "agent": agent_from_session(directory, title),
                "session_id": session_id,
                "tool_name": tool,
                "status": status,
                "text": text,
                "raw_path": db_path,
                "raw_ref": str(row["id"]),
            })
            if len(batch) >= BATCH_SIZE:
                _flush_entries(conn, batch, stats)
                batch = []
    except sqlite3.Error:
        pass
    finally:
        try:
            src.close()
        except Exception:
            pass
    _flush_entries(conn, batch, stats)
    dbm.set_cursor(conn, source, json.dumps({"max_time_updated": max_seen}))
    conn.commit()
    return stats


def ingest_all(
    conn: sqlite3.Connection,
    *,
    telegram_dir: str | None = TELEGRAM_DIR,
    opencode_db: str | None = OPENCODE_DB,
) -> dict:
    result = {}
    if telegram_dir:
        result["telegram"] = ingest_telegram(conn, telegram_dir)
    if opencode_db:
        result["opencode"] = ingest_opencode(conn, opencode_db)
    return result
