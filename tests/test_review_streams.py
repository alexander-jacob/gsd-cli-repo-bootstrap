"""Tests for reading Claude reviewer sessions; logs are fabricated under a fake HOME."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from review_fixtures import append_claude, assistant_record, claude_review_log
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


if __name__ == "__main__":
    unittest.main()
