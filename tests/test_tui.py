"""Tests for the review TUI, driven headless; everything lives under temporary HOME, TMPDIR and projects."""

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from review_fixtures import (add_opencode2_part, add_opencode2_session, add_opencode_session, add_part,
                             append_claude, assistant_record, claude_review_log, opencode2_db_fixture,
                             opencode_db_fixture, temp_run)

HAVE_TEXTUAL = importlib.util.find_spec("textual") is not None
if HAVE_TEXTUAL:
    from gsd_cli import tui

PROMPT = "-\n# Cross-AI Plan Review Request\n\nReview these plans."
PLANS = ["06.47-01", "06.47-02"]
INSTANCES = {
    "fable-review": {"cli": "claude", "model": "claude-fable-5-2"},
    "grok-review": {"cli": "opencode", "model": "openrouter/x-ai/grok-4.7"},
    "astra-review": {"cli": "codex", "model": "gpt-5.5"},
}
CODEX_COPY = "Codex reviews run without a session log; the report appears here when the reviewer finishes."
REVIEWS_MD = '---\nphase: "06.47"\nreviewed_at: 2026-11-04T09:54:52+00:00\n---\n\n# Consolidated reviews\n'


class ShortModelTests(unittest.TestCase):
    @unittest.skipUnless(HAVE_TEXTUAL, "tui extra not installed")
    def test_short_model(self):
        self.assertEqual(tui.short_model("openrouter/x-ai/grok-4.7 (reasoning=high)"), "grok-4.7")
        self.assertEqual(tui.short_model("claude-fable-5-2"), "claude-fable-5-2")
        self.assertEqual(tui.short_model("claude-fable-5-2 (reasoning=high)"), "claude-fable-5-2")
        self.assertEqual(tui.short_model(None), "")


@unittest.skipUnless(HAVE_TEXTUAL, "tui extra not installed")
class ReviewAppTests(unittest.IsolatedAsyncioTestCase):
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
        self.review_config(["fable-review", "grok-review"])
        (self.project / ".planning" / "STATE.md").write_text('---\ncurrent_phase: "06.47"\n---\n', encoding="utf-8")
        for plan in PLANS:
            (self.phase / f"{plan}-PLAN.md").write_text("plan", encoding="utf-8")

    def review_config(self, defaults):
        (self.project / ".planning" / "config.json").write_text(json.dumps(
            {"review": {"reviewer_instances": INSTANCES, "default_reviewers": defaults}}), encoding="utf-8")

    def live_run(self, suffix="live1", **kwargs):
        return temp_run(self.tmp, suffix, prompt=PROMPT, plan_ids=PLANS, **kwargs)

    def stale_run(self, suffix="old1"):
        run = self.live_run(suffix)
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()
        for path in [run, *run.iterdir()]:
            os.utime(path, (old, old))
        return run

    def diagnostics(self, stamp="20261104T095452Z", suffix="past1", **files):
        folder = self.phase / ".review-diagnostics" / f"{stamp}-gsd-review-{suffix}"
        folder.mkdir(parents=True)
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8")
        return folder

    def claude_log(self, blocks):
        start = datetime.now(timezone.utc) - timedelta(seconds=5)
        return claude_review_log(self.home, self.project, "c1", start, "claude-fable-5-2", PROMPT, blocks)

    def app(self):
        return tui.ReviewApp(self.project, None, interval=0.05)

    async def wait_for(self, pilot, condition, timeout=5.0):
        for _ in range(int(timeout / 0.05)):
            if condition():
                return
            await pilot.pause(0.05)
        self.fail("condition not met in time")

    async def open_first_run(self, pilot, app):
        await self.wait_for(pilot, lambda: isinstance(app.screen, tui.PickerScreen) and app.screen.runs)
        await pilot.press("enter")
        await self.wait_for(pilot, lambda: isinstance(app.screen, tui.ReaderScreen) and app.screen.loaded)
        return app.screen

    async def test_picker_groups_live_stale_and_past(self):
        self.live_run()
        self.stale_run()
        self.diagnostics(**{"gsd-review-fable-review.md": "# ok"})
        app = self.app()
        async with app.run_test() as pilot:
            await self.wait_for(pilot, lambda: len(getattr(app.screen, "runs", [])) == 3)
            text = "\n".join(app.screen.lines)
            self.assertIn("gsd-cli / Reviews · phase 06.47", app.screen.title_text)
            positions = [text.index(h) for h in ("Live", "Not cleaned up", "Past runs · 06.47")]
            self.assertEqual(positions, sorted(positions))
            live_row = app.screen.lines[1]
            self.assertIn("fable", live_row)
            self.assertIn(tui.GLYPHS["waiting"], live_row)

    async def test_picker_empty_and_fallback_note(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.wait_for(pilot, lambda: getattr(app.screen, "loaded", False))
            self.assertEqual(app.screen.lines, ["No review runs found for this project."])
        (self.project / ".planning" / "STATE.md").write_text("---\ncurrent_phase: 7\n---\n", encoding="utf-8")
        (self.project / ".planning" / "phases" / "07-next").mkdir()
        self.diagnostics(**{"gsd-review-fable-review.md": "# ok"})
        app = self.app()
        async with app.run_test() as pilot:
            await self.wait_for(pilot, lambda: getattr(app.screen, "runs", None))
            self.assertEqual(app.screen.title_text,
                             "gsd-cli / Reviews · phase 06.47 (no reviews for phase 07; showing 06.47)")

    async def test_reader_tabs_and_live_text_follow(self):
        self.live_run()
        log = self.claude_log([{"type": "text", "text": "Reading the plans."}])
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            self.assertEqual(reader.title_text, "gsd-cli / 06.47 / live")
            self.assertTrue(any("fable-review · claude-fable-5-2" in label for label in reader.tab_labels()))
            await self.wait_for(pilot, lambda: "Reading the plans." in reader.markdown_source)
            self.assertTrue(reader.follow)
            base = {"cwd": str(self.project), "sessionId": "c1", "entrypoint": "sdk-cli"}
            append_claude(log, assistant_record(base, datetime.now(timezone.utc), "claude-fable-5-2",
                                                {"type": "text", "text": "Finding: missing index"}, 9))
            await pilot.pause(0.2)
            await self.wait_for(pilot, lambda: "Finding: missing index" in reader.markdown_source)
            await pilot.press("up")
            self.assertFalse(reader.follow)
            await pilot.press("f")
            self.assertTrue(reader.follow)

    async def test_reasoning_hidden_until_r(self):
        self.live_run()
        self.claude_log([{"type": "thinking", "thinking": "secret thought"},
                         {"type": "text", "text": "Visible finding"}])
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await self.wait_for(pilot, lambda: "Visible finding" in reader.markdown_source)
            self.assertNotIn("secret thought", reader.markdown_source)
            await pilot.press("r")
            await self.wait_for(pilot, lambda: "secret thought" in reader.markdown_source)

    async def test_codex_reviewer_shows_copy(self):
        self.review_config(["astra-review", "fable-review"])
        self.live_run()
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await self.wait_for(pilot, lambda: reader.markdown_source == CODEX_COPY)
            await pilot.press("right")
            await self.wait_for(pilot, lambda: reader.markdown_source == "Waiting for fable-review to start.")

    def age(self, run, minutes):
        old = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).timestamp()
        for path in [run, *run.iterdir()]:
            os.utime(path, (old, old))

    async def test_codex_reviewer_with_in_progress_lane_stays_live(self):
        self.review_config(["astra-review"])
        self.age(self.live_run(lane_texts={"astra-review": ""}), 25)
        app = self.app()
        async with app.run_test() as pilot:
            await self.wait_for(pilot, lambda: getattr(app.screen, "runs", None))
            self.assertEqual(app.screen.lines[0], "Live")
            self.assertIn(f"astra {tui.GLYPHS['running']}", app.screen.lines[1])
            reader = await self.open_first_run(pilot, app)
            self.assertTrue(any(label.endswith("running") for label in reader.tab_labels()))
            await self.wait_for(pilot, lambda: reader.markdown_source == CODEX_COPY)

    async def test_claude_reviewer_with_in_progress_lane_streams(self):
        self.review_config(["fable-review"])
        self.live_run(lane_texts={"fable-review": ""})
        self.claude_log([{"type": "text", "text": "Streaming while the lane runs."}])
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await self.wait_for(pilot, lambda: "Streaming while the lane runs." in reader.markdown_source)
            self.assertTrue(any(label.endswith("running") for label in reader.tab_labels()))

    def test_run_row_leads_with_phase_and_local_time(self):
        started = datetime(2026, 11, 4, 9, 54, tzinfo=timezone.utc)
        run = tui.reviews.ReviewRun("gsd-review-abc", "live", "06.47", started, self.tmp, [])
        row = tui.run_row(run)
        self.assertTrue(row.startswith(f"06.47  started {started.astimezone():%Y-%m-%d %H:%M}"), row)
        self.assertIn("gsd-review-abc", row)

    async def test_failed_picker_refresh_keeps_app_running(self):
        self.live_run()
        app = self.app()
        async with app.run_test() as pilot:
            await self.wait_for(pilot, lambda: getattr(app.screen, "runs", None))
            picker = app.screen
            with mock.patch.object(tui.reviews, "scan", side_effect=RuntimeError("bad log")):
                await self.wait_for(pilot, lambda: "refresh failed" in picker.title_text)
                self.assertTrue(app.is_running)
                self.assertEqual(len(picker.runs), 1)
            await self.wait_for(pilot, lambda: "refresh failed" not in picker.title_text)

    async def test_failed_reader_refresh_keeps_app_running(self):
        self.live_run()
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            with mock.patch.object(tui.reviews, "refresh", side_effect=RuntimeError("bad log")):
                await self.wait_for(pilot, lambda: "refresh failed" in reader.title_text)
                self.assertTrue(app.is_running)
            await self.wait_for(pilot, lambda: "refresh failed" not in reader.title_text)
            self.assertEqual(reader.title_text, "gsd-cli / 06.47 / live")

    async def test_past_run_shows_reports_and_reviews_md_tab(self):
        self.diagnostics(**{"gsd-review-fable-review.md": "# Fable report\n\nAll good.",
                            "gsd-review-grok-review.err": "grok crashed"})
        (self.phase / "06.47-REVIEWS.md").write_text(REVIEWS_MD, encoding="utf-8")
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            self.assertEqual(reader.title_text, "gsd-cli / 06.47 / past")
            labels = reader.tab_labels()
            self.assertEqual(len(labels), 3)
            self.assertEqual(labels[-1], "REVIEWS.md")
            await self.wait_for(pilot, lambda: "All good." in reader.markdown_source)
            await pilot.press("right")
            await self.wait_for(pilot, lambda: "grok crashed" in reader.markdown_source)
            await pilot.press("right")
            await self.wait_for(pilot, lambda: "Consolidated reviews" in reader.markdown_source)
            await pilot.press("escape")
            await self.wait_for(pilot, lambda: isinstance(app.screen, tui.PickerScreen))

    def past_log(self, session, minute, text):
        start = datetime(2026, 11, 4, 9, minute, tzinfo=timezone.utc)
        return claude_review_log(self.home, self.project, session, start, "claude-fable-5-2", PROMPT,
                                 [{"type": "thinking", "thinking": "log reasoning"},
                                  {"type": "text", "text": text}])

    async def test_l_toggles_report_and_log_on_past_run(self):
        report = "# Fable report\n\nAll good."
        self.diagnostics(**{"gsd-review-fable-review.md": report})
        self.past_log("c1", 49, "Reading the plans first.\n\n" + report)
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await self.wait_for(pilot, lambda: reader.markdown_source == report)
            await pilot.press("l")
            # The log opens with reasoning and tools shown: its text alone is mostly the report.
            await self.wait_for(pilot, lambda: "Reading the plans first." in reader.markdown_source)
            self.assertIn("log reasoning", reader.markdown_source)
            self.assertNotIn("Log matched by time", reader.markdown_source)
            self.assertFalse(reader.follow)
            await pilot.press("r")
            await self.wait_for(pilot, lambda: "log reasoning" not in reader.markdown_source)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: reader.markdown_source == report)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: "log reasoning" in reader.markdown_source)

    async def test_log_opens_at_the_top(self):
        report = "# Fable report\n\nAll good."
        self.diagnostics(**{"gsd-review-fable-review.md": report})
        self.past_log("c1", 49, "Reading the plans first.\n\n" + "\n\n".join(f"Line {i}." for i in range(200)))
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await self.wait_for(pilot, lambda: reader.markdown_source == report)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: "Line 199." in reader.markdown_source)
            await pilot.pause(0.3)
            body = reader.query_one("#reader-body")
            self.assertGreater(body.max_scroll_y, 0)
            self.assertEqual(body.scroll_y, 0)

    async def test_l_without_log_shows_note(self):
        self.diagnostics(**{"gsd-review-fable-review.md": "# Fable report"})
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: reader.markdown_source == (
                "No session log found for fable-review. Claude Code keeps session logs for 30 days; "
                "Codex reviews have none."))

    async def test_unverified_log_shows_note(self):
        self.diagnostics(**{"gsd-review-fable-review.md": "# Fable report"})
        self.past_log("c1", 45, "First attempt.")
        self.past_log("c2", 50, "Second attempt.")
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: "Second attempt." in reader.markdown_source)
            self.assertTrue(reader.markdown_source.startswith(
                "Log matched by time and model; not verified against the report."))

    async def test_l_on_done_live_reviewer_shows_stream(self):
        self.review_config(["fable-review"])
        self.live_run(reports={"fable-review": "# Live report"})
        self.claude_log([{"type": "text", "text": "Live log text"}])
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await self.wait_for(pilot, lambda: reader.markdown_source == "# Live report")
            await pilot.press("l")
            await self.wait_for(pilot, lambda: "Live log text" in reader.markdown_source)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: reader.markdown_source == "# Live report")

    async def test_past_run_logs_matched_once(self):
        self.diagnostics(**{"gsd-review-fable-review.md": "# Fable report",
                            "gsd-review-grok-review.err": "grok crashed"})
        self.past_log("c1", 49, "# Fable report")
        app = self.app()
        with mock.patch.object(tui.reviews, "match_past_logs", wraps=tui.reviews.match_past_logs) as match:
            async with app.run_test() as pilot:
                reader = await self.open_first_run(pilot, app)
                await pilot.press("right")
                await self.wait_for(pilot, lambda: "grok crashed" in reader.markdown_source)
                await pilot.press("left")
                await self.wait_for(pilot, lambda: reader.markdown_source == "# Fable report")
                await pilot.press("r")
                await pilot.press("l")
                await self.wait_for(pilot, lambda: "Log matched" not in reader.markdown_source
                                    and reader.markdown_source != "# Fable report")
                await pilot.pause(0.2)
        self.assertEqual(match.call_count, 1)

    async def test_matching_failure_keeps_report_and_surfaces_on_l(self):
        self.diagnostics(**{"gsd-review-fable-review.md": "# Fable report"})
        app = self.app()
        with mock.patch.object(tui.reviews, "match_past_logs", side_effect=RuntimeError("bad log")):
            async with app.run_test() as pilot:
                reader = await self.open_first_run(pilot, app)
                await self.wait_for(pilot, lambda: reader.markdown_source == "# Fable report")
                self.assertNotIn("refresh failed", reader.title_text)
                await pilot.press("l")
                await self.wait_for(pilot, lambda: "refresh failed" in reader.title_text)
                self.assertTrue(app.is_running)

    async def test_opencode_log_matched_again_on_l(self):
        self.diagnostics(**{"gsd-review-grok-review.md": "# Grok report"})
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: reader.markdown_source.startswith("No session log found"))
            db = self.data / "opencode" / "opencode.db"
            db.parent.mkdir(parents=True)
            conn = opencode_db_fixture(db)
            self.addCleanup(conn.close)
            start = int(datetime(2026, 11, 4, 9, 49, tzinfo=timezone.utc).timestamp() * 1000)
            add_opencode_session(conn, "s1", self.project, {"id": "x-ai/grok-4.7", "providerID": "openrouter"},
                                 start, PROMPT)
            add_part(conn, "s1", "m1", "p1", {"type": "text", "text": "# Grok report"}, start + 1000)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: reader.markdown_source == "# Grok report")
            await pilot.press("l")
            await self.wait_for(pilot, lambda: reader.markdown_source == "# Grok report"
                                and reader.selected in reader.log_tabs)
            self.assertIn("p1", [b.key for b in next(iter(reader.streams.values()))[1].blocks])

    async def test_opencode_2_log_is_found_and_followed(self):
        self.diagnostics(**{"gsd-review-grok-review.md": "# Grok report"})
        db = self.data / "opencode" / "opencode.db"
        db.parent.mkdir(parents=True)
        conn = opencode2_db_fixture(db)
        self.addCleanup(conn.close)
        start = int(datetime(2026, 11, 4, 9, 49, tzinfo=timezone.utc).timestamp() * 1000)
        add_opencode2_session(conn, "s1", self.project, {"id": "x-ai/grok-4.7", "providerID": "openrouter"},
                              start, PROMPT)
        add_opencode2_part(conn, "s1", "m1", 0, {"type": "text", "text": "# Grok report"}, start + 1000)
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: reader.markdown_source == "# Grok report"
                                and reader.selected in reader.log_tabs)
            self.assertIn("m1:0", [b.key for b in next(iter(reader.streams.values()))[1].blocks])

    async def test_reader_switches_to_diagnostics_when_temp_run_disappears(self):
        run = self.live_run("abc123")
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            self.assertEqual(reader.title_text, "gsd-cli / 06.47 / live")
            shutil.rmtree(run)
            self.diagnostics(suffix="abc123", **{"gsd-review-fable-review.md": "# Preserved report"})
            await pilot.pause(0.2)
            await self.wait_for(pilot, lambda: reader.title_text == "gsd-cli / 06.47 / past")
            await self.wait_for(pilot, lambda: "Preserved report" in reader.markdown_source)

    async def test_streams_closed_when_leaving_reader(self):
        self.live_run()
        self.claude_log([{"type": "text", "text": "hello"}])
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await self.wait_for(pilot, lambda: "hello" in reader.markdown_source)
            self.assertEqual(len(reader.streams), 1)
            await pilot.press("escape")
            await self.wait_for(pilot, lambda: isinstance(app.screen, tui.PickerScreen))
            await self.wait_for(pilot, lambda: not reader.streams)

    async def test_opencode_stream_read_on_worker_thread_and_closed(self):
        self.review_config(["grok-review"])
        self.live_run()
        db = self.data / "opencode" / "opencode.db"
        db.parent.mkdir(parents=True)
        conn = opencode_db_fixture(db)
        self.addCleanup(conn.close)
        start = int((datetime.now(timezone.utc) - timedelta(seconds=5)).timestamp() * 1000)
        add_opencode_session(conn, "s1", self.project, {"id": "x-ai/grok-4.7", "providerID": "openrouter"},
                             start, PROMPT)
        add_part(conn, "s1", "m1", "p1", {"type": "text", "text": "Grok finding one"}, start + 1000)
        app = self.app()
        async with app.run_test() as pilot:
            reader = await self.open_first_run(pilot, app)
            await self.wait_for(pilot, lambda: "Grok finding one" in reader.markdown_source)
            add_part(conn, "s1", "m1", "p2", {"type": "text", "text": "Grok finding two"}, start + 2000)
            await self.wait_for(pilot, lambda: "Grok finding two" in reader.markdown_source)
            stream = next(iter(reader.streams.values()))[1]
            self.assertIsNotNone(stream._conn)
            await pilot.press("escape")
            await self.wait_for(pilot, lambda: not reader.streams)
            self.assertIsNone(stream._conn)
            reader = await self.open_first_run(pilot, app)
            await self.wait_for(pilot, lambda: reader.streams)
            stream = next(iter(reader.streams.values()))[1]
        self.assertIsNone(stream._conn)  # closed when the app exits
        self.assertFalse(reader.streams)


if __name__ == "__main__":
    unittest.main()
