# `.gsd-cli/` Home Folder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move every file gsd-cli owns under `.gsd-cli/` and let `gsd-cli init` migrate 3.x projects inside its journaled transaction.

**Architecture:** A frozen `Layout` value describes where gsd-cli's files live; `CURRENT` is the new layout and `LEGACY` the 3.x one. The module constants (`POLICY`, `DEFAULT`, `STATE`, `JOURNAL`, `LOCK`) become `CURRENT`'s fields. Recovery is parameterised by layout, so a leftover 3.x journal is replayed with 3.x paths. `init` folds the migration (deletes of old paths, moved pages) into the one transaction it already runs, using journal version 3.

**Tech Stack:** Python 3.10+, Click, unittest run by `python -m pytest -n auto`, real temporary Git repositories.

**Spec:** `docs/superpowers/specs/2026-12-15-gsd-cli-home-folder-design.md`

## Global Constraints

- New paths: `.gsd-cli/policy.json`, `.gsd-cli/config.default.json`, `.gsd-cli/docs/*.md`, `.gsd-cli/local/sync.json`, `.gsd-cli/local/journal.json`, `.gsd-cli/local/gsd-cli.lock`. `.planning/config.json` and `.claude/agents/*.md` do not move.
- Old (3.x) paths: `gsd-cli.config.json`, `.planning/config.default.json`, `.planning/.gsd-cli-sync.json`, `.planning/.gsd-cli-journal.json`, `.planning/.gsd-cli.lock`, marked pages directly in `.gsd-cli/`.
- Only `init` migrates. Every other command on a legacy project fails with: `This project uses the gsd-cli 3.x layout; run 'gsd-cli init' to move gsd-cli files into .gsd-cli/` (error kind `config`, no schema change).
- `status`, `sessions`, `check`, `policy`, `docs --check`, `tui` and `--config` stay strictly read-only.
- No new runtime dependencies. Domain logic stays free of Click.
- Every test run: `python -m pytest -n auto …`.
- No version bump, tag or release in this plan. Release 4.0.0 is a separate, maintainer-requested step (it includes the skill release).
- Commits: imperative subject, body states before/after and why, one behaviour per commit, no attribution lines.

## Review Focus

1. A command run from a subdirectory of a legacy project should give the migration message, not "No GSD project found" (Task 2).
2. A very old project whose `.planning/config.json` is still tracked in Git should get the index removal and the layout move in the same `init` (Task 4).
3. If the root `.gitignore` ignores `.gsd-cli/` wholesale, `init` should re-include it while keeping `.gsd-cli/local/` ignored (Task 1).
4. A symlinked `.gsd-cli`, `.gsd-cli/local` or `.gsd-cli/docs` directory should be refused before anything is written (Task 1).
5. A legacy project that has a policy but has never synchronised (no sync state, no defaults) should migrate what exists and seed the rest (Task 4).

---

## File Structure

- `gsd_cli/config.py`: `Layout`, `CURRENT`, `LEGACY`, path constants, discovery, legacy detection, layout-aware lock/recovery/state loading, the v3 journal, migration entries, ignore rules. Everything stays in this file because it already owns discovery, journal and ignore handling; a separate module would have to reach back into its private helpers.
- `gsd_cli/docs.py`: `DOCS_DIR = '.gsd-cli/docs'`.
- `gsd_cli/cli.py`: the legacy check before every non-init command; init messages.
- Tests: `tests/test_config.py` (new classes `LayoutTests`, `LegacyDetectionTests`, `LegacyRecoveryTests`, `MigrationTests`, `LegacyIgnoreTests`), `tests/test_gsd_cli.py` (CLI-level legacy refusal and migration), plus path updates in `tests/test_config.py`, `tests/test_gsd_cli.py`, `tests/test_docs.py`, `tests/test_json_output.py`, `tests/test_preview.py`.
- Docs: `README.md`, `docs/configuration.md`, `docs/blueprint-docs.md`, `docs/LAUNCHER.md`, `AGENTS.md`, `examples/`, `CHANGELOG.md` (Unreleased).

---

### Task 1: New layout for fresh projects

New projects get only the new layout, with ignore rules and directory safety for it. No migration yet.

**Files:**
- Modify: `gsd_cli/config.py` (constants at 23–30, `locked` 163, `load_state` 258, `apply_transaction` end ~478, `ignore_text` 816, `validate_ignores` 832, `initialize` 860)
- Modify: `gsd_cli/docs.py:13` and `generate()`
- Modify: `gsd_cli/cli.py:50-55` (init message)
- Test: `tests/test_config.py`, `tests/test_gsd_cli.py`, `tests/test_docs.py`, `tests/test_json_output.py`, `tests/test_preview.py`

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True)
  class Layout:
      policy: str; default: str; state: str; journal: str; lock: str; docs: str
  CURRENT = Layout('.gsd-cli/policy.json', '.gsd-cli/config.default.json',
                   '.gsd-cli/local/sync.json', '.gsd-cli/local/journal.json',
                   '.gsd-cli/local/gsd-cli.lock', '.gsd-cli/docs')
  LEGACY = Layout('gsd-cli.config.json', '.planning/config.default.json',
                  '.planning/.gsd-cli-sync.json', '.planning/.gsd-cli-journal.json',
                  '.planning/.gsd-cli.lock', '.gsd-cli')
  POLICY, DEFAULT, STATE, JOURNAL, LOCK = (CURRENT.policy, CURRENT.default, CURRENT.state,
                                           CURRENT.journal, CURRENT.lock)
  def ensure_home(root: Path) -> None   # mkdir .gsd-cli and .gsd-cli/local, refusing symlinks
  def load_state(root: Path, layout: Layout = CURRENT) -> dict | None
  docs.DOCS_DIR = CURRENT.docs  # '.gsd-cli/docs'
  ```
- `TARGETS` is still `(POLICY, DEFAULT, WORKING, STATE, '.gitignore')`, now with the new values.

- [ ] **Step 1: Update the existing tests to the new paths**

  Replace every hardcoded old path in the five test files with the new one, using `config.POLICY` and similar where a module reference reads naturally. Examples: `self.default = self.root / '.gsd-cli/config.default.json'`, `self.state = self.root / '.gsd-cli/local/sync.json'`, `self.policy_file = self.root / '.gsd-cli/policy.json'`, `GsdCliFixture.policy()` and `put_policy()` on `.gsd-cli/policy.json`, `snapshot()` excluding `gsd-cli.lock`. Docs tests expect pages under `.gsd-cli/docs/`. Keep each test's assertions otherwise identical.

- [ ] **Step 2: Add the new-layout tests to `tests/test_config.py` in `class LayoutTests(ConfigTests)`** (add `git init` in `setUp` for the ignore tests)

  ```python
  def test_fresh_init_writes_only_new_layout(self):
      self.init()
      for name in ('.gsd-cli/policy.json', '.gsd-cli/config.default.json', '.gsd-cli/local/sync.json'):
          self.assertTrue((self.root / name).is_file(), name)
      for name in ('gsd-cli.config.json', '.planning/config.default.json',
                   '.planning/.gsd-cli-sync.json', '.planning/.gsd-cli.lock'):
          self.assertFalse((self.root / name).exists(), name)

  def test_fresh_init_ignore_rules(self):
      self.init()
      ignored = lambda name: config.ignored(self.root, name)
      for name in ('.gsd-cli/policy.json', '.gsd-cli/config.default.json', '.gsd-cli/docs/README.md', '.gitignore'):
          self.assertFalse(ignored(name), name)
      for name in ('.planning/config.json', '.gsd-cli/local/sync.json', '.gsd-cli/local/journal.json',
                   '.gsd-cli/local/gsd-cli.lock', '.gsd-cli-tmp-x', '.planning/.gsd-cli-tmp-x',
                   '.gsd-cli/.gsd-cli-tmp-x', '.gsd-cli/docs/.gsd-cli-tmp-x'):
          self.assertTrue(ignored(name), name)
      self.assertNotIn('!/.planning/', (self.root / '.gitignore').read_text().splitlines())

  def test_wholesale_ignored_home_is_reopened_except_local(self):   # Review Focus 3
      (self.root / '.gitignore').write_text('.gsd-cli/\n')
      self.init()
      self.assertFalse(config.ignored(self.root, '.gsd-cli/policy.json'))
      self.assertTrue(config.ignored(self.root, '.gsd-cli/local/sync.json'))

  def test_nested_ignore_conflict_refuses_before_writes(self):
      for nested, content in (('.planning/.gitignore', '!config.json\n'),
                              ('.gsd-cli/.gitignore', 'policy.json\n')):
          with self.subTest(nested=nested):
              # fresh project per subTest; write `nested`
              with self.assertRaisesRegex(config.ConfigError, 'Nested ignore rules conflict'):
                  self.init()
              self.assertFalse((self.root / '.gsd-cli/policy.json').exists())

  def test_symlinked_home_directories_are_refused_before_writes(self):   # Review Focus 4
      for name in ('.gsd-cli', '.gsd-cli/local', '.gsd-cli/docs'):
          with self.subTest(name=name):
              # fresh project per subTest; create parents as real dirs, `name` as a symlink to a temp dir
              ...
              with self.assertRaisesRegex(config.ConfigError, 'Refusing symlink'):
                  self.init()   # for .gsd-cli/docs use docs.generate(self.root) instead
              self.assertFalse((self.root / '.gsd-cli/policy.json').exists())
  ```

- [ ] **Step 3: Run the tests and confirm they fail**

  Run: `python -m pytest -n auto tests/test_config.py tests/test_gsd_cli.py tests/test_docs.py tests/test_json_output.py tests/test_preview.py`
  Expected: many failures on missing `.gsd-cli/...` files.

- [ ] **Step 4: Implement the layout**

  - Add `Layout`, `CURRENT`, `LEGACY` and the derived constants (Interfaces).
  - Add `ensure_home(root)`. It calls `safe_path` on `.gsd-cli` and `.gsd-cli/local` and creates them with `mkdir(exist_ok=True)`, fsyncing the parent after each creation. `locked()` calls it before opening `LOCK`. `preview_lock()` must **not** create anything: it keeps its "lock file missing → yield" path, and a missing `.gsd-cli/local` counts as missing.
  - `load_state(root, layout=CURRENT)` reads `layout.state`.
  - At the end of `apply_transaction`, replace `fsync_directory(root / '.planning')` with `fsync_directory((root / JOURNAL).parent)`.
  - `ignore_text(root)` writes, in order and only when missing from the file:
    1. `!/.gsd-cli/`, only when `ignored(root, '.gsd-cli')`.
    2. `!/.gitignore`, `!/.gsd-cli/policy.json` and `!/.gsd-cli/config.default.json`, under today's "missing or still ignored" condition.
    3. `/.gsd-cli/local/`, `.gsd-cli-tmp-*` and `/.planning/config.json`.

    The `.planning` reopen pair is no longer added.
  - `validate_ignores(root, candidate)` probes the paths listed in the test above: not-ignored for the tracked ones, ignored for the local ones. It mirrors `.planning/.gitignore`, `.gsd-cli/.gitignore` and `.gsd-cli/docs/.gitignore` into the probe. Error text: `Nested ignore rules conflict with the gsd-cli layout: hidden tracked files {hidden}; exposed local files {exposed}. Allow .gsd-cli/ inputs and ignore .gsd-cli/local/ before init`.
  - Keep the `initialize()` guard that `.planning/` must exist.
  - `docs.py`: set `DOCS_DIR = config.CURRENT.docs`. In `generate()`, call `safe_path` on `.gsd-cli` and on `DOCS_DIR`, then `mkdir(parents=True, exist_ok=True)`.
  - `cli.py` init message:
    ```
    Initialized {root}. Existing project policy and working config are preserved.
    Review the runtime blueprints in .gsd-cli/policy.json before the first launch.
    Review and commit .gsd-cli/, .gitignore, and the config.json index removal (if previously tracked).
    ```

- [ ] **Step 5: Run the full suite and confirm it passes**

  Run: `python -m pytest -n auto tests`
  Expected: all pass.

- [ ] **Step 6: Commit**

  `git commit -m "Keep gsd-cli files under .gsd-cli/ in new projects"`. Body: before, the policy sat at the root and the state in `.planning/`; after, the new paths; why, `.planning/` is GSD's.

---

### Task 2: Detect the 3.x layout and refuse every non-init command

**Files:**
- Modify: `gsd_cli/config.py` (`discover`, new helpers)
- Modify: `gsd_cli/cli.py` (every `config.discover()` call except `init`: lines 62, 79, 101, 133, 169, 193, 262)
- Test: `tests/test_config.py` (`class LegacyDetectionTests`), `tests/test_gsd_cli.py`

**Interfaces:**
- Produces:
  ```python
  LEGACY_MESSAGE = ("This project uses the gsd-cli 3.x layout; run 'gsd-cli init' "
                    "to move gsd-cli files into .gsd-cli/")
  def legacy_pages(root: Path) -> list[str]   # '.gsd-cli/<name>.md' regular files carrying the docs marker
  def legacy_files(root: Path) -> dict[str, str]
      # existing old path -> new path, for LEGACY.policy/default/state and legacy pages
      # (page '.gsd-cli/X.md' -> '.gsd-cli/docs/X.md'); excludes journal and lock
  def is_legacy(root: Path) -> bool           # legacy_files(root) or LEGACY.journal exists
  def require_current_layout(root: Path) -> None   # raise ConfigError(LEGACY_MESSAGE) if is_legacy
  ```
  `legacy_pages` checks the marker with a lazy `from .docs_render import parse_marker`, the same way `docs.recorded_versions` does.

- [ ] **Step 1: Write the failing tests**

  ```python
  class LegacyDetectionTests(ConfigTests):
      def make_legacy(self): ...  # writes gsd-cli.config.json, .planning/config.default.json,
                                  # .planning/.gsd-cli-sync.json and one marked page .gsd-cli/README.md
      def test_each_old_file_alone_marks_project_legacy(self): ...
          # subTest per old path (including .planning/.gsd-cli-journal.json): is_legacy() is True
      def test_old_lock_alone_is_not_legacy(self):
          (self.root / '.planning/.gsd-cli.lock').touch()
          self.assertFalse(config.is_legacy(self.root))
      def test_unmarked_top_level_markdown_is_not_legacy(self):
          (self.root / '.gsd-cli').mkdir(); (self.root / '.gsd-cli/NOTES.md').write_text('mine\n')
          self.assertFalse(config.is_legacy(self.root))
      def test_discover_finds_legacy_project_from_subdirectory(self):   # Review Focus 1
          # remove .planning/config.json; legacy policy only; discover(root/'src/pkg') == root
  ```
  In `tests/test_gsd_cli.py` (fixture: `init`, then move the files back to the 3.x paths):
  ```python
  def test_every_non_init_command_refuses_legacy_layout_without_writes(self):
      for args in (['status'], ['status', '--json'], ['check'], ['policy'], ['policy', '--json'],
                   ['sessions'], ['docs'], ['docs', '--check', '--json'],
                   ['claude', 'medium', '--config'], ['codex', 'medium', '--config', '--json'],
                   ['claude', 'medium'], ['codex', 'medium']):
          with self.subTest(args=args):
              before = self.snapshot()
              result = self.run_launcher(*args)
              self.assertNotEqual(result.returncode, 0)
              self.assertIn("run 'gsd-cli init'", result.stdout + result.stderr)
              self.assertEqual(self.snapshot(), before)
  ```
  For the `--json` variants, also assert that the stdout envelope has `ok == False` and `error.kind == 'config'`. The `tui` command calls `discover()` too; assert the refusal there if the `tui` extra is installed in the test environment, and otherwise skip.

- [ ] **Step 2: Run them and confirm they fail**

  Run: `python -m pytest -n auto tests/test_config.py -k Legacy tests/test_gsd_cli.py -k legacy`
  Expected: FAIL (`is_legacy` is not defined; commands do not refuse).

- [ ] **Step 3: Implement**

  - Add the helpers from Interfaces.
  - `discover()` also accepts `LEGACY.policy` and `LEGACY.default` as project markers.
  - In `cli.py`, add `config.require_current_layout(root)` directly after every `config.discover()` call except in `init_command`. It must run before `project_policy()`, the API-key guards and any lock, so nothing is read or written first.

- [ ] **Step 4: Run them and confirm they pass**

  Run: `python -m pytest -n auto tests`
  Expected: all pass.

- [ ] **Step 5: Commit**

  `Refuse commands on the 3.x layout until init migrates`

---

### Task 3: Layout-aware recovery, including leftover 3.x journals

**Files:**
- Modify: `gsd_cli/config.py` (`recover`, `apply_transaction`, `validate_agent_recovery`, `journal_images`, `transaction`)
- Test: `tests/test_config.py` (`class LegacyRecoveryTests`)

**Interfaces:**
- Consumes: `Layout`, `CURRENT`, `LEGACY`, `load_state(root, layout)` from Task 1.
- Produces:
  ```python
  def targets(layout: Layout) -> tuple[str, ...]   # (layout.policy, layout.default, WORKING, layout.state, '.gitignore')
  def recover(root: Path, layout: Layout = CURRENT) -> None
  def recover_all(root: Path) -> None
      # both journals present -> ConfigError('Two recovery journals: .planning/.gsd-cli-journal.json and
      #   .gsd-cli/local/journal.json; inspect both before init')
      # else recover(root, LEGACY) then recover(root, CURRENT)
  def apply_transaction(root, entries, version, untrack, *, resuming, check_inputs=None,
                        layout: Layout = CURRENT) -> None
  def validate_agent_recovery(root, entries, *, resuming, layout: Layout = CURRENT) -> None
  JOURNAL_VERSION = 3
  ```
- Journal rules:
  - The legacy location accepts versions 1 and 2, validated against `targets(LEGACY)`.
  - The current location accepts version 3 only, validated against the v3 target set from Task 4. Until Task 4 lands, that set is `targets(CURRENT)` plus agent paths.
  - `transaction()` now writes `JOURNAL_VERSION`.
  - Every `version == 2` check becomes `version >= 2`.

- [ ] **Step 1: Write the failing tests**

  Build each journal as a 3.x run would: run `config.transaction` under `mock.patch.object(config, 'CURRENT', config.LEGACY)` plus the matching constants, and interrupt `atomic_write` after the first target, as `interrupt_agent_removal` does. If patching proves brittle, write the v2 JSON by hand.
  ```python
  class LegacyRecoveryTests(ConfigTests):
      def test_legacy_v2_journal_is_replayed_with_legacy_paths_then_removed(self):
          # after recover_all: old-path targets hold their postimages, .planning/.gsd-cli-journal.json is gone,
          # nothing exists under .gsd-cli/
      def test_legacy_agent_journal_recovers_owned_agents(self): ...   # v2 with .claude/agents paths
      def test_both_journals_present_refuses_without_changes(self):
          # assertRaisesRegex(ConfigError, 'Two recovery journals'); both files unchanged
      def test_current_location_rejects_v1_and_v2(self):
          # assertRaisesRegex(ConfigError, 'Invalid recovery journal')
      def test_legacy_location_rejects_v3(self): ...
  ```

- [ ] **Step 2: Run them and confirm they fail**

  Run: `python -m pytest -n auto tests/test_config.py -k LegacyRecovery`
  Expected: FAIL (`recover_all` is not defined).

- [ ] **Step 3: Implement**

  Thread `layout` through `recover`, `apply_transaction`, `validate_agent_recovery` and `load_state`:
  - the journal path comes from `layout.journal`
  - the state key from `layout.state`
  - the final directory fsync uses the journal's parent

  The "Invalid recovery journal; inspect …" message names `layout.journal`. `initialize()` calls `recover_all`; `synchronize()` keeps `recover(root)`, because Task 2 already refuses legacy projects there.

- [ ] **Step 4: Run the full suite and confirm it passes**

  Run: `python -m pytest -n auto tests`
  Expected: all pass. The existing interruption tests now produce v3 journals.

- [ ] **Step 5: Commit**

  `Recover leftover 3.x journals before init`

---

### Task 4: Migrate the 3.x layout in init's transaction

**Files:**
- Modify: `gsd_cli/config.py` (`initialize`, `transaction`, `journal_images`, `locked`, v3 target validation)
- Modify: `gsd_cli/cli.py` (`init_command` message)
- Test: `tests/test_config.py` (`class MigrationTests`), `tests/test_gsd_cli.py`

**Interfaces:**
- Consumes: `legacy_files`, `legacy_pages` (Task 2); `recover_all` and `JOURNAL_VERSION` (Task 3).
- Produces:
  ```python
  def is_page_path(name: str) -> bool
      # '.gsd-cli/<n>.md' or '.gsd-cli/docs/<n>.md'; <n> has no '/', no leading '.', is not '..'
  def is_v3_target(name: str) -> bool
      # in targets(CURRENT), in (LEGACY.policy, LEGACY.default, LEGACY.state), or is_page_path(name)
  def migration_entries(root: Path) -> tuple[dict[str, bytes | None], list[tuple[str, str]]]
      # contents for transaction(): None deletes an old path; a page's new path maps to its old bytes.
      # Returns (contents, moved) where moved = sorted (old, new) pairs.
      # Old and new both present: identical bytes -> delete old only (not listed as moved);
      # different bytes -> ConfigError(f'{old} and {new} both exist and differ; keep one and rerun init'),
      #   raised before anything is written.
  @contextmanager
  def locked(root: Path, *, legacy: bool = False)   # legacy=True also takes LEGACY.lock when .planning/ exists
  def initialize(root: Path) -> list[tuple[str, str]]   # returns moved pairs
  ```
- `transaction()` accepts `None` content (a deletion) only for `LEGACY.policy`, `LEGACY.default`, `LEGACY.state` and legacy page paths. `journal_images` allows `after = None` for exactly those names in v3.

- [ ] **Step 1: Write the failing tests** (`MigrationTests(ConfigTests)` with `git init` and a 3.x fixture)

  The fixture builds a legacy project:
  1. Run `init` on the new code.
  2. Move the files to their 3.x paths.
  3. Write the 3.x ignore block: `# gsd-cli project configuration`, `!/.planning/`, `/.planning/*`, `!/.gitignore`, `!/gsd-cli.config.json`, `!/.planning/config.default.json`, `/.planning/config.json`, `/.planning/.gsd-cli-*`, `/.planning/.gsd-cli.lock`, `/.gsd-cli-tmp-*`.
  4. Put a marked page at `.gsd-cli/README.md`.

  ```python
  def test_init_migrates_every_file_and_second_init_is_noop(self):
      old = self.legacy_project()             # returns {old_path: parsed_json_or_bytes}
      moved = config.initialize(self.root)
      self.assertEqual(sorted(moved), sorted([('gsd-cli.config.json', '.gsd-cli/policy.json'), ...]))
      for path in old: self.assertFalse((self.root / path).exists(), path)
      self.assertEqual(self.get(self.root / '.gsd-cli/policy.json'), old['gsd-cli.config.json'])
      self.assertEqual((self.root / '.gsd-cli/docs/README.md').read_bytes(), old['.gsd-cli/README.md'])
      self.assertFalse((self.root / '.planning/.gsd-cli.lock').exists())
      before = snapshot(self.root); self.assertEqual(config.initialize(self.root), []); self.assertEqual(snapshot(self.root), before)
  def test_interrupted_migration_is_completed_by_next_init(self):
      for step in range(N):   # N = number of atomic_write calls in the migration transaction
          with self.subTest(step=step):
              # fresh legacy project; interrupt atomic_write at call `step` with OSError;
              # assert .gsd-cli/local/journal.json exists; then initialize() succeeds and the
              # final tree equals the uninterrupted result
  def test_identical_old_and_new_removes_old(self): ...
  def test_differing_old_and_new_refuses_and_writes_nothing(self):
      # assertRaisesRegex(ConfigError, 'both exist and differ'); snapshot unchanged
  def test_unmarked_top_level_file_survives(self): ...   # .gsd-cli/NOTES.md untouched
  def test_tracked_working_config_untracked_in_same_init(self):   # Review Focus 2
      # git add -f .planning/config.json && commit; init; `git ls-files .planning/config.json` is empty
      # and the layout is migrated
  def test_policy_only_legacy_project_migrates_and_seeds(self):   # Review Focus 5
      # only gsd-cli.config.json + .planning/config.json; init -> policy moved, defaults and state seeded
  def test_init_holds_old_lock_during_migration(self):
      # hold flock on .planning/.gsd-cli.lock in the test; initialize() raises 'Another gsd-cli process'
  ```
  `tests/test_gsd_cli.py`: `gsd-cli init` on a legacy project exits 0 and its output contains `Moved gsd-cli.config.json -> .gsd-cli/policy.json`. A following `gsd-cli status` succeeds.

- [ ] **Step 2: Run them and confirm they fail**

  Run: `python -m pytest -n auto tests/test_config.py -k Migration tests/test_gsd_cli.py -k migrat`
  Expected: FAIL.

- [ ] **Step 3: Implement**

  - `initialize()`:
    1. Enter `locked(root, legacy=True)` and call `recover_all`.
    2. Call `migration_entries`.
    3. Read policy, defaults and state from the new path when it exists, otherwise from the legacy path. `load_state(root, LEGACY)` covers the state.
    4. Build the normal contents and merge in the migration contents.
    5. Run one `transaction(...)` with the existing `untrack` flag.
    6. Afterwards, unlink `LEGACY.lock` if it exists (it is still held) and return `moved`.
  - `cli.py init_command`: after the Task 1 message, print one line per moved pair as `Moved {old} -> {new}`. If any moved, add `Old paths now show as deleted in Git; commit them together with .gsd-cli/.`

- [ ] **Step 4: Run the full suite and confirm it passes**

  Run: `python -m pytest -n auto tests`
  Expected: all pass.

- [ ] **Step 5: Commit**

  `Migrate 3.x projects into .gsd-cli/ during init`

---

### Task 5: Remove obsolete 3.x ignore rules

**Files:**
- Modify: `gsd_cli/config.py` (`ignore_text`)
- Test: `tests/test_config.py` (`class LegacyIgnoreTests`)

**Interfaces:**
- Produces:
  ```python
  CONFIG_BLOCK_HEADER = '# gsd-cli project configuration'
  LEGACY_RULES = ('!/gsd-cli.config.json', '!/.planning/config.default.json',
                  '/.planning/.gsd-cli-*', '/.planning/.gsd-cli.lock', '/.gsd-cli-tmp-*')
  def strip_legacy_rules(text: str) -> str
  ```
  A block is a header line plus the directly following lines that are neither blank nor comments. Every block is cleaned, and every occurrence of a `LEGACY_RULES` line inside it is removed. If a block ends up empty, its header goes too, along with the one blank line directly before the header. Text outside blocks is returned unchanged, and so is the line-ending style. `ignore_text()` applies it to the original text before computing additions.

- [ ] **Step 1: Write the failing tests**

  ```python
  class LegacyIgnoreTests(unittest.TestCase):
      def test_removes_rules_only_inside_blocks(self):
          text = ('/.gsd-cli-tmp-*\n\n# gsd-cli project configuration\n!/.planning/\n/.planning/*\n'
                  '!/gsd-cli.config.json\n/.planning/config.json\n/.gsd-cli-tmp-*\n')
          self.assertEqual(config.strip_legacy_rules(text),
                           '/.gsd-cli-tmp-*\n\n# gsd-cli project configuration\n!/.planning/\n/.planning/*\n'
                           '/.planning/config.json\n')
      def test_cleans_every_block_and_drops_emptied_ones(self):
          text = 'a\n\n# gsd-cli project configuration\n!/gsd-cli.config.json\n\n# gsd-cli project configuration\n/.gsd-cli-tmp-*\n/x\n'
          self.assertEqual(config.strip_legacy_rules(text), 'a\n\n# gsd-cli project configuration\n/x\n')
      def test_agent_block_ends_config_block_and_is_untouched(self): ...
      def test_crlf_preserved(self): ...
  ```
  In `MigrationTests`, extend the migration test from Task 4:
  - The final `.gitignore` contains none of `LEGACY_RULES`.
  - It still contains `!/.planning/` and `/.planning/*`.
  - `config.ignored(self.root, '.planning/STATE.md')` is still True when the user's own `.planning/` rule has been removed before `init`.

- [ ] **Step 2: Run them and confirm they fail**

  Run: `python -m pytest -n auto tests/test_config.py -k "LegacyIgnore or Migration"`
  Expected: FAIL.

- [ ] **Step 3: Implement `strip_legacy_rules` and call it in `ignore_text`.**

- [ ] **Step 4: Run the full suite and confirm it passes**

  Run: `python -m pytest -n auto tests`
  Expected: all pass.

- [ ] **Step 5: Commit**

  `Drop obsolete 3.x ignore rules when init migrates`

---

### Task 6: Documentation and changelog

**Files:**
- Modify: `README.md`, `docs/configuration.md`, `docs/blueprint-docs.md`, `docs/LAUNCHER.md`, `AGENTS.md`, files under `examples/` that name paths, `CHANGELOG.md`

- [ ] **Step 1: Find every old path in user-facing text**

  Run: `grep -rn "gsd-cli.config.json\|\.planning/config.default\|\.gsd-cli-sync\|\.gsd-cli-journal\|\.gsd-cli\.lock\|\.gsd-cli/README" README.md docs/*.md AGENTS.md examples`
  Expected: a list of lines to change. Leave `docs/superpowers/` alone: it is history.

- [ ] **Step 2: Update each hit to the new layout**

  Add a short "Moving from 3.x" section to `docs/configuration.md`. It covers four points:
  - run `gsd-cli init`
  - commit `.gsd-cli/` together with the deleted old files and `.gitignore`
  - every collaborator must upgrade before that commit lands, because a 3.x `init` would seed a fresh root policy
  - an interrupted `init` is finished by the next one

  In `AGENTS.md`, update the Security paragraph: tracked inputs are `.gsd-cli/policy.json` and `.gsd-cli/config.default.json`, and `.gsd-cli/local/` is ignored.

- [ ] **Step 3: Add a `CHANGELOG.md` `Unreleased` entry**

  Mark it as a breaking layout change that needs 4.0.0, and list the path table from the spec.

- [ ] **Step 4: Confirm no old paths remain**

  Rerun the Step 1 grep. Expected: hits only in `CHANGELOG.md`, in the migration section, and in older changelog entries.

- [ ] **Step 5: Run the full suite one last time**

  Run: `python -m pytest -n auto tests`
  Expected: all pass.

- [ ] **Step 6: Commit**

  `Document the .gsd-cli/ layout and the 3.x migration`

---

**After the plan:** releasing 4.0.0 is a separate step, done only when the maintainer asks, and it follows `docs/releasing.md`. It also includes the skill release: update the paths in `plugins/gsd-cli` (`SKILL.md`, `references/*.md`, `README.md`, `PRIVACY.md`), raise the required version, and release the plugin and the marketplace.
