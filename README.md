# history-condom

Offline semantic-ish search vault over OpenCode agent history (tool calls from
`~/.local/share/opencode/opencode.db`, plus Telegram history JSONL for Gideon, Felicity and Frank).
Pure Python stdlib + SQLite FTS5. No API keys, no embeddings, no cloud.
Exposed as an MCP server under tool-call-compactor (group `history_condom`).

## What it does

- **Ingest** (incremental, idempotent, append-only): every tool call and every Telegram message
  becomes one document (≤500 chars, redacted). Sources are never modified or deleted.
- **Redaction**: each excerpt passes through Shengcun's secret scanner
  (`shengcun secrets --stdin --redact`) per chunk plus high-confidence patterns for OpenCode keys,
  GitHub tokens, Telegram bot tokens, PEM blocks, bearer strings.
- **Search**: FTS5 BM25 x recency (30-day half-life) x source weight (note/comment 1.5,
  telegram 1.2, tool_call 1.0), errors x1.3, max 2 hits per session, dedupe by content.
  Snippets cut to 500 chars; `offset`/`next_offset` paginate (continue reading more).
- **Comments**: agents may append comments on top of existing entries (never edit raw history).
  Comments are searchable (source_type `note`) and shown when reading the entry.
- **No wake auto-injection** (opt-in later if wanted).

## MCP tools

| tool | purpose |
| --- | --- |
| `history_search` | query, agent, since, until, source_type, tool_name, status, limit, offset, include_comments |
| `history_recall` | task-description keyword recall (top hits) |
| `history_read` | read one document (with its comments) or one comment |
| `history_comment` | append a comment to a document id |
| `history_stats` | counts by source/agent/status, date range, ingest cursors, DB size |

Ranking in one line: relevant + recent + notes/comments/telegram slightly boosted; errors float up.

## CLI

    bin/history-condom init
    bin/history-condom ingest            # telegram + opencode.db, incremental
    bin/history-condom search "rust borrow" --agent gideon --limit 5
    bin/history-condom search "shengcun sarif" --offset 5
    bin/history-condom recall "how did we fix the borrow check"
    bin/history-condom read 123
    bin/history-condom comment 123 "fixed by adding a lifetime"
    bin/history-condom stats
    bin/history-condom serve             # MCP stdio server

DB: `~/.local/share/history-condom/vault.db` (override with `HCONDOM_DB`).

## Ingest cadence

systemd user timer `history-condom-ingest.timer` runs the ingest every 15 minutes
(`systemd/history-condom-ingest.service`).

## Register under tcc

`~/.config/tool-call-compactor/tcc.config.json`:

- mcp server `history-condom`: `/usr/bin/python3 .../history_condom/server.py`
- group `history_condom` bound to that server (all 5 tools)

## Tests

    python3 -m unittest discover -s tests -v
