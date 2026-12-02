# `gsd-cli tui`: watch cross-AI reviews as they arrive

Status: draft for approval, 2026-12-02.

## Intent

While `/gsd-review` runs, the maintainer wants to read what each external
reviewer is finding *as it arrives*, not wait for `REVIEWS.md`. Afterwards
they want to go back to earlier review runs of the same phase and reread what
each reviewer said. `gsd-cli tui`, run inside a gsd-cli managed project, opens
a Textual TUI that does both, modelled on `xreview tui` in the sibling
`x-review` project.

## Goals

- A picker of review runs for the project: live runs first, then past runs
  of the current phase.
- A reader per run with one tab per reviewer, labelled by reviewer name and
  model (e.g. `fable-review · claude-fable-5-2`), following that reviewer's
  text live; a status line showing each reviewer as waiting, running, done,
  failed or stalled.
- Past runs show each reviewer's final report, plus the phase's `REVIEWS.md`.
- Installed only through an optional extra: `pipx install 'gsd-workflow-cli[tui]'`.

## Non-goals

- Starting, stopping or retrying reviews. gsd-cli never spawns reviewers.
- Editing anything: the TUI is strictly read-only, like `status` and `sessions`.
- Consolidating or deduplicating findings across reviewers.
- `--json` output or a scriptable text command (approach B, possible later on
  the same domain module).
- Live text for Codex reviewers (see Constraints).

## Anti-goals

- Mixing the reviewers' streams into one interleaved log: that is exactly
  what makes findings hard to read.
- Showing the maintainer's own Claude or opencode sessions as reviewers.
- Touching anything in opencode's database beyond the session, message and
  part tables (it also stores accounts and credentials).
- Making Textual a core dependency.

## How GSD reviews work today (facts the design rests on)

- `/gsd-review` (`~/.claude/gsd-core/workflows/review.md`) creates one run
  directory per run: `mktemp -d "${TMPDIR:-/tmp}/gsd-review-XXXXXX"`. It holds
  `gsd-review-prompt.md` (the exact prompt every reviewer receives on stdin),
  `.plans-manifest.md` (plan IDs such as `06.47-01`, whose prefix is the
  phase), `gsd-review-lanes.json` (lanes by CLI: `claude`, `codex`,
  `opencode`), and per reviewer `gsd-review-<reviewer>.md` (report),
  `gsd-review-<reviewer>.err` and `gsd-review-lane-result-<reviewer>.json`
  (`{"slug","ok","stubbed","model":{"value","source"}}`). The run may hold
  other helper files; ignore them.
- Reviewers run through Node `spawnSync`; the `.md` appears only when that
  reviewer exits. Nothing in the run directory streams.
- At the end the workflow copies reports and non-empty `.err` files to
  `{phase_dir}/.review-diagnostics/<UTC stamp>-gsd-review-XXXXXX/` and deletes
  the run directory. If preservation fails, the run directory is left behind.
  Abandoned runs also leave directories behind (several exist in `/tmp` today).
- The consolidated result is `{phase_dir}/{phase}-REVIEWS.md`, overwritten
  per review run.
- Reviewer names and models come from the project policy: each runtime's
  `review.reviewer_instances` (`name → {cli, model}`) and
  `review.default_reviewers`. The runtime that started the review is the one
  whose session runs `/gsd-review`.
- Live sources per reviewer CLI:
  - **Claude** (`claude --model M --effort E -p -`, cwd = repo root): a
    session log `~/.claude/projects/<root with non-alphanumerics → "-">/<uuid>.jsonl`,
    appended per message. `gsd_cli/sessions.py` already reads these and
    recognises reviewers (`entrypoint == "sdk-cli"` and a first prompt
    starting with `# Cross-AI Plan Review Request`, after a leading `-`).
  - **opencode** (`opencode run --model M ... --format json -`): SQLite
    `~/.local/share/opencode/opencode.db` (WAL). `session` has `directory`,
    `model`, `time_created`, `time_updated`; `part` rows
    (`session_id`, `time_created`, `time_updated`, `data` JSON with `type` of
    `text`, `reasoning`, `tool`, `step-start`, ...) are written and updated as
    the model produces output. The first `text` part is the prompt.
  - **Codex** (`codex exec --ephemeral ... -o FILE -`): `--ephemeral` writes no
    session file; only the final report appears. No live text is possible
    without a change in GSD itself.

## Constraints

- AGENTS.md: runtime dependencies are Click, Pydantic and the standard
  library. Textual goes in a new `tui` extra, pinned as x-review does
  (`textual>=8.2.8,<9`).
- Domain logic usable without Click or Textual; Click stays at the CLI
  boundary.
- Python 3.10 and 3.11, POSIX.
- Read-only: open opencode's database with `file:...?mode=ro` URIs; never
  write lock, journal, logs or config. No capture or recovery.
- Tests: unittest style, temporary files, no real credentials or paid calls.

## Approaches considered

- **A. Textual TUI as an optional `tui` extra (picked).** Tabs per reviewer
  and Markdown rendering; same stack and key habits as `xreview tui`; core
  install unchanged. Cost: one more install variant to test and document.
- B. A dependency-free `gsd-cli reviews --follow` text command. No tabs or
  Markdown; following all reviewers at once recreates the interleaved log.
- C. Textual as a required dependency. Simplest install, but breaks the
  dependency rule and burdens everyone who never opens the TUI.

The maintainer chose A.

## Design

### Command

`gsd-cli tui [--phase PHASE]`

- Resolves the project root the same way `status` and `sessions` do. Outside
  a project: the usual project-not-found error.
- If `textual` is not importable: exit nonzero with
  `gsd-cli tui needs the tui extra: pipx install 'gsd-workflow-cli[tui]'`
  (or `pip install 'gsd-workflow-cli[tui]'`). Textual is imported lazily inside
  the command so every other command works without it.
- `--phase` selects the phase for past runs; default is `current_phase` from
  `.planning/STATE.md` frontmatter. Live runs are always shown whatever their
  phase.
- `q` / `ctrl+c` quit.

### Domain module `gsd_cli/reviews.py` (no Textual, no Click)

- **Run discovery.**
  - *Live candidates*: directories `gsd-review-*` in `${TMPDIR:-/tmp}` that
    contain `gsd-review-prompt.md`.
  - *Past runs*: subdirectories of `{phase_dir}/.review-diagnostics/`, newest
    first by their stamp, with the phase's `REVIEWS.md`.
- **Belongs to this project.** A temp run belongs to the project when at least
  one of its reviewers is matched to a session whose cwd/directory is the
  project root (below), or, before any reviewer has started, when its
  `.plans-manifest.md` plan IDs exist as `*-PLAN.md` in this project's phase
  directories. Unmatched runs are not listed.
- **Sessions from other checkouts.** `/tmp` is shared by every checkout of the
  repository, so a temp run can come from a sibling checkout (a workspace
  clone or worktree) whose sessions are logged under that checkout's
  directory. A temp run's reviewers are therefore matched against sessions
  from any directory whose prompt digest equals the run's; the digest proves
  the match. Ownership still needs a session in this checkout or this
  project's plans, so another project's runs stay unlisted.
- **Phase of a run**: the common prefix of the plan IDs in
  `.plans-manifest.md`; past runs take it from their phase directory.
- **Expected reviewers** (builder-check answer, my call): the effective
  `.planning/config.json` `review.default_reviewers` (gsd-cli materialises the
  launching runtime's review block there, so it reflects the runtime that
  started the review), plus any name that has a `gsd-review-<name>.md`, `.err`
  or `lane-result` file in the run (covers explicit `/gsd-review` flags).
  Only names present in `review.reviewer_instances` count as reviewers; other
  `gsd-review-*.md` files (e.g. `gsd-review-source-grounding.md`, prompt and
  plan copies) are ignored. `gsd-review-lanes.json` lists lanes by CLI
  (`claude`, `opencode`), not by reviewer, and is not used to enumerate
  reviewers. CLI per name comes from `reviewer_instances`; model from the
  lane-result file when present, else from `reviewer_instances`.
- **Matching a reviewer to its live session.** Candidates are reviewer
  sessions (Claude: headless with the review prompt; opencode: first `text`
  part starting with the review prompt) in the project root, started no
  earlier than the run directory's creation time. A candidate matches the run
  when its prompt text equals `gsd-review-prompt.md` (compare a hash of the
  normalised text: strip the leading `-` line Claude records). It matches the
  reviewer whose CLI and model agree (Claude model from assistant records;
  opencode from `session.model` / message `providerID/modelID`). If two
  reviewers share CLI and model, assign by start order.
- **Reviewer state**: `done` when its `.md` exists and the lane result has
  `ok: true`; `failed` when the lane result says not ok, or the `.md` is a GSD
  stub (`review did not run: prompt exceeds` / `failed or returned empty
  output`); `running` when matched and its source was updated within the
  stall window; `stalled` when matched but not updated within it; `waiting`
  otherwise. Stall window: 10 minutes (builder may make it a constant).
  GSD redirects each lane's output into its lane-result file, so the shell
  creates that file empty when the lane starts; an empty or not-yet-valid
  lane-result file means the lane is in progress: `running` (matched or not)
  until 60 minutes after the file's mtime, then `stalled`. Only a parsed lane
  result with `ok: false`, or a valid one without a report, is `failed`.
- **A run is live** while its temp directory exists, any reviewer is
  `waiting` or `running`, and something in it moved within the stall window:
  a file in the run directory or a matched session was updated, or a lane
  is in progress (for up to 60 minutes; Codex lanes write nothing else until
  they exit). Lanes run
  sequentially by default, so a `waiting` reviewer is normal while another
  runs. A temp directory with no activity in the stall window, or whose
  reviewers are all done, failed or stalled, is listed as "Not cleaned up"
  (my call: shown, not hidden, since it may hold the only copy of a report).
- **Incremental readers.** Claude: remember the byte offset of the JSONL and
  parse only new complete lines. opencode: query `part` rows for the session
  with `time_updated` greater than the last seen value, replacing updated parts
  by id (text parts grow in place). Each reader yields an ordered list of
  blocks: `text` (assistant prose), `reasoning`, `tool` (one-line summary).
- **Past runs** read only the preserved files; no session lookups. Reviewers
  are the `reviewer_instances` names with a preserved `.md` or `.err`. Model
  labels (my call, in order): the preserved lane-result file (some GSD
  versions keep it), else the `models:` frontmatter of `REVIEWS.md` when that
  file belongs to this run (below), else the name alone. Never label a past
  run from today's policy. State: `failed` when the `.md` is a GSD stub or only
  an `.err` exists, otherwise `done`.
- **Which run `REVIEWS.md` belongs to** (my call): the file is overwritten per
  run, so it is attached only to the run whose stamp is the newest one not
  later than its frontmatter `reviewed_at` (fallback: file mtime). A live run
  gets the `REVIEWS.md` tab only once the file's `reviewed_at`/mtime is later
  than the run directory's creation time.
- **Live → past hand-over**: when the temp directory disappears, the reader
  keeps the labels and states it already knew in memory and swaps the content
  source to the matching `.review-diagnostics` run.
- **Project and phase lookup** (my calls): match sessions against the Git
  top-level of the project (what GSD uses as the reviewer's cwd), which equals
  the project root in supported layouts. A phase is found by globbing
  `.planning/phases/<phase>-*` after normalising padding (`7` ↔ `07`); archived
  milestones and workstreams are out of scope. If the current phase has no
  review runs, the picker defaults to the most recently reviewed phase and
  says so.

### TUI `gsd_cli/tui.py`

```
gsd-cli / Reviews · phase 06.47
──────────────────────────────────
 Live
 > 06.47  started 14:02  fable ●  grok ✓  gemini ●
 Not cleaned up
   06.42  started Nov 21 19:46
 Past runs · 06.47
   2026-11-21 19:46  3 reviewers
   2026-11-21 09:27  3 reviewers
──────────────────────────────────
 ↑↓ select  enter open  q quit
```

```
gsd-cli / 06.47 / live
 fable-review · claude-fable-5-2 ● running │ grok-review · grok-4.7 ✓ done │ gemini-review · gemini-4-argon ● running │ REVIEWS.md
──────────────────────────────────────────────────────────────────────
 (Markdown of the selected reviewer's text so far, following the end)
──────────────────────────────────────────────────────────────────────
 ←→ reviewer  r reasoning/tools  f follow  esc back  q quit
```

- Picker screen like xreview's `PickerScreen`: groups as sketched; enter
  opens the reader.
- Reader screen: `Tabs` for reviewers (plus `REVIEWS.md` for past runs, and
  for a live run once it exists), a scrollable Markdown body.
- Polls every second (as xreview does with `set_interval(1, ...)`) while a
  live run is open; the picker refreshes on the same tick.
- Follow mode on by default: the body sticks to the end while new text
  arrives; scrolling up pauses following, `f` resumes.
- `r` toggles showing reasoning and tool blocks (dimmed) alongside the text;
  default shows assistant text only.
- When the run finishes, a reviewer's tab switches from its live stream to its
  final report `.md`.
- Codex reviewers: the tab says "Codex reviews run without a session log; the
  report appears here when the reviewer finishes."
- Once the workflow deletes the temp run directory, an open live reader
  switches to the matching `.review-diagnostics` run (same `gsd-review-XXXXXX`
  suffix) instead of erroring.

### Packaging, docs, tests

- `pyproject.toml`: `tui = ["textual>=8.2.8,<9"]`; CI installs `.[test,tui]`.
- README, AGENTS.md command list and module list, CHANGELOG `Unreleased`.
  The skill in `jacob-consulting/skills` follows with the release as usual.
- Tests for `reviews.py` without Textual: fabricated run directories,
  fabricated Claude JSONL logs under a temporary `HOME`, a temporary SQLite
  file with the subset of the opencode schema used, diagnostics directories,
  stubs, two reviewers on the same CLI and model, runs from another project,
  abandoned run directories, deletion mid-read, incremental reads of growing
  logs, and the read-only opencode connection. TUI smoke tests with Textual's
  `App.run_test()` pilot, skipped when Textual is missing.

## Left to the builder

- Exact module split, widget classes, CSS and key bindings beyond those named.
- Status glyphs and colours.
- Whether past runs read Claude/opencode sessions for the full stream (not
  required; final reports suffice).
- How long to cache the opencode connection and parsed JSONL between ticks.

## Addendum (2026-12-02): session logs for finished reviewers

The maintainer wants to read a finished reviewer's full session log, not only
its report. Approved: the report stays the default; `l` switches the selected
tab between report and log.

- Facts: Claude Code deletes session logs after 30 days by default
  (`cleanupPeriodDays`); opencode keeps its rows; Codex (`--ephemeral`) has none.
  Past runs know their end (diagnostics stamp) but not their prompt, which is
  not preserved.
- Matching a past run: window from the previous past run's stamp (or two
  hours before, for the oldest) to this run's stamp; per reviewer, candidates
  of the same CLI and model (CLI only when the model is unknown). One
  candidate: it. Several (retries): the one whose assistant text contains the
  preserved report; none contains it: the newest, marked as unverified.
  Matching runs once when a past run is opened, in the worker, never per tick.
- Live and not-cleaned-up runs already know their reviewers' sessions; `l`
  works there too for done or failed reviewers.
- `l` with no log: "No session log found for <name>. Claude Code keeps session
  logs for 30 days; Codex reviews have none." An unverified match shows the
  line "Log matched by time and model; not verified against the report." above
  the log.
- Approaches: a separate log tab per reviewer was the alternative; rejected by
  the maintainer in favour of one tab with a toggle.
- A log opens at its top with reasoning and tool calls shown (`r` hides them).
  Its text alone is mostly the report itself, and the view used to jump to the
  end, so the maintainer saw the report again and took the switch for broken.
