# `gsd-cli docs`: blueprint pages for teammates on GitHub

Status: draft for approval, 2026-12-15.

## Intent

Teammates browsing a gsd-cli managed project on GitHub cannot see what a
blueprint does: which GSD command starts which agent, and which model and
effort each agent gets under `claude high` or `codex low`. The policy file
holds the answer only in combination with the installed GSD catalog, so
reading it takes gsd-cli and GSD knowledge.

`gsd-cli docs` writes linked Markdown pages into `.gsd-cli/` in the project:
an index comparing all blueprints, and one page per blueprint with a Mermaid
diagram of the GSD workflow. The pages are committed, and
`gsd-cli docs --check` fails when they no longer match the policy, so CI can
keep them current.

The design came out of a spike against `dpl-examples` (2026-12-15, throwaway
scripts, not kept). Its findings are folded in below.

## Goals

- `.gsd-cli/README.md`: the index. GitHub shows it when the folder is opened.
- One page per blueprint, `.gsd-cli/<runtime>-<blueprint>.md`, with a
  command-based workflow diagram, a table of all agents and a table of the
  other commands. Pages link to the index and to the other blueprints of
  their runtime.
- `gsd-cli docs --check`: read-only, exits nonzero when the committed pages
  differ from what `gsd-cli docs` would write.
- Same inputs give the same bytes on every machine.

## Non-goals

- Moving gsd-cli's other files (policy, defaults, sync state, journal, lock)
  into `.gsd-cli/`. That is the planned 4.0 change; this design only keeps
  room for it (see Layout).
- A phase-grouped diagram. The spike showed it misleads: GSD's catalog phase
  is not the workflow step that starts an agent (`gsd-plan-checker` is a
  verification agent that runs during planning). The phase survives as a
  column in the agent table and as the phase defaults in the index.
- HTML, SVG or PNG output. GitHub renders Mermaid in Markdown.
- Shipping a CI workflow file. The docs show an example job.
- Verifying models against the installed resolver. That is the preview's job
  (`RUNTIME BLUEPRINT --config`); the pages show what the policy asks for.

## Anti-goals

- Pages that differ between two developers with the same policy and GSD
  version. A drift check that fails on a clean checkout is worse than none.
- Writes anywhere outside `.gsd-cli/`, or by any other command. `status`,
  `check`, `policy`, `sessions`, `tui` and launches stay as they are.
- Deleting or overwriting a file in `.gsd-cli/` that gsd-cli did not write.

## Constraints

- Runtime dependencies stay Click, Pydantic and the standard library. Node
  is already required for the preview bridge.
- Domain logic in a new module (`gsd_cli/docs.py`), usable without Click.
  `cli.py` only parses options and prints.
- Requires an installed GSD with the capability registry
  (`bin/lib/capability-registry.cjs`, GSD 1.25.0 or later) for each runtime
  the policy defines. This is independent of the policy's `gsd.min_version`:
  a project may allow 1.21 for launches yet need 1.25 for pages.
- No timestamps, absolute paths, user names or host details in the output.

## Approaches

1. **Read the installed GSD** (chosen). The workflow structure comes from
   the installed GSD through a Node bridge, model and effort from the policy
   plus the installed catalog. Accurate for the GSD the team runs; CI needs
   Node and GSD for `--check`.
2. **A GSD snapshot bundled with gsd-cli.** CI needs only gsd-cli, but every
   GSD workflow change needs a gsd-cli release, and pages can describe a GSD
   the team does not run. Rejected: the starter tracks the latest GSD.
3. **Regenerate on `init` or launch.** Rejected: launches would change
   tracked files and put surprise diffs into unrelated commits.

The maintainer chose 1.

## Decisions made with the maintainer

- One page per blueprint plus an index, all linked, in `.gsd-cli/`.
- Readers are teammates on GitHub: the pages are committed and checked for
  drift.
- The diagram groups agents by the GSD command that starts them, in the
  order the commands are run: discuss → plan → execute → verify → ship, with
  `/gsd-review` beside planning.
- Agents at their phase default and agents with their own model or effort
  get different colours (blue and yellow), and the tables mark the latter
  with ★.
- The index starts with the overview tables, one per runtime. The blueprint
  names in their header row link to the pages. A row
  `agents off phase default\*` counts the ★ agents, explained by a GitHub
  note (`> [!NOTE]`) under each table.
- The `.gsd-cli/` move of the other files is 4.0, after this.
- The `/gsd-review` box shows all reviewer instances: default reviewers
  solid, the others dashed.

## Layout

```
.gsd-cli/
  README.md            index (generated)
  claude-high.md       one page per blueprint (generated)
  …
```

gsd-cli owns exactly the files it generates. In 4.0 the folder will also
hold `config.json`, `config.default.json` and an ignored `state/`
directory; nothing here may assume the folder contains only pages.

## Inputs

All tracked, so every checkout produces the same pages for the same GSD
version:

- `gsd-cli.config.json`: blueprints, phase defaults, agent overrides,
  reviewers.
- `.planning/config.default.json`: the workflow switches (`workflow.*`,
  `mempalace.*`, `intel.*`) and `workflow.discuss_mode`. The untracked
  `.planning/config.json` is not read.
- The installed GSD for each runtime (the directory `versions.installation_dir`
  selects, honouring `CLAUDE_CONFIG_DIR` and `CODEX_HOME` like `check`):
  - `bin/shared/model-catalog.json`: each agent's phase, via the existing
    `resolver.load_catalog`.
  - `bin/lib/capability-registry.cjs`: `byLoopPoint` (steps per loop point
    with `ref.agent` or `ref.skill`, `produces`, `consumes`, `when`),
    `capabilities[].activationKey` and `configSchema[key].default`.
  - `workflows/**/*.md`: which command starts which agent.
  - `references/agent-contracts.md`: fallback for commands whose workflow
    text names no spawn.

Model and effort per agent come from `policy.resolve` against the catalog,
the same expansion the preview's `expected` values use. GSD's resolver is not
run.

A step is on when its capability's `activationKey` and its own `when` key
are both true. A key's value is the one in `config.default.json`, else
`configSchema[key].default`, else the fallback the core-agent table records
for it (below), else off. *(Builder-check call: `init` copies the user's
config into `config.default.json`, so keys can be missing, and GSD keeps
some defaults, e.g. `workflow.plan_check`, only in an unexported object in
`bin/lib/config.cjs`.)*

## The Node bridge

A second bridge script next to `preview-resolver.cjs`, run the same way
(`node -e`, request on stdin, JSON on stdout, timeout, output limit). It only
`require`s `capability-registry.cjs` and prints the registry facts listed
above; it never loads config, runs commands or writes. Reading the Markdown
workflow files and contracts happens in Python.

## Which command starts which agent

Derived, per command name (the first path component under `workflows/`,
without `.md`):

- A workflow file *starts* an agent when it contains
  `subagent_type="gsd-…"`, `resolve-model gsd-…`, or "Spawn `gsd-…`".
- When a command's files contain none of these, fall back to the commands
  `agent-contracts.md` lists in "Consumed by".
- Only agents present in the installed catalog count.
- A workflow file whose name has no command of its own (no
  `commands/gsd/<name>.md`) is credited to the commands that load it:
  follow `workflows/<name>.md` references from command and workflow files,
  transitively, and attribute its agents to every real command reached.
  In GSD 1.25 this maps `discuss-phase-assumptions` to `/gsd-discuss-phase`,
  `code-review-fix` (via `code-review/…/dispatch-fix.md`) to
  `/gsd-code-review`, `diagnose-issues` to `/gsd-verify-work`,
  `execute-plan` to `/gsd-execute-phase` and `scan` to
  `/gsd-map-codebase`. A file no command reaches is dropped. Only real
  commands appear on the pages. *(Builder-check call.)*

Do not take the union of both sources: "Consumed by" means "reads the
result", and the spike showed the union puts `gsd-plan-checker` into
`/gsd-ui-phase` and both auditors into both `/gsd-validate-phase` and
`/gsd-secure-phase`.

## The hand-written part: core agents per command

The registry has hook steps but not each command's own agents or their
order. gsd-cli carries a small table for the five main commands, as data in
`gsd_cli/data/` (not code), written against GSD 1.25:

| Command | Core agents and order |
|---|---|
| `/gsd-discuss-phase` | `gsd-assumptions-analyzer` when `workflow.discuss_mode` is `assumptions` (fallback default `discuss`), otherwise the discussion itself; `gsd-advisor-researcher` as a conditional note ("advisor mode, when USER-PROFILE.md exists"), since GSD switches it on from an untracked file |
| `/gsd-plan-phase` | plan:pre steps → `gsd-planner` → `gsd-plan-checker` (switch `workflow.plan_check`, fallback `true`), back to the planner "revise, max 3" |
| `/gsd-execute-phase` | `gsd-codebase-mapper` (drift gate) → `gsd-executor` (per plan, in waves) → execute:wave:post and execute:post steps → `gsd-verifier` (phase goal; switch `workflow.verifier`, fallback `true`) |
| `/gsd-verify-work` | verify:pre steps → UAT conversation → `gsd-planner` → `gsd-plan-checker` for gaps; verify:post steps |
| `/gsd-ship` | ship:pre and ship:post steps |

Core agents with a switch are drawn grey and dashed when it is off, like
registry steps. Registry `ref.command` steps (e.g. `intel api-surface`),
contributions and gates start no agents and are not drawn.

Between commands: CONTEXT.md, PLAN.md, SUMMARY.md, UAT.md. `/gsd-review`
receives PLAN.md and feeds back into `/gsd-plan-phase --reviews`.

Registry steps the table does not place appear inside their command's box
in registry order, so a new GSD step shows up without a gsd-cli change.
A step registered at both `execute:wave:post` and `execute:post` is drawn
once, labelled "each wave".

## Page content

**Index (`README.md`)**

1. Generated-file marker (see Ownership), then the title and a one-paragraph
   intro: what a blueprint is, how to launch one (`gsd-cli claude high`),
   that the pages are generated and how to regenerate them.
2. `## Overview` with `### claude blueprints` and `### codex blueprints`
   (only runtimes the policy defines). Each table: a column per blueprint in
   policy order, its header linking to the page; rows `session`, the five
   phases (`model · effort`), `agents off phase default\*`; under it the
   `> [!NOTE]` defining the asterisk.
3. A line naming the GSD version each runtime's pages were built from.

**Blueprint page (`<runtime>-<blueprint>.md`)**

1. Marker, title `<runtime> <blueprint>`, navigation line:
   `[Index](README.md) · <runtime>: high · medium · low` with the current
   blueprint in bold and the others linked.
2. Launch command, session model and effort, GSD version.
3. The workflow diagram (below).
4. A legend: blue, yellow (★), grey dashed (switched off, with the switch
   named), purple reviewers (dashed: not a default reviewer, used on
   request).
5. `<details>` table of all agents: phase, agent, model, effort, set by
   (`phase` or `agent`), ★ when model or effort differs from the phase
   default.
6. `## Other commands`: every command that starts agents and is not in the
   diagram, with each agent's model and effort and ★; then any catalog agent
   no command starts (in GSD 1.25: `gsd-intel-updater`).

## The diagram

Mermaid `flowchart TB`, as in the spike's final version:

- A session node, then one box per main command in run order, and the
  `/gsd-review` box beside planning with every reviewer in the runtime's
  `reviewer_instances` (name, CLI, model, effort for that CLI). Reviewers in
  `default_reviewers` are solid; the others are dashed and noted "on
  request". *(Decided with the maintainer.)*
- Agent nodes: `name<br/>model · effort`, optional italic note (mode,
  "per plan, in waves", "phase goal", "drift gate", "gap plans").
- A skill step (`ref.skill`) is a nested box titled `/gsd-<skill>` holding
  the agents that command starts; a skill that starts no agents is a single
  node.
- Switched-off steps are grey and dashed, naming the switch
  (`off: workflow.deep_verify`).
- Inside `/gsd-plan-phase`, edges follow `produces` → `consumes` and each
  plan:pre product → planner, labelled with the artifact.
- Classes: `phase` (blue), `override` (yellow), `reviewer` (purple),
  `reviewer_optional` (purple, dashed), `off`
  (grey dashed), `skill` (white).
- Node ids are derived from command, step and agent names, so they are
  stable across runs.

Left-to-right layouts and `direction` inside boxes do not work: Mermaid
ignores a subgraph's direction once its box has outside edges.

## Command and output

```
gsd-cli docs [--check] [--json]
```

- `docs` writes the pages atomically under the existing project lock, and
  prints which files it created, updated, removed or left unchanged.
- `docs --check` writes nothing and prints the same list as differences.
  Exit 0 when nothing differs, 1 when pages differ or are missing.
- `--json` is allowed only with `--check`, keeping the documented rule that
  `--json` never writes; plain `docs --json` is a usage error.
  *(Builder-check call.)* It prints one envelope (schema version 2) with a new `docs` payload:
  per file `path` and `action` (`create`, `update`, `remove`, `unchanged`),
  and the GSD version per runtime. `gsd-cli schema docs` prints its schema.
- Errors use the existing kinds: `version` when a runtime's installed GSD is
  missing or lacks the registry, `policy` for an invalid policy, `os` for
  write failures.

### Drift check and GSD versions

Each generated file records, in its marker, the gsd-cli docs format version
and the GSD version per runtime it was built from. `--check` compares the
recorded GSD versions with the installed ones first. On a mismatch it exits
1 with reason `gsd_version_mismatch`, naming both versions, instead of
showing a content diff. Bumping GSD therefore needs a regenerate and commit,
just as a policy change does.

## Ownership

Every generated file starts with
`<!-- gsd-cli docs: generated, do not edit. format=1 claude=1.25.0 codex=1.25.0 -->`.

- `docs` overwrites a file in `.gsd-cli/` only if it carries the marker, and
  removes a `<runtime>-<blueprint>.md` with the marker whose blueprint no
  longer exists.
- A file at a target path without the marker blocks the run with a
  `config` error naming it; nothing is written.
- Files without the marker are never removed.

## Testing

unittest, run by pytest with `-n auto`, as elsewhere.

- A GSD double with a capability registry, catalog, contracts and workflow
  files, in the style of `tests/resolver_fixtures.py`.
- Golden-file tests for the index and one page per runtime.
- Determinism: two runs produce identical bytes; output contains no
  temporary or home paths.
- `--check`: clean, content drift, missing page, stale page,
  `gsd_version_mismatch`; it writes nothing (snapshot the tree).
- Ownership: an unmarked file blocks; a removed blueprint's page is deleted;
  unmarked extra files survive.
- Switches come from `config.default.json`; an edited `.planning/config.json`
  changes nothing.
- An installation without the registry gives a `version` error.
- JSON output validates against `gsd-cli schema docs`.

## Documentation and release

- `README.md` and `docs/`: the command, the folder, and an example CI job
  that installs GSD with `npx` and runs `gsd-cli docs --check`.
- `CHANGELOG.md`: an Added entry. Released as a minor version.
- The `jacob-consulting/skills` gsd-cli skill learns the command (regenerate
  after policy edits; never edit the pages), per the usual skill release.

## Left to the builder

- Module boundaries inside `gsd_cli/docs.py` and how rendering is split.
- The exact intro and legend wording.
- How the core-agent table is encoded in `gsd_cli/data/`.
- Order of the "Other commands" table (alphabetical in the spike).
