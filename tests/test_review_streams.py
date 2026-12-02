"""Tests for reading Claude reviewer sessions; logs are fabricated under a fake HOME."""

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from review_fixtures import (add_opencode_session, add_part, append_claude, assistant_record,
                             claude_review_log, opencode_db_fixture)
from gsd_cli import review_streams

START = datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
REVIEW = "-\n# Cross-AI Plan Review Request\n\nReview this."


def text_block(text):
    return {"type": "text", "text": text}


class ClaudeStreamTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "home"
        self.project = Path(temp.name) / "project"
        self.project.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def log(self, session_id="s1", **kwargs):
        args = {"cwd": self.project, "model": "claude-fable-5-2", "prompt": REVIEW, **kwargs}
        return claude_review_log(self.home, args.pop("cwd"), session_id, args.pop("start", START),
                                 args.pop("model"), args.pop("prompt"), **args)

    def record(self, block, number=9):
        base = {"cwd": str(self.project), "sessionId": "s1", "entrypoint": "sdk-cli"}
        return assistant_record(base, START + timedelta(minutes=number), "claude-fable-5-2", block, number)

    def test_prompt_digest_ignores_leading_dash_and_whitespace(self):
        self.assertEqual(
            review_streams.prompt_digest("-\n# Cross-AI Plan Review Request\n\nA  b"),
            review_streams.prompt_digest("# Cross-AI Plan Review Request\nA b"))

    def test_candidates_only_headless_review_sessions_in_root(self):
        self.log("review", blocks=[text_block("x")])
        self.log("interactive", entrypoint="cli")
        self.log("other-prompt", prompt="-\nHello")
        self.log("elsewhere", cwd=self.project.parent / "other")
        found = review_streams.claude_candidates(self.project, START - timedelta(hours=1))
        self.assertEqual([c.session_id for c in found], ["review"])
        self.assertEqual(found[0].cli, "claude")
        self.assertEqual(found[0].model, "claude-fable-5-2")
        self.assertEqual(found[0].start, START)
        self.assertEqual(found[0].updated, START + timedelta(seconds=1))

    def test_candidates_before_since_are_ignored(self):
        self.log()
        self.assertEqual(review_streams.claude_candidates(self.project, START + timedelta(seconds=1)), [])

    def test_candidates_after_until_are_ignored(self):
        self.log()
        self.assertEqual(len(review_streams.claude_candidates(self.project, START, START)), 1)
        self.assertEqual(review_streams.claude_candidates(self.project, START, START - timedelta(seconds=1)), [])

    def test_stream_yields_text_reasoning_and_tool_blocks(self):
        path = self.log(blocks=[
            {"type": "thinking", "thinking": "hmm"},
            text_block("Finding 1"),
            {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}},
        ])
        stream = review_streams.ClaudeStream(path)
        self.assertTrue(stream.poll())
        self.assertEqual([b.kind for b in stream.blocks], ["reasoning", "text", "tool"])
        self.assertIn("Read", stream.blocks[2].text)
        self.assertIn("a.py", stream.blocks[2].text)
        self.assertEqual(len({b.key for b in stream.blocks}), 3)

    def test_poll_reads_only_appended_records(self):
        path = self.log(blocks=[text_block("one")])
        stream = review_streams.ClaudeStream(path)
        stream.poll()
        append_claude(path, self.record(text_block("two")))
        self.assertTrue(stream.poll())
        self.assertEqual([b.text for b in stream.blocks], ["one", "two"])
        self.assertFalse(stream.poll())

    def test_malformed_message_and_model_do_not_raise(self):
        path = self.log("s1", blocks=[text_block("one")])
        base = {"cwd": str(self.project), "sessionId": "s1", "entrypoint": "sdk-cli"}
        odd_user = {**base, "type": "user", "timestamp": "2026-10-01T08:59:00Z", "message": "plain"}
        path.write_text(json.dumps(odd_user) + "\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
        append_claude(path, {**base, "type": "assistant", "timestamp": "2026-10-01T09:00:05Z",
                             "message": "plain"})
        append_claude(path, {**base, "type": "assistant", "timestamp": "2026-10-01T09:00:06Z",
                             "message": {"model": {"id": "x"}, "content": [text_block("two")]}})
        append_claude(path, {**base, "type": "assistant", "timestamp": "2026-10-01T09:00:07Z",
                             "message": {"model": ["y"], "content": []}})
        found = review_streams.claude_candidates(self.project, START - timedelta(hours=1))
        self.assertEqual([(c.session_id, c.model) for c in found], [("s1", "claude-fable-5-2")])
        stream = review_streams.ClaudeStream(path)
        self.assertTrue(stream.poll())
        self.assertEqual([b.text for b in stream.blocks], ["one", "two"])

    def test_rewritten_shorter_log_is_read_from_the_start(self):
        path = self.log(blocks=[text_block("one"), text_block("two")])
        stream = review_streams.ClaudeStream(path)
        stream.poll()
        self.log(blocks=[text_block("fresh")])
        self.assertTrue(stream.poll())
        self.assertEqual([b.text for b in stream.blocks], ["fresh"])

    def test_partial_line_waits_for_newline(self):
        path = self.log()
        stream = review_streams.ClaudeStream(path)
        stream.poll()
        line = json.dumps(self.record(text_block("late")))
        append_claude(path, line[:30], newline=False)
        self.assertFalse(stream.poll())
        self.assertEqual(stream.blocks, [])
        append_claude(path, line[30:])
        self.assertTrue(stream.poll())
        self.assertEqual([b.text for b in stream.blocks], ["late"])


class OpencodeStreamTests(unittest.TestCase):
    MODEL = {"id": "x-ai/grok-4.7", "providerID": "openrouter", "variant": "high"}
    T0 = int(START.timestamp() * 1000)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.project = self.temp / "project"
        self.project.mkdir()
        self.db = self.temp / "opencode.db"
        self.conn = opencode_db_fixture(self.db)
        self.addCleanup(self.conn.close)

    def session(self, sid="s1", **kwargs):
        args = {"directory": self.project, "model": self.MODEL, "created_ms": self.T0, "prompt": REVIEW, **kwargs}
        add_opencode_session(self.conn, sid, args.pop("directory"), args.pop("model"),
                             args.pop("created_ms"), args.pop("prompt"), **args)

    def part(self, part_id, data, offset=1000, message_id="m1", sid="s1"):
        add_part(self.conn, sid, message_id, part_id, data, self.T0 + offset)

    def test_candidates_match_directory_and_review_prompt(self):
        self.session("review")
        self.session("plain", prompt="Hello")
        self.session("elsewhere", directory=self.temp / "other")
        self.session("child", parent_id="review")
        found = review_streams.opencode_candidates(self.project, START - timedelta(hours=1), self.db)
        self.assertEqual([c.session_id for c in found], ["review"])
        self.assertEqual(found[0].cli, "opencode")
        self.assertEqual(found[0].model, "openrouter/x-ai/grok-4.7")
        self.assertEqual(found[0].start, START)
        self.assertEqual(found[0].digest, review_streams.prompt_digest(REVIEW))
        self.assertEqual(found[0].source, self.db)
        self.assertEqual(review_streams.opencode_candidates(self.project, START + timedelta(seconds=1), self.db), [])

    def test_candidates_after_until_are_ignored(self):
        self.session("s1")
        since = START - timedelta(hours=1)
        self.assertEqual(len(review_streams.opencode_candidates(self.project, since, self.db, START)), 1)
        self.assertEqual(
            review_streams.opencode_candidates(self.project, since, self.db, START - timedelta(seconds=1)), [])

    def test_candidates_skip_malformed_rows(self):
        self.session("bad-model", model="not json")
        self.session("good")
        self.conn.execute("INSERT INTO part VALUES ('junk', 'm', 'good', 1, 1, 'not json')")
        self.conn.commit()
        found = review_streams.opencode_candidates(self.project, START - timedelta(hours=1), self.db)
        self.assertEqual([c.session_id for c in found], ["bad-model", "good"])
        self.assertIsNone(found[0].model)

    def test_opencode_db_honours_xdg_data_home(self):
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": "/x"}):
            self.assertEqual(review_streams.opencode_db(), Path("/x/opencode/opencode.db"))

    def test_stream_skips_prompt_and_reads_assistant_parts(self):
        self.session()
        self.part("p1", {"type": "step-start"}, 1000)
        self.part("p2", {"type": "reasoning", "text": "hmm"}, 2000)
        self.part("p3", {"type": "text", "text": "Finding 1"}, 3000)
        self.part("p4", {"type": "tool", "tool": "read",
                         "state": {"status": "completed", "input": {"filePath": "a.py"}}}, 4000)
        stream = review_streams.OpencodeStream(self.db, "s1")
        self.addCleanup(stream.close)
        self.assertTrue(stream.poll())
        self.assertEqual([b.kind for b in stream.blocks], ["reasoning", "text", "tool"])
        self.assertEqual(stream.blocks[2].text, "read completed a.py")
        self.assertEqual(stream.updated, START + timedelta(seconds=4))
        self.assertFalse(stream.poll())

    def test_updated_text_part_replaces_in_place(self):
        self.session()
        self.part("p1", {"type": "text", "text": "par"}, 1000)
        stream = review_streams.OpencodeStream(self.db, "s1")
        self.addCleanup(stream.close)
        stream.poll()
        self.part("p1", {"type": "text", "text": "partial done"}, 2000)
        self.assertTrue(stream.poll())
        self.assertEqual([b.text for b in stream.blocks], ["partial done"])
        self.part("p2", {"type": "text", "text": "next"}, 3000)
        self.assertTrue(stream.poll())
        self.assertEqual([b.text for b in stream.blocks], ["partial done", "next"])

    def test_db_is_opened_read_only(self):
        self.session()
        self.part("p1", {"type": "text", "text": "x"})
        before = self.db.stat().st_mtime_ns
        stream = review_streams.OpencodeStream(self.db, "s1")
        self.addCleanup(stream.close)
        stream.poll()
        stream.poll()
        with self.assertRaises(sqlite3.OperationalError):
            stream._conn.execute("INSERT INTO session VALUES ('z', 'd', NULL, NULL, 1, 1)")
        self.assertEqual(self.db.stat().st_mtime_ns, before)

    def test_locked_or_missing_db_keeps_last_blocks(self):
        self.session()
        self.part("p1", {"type": "text", "text": "x"})
        stream = review_streams.OpencodeStream(self.db, "s1")
        self.addCleanup(stream.close)
        stream.poll()
        self.conn.close()
        good = self.temp / "good.db"
        shutil.copy(self.db, good)
        # Drop the open connection so the next poll must reconnect to the bad file.
        stream.close()
        broken = self.temp / "broken.db"
        broken.write_text("not sqlite")
        os.replace(broken, self.db)
        self.assertFalse(stream.poll())
        self.assertIsNone(stream._conn)
        self.assertEqual([b.text for b in stream.blocks], ["x"])
        self.db.unlink()
        self.assertFalse(stream.poll())
        self.assertIsNone(stream._conn)
        self.assertEqual([b.text for b in stream.blocks], ["x"])
        self.assertEqual(review_streams.opencode_candidates(self.project, START, self.db), [])
        shutil.copy(good, self.db)
        self.conn = sqlite3.connect(self.db)
        self.part("p2", {"type": "text", "text": "back"}, 2000)
        self.assertTrue(stream.poll())
        self.assertEqual([b.text for b in stream.blocks], ["x", "back"])

    def test_malformed_part_rows_are_skipped(self):
        self.session()
        self.conn.execute("INSERT INTO part VALUES ('bad', 'm1', 's1', ?, ?, 'not json')",
                          (self.T0 + 500, self.T0 + 500))
        self.part("p1", {"type": "text", "text": "ok"}, 1000)
        self.part("p2", {"type": "tool", "tool": "read", "state": "oops"}, 2000)
        self.part("p3", ["list"], 3000)
        stream = review_streams.OpencodeStream(self.db, "s1")
        self.addCleanup(stream.close)
        self.assertTrue(stream.poll())
        self.assertEqual(stream.blocks[0].text, "ok")


if __name__ == "__main__":
    unittest.main()


class ClaudeScanCostTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "home"
        self.project = Path(temp.name) / "project"
        self.project.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_log_written_before_since_is_not_read(self):
        path = claude_review_log(self.home, self.project, "old", START, "m", REVIEW)
        os.utime(path, (START.timestamp(), START.timestamp()))
        with mock.patch.object(review_streams, "read_head") as head, \
                mock.patch.object(review_streams, "read_jsonl") as full:
            found = review_streams.claude_candidates(self.project, START + timedelta(hours=1))
        self.assertEqual(found, [])
        head.assert_not_called()
        full.assert_not_called()

    def test_interactive_log_rejected_without_full_parse(self):
        claude_review_log(self.home, self.project, "chat", START, "m", REVIEW, entrypoint="cli")
        with mock.patch.object(review_streams, "read_jsonl") as full:
            found = review_streams.claude_candidates(self.project, START - timedelta(hours=1))
        self.assertEqual(found, [])
        full.assert_not_called()

    def test_full_parse_is_cached_until_the_log_changes(self):
        path = claude_review_log(self.home, self.project, "s", START, "m", REVIEW)
        since = START - timedelta(hours=1)
        review_streams.claude_candidates(self.project, since)
        with mock.patch.object(review_streams, "read_jsonl") as full:
            again = review_streams.claude_candidates(self.project, since)
            full.assert_not_called()
        self.assertEqual(len(again), 1)
        append_claude(path, assistant_record({}, START + timedelta(minutes=5), "m", text_block("x"), 9))
        self.assertEqual(review_streams.claude_candidates(self.project, since)[0].updated,
                         START + timedelta(minutes=5))

    def test_head_cache_does_not_keep_prompt_text(self):
        path = claude_review_log(self.home, self.project, "s", START, "m", REVIEW)
        found = review_streams.claude_candidates(self.project, START - timedelta(hours=1))
        self.assertEqual(found[0].digest, review_streams.prompt_digest(REVIEW))
        self.assertNotIn(REVIEW, review_streams._heads[path])

    def test_logs_outside_every_window_are_not_parsed(self):
        claude_review_log(self.home, self.project, "s", START, "m", REVIEW)
        window = [(START + timedelta(hours=1), START + timedelta(hours=2))]
        with mock.patch.object(review_streams, "read_jsonl") as full:
            found = review_streams.claude_candidates(self.project, START - timedelta(hours=1),
                                                     None, window)
        self.assertEqual(found, [])
        full.assert_not_called()
