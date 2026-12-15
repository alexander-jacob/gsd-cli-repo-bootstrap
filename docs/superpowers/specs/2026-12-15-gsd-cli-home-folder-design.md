# `.gsd-cli/` as gsd-cli's home: layout move and init migration

## Intent

`.planning/` is GSD's directory. `.gsd-cli/` was introduced for the blueprint
pages and becomes the single home of everything gsd-cli owns in a project.
Projects already using gsd-cli move to the new layout through `gsd-cli init`,
crash-safely, in one reviewable commit.

## Goals

- Every file gsd-cli owns lives under `.gsd-cli/`, tracked and local alike.
- `.planning/` holds only GSD's own files again.
- Existing projects migrate with `gsd-cli init`, inside the existing journaled
  transaction: an interrupted migration is finished by the next `init`.
- Every other command detects the old layout and stops with a clear
  "run gsd-cli init" message.

## Non-goals

- Moving files gsd-cli writes but does not own: `.planning/config.json`
  (GSD's effective config, read by GSD from there) and `.claude/agents/*.md`
  (must stay where Claude Code discovers agents).
- Moving the per-user launch log (`$XDG_STATE_HOME/gsd-cli/launches.jsonl`); it
  is not project state.
- Reading both layouts. There is no compatibility period.
- Staging the move in Git. `init` keeps refusing to touch a staged index; the
  user reviews and commits.

## Anti-goals

- A migration that leaves a project half in each layout after a crash.
- Any command other than `init` moving, creating or deleting files to migrate.
  `status`, `sessions`, `check`, `policy`, `docs --check` and `tui` stay
  strictly read-only.
- Losing or silently overwriting a user edit when old and new files both exist.

## Layout

| Today | New | Git |
|---|---|---|
| `gsd-cli.config.json` | `.gsd-cli/policy.json` | tracked |
| `.planning/config.default.json` | `.gsd-cli/config.default.json` | tracked |
| `.gsd-cli/*.md` (marked pages) | `.gsd-cli/docs/*.md` | tracked |
| `.planning/.gsd-cli-sync.json` | `.gsd-cli/local/sync.json` | ignored |
| `.planning/.gsd-cli-journal.json` | `.gsd-cli/local/journal.json` | ignored |
| `.planning/.gsd-cli.lock` | `.gsd-cli/local/gsd-cli.lock` | ignored |
| `.planning/config.json` | unchanged | ignored |
| `.claude/agents/*.md` | unchanged | ignored |

Naming calls (mine): the policy becomes `policy.json` because the CLI already
calls it policy (`gsd-cli policy`, schema `policy-file`) and `config.json` would
collide in conversation with GSD's `.planning/config.json`. The defaults file
keeps its name. Pages move into `docs/` so the top of `.gsd-cli/` holds only the
two tracked inputs. Pages contain no links outside their own directory, so they
move byte-for-byte.

Temporary files: `atomic_write` creates `.gsd-cli-tmp-*` next to its target
(required for an atomic rename), so temporaries appear in `.gsd-cli/`,
`.gsd-cli/docs/`, `.gsd-cli/local/`, `.planning/`, `.claude/agents/` and the
root. They are ignored by one unanchored rule, `.gsd-cli-tmp-*`.

## Approaches

1. **Migration inside `init`'s existing journaled transaction (chosen).** The
   journal already stores before/after images per file; a move is "old path:
   after = absent" plus "new path: before = absent". New files, deletions of
   old files, `.gitignore`, `config.json` and agent definitions are one
   transaction. Costs a new journal version and a legacy-journal recovery path.
2. Plain renames before the normal `init`, each detectable and idempotent.
   Less code, but a crash leaves a mixed layout on disk until the next `init`,
   and it adds a second recovery mechanism. Rejected: interrupted-write
   recovery is a core project invariant.
3. Staging with `git mv`. Rejected: `init` deliberately refuses a staged index.

Migration trigger (decided): only `init` migrates. Launches and read-only
commands stop on the old layout.

## Design

### Paths and discovery (`config.py`)

- Constants become `POLICY = '.gsd-cli/policy.json'`,
  `DEFAULT = '.gsd-cli/config.default.json'`, `STATE = '.gsd-cli/local/sync.json'`,
  `JOURNAL = '.gsd-cli/local/journal.json'`, `LOCK = '.gsd-cli/local/gsd-cli.lock'`;
  `WORKING` is unchanged. A `LEGACY` mapping lists each old path and its new path
  (including the old journal and lock); `docs.DOCS_DIR` becomes `.gsd-cli/docs`.
- `discover()` recognises a project by the new markers, by `WORKING`, and by
  the legacy markers (`gsd-cli.config.json`, `.planning/config.default.json`),
  so a legacy project is found and gets the migration message rather than
  "No GSD project found".
- `locked()` creates `.gsd-cli/` and `.gsd-cli/local/` on demand (with
  `safe_path` symlink refusal on both directories).

### Legacy detection

A project is legacy when any old path exists: `gsd-cli.config.json`,
`.planning/config.default.json`, `.planning/.gsd-cli-sync.json`,
`.planning/.gsd-cli-journal.json`, or a gsd-cli-marked `.md` page directly in
`.gsd-cli/`. (The old lock file alone does not count; it is harmless and is
removed by migration.)

Every command except `init` checks this first and fails with a `config` error:
`This project uses the gsd-cli 3.x layout; run 'gsd-cli init' to move gsd-cli
files into .gsd-cli/`. In `--json` mode this is the normal error envelope with
kind `config`; no schema change.

### Migration in `init`

1. Take the **old lock** (`.planning/.gsd-cli.lock`, if `.planning/` exists) and
   the new lock, so a concurrently running 3.x process is excluded.
2. **Recover a legacy journal first.** If `.planning/.gsd-cli-journal.json`
   exists, replay it exactly as 3.x would (versions 1/2, old target names),
   then delete it. Then recover a new-location journal as usual. Both may
   not exist at once; if they do, stop and ask the user to inspect both.
3. **Collect moves.** For each legacy file present:
   - new path absent: move (old after = absent, new before = absent, new after
     = old bytes).
   - new path present with identical bytes: delete old only.
   - new path present with different bytes: stop, naming both paths; nothing
     is written.
   Marked pages in `.gsd-cli/*.md` move to `.gsd-cli/docs/` the same way;
   unmarked files there are left alone.
4. The rest of `init` runs on the moved content (policy, defaults, state read
   from their old locations when migrating), producing its normal targets.
   Policy, defaults and state are therefore written in `serialize()` form at
   their new paths, exactly as every 3.x `init` already rewrites them; they are
   equal as JSON to the old files, not necessarily byte-identical. (My call:
   this is today's behaviour, and Git still pairs the files as renames
   because the content is nearly the same.) Pages are not touched by `init`'s
   rewrite and move byte-for-byte.
5. **One transaction.** Journal version 3 extends the target set with the
   legacy paths and `.gsd-cli/docs/*.md`, and allows an `after` of absent for
   legacy paths (today only agent paths may be deleted). The journal lives at
   the new location. Recovery validates v3 entries against the v3 target set.
6. After success, remove `.planning/.gsd-cli.lock` (ignored, never tracked) and
   empty legacy directories gsd-cli created (none expected: `.planning/` is
   GSD's and stays).
7. The closing message names what moved and asks the user to review and
   commit `.gsd-cli/`, the deleted old files and `.gitignore`.

A non-legacy project runs `init` exactly as today, with new paths.

### `.gitignore`

`ignore_text()` produces, under the existing `# gsd-cli project configuration`
header:

- `!/.gsd-cli/` (only when `.gsd-cli` would otherwise be ignored), plus
  `!/.gitignore`, `!/.gsd-cli/policy.json`, `!/.gsd-cli/config.default.json`
  under the same "rule missing or still ignored" condition used today.
- `/.gsd-cli/local/`, `.gsd-cli-tmp-*`, and `/.planning/config.json`.

New rules are appended as today: missing rules go into one new
`# gsd-cli project configuration` block at the end of the file.

On migration it removes the obsolete 3.x rules `!/gsd-cli.config.json`,
`!/.planning/config.default.json`, `/.planning/.gsd-cli-*`,
`/.planning/.gsd-cli.lock` and `/.gsd-cli-tmp-*`, **only inside gsd-cli
blocks**: a block is a `# gsd-cli project configuration` header line and the
non-blank, non-comment lines directly following it. Every such block is
cleaned (3.x could write several), duplicates included; a block left empty
loses its header too. Identical lines outside these blocks are the user's and
are never touched. (My call.)

The `!/.planning/` + `/.planning/*` reopen pair is **kept**. If the user has
since removed their own `.planning` ignore, the pair is what keeps GSD's local
planning files ignored, and removing it would expose them. While the pair
stays, the probe must also confirm `.planning/config.json` is still ignored.
(My call: the pair is harmless, and keeping it means migration never changes
whether GSD's files are ignored.)

`validate_ignores()` probes the new layout instead: tracked files
(`policy.json`, `config.default.json`, a page under `docs/`, `.gitignore`) must
not be ignored; `.planning/config.json`, everything under `.gsd-cli/local/` and
a temporary-name probe in each directory must be ignored. Nested ignore files
mirrored into the probe are `.planning/.gitignore`, `.gsd-cli/.gitignore` and
`.gsd-cli/docs/.gitignore`.

### Other modules

- `docs.py`: writes `.gsd-cli/docs/`; `stale_pages` scans only that directory.
- `cli.py`: messages naming old paths; the post-init "review and commit" text.
- `reviews.py`, `sessions.py`, `resolver.py`: unchanged (they read GSD's files).
- `policy_model.py` / `gsd-cli schema policy-file`: unchanged content.

### Release

Breaking layout change: **4.0.0**. CHANGELOG says every collaborator must
upgrade before the migration commit lands, because a 3.x `gsd-cli init` on a
migrated project would seed a fresh root policy. The skill release that
follows updates the paths in `SKILL.md`, `references/*.md`, `README.md` and
`PRIVACY.md` in `jacob-consulting/skills`.

Documentation in this repo: `README.md`, `docs/configuration.md`,
`docs/blueprint-docs.md`, `docs/LAUNCHER.md`, `AGENTS.md` (Security section),
`examples/`.

## Testing

Against real temporary projects and Git indexes:

- Fresh project: `init` writes only the new layout; ignore rules verified with
  `git check-ignore`.
- Legacy project (3.x layout, with pages, state, ignore block): `init` migrates;
  every old file gone, policy/defaults/state JSON-equal and pages
  byte-identical at their new paths, obsolete rules gone from every gsd-cli
  block, user lines and the reopen pair kept, second `init` is a no-op.
- Interrupted migration at each write step (existing journal-interruption
  harness): next `init` completes it; never a mixed layout after recovery.
- Legacy 3.x journal left over: replayed, then migration proceeds.
- Old and new both present: identical → old removed; different → refusal,
  nothing written.
- Every non-init command (both runtimes for launches, `--json` variants) on a
  legacy project: fails with the migration message and writes nothing.
- Unmarked file in `.gsd-cli/` top level survives migration untouched.
- Nested `.planning/.gitignore` / `.gsd-cli/.gitignore` conflicting with the
  new rules: refusal naming the exposed/hidden files.

## Left to the builder

- Internal structure of the migration code (a `migrate.py` module or inside
  `config.py`).
- Exact wording of messages beyond those quoted.
- Whether legacy constants live in `config.py` or a small module of their own.
