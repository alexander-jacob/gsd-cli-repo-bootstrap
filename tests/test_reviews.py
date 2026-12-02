"""Tests for finding live review runs; everything lives under temporary HOME, TMPDIR and projects."""

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from review_fixtures import (add_opencode_session, claude_review_log, opencode_db_fixture, temp_run)
from gsd_cli import reviews

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
PROMPT = "-\n# Cross-AI Plan Review Request\n\nReview these plans."
PLANS = ["06.47-01", "06.47-02"]
INSTANCES = {
    "fable-review": {"cli": "claude", "model": "claude-fable-5-2"},
    "grok-review": {"cli": "opencode", "model": "openrouter/x-ai/grok-4.7"},
    "gemini-review": {"cli": "opencode", "model": "openrouter/google/gemini-3"},
    "astra-review": {"cli": "opencode", "model": "openrouter/astra/astra-1"},
}
DEFAULTS = ["fable-review", "grok-review", "gemini-review"]
OK = {"slug": "claude", "ok": True, "stubbed": False, "model": {"value": "claude-fable-5-2 (reasoning=high)", "source": "pinned"}}


def millis(moment):
    return int(moment.timestamp() * 1000)


class LiveRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.home, self.tmp, self.data = base / "home", base / "tmp", base / "data"
        self.project = base / "project"
        for folder in (self.home, self.tmp, self.data, self.project / ".planning"):
            folder.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        env = {"HOME": str(self.home), "TMPDIR": str(self.tmp), "XDG_DATA_HOME": str(self.data)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write_config({"review": {"reviewer_instances": INSTANCES, "default_reviewers": DEFAULTS}})
        self.plans_exist()
        self.db = self.data / "opencode" / "opencode.db"
        self.db.parent.mkdir(parents=True)
        self.conn = opencode_db_fixture(self.db)
        self.addCleanup(self.conn.close)

    def plans_exist(self):
        folder = self.project / ".planning" / "phases" / "06.47-thing"
        folder.mkdir(parents=True, exist_ok=True)
        for plan in PLANS:
            (folder / f"{plan}-PLAN.md").write_text("plan", encoding="utf-8")

    def write_config(self, data):
        (self.project / ".planning" / "config.json").write_text(json.dumps(data), encoding="utf-8")

    def run_dir(self, suffix="abc", age=timedelta(0), **kwargs):
        args = {"prompt": PROMPT, "plan_ids": PLANS, **kwargs}
        run = temp_run(self.tmp, suffix, **args)
        stamp = (NOW - age).timestamp()
        for path in run.iterdir():
            os.utime(path, (stamp, stamp))
        return run

    def claude(self, session="c1", start=None, prompt=PROMPT, model="claude-fable-5-2", blocks=1, **kwargs):
        start = start or NOW - timedelta(minutes=2)
        return claude_review_log(self.home, self.project, session, start, model, prompt,
                                 blocks=[{"type": "text", "text": "x"}] * blocks, **kwargs)

    def opencode(self, sid, model, start, prompt=PROMPT, directory=None):
        add_opencode_session(self.conn, sid, directory or self.project, model, millis(start), prompt)

    def scan(self):
        return reviews.scan_live(self.project, NOW)

    def states(self, run):
        return {r.name: r.state for r in run.reviewers}

    def test_live_run_lists_expected_reviewers_with_states(self):
        self.run_dir(reports={"grok-review": "# Grok\n"}, lane_results={"grok-review": {**OK, "slug": "opencode"}})
        self.claude(start=NOW - timedelta(seconds=30))
        runs = self.scan()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].kind, "live")
        self.assertEqual(runs[0].phase, "06.47")
        self.assertEqual(runs[0].key, "gsd-review-abc")
        self.assertEqual(self.states(runs[0]),
                         {"fable-review": "running", "grok-review": "done", "gemini-review": "waiting"})
        fable = runs[0].reviewers[0]
        self.assertEqual((fable.cli, fable.model), ("claude", "claude-fable-5-2"))
        self.assertEqual(fable.candidate.session_id, "c1")

    def test_stub_report_and_failed_lane_are_failed(self):
        self.run_dir(
            reports={"fable-review": "review did not run: prompt exceeds the limit",
                     "gemini-review": "ok report"},
            errors={"grok-review": "boom"},
            lane_results={"grok-review": {**OK, "ok": False}, "gemini-review": {**OK, "ok": False}})
        run = self.scan()[0]
        self.assertEqual(self.states(run),
                         {"fable-review": "failed", "grok-review": "failed", "gemini-review": "failed"})
        self.run_dir("two", reports={"fable-review": "failed or returned empty output"})
        self.assertEqual(self.states(reviews.scan_live(self.project, NOW)[0])["fable-review"], "failed")

    def test_lane_result_without_report_is_failed_and_model_comes_from_it(self):
        self.run_dir(lane_results={"fable-review": OK})
        run = self.scan()[0]
        self.assertEqual(run.reviewers[0].state, "failed")
        self.assertEqual(run.reviewers[0].model, "claude-fable-5-2 (reasoning=high)")

    def test_same_cli_and_model_assigned_by_start_order(self):
        instances = {**INSTANCES, "astra-review": {"cli": "opencode", "model": "openrouter/x-ai/grok-4.7"}}
        self.write_config({"review": {"reviewer_instances": instances,
                                      "default_reviewers": ["grok-review", "astra-review"]}})
        self.run_dir()
        model = {"id": "x-ai/grok-4.7", "providerID": "openrouter"}
        self.opencode("late", model, NOW - timedelta(seconds=20))
        self.opencode("early", model, NOW - timedelta(seconds=40))
        run = self.scan()[0]
        by_name = {r.name: r.candidate.session_id for r in run.reviewers}
        self.assertEqual(by_name, {"grok-review": "early", "astra-review": "late"})

    def test_interactive_session_not_matched(self):
        self.run_dir()
        self.claude(entrypoint="cli")
        run = self.scan()[0]
        self.assertEqual(self.states(run)["fable-review"], "waiting")

    def test_other_project_run_not_listed(self):
        self.run_dir(plan_ids=["09.01-01"])
        self.claude(entrypoint="cli")
        other = self.project.parent / "other"
        other.mkdir()
        claude_review_log(self.home, other, "o1", NOW - timedelta(minutes=1), "claude-fable-5-2", PROMPT)
        self.assertEqual(self.scan(), [])

    def test_run_owned_by_planning_files(self):
        self.run_dir()
        self.assertEqual(len(self.scan()), 1)

    def test_quiet_run_is_stale(self):
        self.run_dir(age=timedelta(minutes=12))
        self.claude(start=NOW - timedelta(minutes=12), blocks=1)
        run = self.scan()[0]
        self.assertEqual(run.kind, "stale")
        self.assertEqual(self.states(run)["fable-review"], "stalled")

    def test_unrelated_gsd_review_files_ignored(self):
        self.run_dir(reports={"source-grounding": "x", "grok-review": "r"})
        names = [r.name for r in self.scan()[0].reviewers]
        self.assertEqual(names, ["fable-review", "grok-review", "gemini-review"])

    def test_reviewers_from_files_without_config(self):
        (self.project / ".planning" / "config.json").unlink()
        self.run_dir(reports={"zeta-review": "r", "source-grounding": "x"}, errors={"alpha-review": "e"})
        run = self.scan()[0]
        self.assertEqual([r.name for r in run.reviewers], ["alpha-review", "zeta-review"])
        self.assertIsNone(run.reviewers[0].cli)
        self.assertEqual(run.reviewers[0].error.name, "gsd-review-alpha-review.err")
        self.assertEqual(run.reviewers[1].report.name, "gsd-review-zeta-review.md")

    def test_run_vanishing_during_scan_is_skipped(self):
        self.run_dir("gone")
        self.run_dir("kept")
        real = reviews.read_run

        def reader(directory, *args, **kwargs):
            if directory.name.endswith("gone"):
                raise FileNotFoundError(directory)
            return real(directory, *args, **kwargs)

        with mock.patch.object(reviews, "read_run", reader):
            runs = self.scan()
        self.assertEqual([r.key for r in runs], ["gsd-review-kept"])

    def test_refresh_reevaluates_existing_run(self):
        self.run_dir()
        run = self.scan()[0]
        (run.directory / "gsd-review-gemini-review.md").write_text("done", encoding="utf-8")
        again = reviews.refresh(run, self.project, NOW)
        self.assertEqual(self.states(again)["gemini-review"], "done")


if __name__ == "__main__":
    unittest.main()
