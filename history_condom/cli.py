"""CLI for history-condom: init, ingest, search, read, comment, stats, serve."""
from __future__ import annotations

import argparse
import json
import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from history_condom import db as dbm, ingest as ing, search as srch, server
from history_condom.server import call_tool


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="history-condom", description="Offline searchable vault over agent history.")
    parser.add_argument("--db", default=None, help="Override DB path (default ~/.local/share/history-condom/vault.db).")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Create the SQLite schema.")
    p_ing = sub.add_parser("ingest", help="Incrementally ingest Telegram history and OpenCode tool calls.")
    p_ing.add_argument("--telegram-dir", default=ing.TELEGRAM_DIR)
    p_ing.add_argument("--opencode-db", default=ing.OPENCODE_DB)
    p_ing.add_argument("--skip-telegram", action="store_true")
    p_ing.add_argument("--skip-opencode", action="store_true")

    p_search = sub.add_parser("search", help="Search the vault.")
    p_search.add_argument("query")
    p_search.add_argument("--agent")
    p_search.add_argument("--since")
    p_search.add_argument("--until")
    p_search.add_argument("--source-type", dest="source_type")
    p_search.add_argument("--tool-name", dest="tool_name")
    p_search.add_argument("--status")
    p_search.add_argument("--limit", type=int, default=5)
    p_search.add_argument("--offset", type=int, default=0)
    p_search.add_argument("--no-comments", action="store_true")

    p_recall = sub.add_parser("recall", help="Keyword recall for a task description.")
    p_recall.add_argument("task")
    p_recall.add_argument("--agent")
    p_recall.add_argument("--limit", type=int, default=6)

    p_read = sub.add_parser("read", help="Read one stored entry.")
    p_read.add_argument("id", type=int)
    p_read.add_argument("--kind", default="document", choices=["document", "comment"])

    p_comment = sub.add_parser("comment", help="Append a comment to a history entry.")
    p_comment.add_argument("doc_id", type=int)
    p_comment.add_argument("text")
    p_comment.add_argument("--agent", default=os.environ.get("AGENT_NAME") or "cli")

    sub.add_parser("stats", help="Vault statistics.")
    sub.add_parser("serve", help="Run the MCP server on stdio.")

    args = parser.parse_args(argv)
    db_path = args.db or os.environ.get("HCONDOM_DB")
    if args.command == "serve":
        server.serve(db_path)
        return 0
    conn = dbm.init_db(db_path)
    try:
        if args.command == "init":
            print(json.dumps({"ok": True, "db": db_path or dbm.DEFAULT_DB}))
        elif args.command == "ingest":
            result = ing.ingest_all(
                conn,
                telegram_dir=None if args.skip_telegram else args.telegram_dir,
                opencode_db=None if args.skip_opencode else args.opencode_db,
            )
            print(json.dumps(result, indent=2))
        elif args.command == "search":
            result = srch.search(conn, args.query, agent=args.agent, since=args.since, until=args.until,
                                 source_type=args.source_type, tool_name=args.tool_name, status=args.status,
                                 limit=args.limit, offset=args.offset, include_comments=not args.no_comments)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "recall":
            print(json.dumps(srch.recall(conn, args.task, agent=args.agent, limit=args.limit), ensure_ascii=False, indent=2))
        elif args.command == "read":
            print(json.dumps(srch.read_entry(conn, args.id, args.kind), ensure_ascii=False, indent=2))
        elif args.command == "comment":
            print(json.dumps(call_tool(conn, "history_comment",
                                       {"doc_id": args.doc_id, "text": args.text, "agent": args.agent}),
                             ensure_ascii=False, indent=2))
        elif args.command == "stats":
            print(json.dumps(srch.stats(conn), ensure_ascii=False, indent=2))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
