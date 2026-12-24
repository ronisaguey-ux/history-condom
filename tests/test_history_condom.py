"""Unit tests for history-condom."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from history_condom import db as dbm, ingest as ing, search as srch, server
from history_condom.redact import redact, redact_batch

_FAKE_OPENAI = "sk-" + "abcdef1234567890" * 2 + "abcdef12"
_FAKE_OC = "oc_sk_" + "f48bcf45" + "deadbeef1234"
_FAKE_GH = "ghp_" + "a" * 36


class VaultTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "vault.db")
        self.conn = dbm.init_db(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def add_doc(self, text, *, source_type="tool_call", ts=None, agent="gideon",
                session_id="", tool_name="bash", status="success", external_id=None,
                direction="", speaker=""):
        content, cut = dbm.truncate_text(text)
        row = dbm.add_document(
            self.conn, source_type=source_type, content=content, is_truncated=cut,
            external_id=external_id or (source_type + ":" + str(time.time_ns()) + ":" + str(hash(text))),
            ts=ts if ts is not None else time.time(), agent=agent, session_id=session_id,
            tool_name=tool_name, status=status, direction=direction, speaker=speaker,
            raw_path="/tmp/raw.jsonl", raw_ref="1",
        )
        self.conn.commit()
        return row


class RedactionTests(unittest.TestCase):
    def test_redacts_secrets_and_keeps_text(self):
        out = redact("key=" + _FAKE_OPENAI + " and " + _FAKE_OC + " then hello")
        self.assertIn("[REDACTED]", out)
        self.assertNotIn(_FAKE_OPENAI, out)
        self.assertNotIn(_FAKE_OC, out)
        self.assertIn("hello", out)

    def test_batch_redaction_preserves_order_and_empty(self):
        texts = ["first " + _FAKE_OPENAI, "", "third " + _FAKE_GH]
        out = redact_batch(texts)
        self.assertEqual(len(out), 3)
        self.assertEqual(out[1], "")
        self.assertIn("first", out[0])
        self.assertIn("third", out[2])
        self.assertNotIn(_FAKE_GH, out[2])


class SearchTests(VaultTestBase):
    def test_search_multiword_or_and_phrase_and_negative(self):
        self.add_doc("rust borrow checker fix", ts=time.time())
        self.add_doc("sarif upload tool", ts=time.time())
        res = srch.search(self.conn, "rust sarif")
        self.assertEqual(res["count"], 2)
        res_phrase = srch.search(self.conn, '"borrow checker"')
        self.assertEqual(res_phrase["count"], 1)
        res_neg = srch.search(self.conn, "rust -sarif")
        self.assertEqual(res_neg["count"], 1)
        self.assertEqual(srch.search(self.conn, "nonexistentwordxyz")["count"], 0)
        with self.assertRaises(ValueError):
            srch.search(self.conn, "  ")

    def test_recency_and_status_and_weights(self):
        now = time.time()
        old = now - 120 * 86400
        self.add_doc("alpha zebra oldcopy", ts=old, session_id="ses_old", external_id="old")
        self.add_doc("alpha zebra newcopy", ts=now, session_id="ses_new", external_id="new")
        res = srch.search(self.conn, "zebra", now=now)
        self.assertEqual(res["results"][0]["truncated"], False)
        # newer wins over an old identical document
        snippets = [r["snippet"] for r in res["results"]]
        self.assertEqual(len(snippets), 2)
        res_err = srch.search(self.conn, "alpha", now=now)
        err = self.add_doc("alpha error token", ts=now, status="error", external_id="err1")
        self.add_doc("alpha success token", ts=now, status="success", external_id="ok1")
        res2 = srch.search(self.conn, "alpha", now=now)
        order_ids = [r["id"] for r in res2["results"]]
        self.assertLess(order_ids.index(err), order_ids.index(err + 1))

    def test_max_two_per_session(self):
        now = time.time()
        for i in range(4):
            self.add_doc("sessioncap needle entry" + str(i), ts=now - i, session_id="ses_same", external_id="sess" + str(i))
        res = srch.search(self.conn, "needle", now=now)
        self.assertEqual(res["count"], 2)
        res_other = srch.search(self.conn, "needle", now=now, source_type="telegram")
        self.assertEqual(res_other["count"], 0)

    def test_pagination(self):
        now = time.time()
        for i in range(5):
            self.add_doc("pagingtoken entry " + str(i), ts=now - i * 3600, session_id="ses_" + str(i), external_id="pg" + str(i))
        page1 = srch.search(self.conn, "pagingtoken", limit=2, now=now)
        self.assertEqual(page1["count"], 2)
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["next_offset"], 2)
        page2 = srch.search(self.conn, "pagingtoken", limit=2, offset=2, now=now)
        page3 = srch.search(self.conn, "pagingtoken", limit=2, offset=4, now=now)
        self.assertEqual(page3["count"], 1)
        self.assertFalse(page3["has_more"])
        ids = [r["id"] for r in page1["results"] + page2["results"] + page3["results"]]
        self.assertEqual(len(set(ids)), 5)

    def test_filters(self):
        t0 = 1766000000.0
        self.add_doc("filterterm gideon tool", ts=t0, agent="gideon", tool_name="bash", status="success", external_id="f1")
        self.add_doc("filterterm felicity tool", ts=t0 + 86400, agent="felicity", tool_name="edit", status="error", external_id="f2")
        self.add_doc("filterterm telegram message", ts=t0, source_type="telegram", agent="frank", external_id="f3")
        self.assertEqual(srch.search(self.conn, "filterterm", agent="felicity")["count"], 1)
        self.assertEqual(srch.search(self.conn, "filterterm", source_type="telegram")["count"], 1)
        self.assertEqual(srch.search(self.conn, "filterterm", tool_name="edit")["count"], 1)
        self.assertEqual(srch.search(self.conn, "filterterm", status="error")["count"], 1)
        self.assertEqual(srch.search(self.conn, "filterterm", since="2025-12-18", until="2025-12-18")["count"], 1)

    def test_truncation(self):
        long_text = ("word " * 200) + _FAKE_OPENAI
        row = self.add_doc(long_text)
        doc = srch.read_entry(self.conn, row)
        self.assertTrue(doc["truncated"])
        self.assertLessEqual(len(doc["content"]), 500)
        self.assertNotIn(_FAKE_OPENAI, doc["content"])


class CommentAndReadTests(VaultTestBase):
    def test_comment_appends_without_editing_history(self):
        row = self.add_doc("original history text", ts=time.time())
        before = srch.read_entry(self.conn, row)["content"]
        res = server.call_tool(self.conn, "history_comment", {"doc_id": row, "text": "fixed by waiting", "agent": "felicity"})
        self.assertEqual(res["doc_id"], row)
        after = srch.read_entry(self.conn, row)
        self.assertEqual(after["content"], before)
        self.assertEqual(len(after["comments"]), 1)
        self.assertEqual(after["comments"][0]["agent"], "felicity")
        found = srch.search(self.conn, "waiting")
        self.assertEqual(found["count"], 1)
        self.assertEqual(found["results"][0]["kind"], "comment")
        self.assertEqual(found["results"][0]["source_type"], "note")
        c = srch.read_entry(self.conn, res["id"], "comment")
        self.assertEqual(c["text"], "fixed by waiting")

    def test_comment_rejects_missing_doc(self):
        with self.assertRaises(LookupError):
            server.call_tool(self.conn, "history_comment", {"doc_id": 999, "text": "x"})

    def test_recall_and_stats(self):
        now = time.time()
        self.add_doc("bot token rotation script", ts=now, agent="felicity", external_id="r1")
        self.add_doc("unrelated thing", ts=now, agent="frank", external_id="r2")
        rec = srch.recall(self.conn, "how did we do bot token rotation?")
        self.assertGreaterEqual(rec["count"], 1)
        st = srch.stats(self.conn)
        self.assertEqual(st["documents"], 2)
        self.assertEqual(st["by_agent"].get("felicity"), 1)
        self.assertEqual(st["comments"], 0)


class IngestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "v.db")
        self.conn = dbm.init_db(self.db_path)
        self.tdir = Path(self.tmp.name) / "history"
        self.tdir.mkdir()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_telegram_incremental_dedup_and_truncation(self):
        f = self.tdir / "gideon-tele-log.jsonl"
        lines = [
            json.dumps({"ts": 1766000000.0, "dir": "in", "key": "k1", "from": "Emperor Bob", "text": "hello " + _FAKE_OPENAI + " world"}),
            json.dumps({"ts": 1766000100.0, "dir": "out", "key": "k2", "text": "reply one"}),
        ]
        f.write_text("\n".join(lines) + "\n")
        s1 = ing.ingest_telegram(self.conn, str(self.tdir))
        self.assertEqual(s1["inserted"], 2)
        s2 = ing.ingest_telegram(self.conn, str(self.tdir))
        self.assertEqual(s2["inserted"], 0)
        self.assertEqual(s2["skipped"], 0)
        with f.open("a") as fh:
            fh.write(json.dumps({"ts": 1766000200.0, "dir": "in", "key": "k3", "from": "RS", "text": "third message"}) + "\n")
        s3 = ing.ingest_telegram(self.conn, str(self.tdir))
        self.assertEqual(s3["inserted"], 1)
        res = srch.search(self.conn, "hello")
        self.assertEqual(res["count"], 1)
        self.assertNotIn(_FAKE_OPENAI, res["results"][0]["snippet"])
        self.assertEqual(res["results"][0]["source_type"], "telegram")
        self.assertEqual(res["results"][0]["speaker"], "Emperor Bob")
        self.assertEqual(srch.search(self.conn, "third")["count"], 1)

    def test_opencode_incremental(self):
        oc_path = os.path.join(self.tmp.name, "opencode.db")
        oc = sqlite3.connect(oc_path)
        oc.executescript("""
            CREATE TABLE session (id TEXT PRIMARY KEY, title TEXT, directory TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
                               time_created INTEGER, time_updated INTEGER, data TEXT);
        """)
        oc.execute("INSERT INTO session VALUES ('ses_1', 'tick', '/home/roni/Roni_workspace/bugbounty_agent')")
        oc.execute("INSERT INTO part VALUES ('p1', 'm1', 'ses_1', 1766000000000, 1766000001000, ?)",
                   (json.dumps({"type": "tool", "tool": "bash", "state": {"status": "completed", "input": {"command": "rg foo"}, "output": "found bar"}}),))
        oc.execute("INSERT INTO part VALUES ('p2', 'm1', 'ses_1', 1766000000000, 1766000002000, ?)",
                   (json.dumps({"type": "tool", "tool": "edit", "state": {"status": "running", "input": {"path": "x"}}}),))
        oc.execute("INSERT INTO part VALUES ('p3', 'm1', 'ses_1', 1766000000000, 1766000003000, ?)",
                   (json.dumps({"type": "text", "text": "not a tool"}),))
        oc.commit()
        oc.close()
        s1 = ing.ingest_opencode(self.conn, oc_path)
        self.assertEqual(s1["inserted"], 1)
        res = srch.search(self.conn, "found")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["results"][0]["agent"], "felicity")
        self.assertEqual(res["results"][0]["tool_name"], "bash")
        self.assertEqual(res["results"][0]["status"], "success")
        oc = sqlite3.connect(oc_path)
        oc.execute("UPDATE part SET time_updated=1766000010000, data=? WHERE id='p2'",
                   (json.dumps({"type": "tool", "tool": "edit", "state": {"status": "error", "input": {"path": "x"}, "error": "edit failed boom"}}),))
        oc.commit()
        oc.close()
        s2 = ing.ingest_opencode(self.conn, oc_path)
        self.assertEqual(s2["inserted"], 1)
        self.assertEqual(srch.search(self.conn, "boom")["count"], 1)
        s3 = ing.ingest_opencode(self.conn, oc_path)
        self.assertEqual(s3["inserted"], 0)


class McpProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "mcp.db")
        conn = dbm.init_db(self.db_path)
        dbm.add_document(conn, source_type="telegram", content="mcp protocol probe", external_id="m1", ts=time.time(), agent="gideon")
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_initialize_list_call(self):
        init = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {"protocolVersion": "2025-06-18"}}, self.db_path)
        self.assertEqual(init["result"]["serverInfo"]["name"], "history-condom")
        tools = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, self.db_path)
        names = [t["name"] for t in tools["result"]["tools"]]
        self.assertEqual(names, ["history_search", "history_recall", "history_read", "history_comment", "history_stats"])
        call = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                      "params": {"name": "history_search", "arguments": {"query": "probe"}}}, self.db_path)
        payload = json.loads(call["result"]["content"][0]["text"])
        self.assertEqual(payload["count"], 1)
        err = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                     "params": {"name": "history_search", "arguments": {"query": ""}}}, self.db_path)
        self.assertTrue(err["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
