"""history-condom MCP server (stdio, newline-delimited JSON-RPC 2.0)."""
from __future__ import annotations

import json
import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from history_condom import __version__, db as dbm, search as srch
from history_condom.redact import redact

SERVER_NAME = "history-condom"

TOOLS = [
    {
        "name": "history_search",
        "description": (
            "Search the agent history vault (tool calls, Telegram messages, comments) offline. "
            "Multi-word query matches any word; quote for exact phrase; prefix -word to exclude. "
            "Results are ranked by BM25 relevance x recency (30-day half-life) x source weight "
            "(notes/comments 1.5, telegram 1.2, tool_calls 1.0), errors x1.3, max 2 hits per session. "
            "Snippets are cut to 500 chars; use offset/next_offset to continue reading more hits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search text."},
                "agent": {"type": "string", "description": "Optional filter: gideon, felicity, frank, ..."},
                "since": {"type": "string", "description": "Optional inclusive start: YYYY-MM-DD or epoch."},
                "until": {"type": "string", "description": "Optional inclusive end: YYYY-MM-DD or epoch."},
                "source_type": {"type": "string", "enum": ["tool_call", "telegram", "note"],
                                "description": "Optional source filter; note = comments."},
                "tool_name": {"type": "string", "description": "Optional exact tool name filter."},
                "status": {"type": "string", "enum": ["success", "error", "timeout"],
                           "description": "Optional tool-call status filter."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                "offset": {"type": "integer", "minimum": 0, "default": 0,
                           "description": "Pass next_offset from a previous reply to read further."},
                "include_comments": {"type": "boolean", "default": True},
            },
            "required": ["query"],
        },
    },
    {
        "name": "history_recall",
        "description": (
            "High-level recall for a task description: extracts keywords and returns the most "
            "relevant past tool calls, Telegram messages and comments so you can see what was "
            "done last time. Use before starting work you think has been done before."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Task or question to recall history for."},
                "agent": {"type": "string", "description": "Optional agent filter."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 6},
            },
            "required": ["task"],
        },
    },
    {
        "name": "history_read",
        "description": (
            "Read one stored entry in full (stored content up to 500 chars plus source pointer) "
            "and all comments attached to it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "minimum": 1},
                "kind": {"type": "string", "enum": ["document", "comment"], "default": "document"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "history_comment",
        "description": (
            "Append an agent comment on top of an existing history entry (read-only history: "
            "comments never edit or replace the raw record). Comments are searchable with "
            "source_type note and carry the highest ranking weight."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "integer", "minimum": 1, "description": "Document id from history_search."},
                "text": {"type": "string", "description": "Comment text to append."},
                "agent": {"type": "string", "description": "Author name; defaults to AGENT_NAME env."},
            },
            "required": ["doc_id", "text"],
        },
    },
    {
        "name": "history_stats",
        "description": "Vault stats: document/comment counts by source, agent and status, date range, ingest cursors and DB size.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _agent() -> str:
    return os.environ.get("AGENT_NAME") or "unknown"


def _int_arg(args: dict, key: str, default=None, minimum: int = 0, maximum=None):
    value = args.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(key + " must be an integer")
    try:
        num = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(key + " must be an integer") from exc
    if num < minimum:
        raise ValueError(key + " must be >= " + str(minimum))
    if maximum is not None and num > maximum:
        raise ValueError(key + " must be <= " + str(maximum))
    return num


def call_tool(conn, name: str, args: dict) -> dict:
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    if name == "history_search":
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query is required")
        return srch.search(
            conn, query,
            agent=args.get("agent") or None,
            since=args.get("since"),
            until=args.get("until"),
            source_type=args.get("source_type") or None,
            tool_name=args.get("tool_name") or None,
            status=args.get("status") or None,
            limit=_int_arg(args, "limit", 5, 1, 20),
            offset=_int_arg(args, "offset", 0, 0),
            include_comments=bool(args.get("include_comments", True)),
        )
    if name == "history_recall":
        task = args.get("task")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("task is required")
        return srch.recall(conn, task, agent=args.get("agent") or None,
                           limit=_int_arg(args, "limit", 6, 1, 20))
    if name == "history_read":
        entry_id = _int_arg(args, "id", None, 1)
        if entry_id is None:
            raise ValueError("id is required")
        return srch.read_entry(conn, entry_id, args.get("kind") or "document")
    if name == "history_comment":
        doc_id = _int_arg(args, "doc_id", None, 1)
        if doc_id is None:
            raise ValueError("doc_id is required")
        text = args.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text is required")
        doc = conn.execute("SELECT id FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if doc is None:
            raise LookupError("document " + str(doc_id) + " not found")
        agent = str(args.get("agent") or _agent())
        clean = redact(text)
        content, cut = dbm.truncate_text(clean)
        comment_id = dbm.add_comment(conn, doc_id, agent, content, is_truncated=cut)
        conn.commit()
        return {"id": comment_id, "doc_id": doc_id, "agent": agent, "text": content,
                "truncated": cut, "note": "comment appended; raw history unchanged"}
    if name == "history_stats":
        return srch.stats(conn)
    raise ValueError("unknown tool: " + str(name))


def handle_message(msg: dict, db_path=None):
    """Handle one JSON-RPC message; returns a response dict or None for notifications."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method = msg.get("method")
    msg_id = msg.get("id")
    if method is None or msg_id is None:
        return None
    if method == "initialize":
        params = msg.get("params") or {}
        version = params.get("protocolVersion") or "2025-06-18"
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        conn = None
        try:
            conn = dbm.init_db(db_path)
            output = call_tool(conn, str(name), args)
            text = json.dumps(output, ensure_ascii=False)
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "content": [{"type": "text", "text": text}], "isError": False}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "content": [{"type": "text", "text": "history-condom error: " + str(exc)}],
                "isError": True}}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": "method not found: " + str(method)}}


def serve(db_path=None) -> None:
    conn = dbm.init_db(db_path)
    conn.close()
    stdin = sys.stdin.buffer
    while True:
        first = stdin.readline()
        if not first:
            break
        if first.lower().startswith(b"content-length:"):
            length = 0
            try:
                length = int(first.split(b":", 1)[1].strip())
            except ValueError:
                pass
            while True:
                header = stdin.readline()
                if not header or header in (b"\r\n", b"\n"):
                    break
            body = stdin.read(length)
            try:
                msg = json.loads(body.decode("utf-8", "replace"))
            except Exception:
                continue
            resp = handle_message(msg, db_path)
            if resp is not None:
                data = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                sys.stdout.buffer.write(b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
                sys.stdout.buffer.flush()
            continue
        line = first.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8", "replace"))
        except Exception:
            continue
        responses = []
        if isinstance(msg, list):
            for item in msg:
                resp = handle_message(item, db_path)
                if resp is not None:
                    responses.append(resp)
        else:
            resp = handle_message(msg, db_path)
            if resp is not None:
                responses.append(resp)
        for resp in responses:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    db_override = sys.argv[1] if len(sys.argv) > 1 else None
    serve(db_override)
