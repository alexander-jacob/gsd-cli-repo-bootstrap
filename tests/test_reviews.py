"""Tests for finding live review runs; everything lives under temporary HOME, TMPDIR and projects."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from review_fixtures import (add_opencode_session, add_part, claude_review_log, opencode_db_fixture, temp_run)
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

    def test_empty_lane_file_is_running_and_keeps_run_live(self):
        # GSD redirects the lane's output into its result file, so the shell creates it
        # empty when the lane starts; nothing else changes until the lane exits.
        self.run_dir(age=timedelta(minutes=30),
                     reports={"fable-review": "# ok", "grok-review": "# ok"},
                     lane_results={"fable-review": OK, "grok-review": {**OK, "slug": "opencode"}},
                     lane_texts={"gemini-review": ""})
        run = self.scan()[0]
        self.assertEqual(run.kind, "live")
        self.assertEqual(self.states(run),
                         {"fable-review": "done", "grok-review": "done", "gemini-review": "running"})

    def test_half_written_lane_with_candidate_is_running(self):
        self.run_dir(age=timedelta(minutes=20), lane_texts={"fable-review": '{"slug": "cla'})
        self.claude(start=NOW - timedelta(minutes=20))
        run = self.scan()[0]
        self.assertEqual(run.kind, "live")
        self.assertEqual(self.states(run)["fable-review"], "running")
        self.assertEqual(run.reviewers[0].candidate.session_id, "c1")

    def test_in_progress_lane_older_than_an_hour_is_stalled(self):
        self.run_dir(age=timedelta(minutes=61), lane_texts={"gemini-review": ""})
        run = self.scan()[0]
        self.assertEqual(run.kind, "stale")
        self.assertEqual(self.states(run)["gemini-review"], "stalled")

    def test_codex_reviewer_with_in_progress_lane_is_running(self):
        instances = {**INSTANCES, "astra-review": {"cli": "codex", "model": "gpt-5.5"}}
        self.write_config({"review": {"reviewer_instances": instances, "default_reviewers": ["astra-review"]}})
        self.run_dir(age=timedelta(minutes=25), lane_texts={"astra-review": ""})
        run = self.scan()[0]
        self.assertEqual(run.kind, "live")
        self.assertEqual(self.states(run), {"astra-review": "running"})

    def test_valid_lane_with_ok_false_is_failed(self):
        self.run_dir(lane_results={"gemini-review": {**OK, "ok": False}})
        self.assertEqual(self.states(self.scan()[0])["gemini-review"], "failed")

    def test_invalid_lane_with_report_takes_state_from_report(self):
        self.run_dir(reports={"fable-review": "# ok",
                              "grok-review": "failed or returned empty output"},
                     lane_texts={"fable-review": "", "grok-review": "{"})
        states = self.states(self.scan()[0])
        self.assertEqual((states["fable-review"], states["grok-review"]), ("done", "failed"))

    def test_live_report_stub_check_uses_the_cache(self):
        self.run_dir(reports={"fable-review": "# ok"})
        with mock.patch.object(reviews, "has_stub_marker", wraps=reviews.has_stub_marker) as check:
            self.scan()
        check.assert_called_once_with(self.tmp / "gsd-review-abc" / "gsd-review-fable-review.md")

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

    def test_run_reviewed_from_another_checkout_finds_its_sessions(self):
        # A sibling checkout of the same repository ran the review: its sessions are
        # logged under that checkout's directory, and the prompt digest proves the match.
        self.run_dir()
        other = self.project.parent / "workspace" / "project"
        other.mkdir(parents=True)
        claude_review_log(self.home, other, "o1", NOW - timedelta(minutes=1), "claude-fable-5-2", PROMPT,
                          blocks=[{"type": "text", "text": "x"}])
        self.opencode("g1", {"id": "x-ai/grok-4.7", "providerID": "openrouter"},
                      NOW - timedelta(seconds=50), directory=other)
        run = self.scan()[0]
        found = {r.name: r.candidate and r.candidate.session_id for r in run.reviewers}
        self.assertEqual(found, {"fable-review": "o1", "grok-review": "g1", "gemini-review": None})

    def test_other_checkout_session_with_another_prompt_is_not_matched(self):
        self.run_dir()
        other = self.project.parent / "workspace" / "project"
        other.mkdir(parents=True)
        claude_review_log(self.home, other, "o1", NOW - timedelta(minutes=1), "claude-fable-5-2",
                          PROMPT + "\nOther plans.", blocks=[{"type": "text", "text": "x"}])
        self.assertIsNone(self.scan()[0].reviewers[0].candidate)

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


REVIEWS_MD = """---
phase: "06.47"
reviewers: [fable-review, grok-review, gemini-review]
reviewed_at: %s
cycle: 3
plan_commit: "afe2273"
models:
  fable-review: "claude-fable-5-1 (reasoning=high)"
  grok-review: "openrouter/x-ai/grok-4.7 (reasoning=high)"
model_sources:
  fable-review: "pinned"
---

# Reviews
"""


class PastRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.tmp, self.project = base / "tmp", base / "project"
        self.phase = self.project / ".planning" / "phases" / "06.47-thing"
        for folder in (self.tmp, self.phase):
            folder.mkdir(parents=True)
        (self.project / ".planning" / "config.json").write_text(json.dumps(
            {"review": {"reviewer_instances": INSTANCES, "default_reviewers": DEFAULTS}}), encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"HOME": str(base / "home"), "TMPDIR": str(self.tmp)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def diagnostics(self, stamp, suffix="abc123", phase=None, **files):
        folder = (phase or self.phase) / ".review-diagnostics" / f"{stamp}-gsd-review-{suffix}"
        folder.mkdir(parents=True)
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8")
        return folder

    def test_normalise_phase(self):
        self.assertEqual(reviews.normalise_phase("7"), "07")
        self.assertEqual(reviews.normalise_phase("6.9"), "06.9")
        self.assertEqual(reviews.normalise_phase("06.47"), "06.47")

    def test_current_phase_from_state_frontmatter(self):
        state = self.project / ".planning" / "STATE.md"
        state.write_text("---\ncurrent_phase: 7\n---\n", encoding="utf-8")
        self.assertEqual(reviews.current_phase(self.project), "7")
        state.write_text('---\ncurrent_phase: "06.47"\n---\n', encoding="utf-8")
        self.assertEqual(reviews.current_phase(self.project), "06.47")

    def test_phase_dir_lookup(self):
        self.assertEqual(reviews.phase_dir(self.project, "6.47"), self.phase)
        self.assertIsNone(reviews.phase_dir(self.project, "7"))

    def test_frontmatter_parses_lists_and_maps(self):
        fm = reviews.frontmatter(REVIEWS_MD % "2026-11-04T09:54:52.865522+00:00")
        self.assertEqual(fm["phase"], "06.47")
        self.assertEqual(fm["reviewers"], ["fable-review", "grok-review", "gemini-review"])
        self.assertEqual(fm["models"]["grok-review"], "openrouter/x-ai/grok-4.7 (reasoning=high)")
        self.assertEqual(fm["model_sources"], {"fable-review": "pinned"})
        self.assertEqual(fm["cycle"], "3")

    def test_past_runs_newest_first_with_states(self):
        self.diagnostics("20261104T091502Z", "old", **{"gsd-review-fable-review.md": "# ok"})
        self.diagnostics("20261104T095452Z", "new", **{
            "gsd-review-fable-review.md": "review did not run: prompt exceeds the limit",
            "gsd-review-grok-review.err": "boom",
            "gsd-review-gemini-review.md": "# fine",
            "gsd-review-source-grounding.md": "helper"})
        runs = reviews.past_runs(self.project, "6.47")
        self.assertEqual([r.key for r in runs], ["gsd-review-new", "gsd-review-old"])
        self.assertEqual(runs[0].kind, "past")
        self.assertEqual(runs[0].started, datetime(2026, 11, 4, 9, 54, 52, tzinfo=timezone.utc))
        self.assertEqual({r.name: r.state for r in runs[0].reviewers},
                         {"fable-review": "failed", "grok-review": "failed", "gemini-review": "done"})
        self.assertEqual({r.name: r.state for r in runs[1].reviewers}, {"fable-review": "done"})

    def test_reviews_md_attached_to_nearest_run(self):
        self.diagnostics("20261104T091502Z", "old", **{"gsd-review-fable-review.md": "# ok"})
        self.diagnostics("20261104T095452Z", "new", **{"gsd-review-fable-review.md": "# ok"})
        (self.phase / "06.47-REVIEWS.md").write_text(
            REVIEWS_MD % "2026-11-04T09:54:52.865+00:00", encoding="utf-8")
        new, old = reviews.past_runs(self.project, "06.47")
        self.assertIsNone(old.reviews_md)
        self.assertEqual(new.reviews_md.name, "06.47-REVIEWS.md")
        self.assertEqual(new.reviewers[0].model, "claude-fable-5-1 (reasoning=high)")
        self.assertIsNone(old.reviewers[0].model)

    def test_reviews_md_older_than_hour_not_attached(self):
        self.diagnostics("20261104T095452Z", "new", **{"gsd-review-fable-review.md": "# ok"})
        (self.phase / "06.47-REVIEWS.md").write_text(
            REVIEWS_MD % "2026-11-04T08:30:00+00:00", encoding="utf-8")
        run = reviews.past_runs(self.project, "06.47")[0]
        self.assertIsNone(run.reviews_md)
        self.assertIsNone(run.reviewers[0].model)

    def test_past_models_never_from_policy(self):
        self.diagnostics("20261104T095452Z", "new", **{"gsd-review-grok-review.md": "# ok"})
        reviewer = reviews.past_runs(self.project, "06.47")[0].reviewers[0]
        self.assertIsNone(reviewer.model)
        self.assertEqual(reviewer.cli, "opencode")

    def test_lane_result_model_wins(self):
        self.diagnostics("20261104T095452Z", "new", **{
            "gsd-review-fable-review.md": "# ok",
            "gsd-review-lane-result-fable-review.json": json.dumps(OK)})
        self.assertEqual(reviews.past_runs(self.project, "06.47")[0].reviewers[0].model,
                         "claude-fable-5-2 (reasoning=high)")

    def test_empty_preserved_lane_does_not_fail_a_reported_reviewer(self):
        self.diagnostics("20261104T095452Z", "new", **{
            "gsd-review-fable-review.md": "# ok",
            "gsd-review-lane-result-fable-review.json": ""})
        reviewer = reviews.past_runs(self.project, "06.47")[0].reviewers[0]
        self.assertEqual((reviewer.state, reviewer.model), ("done", None))

    def test_past_run_for(self):
        self.diagnostics("20261104T095452Z", "new", **{"gsd-review-fable-review.md": "# ok"})
        self.assertEqual(reviews.past_run_for(self.project, "gsd-review-new", None).key, "gsd-review-new")
        self.assertIsNone(reviews.past_run_for(self.project, "gsd-review-zzz", "06.47"))

    def test_scan_falls_back_to_latest_reviewed_phase(self):
        (self.project / ".planning" / "STATE.md").write_text("---\ncurrent_phase: 7\n---\n", encoding="utf-8")
        (self.project / ".planning" / "phases" / "07-next").mkdir()
        self.diagnostics("20261104T095452Z", "new", **{"gsd-review-fable-review.md": "# ok"})
        listing = reviews.scan(self.project, now=NOW)
        self.assertEqual((listing.phase, listing.fell_back), ("06.47", True))
        self.assertEqual(len(listing.past), 1)

    def test_scan_uses_current_phase_when_it_has_runs(self):
        (self.project / ".planning" / "STATE.md").write_text("---\ncurrent_phase: 6.47\n---\n", encoding="utf-8")
        self.diagnostics("20261104T095452Z", "new", **{"gsd-review-fable-review.md": "# ok"})
        listing = reviews.scan(self.project, now=NOW)
        self.assertEqual((listing.phase, listing.fell_back, listing.live, listing.stale),
                         ("06.47", False, [], []))

    def test_refresh_hands_over_to_diagnostics(self):
        run = temp_run(self.tmp, "abc123", prompt=PROMPT, plan_ids=PLANS,
                       reports={"fable-review": "# ok"})
        for plan in PLANS:
            (self.phase / f"{plan}-PLAN.md").write_text("plan", encoding="utf-8")
        live = reviews.scan_live(self.project, datetime.now(timezone.utc))[0]
        live.reviewers[0].model = "claude-fable-5-2"
        known = live.reviewers[0].candidate = reviews.Candidate(
            "claude", "c1", "claude-fable-5-2", NOW, NOW, "digest", self.tmp / "c1.jsonl")
        shutil.rmtree(run)
        self.assertEqual(reviews.refresh(live, self.project).kind, "stale")
        self.diagnostics("20261104T095452Z", "abc123", **{"gsd-review-fable-review.md": "# ok"})
        again = reviews.refresh(live, self.project)
        self.assertEqual((again.kind, again.key), ("past", "gsd-review-abc123"))
        fable = again.reviewers[0]
        self.assertEqual((fable.model, fable.cli), ("claude-fable-5-2", "claude"))
        self.assertEqual((fable.candidate, fable.log_verified), (known, True))

    def test_live_run_gets_newer_reviews_md_only(self):
        run = temp_run(self.tmp, "live1", prompt=PROMPT, plan_ids=PLANS)
        (self.phase / "06.47-REVIEWS.md").write_text(
            REVIEWS_MD % "2026-11-04T09:00:00+00:00", encoding="utf-8")
        live = reviews.ReviewRun(
            "gsd-review-live1", "live", "06.47", datetime(2026, 11, 4, 9, 30, tzinfo=timezone.utc), run, [])
        reviews.attach_reviews_md(live, self.project)
        self.assertIsNone(live.reviews_md)
        live.started = datetime(2026, 11, 4, 8, 30, tzinfo=timezone.utc)
        reviews.attach_reviews_md(live, self.project)
        self.assertEqual(live.reviews_md.name, "06.47-REVIEWS.md")

    def test_scan_drops_stale_run_already_preserved(self):
        for plan in PLANS:
            (self.phase / f"{plan}-PLAN.md").write_text("plan", encoding="utf-8")
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        for suffix in ("abc123", "other1"):
            run = temp_run(self.tmp, suffix, prompt=PROMPT, plan_ids=PLANS)
            for path in [run, *run.iterdir()]:
                os.utime(path, (old.timestamp(), old.timestamp()))
        self.diagnostics("20261104T095452Z", "abc123", **{"gsd-review-fable-review.md": "# ok"})
        listing = reviews.scan(self.project, "06.47")
        self.assertEqual([r.key for r in listing.stale], ["gsd-review-other1"])
        self.assertEqual([r.key for r in listing.past], ["gsd-review-abc123"])

    def test_newest_stamp_phase_skips_unmatched_directories(self):
        (self.project / ".planning" / "phases" / "7-foo").mkdir()
        self.diagnostics("20261104T095452Z", "new", **{"gsd-review-fable-review.md": "# ok"})
        self.assertEqual(reviews.newest_stamp_phase(self.project), "06.47")

    def test_impossible_stamp_is_skipped(self):
        self.diagnostics("20261399T095452Z", "bad", **{"gsd-review-fable-review.md": "# ok"})
        self.diagnostics("20261104T095452Z", "good", **{"gsd-review-fable-review.md": "# ok"})
        self.assertEqual([r.key for r in reviews.past_runs(self.project, "06.47")], ["gsd-review-good"])
        self.assertEqual(reviews.newest_stamp_phase(self.project), "06.47")

    def test_refresh_returns_past_run_unchanged(self):
        self.diagnostics("20261104T095452Z", "new", **{"gsd-review-fable-review.md": "# ok"})
        run = reviews.past_runs(self.project, "06.47")[0]
        self.assertIs(reviews.refresh(run, self.project), run)
        self.assertEqual(run.kind, "past")

    def test_explicit_phase_without_runs_does_not_fall_back(self):
        (self.project / ".planning" / "phases" / "07-next").mkdir()
        self.diagnostics("20261104T095452Z", "new", **{"gsd-review-fable-review.md": "# ok"})
        listing = reviews.scan(self.project, "7", NOW)
        self.assertEqual((listing.phase, listing.past, listing.fell_back), ("07", [], False))

    def test_stub_marker_beyond_head_ignored_and_unchanged_files_not_reread(self):
        self.diagnostics("20261104T095452Z", "new", **{
            "gsd-review-fable-review.md": "x" * 5000 + "failed or returned empty output"})
        self.assertEqual(reviews.past_runs(self.project, "06.47")[0].reviewers[0].state, "done")
        with mock.patch.object(reviews, "frontmatter", side_effect=AssertionError):
            (self.phase / "06.47-REVIEWS.md").write_text(
                REVIEWS_MD % "2026-11-04T09:54:52+00:00", encoding="utf-8")
            with self.assertRaises(AssertionError):
                reviews.past_runs(self.project, "06.47")
        reviews.past_runs(self.project, "06.47")
        with mock.patch.object(reviews, "frontmatter", side_effect=AssertionError):
            reviews.past_runs(self.project, "06.47")


GROK = {"id": "x-ai/grok-4.7", "providerID": "openrouter"}
GEMINI = {"id": "google/gemini-3", "providerID": "openrouter"}


def at(hour, minute):
    return datetime(2026, 11, 4, hour, minute, tzinfo=timezone.utc)


class PastLogTests(unittest.TestCase):
    """Matching a past run's reviewers to their session logs by time window and model."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.home, self.tmp, self.data = base / "home", base / "tmp", base / "data"
        self.project = base / "project"
        self.phase = self.project / ".planning" / "phases" / "06.47-thing"
        for folder in (self.home, self.tmp, self.data, self.phase):
            folder.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        env = {"HOME": str(self.home), "TMPDIR": str(self.tmp), "XDG_DATA_HOME": str(self.data)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        instances = {**INSTANCES, "astra-review": {"cli": "codex", "model": "gpt-5.5"}}
        (self.project / ".planning" / "config.json").write_text(json.dumps(
            {"review": {"reviewer_instances": instances,
                        "default_reviewers": DEFAULTS + ["astra-review"]}}), encoding="utf-8")
        db = self.data / "opencode" / "opencode.db"
        db.parent.mkdir(parents=True)
        self.conn = opencode_db_fixture(db)
        self.addCleanup(self.conn.close)

    def past(self, stamp, suffix, reports, models=None):
        folder = self.phase / ".review-diagnostics" / f"{stamp}-gsd-review-{suffix}"
        folder.mkdir(parents=True)
        for name, text in reports.items():
            (folder / f"gsd-review-{name}.md").write_text(text, encoding="utf-8")
        for name, model in (models or {}).items():
            (folder / f"gsd-review-lane-result-{name}.json").write_text(
                json.dumps({**OK, "model": {"value": model, "source": "pinned"}}), encoding="utf-8")
        return folder

    def claude(self, session, start, text):
        claude_review_log(self.home, self.project, session, start, "claude-fable-5-2", PROMPT,
                          [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": text}])

    def opencode(self, sid, model, start, texts):
        add_opencode_session(self.conn, sid, self.project, model, millis(start), PROMPT)
        for index, text in enumerate(texts, 1):
            add_part(self.conn, sid, f"{sid}-m", f"{sid}-p{index}", {"type": "text", "text": text},
                     millis(start) + index * 1000)

    def runs(self):
        return {run.key: run for run in reviews.past_runs(self.project, "06.47")}

    def match(self, run, previous=None):
        return {r.name: r for r in reviews.match_past_logs(self.project, run, previous).reviewers}

    def test_past_run_matches_single_session_per_reviewer(self):
        models = {"fable-review": "claude-fable-5-2 (reasoning=high)",
                  "grok-review": "openrouter/x-ai/grok-4.7 (reasoning=high)",
                  "gemini-review": "openrouter/google/gemini-3"}
        reports = {"fable-review": "# Fable\n\nNew finding.", "grok-review": "# Grok\n\nNew grok.",
                   "gemini-review": "# Gemini\n\nNew gemini."}
        self.past("20261104T094200Z", "old", {k: v.replace("New", "Old") for k, v in reports.items()}, models)
        self.past("20261104T095400Z", "new", reports, models)
        self.claude("c-new", at(9, 49), "Let me look.\n\n# Fable\n\nNew finding.")
        self.claude("c-old", at(9, 29), "# Fable\n\nOld finding.")
        self.opencode("g-new", GROK, at(9, 49), ["# Grok\n\n", "New grok."])
        self.opencode("m-new", GEMINI, at(9, 49), ["# Gemini\n\nNew gemini."])
        self.opencode("g-old", GROK, at(9, 29), ["# Grok\n\nOld grok."])
        self.opencode("m-old", GEMINI, at(9, 29), ["# Gemini\n\nOld gemini."])
        runs = self.runs()
        new = self.match(runs["gsd-review-new"], at(9, 42))
        self.assertEqual({n: r.candidate.session_id for n, r in new.items()},
                         {"fable-review": "c-new", "grok-review": "g-new", "gemini-review": "m-new"})
        self.assertTrue(all(r.log_verified is True for r in new.values()))
        old = self.match(runs["gsd-review-old"])
        self.assertEqual({n: r.candidate.session_id for n, r in old.items()},
                         {"fable-review": "c-old", "grok-review": "g-old", "gemini-review": "m-old"})
        self.assertEqual(reviews.previous_stamp(runs["gsd-review-new"]), at(9, 42))
        self.assertIsNone(reviews.previous_stamp(runs["gsd-review-old"]))

    def test_retry_picks_session_containing_report(self):
        self.past("20261104T095400Z", "new", {"gemini-review": "# Gemini\n\nThe   real\nreport."},
                  {"gemini-review": "openrouter/google/gemini-3"})
        self.opencode("first", GEMINI, at(9, 45), ["# Gemini\n\nThe real report."])
        self.opencode("retry", GEMINI, at(9, 50), ["Something else entirely."])
        gemini = self.match(self.runs()["gsd-review-new"])["gemini-review"]
        self.assertEqual((gemini.candidate.session_id, gemini.log_verified), ("first", True))

    def test_no_containing_session_takes_newest_unverified(self):
        self.past("20261104T095400Z", "new", {"gemini-review": "# Gemini\n\nNot in any log."},
                  {"gemini-review": "openrouter/google/gemini-3"})
        self.opencode("first", GEMINI, at(9, 45), ["One."])
        self.opencode("retry", GEMINI, at(9, 50), ["Two."])
        gemini = self.match(self.runs()["gsd-review-new"])["gemini-review"]
        self.assertEqual((gemini.candidate.session_id, gemini.log_verified), ("retry", False))

    def test_codex_and_missing_logs_have_no_candidate(self):
        self.past("20261104T095400Z", "new", {"astra-review": "# Astra", "fable-review": "# Fable"})
        self.opencode("grok", GROK, at(9, 50), ["# Astra"])
        matched = self.match(self.runs()["gsd-review-new"])
        for name in ("astra-review", "fable-review"):
            self.assertIsNone(matched[name].candidate)
            self.assertIsNone(matched[name].log_verified)

    def test_unknown_model_single_session_is_checked_and_claims_are_exclusive(self):
        self.past("20261104T095400Z", "new", {
            "grok-review": "# Grok\n\nGrok finding.",
            "gemini-review": "review did not run: prompt exceeds the limit"})
        self.opencode("grok", GROK, at(9, 50), ["# Grok\n\nGrok finding."])
        matched = self.match(self.runs()["gsd-review-new"])
        self.assertEqual((matched["grok-review"].candidate.session_id, matched["grok-review"].log_verified),
                         ("grok", True))
        self.assertEqual((matched["gemini-review"].candidate, matched["gemini-review"].log_verified),
                         (None, None))

    def test_unknown_model_single_foreign_session_is_unverified(self):
        self.past("20261104T095400Z", "new", {"gemini-review": "# Gemini\n\nNot in the log."})
        self.opencode("other", GROK, at(9, 50), ["Something else."])
        gemini = self.match(self.runs()["gsd-review-new"])["gemini-review"]
        self.assertEqual((gemini.candidate.session_id, gemini.log_verified), ("other", False))

    def test_same_cli_and_model_reviewers_get_their_own_sessions(self):
        model = "openrouter/google/gemini-3"
        self.past("20261104T095400Z", "new", {"grok-review": "# First report", "gemini-review": "# Second report"},
                  {"grok-review": model, "gemini-review": model})
        self.opencode("s1", GEMINI, at(9, 45), ["# First report"])
        self.opencode("s2", GEMINI, at(9, 46), ["# Second report"])
        matched = self.match(self.runs()["gsd-review-new"])
        self.assertEqual({n: (r.candidate.session_id, r.log_verified) for n, r in matched.items()},
                         {"grok-review": ("s1", True), "gemini-review": ("s2", True)})

    def test_stub_report_skips_containment_reads(self):
        self.past("20261104T095400Z", "new", {"gemini-review": "failed or returned empty output"},
                  {"gemini-review": "openrouter/google/gemini-3"})
        self.opencode("first", GEMINI, at(9, 45), ["failed or returned empty output"])
        self.opencode("retry", GEMINI, at(9, 50), ["Two."])
        with mock.patch.object(reviews, "session_text", side_effect=AssertionError):
            gemini = self.match(self.runs()["gsd-review-new"])["gemini-review"]
        self.assertEqual((gemini.candidate.session_id, gemini.log_verified), ("retry", False))


if __name__ == "__main__":
    unittest.main()
