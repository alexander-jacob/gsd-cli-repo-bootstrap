# Review TUI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `gsd-cli tui` follows each cross-AI reviewer's findings live while `/gsd-review` runs and reopens past review runs of a phase.

**Architecture:** Two Textual-free domain modules: `gsd_cli/review_streams.py` finds reviewer sessions and reads them incrementally (Claude JSONL, opencode SQLite read-only), and `gsd_cli/reviews.py` discovers review runs (temp run directories, `.review-diagnostics`), assigns reviewers, states and `REVIEWS.md`. `gsd_cli/tui.py` is a Textual app over them; `cli.py` adds a `tui` command that imports Textual lazily.

**Tech Stack:** Python 3.10+, Click, standard library (`sqlite3`, `hashlib`), Textual `>=8.2.8,<9` in a new `tui` extra, unittest run by pytest.

**Spec:** `docs/superpowers/specs/2026-12-02-review-tui-design.md`

## Global Constraints

- Runtime dependencies stay `click>=8.1,<9`, `pydantic>=2,<3`; Textual only in `[project.optional-dependencies] tui = ["textual>=8.2.8,<9"]`.
- `review_streams.py` and `reviews.py` import neither Click nor Textual; `cli.py` imports `gsd_cli.tui` only inside the `tui` command.
- Strictly read-only: no writes anywhere (no launch log, capture, recovery, lock, journal). opencode DB opened only as `sqlite3.connect(f"file:{path}?mode=ro", uri=True)` and queried only on `session`, `message`, `part`.
- Temp root: `Path(os.environ.get("TMPDIR") or "/tmp")`, read at call time.
- Stall window: `STALL = timedelta(minutes=10)`.
- GSD stub markers: `"review did not run: prompt exceeds"`, `"failed or returned empty output"`.
- Missing extra message (exact): `gsd-cli tui needs the tui extra: pipx install 'gsd-workflow-cli[tui]' (or pip install 'gsd-workflow-cli[tui]')`.
- Codex tab copy (exact): `Codex reviews run without a session log; the report appears here when the reviewer finishes.`
- Tests: unittest style, temp files, fake `HOME`/`TMPDIR`/`XDG_DATA_HOME`; run with `python -m pytest -n auto tests`. Python 3.10 and 3.11.
- Commits: imperative subject, body with before/after and why, `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **opencode DB locked, missing, or mid-write** (opencode writing while we read): polling must not raise; the stream keeps its last blocks and retries next tick. → Task 2 test `test_locked_or_missing_db_keeps_last_blocks`.
2. **Claude log line half-written at poll time** (no trailing newline yet): must not be parsed or dropped; it appears once on the next poll when complete. → Task 1 test `test_partial_line_waits_for_newline`.
3. **Run directory deleted between listing and reading** (the workflow's `rm -rf` races the poll): `scan` skips it without raising; an open reader swaps to the diagnostics copy. → Task 3 test `test_run_vanishing_during_scan_is_skipped`, Task 5 test `test_reader_switches_to_diagnostics_when_temp_run_disappears`.
4. **The maintainer's own Claude/opencode sessions, and reviews of other projects running at the same time**: never matched or listed. → Task 3 tests `test_interactive_session_not_matched`, `test_other_project_run_not_listed`.
5. **No `.planning/config.json` or unreadable policy** (fresh checkout): reviewers come from run files alone; nothing crashes. → Task 3 test `test_reviewers_from_files_without_config`.

---

## File Structure

- Create `gsd_cli/review_streams.py`: `Block`, `Candidate`, `prompt_digest`, Claude and opencode candidate discovery and incremental streams.
- Create `gsd_cli/reviews.py`: `Reviewer`, `ReviewRun`, `Listing`, phase lookup, frontmatter parsing, run scanning and states.
- Create `gsd_cli/tui.py`: Textual `ReviewApp`, `PickerScreen`, `ReaderScreen`, `run_tui`.
- Modify `gsd_cli/cli.py`: `tui` command.
- Modify `pyproject.toml`, `.github/workflows/tests.yml` (`.[test,tui]`), `README.md`, `AGENTS.md`, `docs/checks.md`, `CHANGELOG.md`.
- Create `tests/review_fixtures.py`, `tests/test_review_streams.py`, `tests/test_reviews.py`, `tests/test_tui.py`.

---

### Task 1: Claude reviewer sessions and their live stream

**Files:**
- Create: `gsd_cli/review_streams.py`
- Create: `tests/review_fixtures.py`
- Test: `tests/test_review_streams.py`

**Interfaces:**
- Consumes: `sessions.parse_timestamp`, `sessions.prompt_text` (existing).
- Produces:
  - `@dataclass Block: kind: str` (`"text" | "reasoning" | "tool"`), `text: str`, `key: str` (stable id for in-place updates).
  - `@dataclass Candidate: cli: str` (`"claude" | "opencode"`), `session_id: str`, `model: str | None`, `start: datetime` (UTC), `updated: datetime`, `digest: str`, `source: Path` (Claude: the `.jsonl`; opencode: the DB).
  - `prompt_digest(text: str) -> str`: strip, drop one leading line that is exactly `-`, collapse all whitespace runs to one space, sha256 hex.
  - `claude_candidates(git_root: Path, since: datetime) -> list[Candidate]`: logs in `~/.claude/projects/<git_root with [^A-Za-z0-9] → "-">/*.jsonl` whose first `cwd` equals `str(git_root)`, that have a record with `entrypoint == "sdk-cli"`, whose first user prompt passes `sessions.is_review_prompt`, and whose first timestamp is `>= since`. `model` = most common assistant `message.model` excluding `<synthetic>`; `updated` = last timestamp.
  - `class ClaudeStream(path: Path)` with `poll() -> bool` (True when blocks changed), `blocks: list[Block]`, `updated: datetime | None`.
  - Fixture writers in `tests/review_fixtures.py`: `claude_review_log(home, cwd, session_id, start, model, prompt, blocks=()) -> Path` and `append_claude(path, record_or_text, *, newline=True)`.

- [ ] **Step 1: Write the failing tests** in `tests/test_review_streams.py` (`ClaudeStreamTests`, fake `HOME` via `mock.patch.dict(os.environ, ...)` as `tests/test_sessions.py` does):
  - `test_prompt_digest_ignores_leading_dash_and_whitespace`: `prompt_digest("-\n# Cross-AI Plan Review Request\n\nA  b") == prompt_digest("# Cross-AI Plan Review Request\nA b")`.
  - `test_candidates_only_headless_review_sessions_in_root`: three logs in the project (headless review, interactive `entrypoint="cli"` with the review prompt, headless non-review prompt) plus one headless review whose cwd is another directory → exactly one candidate, `cli == "claude"`, `model == "claude-fable-5-2"`.
  - `test_candidates_before_since_are_ignored`.
  - `test_stream_yields_text_reasoning_and_tool_blocks`: assistant records with content `[{"type":"thinking","thinking":"hmm"}]`, `[{"type":"text","text":"Finding 1"}]`, `[{"type":"tool_use","name":"Read","input":{"file_path":"a.py"}}]` → `[b.kind for b in stream.blocks] == ["reasoning","text","tool"]`, tool text contains `Read` and `a.py`.
  - `test_poll_reads_only_appended_records`: poll, append one text record, poll → second poll returns True and one new block; a third poll returns False.
  - `test_partial_line_waits_for_newline` (Review Focus 2): append half a JSON line without newline → poll adds nothing; append the rest with newline → exactly one new block.

- [ ] **Step 2: Run** `python -m pytest -n auto tests/test_review_streams.py` → FAIL (`ModuleNotFoundError: gsd_cli.review_streams`).

- [ ] **Step 3: Implement** `Block`, `Candidate`, `prompt_digest`, `claude_candidates`, `ClaudeStream` in `gsd_cli/review_streams.py`. `ClaudeStream` keeps a byte offset, reads from it in binary, parses only up to the last `\n`, and advances the offset by the bytes consumed. Tool block text: `f"{name} {first input value}"` truncated to 120 chars. `Block.key` = `f"{record uuid or line offset}:{index}"`.

- [ ] **Step 4: Run** `python -m pytest -n auto tests/test_review_streams.py` → PASS.

- [ ] **Step 5: Commit** `Read Claude reviewer sessions incrementally` (files above).

---

### Task 2: opencode reviewer sessions and their live stream

**Files:**
- Modify: `gsd_cli/review_streams.py`
- Modify: `tests/review_fixtures.py`
- Test: `tests/test_review_streams.py`

**Interfaces:**
- Consumes: `Block`, `Candidate`, `prompt_digest` (Task 1).
- Produces:
  - `opencode_db() -> Path`: `Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "opencode" / "opencode.db"`.
  - `opencode_candidates(git_root: Path, since: datetime, db: Path | None = None) -> list[Candidate]`: sessions with `directory == str(git_root)`, `parent_id IS NULL`, `time_created >= since` (ms epoch), whose first `text` part (by `time_created`) passes `sessions.is_review_prompt`. `model` = `f"{providerID}/{id}"` from the `session.model` JSON (e.g. `openrouter/x-ai/grok-4.7`); `digest` from that first text part; `updated` = `session.time_updated`. Returns `[]` when the DB is missing or any `sqlite3.Error` occurs.
  - `class OpencodeStream(db: Path, session_id: str)` with the same `poll()`, `blocks`, `updated` as `ClaudeStream`.
  - Fixture: `opencode_db_fixture(path) -> sqlite3.Connection` creating only `session(id, directory, parent_id, model, time_created, time_updated)`, `message(id, session_id, time_created, time_updated, data)`, `part(id, message_id, session_id, time_created, time_updated, data)`; helpers `add_opencode_session(conn, sid, directory, model, created_ms, prompt)`, `add_part(conn, sid, message_id, part_id, data, t_ms, role="assistant")`.

- [ ] **Step 1: Write the failing tests** (`OpencodeStreamTests`):
  - `test_candidates_match_directory_and_review_prompt`: review session in the project, a non-review session in the project, a review session in another directory, a child session (`parent_id` set) → one candidate, `model == "openrouter/x-ai/grok-4.7"`.
  - `test_stream_skips_prompt_and_reads_assistant_parts`: user message text part (prompt), assistant parts `reasoning`, `text`, `tool` (`{"type":"tool","tool":"read","state":{"status":"completed","input":{"filePath":"a.py"}}}`), and a `step-start` part → kinds `["reasoning","text","tool"]`.
  - `test_updated_text_part_replaces_in_place`: poll, update the same part id's `data.text` and `time_updated` → poll True, same number of blocks, last block text is the new text.
  - `test_db_is_opened_read_only`: after polls, an attempted `INSERT` through `stream`'s connection raises `sqlite3.OperationalError` (expose the connection as `stream._conn` for this test only), and the DB file's mtime is unchanged.
  - `test_locked_or_missing_db_keeps_last_blocks` (Review Focus 1): poll once, then make queries raise (`os.replace` the DB with a non-SQLite file, or delete it) → `poll()` returns False, does not raise, `blocks` unchanged; `opencode_candidates` on a missing DB returns `[]`.

- [ ] **Step 2: Run** `python -m pytest -n auto tests/test_review_streams.py` → new tests FAIL.

- [ ] **Step 3: Implement** in `gsd_cli/review_streams.py`. `OpencodeStream.poll` selects `part` rows joined to `message` for the session with `part.time_updated > last_seen`, keeps only parts whose message `data.role == "assistant"`, maps `text`→text, `reasoning`→reasoning, `tool`→`f"{tool} {status} {first input value}"`, ignores other types, and replaces by part id. Reconnect on the next poll after any `sqlite3.Error`.

- [ ] **Step 4: Run** `python -m pytest -n auto tests/test_review_streams.py` → PASS.

- [ ] **Step 5: Commit** `Read opencode reviewer sessions read-only`.

---

### Task 3: Live review runs, reviewers and states

**Files:**
- Create: `gsd_cli/reviews.py`
- Modify: `tests/review_fixtures.py`
- Test: `tests/test_reviews.py`

**Interfaces:**
- Consumes: `Candidate`, `prompt_digest`, `claude_candidates`, `opencode_candidates` (Tasks 1–2); `config.git(root, *args)`; `config.read_json`.
- Produces:
  - `@dataclass Reviewer: name: str`, `cli: str | None`, `model: str | None`, `state: str` (`"waiting" | "running" | "stalled" | "done" | "failed"`), `report: Path | None`, `error: Path | None`, `candidate: Candidate | None = None`.
  - `@dataclass ReviewRun: key: str` (e.g. `gsd-review-kgzir0tp`), `kind: str` (`"live" | "stale" | "past"`), `phase: str | None`, `started: datetime`, `directory: Path`, `reviewers: list[Reviewer]`, `reviews_md: Path | None = None`.
  - `temp_root() -> Path`; `git_root(root: Path) -> Path` (`git rev-parse --show-toplevel`, fallback `root`).
  - `scan_live(root: Path, now: datetime | None = None) -> list[ReviewRun]`: runs of `kind` `"live"` or `"stale"`, newest first.
  - `refresh(run: ReviewRun, root: Path, now: datetime | None = None) -> ReviewRun`: re-evaluates one temp run; returns it with `kind="past"` content swapped in (Task 4's `past_run_for`) when the directory is gone.
  - Fixture: `temp_run(tmpdir, suffix, *, prompt, plan_ids, reports={}, errors={}, lane_results={}) -> Path` writing `gsd-review-prompt.md`, `.plans-manifest.md` (`- 06.47-01` lines), `gsd-review-<name>.md/.err`, `gsd-review-lane-result-<name>.json`.

Rules (from the spec, exact):
- Temp run candidates: `temp_root().glob("gsd-review-*")` directories containing `gsd-review-prompt.md`. Any `OSError` while reading one skips it.
- `started` = mtime of `.plans-manifest.md`, else of `gsd-review-prompt.md`.
- Phase = plan IDs from `.plans-manifest.md` lines `- <id>`, phase = `id.rsplit("-", 1)[0]` of the first ID.
- Expected reviewers: `review.default_reviewers` from `<root>/.planning/config.json` plus names with any `gsd-review-<name>.md/.err` or `gsd-review-lane-result-<name>.json`, kept only if in `review.reviewer_instances`; when the config is missing/unreadable, keep file-derived names whose suffix is `-review`. CLI from `reviewer_instances`; model from the lane result `model.value`, else `reviewer_instances`.
- Matching: candidates from both CLIs with `since = started - 1 minute` and `digest == prompt_digest(prompt file)`; assign to the reviewer with the same `cli` and a model that is equal after stripping a trailing ` (…)` suffix; if several reviewers fit, assign by candidate start order to reviewers in expected order.
- Ownership: a run belongs to the project if any candidate matched, or every plan ID has `<root>/.planning/phases/<phase>-*/<id>-PLAN.md`.
- Reviewer state: report with a stub marker → failed; lane result `ok: false` → failed; report → done; lane result without report → failed; candidate updated within `STALL` → running; candidate older → stalled; else waiting.
- Run kind: `"live"` if any reviewer is waiting or running and the newest of (file mtimes in the directory, matched candidates' `updated`) is within `STALL`; otherwise `"stale"`.

- [ ] **Step 1: Write the failing tests** (`LiveRunTests`, fake `HOME`, `TMPDIR`, `XDG_DATA_HOME`; a temp Git project with `.planning/config.json` holding `review` with `reviewer_instances` fable/grok/gemini/astra and `default_reviewers` `["fable-review","grok-review","gemini-review"]`):
  - `test_live_run_lists_expected_reviewers_with_states`: run with a Claude candidate updated now (fable running), `gsd-review-grok-review.md` + ok lane result (done), gemini nothing (waiting) → one run, `kind == "live"`, states `{"fable-review":"running","grok-review":"done","gemini-review":"waiting"}`, `phase == "06.47"`.
  - `test_stub_report_and_failed_lane_are_failed`.
  - `test_same_cli_and_model_assigned_by_start_order`: two opencode reviewers configured with the same model → earlier candidate to the first expected name.
  - `test_interactive_session_not_matched` (Review Focus 4): interactive Claude session with the same prompt text → fable stays waiting.
  - `test_other_project_run_not_listed` (Review Focus 4): run whose candidates are in another directory and whose plan IDs do not exist here → `scan_live` returns `[]`.
  - `test_quiet_run_is_stale`: no file or session activity for 11 minutes → `kind == "stale"`; a matched candidate last updated 11 minutes ago → `stalled`.
  - `test_unrelated_gsd_review_files_ignored`: `gsd-review-source-grounding.md` not a reviewer.
  - `test_reviewers_from_files_without_config` (Review Focus 5): no `.planning/config.json` → reviewers derived from `gsd-review-*-review.md` names; no exception.
  - `test_run_vanishing_during_scan_is_skipped` (Review Focus 3): patch the per-run reader to raise `FileNotFoundError` for one run → other runs still returned.

- [ ] **Step 2: Run** `python -m pytest -n auto tests/test_reviews.py` → FAIL.
- [ ] **Step 3: Implement** the interfaces above in `gsd_cli/reviews.py` (for now `refresh` re-evaluates only existing directories; Task 4 adds the hand-over).
- [ ] **Step 4: Run** `python -m pytest -n auto tests/test_reviews.py tests/test_review_streams.py` → PASS.
- [ ] **Step 5: Commit** `Find live review runs and their reviewers`.

---

### Task 4: Past runs, REVIEWS.md attribution and phase lookup

**Files:**
- Modify: `gsd_cli/reviews.py`
- Modify: `tests/review_fixtures.py`
- Test: `tests/test_reviews.py`

**Interfaces:**
- Consumes: Task 3 types and rules.
- Produces:
  - `normalise_phase(phase: str) -> str`: first dot-separated component zero-padded to 2 (`"7"→"07"`, `"6.9"→"06.9"`, `"06.47"` unchanged).
  - `current_phase(root: Path) -> str | None`: `current_phase:` from the frontmatter of `.planning/STATE.md` (quotes stripped).
  - `phase_dir(root: Path, phase: str) -> Path | None`: first directory matching `.planning/phases/<normalised>-*` or `.planning/phases/<normalised>`.
  - `frontmatter(text: str) -> dict`: parses the leading `---` block: `key: scalar` (quotes stripped), `key: [a, b]` lists, and one level of indented `key:` maps. No YAML dependency.
  - `past_runs(root: Path, phase: str) -> list[ReviewRun]`: subdirectories of `<phase_dir>/.review-diagnostics/` named `<YYYYmmddTHHMMSSZ>-gsd-review-XXXXXX`, newest first, `kind="past"`, `started` parsed from the stamp, `key` = the part after the first `-`.
  - `past_run_for(root: Path, key: str, phase: str | None) -> ReviewRun | None`.
  - `@dataclass Listing: phase: str | None`, `fell_back: bool`, `live: list[ReviewRun]`, `stale: list[ReviewRun]`, `past: list[ReviewRun]`.
  - `scan(root: Path, phase: str | None = None, now: datetime | None = None) -> Listing`: `phase` defaults to `current_phase(root)`; if that phase has no past runs, use the phase whose diagnostics hold the newest stamp and set `fell_back=True`.

Rules:
- Past reviewers: `reviewer_instances` names (or `*-review` without config) with a preserved `.md` or `.err`. State: failed if the `.md` has a stub marker or only `.err` exists, else done. Model: preserved lane result → `REVIEWS.md` `models:` entry when `REVIEWS.md` belongs to this run → `None`. Never from today's policy.
- `REVIEWS.md` = `<phase_dir>/*-REVIEWS.md`; its time = frontmatter `reviewed_at`, else mtime. **Plan call (refines the spec):** the diagnostics stamp is taken at cleanup, *after* `REVIEWS.md` is written (observed: stamp `09:54:52Z`, `reviewed_at 09:54:52.86`), so "newest stamp not later than `reviewed_at`" can miss by seconds. Attach to the past run whose stamp is nearest to `reviewed_at`, only if within 1 hour; ties → newest. A live run gets it when its time is later than `run.started`.
- `refresh` on a vanished temp directory returns `past_run_for(...)` with the reviewers' `model` and `cli` carried over from the live run when the past run lacks them; if no diagnostics copy exists yet, keep the old run with `kind="stale"`.

- [ ] **Step 1: Write the failing tests** (`PastRunTests`, `PhaseTests`):
  - `test_normalise_phase` for `7`, `6.9`, `06.47`.
  - `test_current_phase_from_state_frontmatter` (`current_phase: 7` and `current_phase: "06.47"`).
  - `test_frontmatter_parses_lists_and_maps`: the `REVIEWS.md` header from the spec's example (`reviewers: [fable-review, grok-review, gemini-review]`, `models:` map with quoted values) → `fm["models"]["grok-review"] == "openrouter/x-ai/grok-4.7 (reasoning=high)"`.
  - `test_past_runs_newest_first_with_states`: two diagnostics dirs; one with a stub `.md` → failed.
  - `test_reviews_md_attached_to_nearest_run`: stamps `09:15:02Z`, `09:54:52Z`; `reviewed_at: 2026-11-04T09:54:52.865+00:00` → only the second has `reviews_md`, and its models come from the frontmatter.
  - `test_reviews_md_older_than_hour_not_attached`.
  - `test_past_models_never_from_policy`: no lane result, no attached `REVIEWS.md` → `model is None` even though the policy names one.
  - `test_scan_falls_back_to_latest_reviewed_phase`: `STATE.md` says phase 7 with no diagnostics; phase `06.47` has some → `listing.phase == "06.47"`, `fell_back is True`.
  - `test_refresh_hands_over_to_diagnostics`: temp run with a Claude candidate; delete the temp dir, create the matching diagnostics dir → `refresh` returns `kind == "past"`, same `key`, fable `model` carried over.

- [ ] **Step 2: Run** `python -m pytest -n auto tests/test_reviews.py` → new tests FAIL.
- [ ] **Step 3: Implement** the interfaces above in `gsd_cli/reviews.py`.
- [ ] **Step 4: Run** `python -m pytest -n auto tests` → PASS.
- [ ] **Step 5: Commit** `List past review runs of a phase`.

---

### Task 5: Textual TUI, `gsd-cli tui` command, packaging and docs

**Files:**
- Create: `gsd_cli/tui.py`
- Modify: `gsd_cli/cli.py` (new command after `sessions_command`)
- Modify: `pyproject.toml`, `.github/workflows/tests.yml`, `README.md` (Inspection section: `gsd-cli tui` and `pip install -e '.[test,tui]'`), `AGENTS.md` (module list: `reviews.py`, `review_streams.py`, `tui.py`; command list: `gsd-cli tui [--phase PHASE]`, read-only, needs the `tui` extra; dev install `.[test,tui]`), `docs/checks.md` (table row: `tui [--phase PHASE]` | live and past cross-AI reviews | Read-only; needs the `tui` extra), `CHANGELOG.md` (Unreleased: Added `gsd-cli tui`)
- Test: `tests/test_tui.py`, `tests/test_gsd_cli.py`

**Interfaces:**
- Consumes: `scan`, `refresh`, `Listing`, `ReviewRun`, `Reviewer` (Tasks 3–4); `ClaudeStream`, `OpencodeStream` (Tasks 1–2).
- Produces:
  - `run_tui(root: Path, phase: str | None) -> None`.
  - `class ReviewApp(App[None])(root: Path, phase: str | None, *, interval: float = 1.0)`; `PickerScreen`; `ReaderScreen(run: ReviewRun)`.
  - `short_model(value: str | None) -> str`: drop a trailing ` (…)` and everything up to the last `/` (`"openrouter/x-ai/grok-4.7 (reasoning=high)" → "grok-4.7"`).
  - CLI: `gsd-cli tui [--phase PHASE]`.

Behaviour (spec, exact):
- Picker title `gsd-cli / Reviews · phase <phase>`; when `fell_back`, add `(no reviews for phase <current>; showing <phase>)`. Groups in order `Live`, `Not cleaned up`, `Past runs · <phase>`; empty: `No review runs found for this project.` Live rows show each reviewer's short name and a state glyph. Enter opens the reader; picker refreshes every `interval`.
- Reader title `gsd-cli / <phase> / <live|not cleaned up|past>`. One tab per reviewer labelled `<name> · <short_model>` plus state, then a `REVIEWS.md` tab when `run.reviews_md` is set. Body: Markdown in a scroll container.
- Tab content: `report` when the reviewer is done or failed (or for past runs; `.err` text when there is no report); otherwise the stream for its `candidate` (`ClaudeStream` / `OpencodeStream`), text blocks only, reasoning and tool blocks dimmed when `r` is on; Codex reviewer without report → the exact Codex copy; waiting → `Waiting for <name> to start.`
- Every `interval` while a live or stale run is open: `refresh(run)`, poll the selected reviewer's stream, re-render if changed. Follow mode on by default: scroll to end after re-render; scrolling up turns it off; `f` turns it on and scrolls to end.
- Keys: `←/→` previous/next tab, `r` reasoning/tools, `f` follow, `escape` back, `q` and `ctrl+c` quit.
- `cli.py`: `root = config.discover()`; then `try: from . import tui except ImportError: raise click.ClickException(<missing extra message>)`; then `tui.run_tui(root, phase)`. `gsd_cli/tui.py` imports `textual` at module top, so a missing Textual surfaces as that `ImportError`.

- [ ] **Step 1: Write the failing tests.**
  - `tests/test_gsd_cli.py`, `test_tui_without_textual_explains_extra`: put a directory with `textual/__init__.py` containing `raise ImportError("blocked")` first on `PYTHONPATH`, run `gsd-cli tui` via `run_launcher` in the test project → returncode 1, stderr contains the exact missing-extra message.
  - `tests/test_gsd_cli.py`, `test_tui_outside_project_fails`: run in an empty temp dir → returncode 1, `No GSD project found` in stderr.
  - `tests/test_tui.py` (`@unittest.skipUnless(importlib.util.find_spec("textual"), "tui extra not installed")`, `unittest.IsolatedAsyncioTestCase`, fixtures from `tests/review_fixtures.py`, `ReviewApp(..., interval=0.05)`, `async with app.run_test() as pilot`):
    - `test_short_model`.
    - `test_picker_groups_live_stale_and_past`: rendered text contains `Live`, `Not cleaned up`, `Past runs · 06.47` in that order.
    - `test_reader_tabs_and_live_text_follow`: open the live run → tab labels include `fable-review · claude-fable-5-2`; append a Claude text record `Finding: missing index` → after `await pilot.pause(0.2)` the body contains it.
    - `test_reasoning_hidden_until_r`: a thinking block `secret thought` absent, then present after `pilot.press("r")`.
    - `test_codex_reviewer_shows_copy`: an `astra-review` (cli codex) without report → exact Codex copy.
    - `test_past_run_shows_reports_and_reviews_md_tab`.
    - `test_reader_switches_to_diagnostics_when_temp_run_disappears` (Review Focus 3): delete the temp dir and create the diagnostics copy → after a pause the title says `past` and the report text shows; no exception.
- [ ] **Step 2: Run** `python -m pytest -n auto tests/test_tui.py tests/test_gsd_cli.py` → FAIL (with `pip install -e '.[test,tui]'` done first).
- [ ] **Step 3: Implement** `gsd_cli/tui.py` (follow `../x-review/xreview/tui.py` `PickerScreen`/`ReaderScreen` structure and its `set_interval` polling), the `tui` command, the `tui` extra, CI install `'.[test,tui]'`, and the docs listed above.
- [ ] **Step 4: Run** `python -m pytest -n auto tests` → PASS. Then in a scratch venv with only `pip install .` run `gsd-cli tui` in a project → exits 1 with the missing-extra message; `gsd-cli status` still works.
- [ ] **Step 5: Manual check** in a real managed project (`../django-crud-views`): `gsd-cli tui` lists past runs of the latest reviewed phase; open one, tabs show reports and `REVIEWS.md`; `q` quits. Note results in the PR.
- [ ] **Step 6: Commit** `Add gsd-cli tui for following cross-AI reviews`.

---

### Task 6: Session logs for finished reviewers (`l` toggle)

Spec: the 2026-12-02 addendum at the end of the design.

**Files:**
- Modify: `gsd_cli/reviews.py`, `gsd_cli/tui.py`, `README.md` (one line on `l`), `CHANGELOG.md` (extend the Unreleased entry)
- Test: `tests/test_reviews.py`, `tests/test_tui.py`

**Interfaces:**
- Consumes: `claude_candidates`/`opencode_candidates(git_root, since, until=...)`, `ClaudeStream`, `OpencodeStream`, `past_runs`, `same_model`, `git_root`.
- Produces:
  - `Reviewer.log_verified: bool | None = None` (None: no log; True: single candidate or report found in its text; False: newest of several, unverified).
  - `match_past_logs(root: Path, run: ReviewRun, previous: datetime | None) -> ReviewRun`: sets `candidate` and `log_verified` on each reviewer of a past run (window `previous` or `run.started - 2h` → `run.started`).
  - `stream_text(stream) -> str`: assistant text blocks joined, for the containment check (whitespace-normalised comparison with the report).

Exact copy:
- `No session log found for <name>. Claude Code keeps session logs for 30 days; Codex reviews have none.`
- `Log matched by time and model; not verified against the report.`

- [ ] **Step 1: Failing tests**
  - `test_past_run_matches_single_session_per_reviewer`: two past runs (stamps 09:42, 09:54); Claude and opencode review sessions at 09:49 → the 09:54 run's reviewers get them, `log_verified is True`; sessions at 09:29 go to the 09:42 run.
  - `test_retry_picks_session_containing_report`: two Gemini sessions in one window; only the earlier one's text contains the report → it is chosen, verified.
  - `test_no_containing_session_takes_newest_unverified` → `log_verified is False`.
  - `test_codex_and_missing_logs_have_no_candidate` → `candidate is None`, `log_verified is None`.
  - TUI: `test_l_toggles_report_and_log_on_past_run` (report text shown, `l` → log text, `l` → report); `test_l_without_log_shows_note` (exact copy); `test_unverified_log_shows_note`; `test_l_on_done_live_reviewer_shows_stream`.
- [ ] **Step 2: Run** `python -m pytest -n auto tests/test_reviews.py tests/test_tui.py` → new tests FAIL.
- [ ] **Step 3: Implement.** Matching runs in the TUI worker once when a past run is opened (cache per run key), never per tick. `l` is a reader binding shown in the footer as `l log/report`; per-tab view state; reasoning toggle `r` applies to the log view.
- [ ] **Step 4: Run** the full suite → PASS (2 known environmental DiscoverTests failures aside). Measure read-only on `../django-crud-views`: `past_runs` + `match_past_logs` for phase 06.9 and 06.55 — report per-reviewer `(name, candidate start, log_verified)` and the time.
- [ ] **Step 5: Commit** `Show finished reviewers' session logs with l`.
