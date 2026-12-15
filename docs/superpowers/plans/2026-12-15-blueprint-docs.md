# `gsd-cli docs` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `gsd-cli docs [--check] [--json]` writes and checks linked Markdown blueprint pages with Mermaid workflow diagrams in `.gsd-cli/`.

**Architecture:** `gsd_structure.py` reads the installed GSD (capability registry through a Node bridge, catalog, workflow and command files, agent contracts) into a `GsdStructure`. `docs.py` combines it with the policy and the tracked defaults into one `BlueprintView` per blueprint, plans file actions under an ownership marker, and writes or checks them. `docs_render.py` turns views into Markdown and Mermaid and has no I/O. `cli.py` only parses options and prints.

**Tech Stack:** Python 3.10+, Click, Pydantic (JSON output models only), Node (bridge), unittest run by pytest `-n auto`.

**Spec:** `docs/superpowers/specs/2026-12-15-blueprint-docs-design.md`

## Global Constraints

- Runtime dependencies: Click, Pydantic and the standard library only. Node is already required by the preview bridge.
- Domain modules import no Click. Keep Click in `cli.py`.
- Inputs are `gsd-cli.config.json`, `.planning/config.default.json` and the installed GSD only. Never read `.planning/config.json`.
- Output contains no timestamps, absolute paths, user or host names. Same inputs give the same bytes.
- Pages require `bin/lib/capability-registry.cjs` (GSD 1.25.0 or later) for each runtime the policy defines, independent of `gsd.min_version`.
- Writes only inside `.gsd-cli/`, only by `gsd-cli docs` without `--check`, atomically (`config.atomic_write`) under `config.locked(root)`.
- Marker, first line of every generated file: `<!-- gsd-cli docs: generated, do not edit. format=1 claude=1.25.0 codex=1.25.0 -->` (runtimes in policy order, versions as installed).
- `--json` is allowed only with `--check`; envelope `schema_version` 2.
- Four-space indentation, two-space JSON, unittest-style tests, always run with `python -m pytest -n auto`.

## Review Focus

1. A runtime the policy defines has no installed GSD, or one without the registry: `docs` fails with a `version` error naming the runtime and its directory, and writes nothing (not even the other runtime's pages). Test in Task 5.
2. A file without the marker sits at a target path (a teammate hand-wrote `.gsd-cli/README.md`): `docs` blocks with a `config` error naming it and writes nothing; `--check` reports it the same way. Test in Task 5.
3. A blueprint is removed from the policy: its marked page is deleted, the index and sibling navigation no longer link to it, and an unmarked extra file in `.gsd-cli/` survives. Test in Task 5.
4. An agent's catalog phase has no entry in the blueprint's `phases` (or `phaseType` is missing), so `policy.resolve` yields `model`/`effort` `None`: the page shows `GSD default` and the agent is not starred, never the text `None`. Test in Task 2.
5. Model names, reviewer names or notes that contain Mermaid-significant characters (`"`, `<`, `>`, `|`, `#`): labels are escaped (`"` → `#quot;`, `<` → `#lt;`, `>` → `#gt;`) so the diagram still parses, and the escaped value appears in the label. Test in Task 3.

---

## File Structure

- Create `gsd_cli/data/docs-registry.cjs`: Node bridge; prints registry facts as JSON.
- Create `gsd_cli/data/docs-workflow.json`: hand-written core agents per main command and fallback switch defaults, written against GSD 1.25.0.
- Create `gsd_cli/gsd_structure.py`: `GsdStructure`, `Step`, `read_structure()`.
- Create `gsd_cli/docs.py`: switches, `BlueprintView`, file planning, `generate()`, `check()`.
- Create `gsd_cli/docs_render.py`: `render_page()`, `render_index()`, `marker()`, `parse_marker()`.
- Modify `gsd_cli/models.py`: `DocsFile`, `DocsData`, `DocsEnvelope`, `SCHEMAS['docs']`, `JSON_COMMANDS`.
- Modify `gsd_cli/cli.py`: `docs` command.
- Modify `pyproject.toml`: nothing (`data/*.json` and `data/*.cjs` are already package data).
- Create `tests/docs_fixtures.py`: an installed-GSD double for docs.
- Create `tests/test_gsd_structure.py`, `tests/test_docs.py`, `tests/test_docs_render.py`, `tests/golden/docs/` (golden pages).
- Modify `tests/test_json_output.py`: schema list and docs envelope.
- Modify `README.md`, `docs/configuration.md` (or a new `docs/blueprint-docs.md` linked from `docs/index.md`), `CHANGELOG.md`, `AGENTS.md`.

---

### Task 1: Read the installed GSD structure

**Files:**
- Create: `gsd_cli/data/docs-registry.cjs`, `gsd_cli/gsd_structure.py`, `tests/docs_fixtures.py`
- Test: `tests/test_gsd_structure.py`

**Interfaces:**
- Consumes: `resolver.load_catalog(installation: Path) -> dict`, `versions.read_version(path: Path) -> str`, `versions.VersionError`, `config.ConfigError`, `resolver.QUERY_TIMEOUT`, `resolver.OUTPUT_LIMIT`.
- Produces:
  ```python
  @dataclass(frozen=True)
  class Step:
      point: str                    # 'plan:pre', 'execute:wave:post', ...
      cap_id: str
      agent: str | None             # ref.agent
      skill: str | None             # ref.skill (command name without /gsd-)
      produces: tuple[str, ...]
      consumes: tuple[str, ...]
      when: str | None
      activation: str | None        # the capability's activationKey

  @dataclass(frozen=True)
  class GsdStructure:
      version: str                                  # VERSION file
      phases: dict[str, str | None]                 # agent -> catalog phaseType
      steps: tuple[Step, ...]                       # registry order, agent/skill refs only
      schema_defaults: dict[str, object]            # configSchema[key].default where present
      commands: dict[str, tuple[str, ...]]          # real command -> agents it starts, sorted

  def read_structure(installation: Path) -> GsdStructure
  ```
- Fixture: `install_docs_gsd(directory: Path, version='1.25.0', *, registry=True) -> Path` in `tests/docs_fixtures.py`, returning the `gsd-core` path. It builds on `test_versions.install_gsd` and writes the catalog, registry module, `commands/gsd/*.md`, `workflows/**` and `references/agent-contracts.md` listed in Step 1.

- [ ] **Step 1: Write the fixture and failing tests**

The fixture's registry module (`bin/lib/capability-registry.cjs`) exports `byLoopPoint` as `{point: {steps: [...], contributions: [...], gates: [...]}}`, `capabilities` as a list of `{id, activationKey}`, and `configSchema` as `{key: {default}}`. Its steps, in this order:

| point | capId | ref | produces | consumes | when |
|---|---|---|---|---|---|
| plan:pre | intel | `{command: 'intel api-surface'}` | | | intel.enabled |
| plan:pre | research | `{agent: 'gsd-phase-researcher'}` | RESEARCH.md | CONTEXT.md | workflow.research |
| plan:pre | ui | `{skill: 'ui-phase'}` | UI-SPEC.md | CONTEXT.md | workflow.ui_phase |
| plan:pre | pattern-mapper | `{agent: 'gsd-pattern-mapper'}` | PATTERNS.md | RESEARCH.md | workflow.pattern_mapper |
| execute:wave:post | code-review | `{skill: 'code-review'}` | REVIEW.md | | workflow.code_review |
| execute:post | code-review | `{skill: 'code-review'}` | REVIEW.md | SUMMARY.md | workflow.code_review |
| verify:pre | deep-verify | `{agent: 'gsd-behavior-verifier'}` | | PLAN.md | workflow.deep_verify |
| ship:post | mempalace | `{agent: 'gsd-mempalace-curator'}` | | UAT.md | mempalace.enabled |

Capabilities: `deep-verify` activationKey `workflow.deep_verify`, `mempalace` activationKey `mempalace.enabled`. `configSchema` defaults: `workflow.research` true, `workflow.ui_phase` true, `workflow.pattern_mapper` true, `workflow.code_review` true, `workflow.deep_verify` false, `mempalace.enabled` false.

Files that decide command membership:
- `commands/gsd/` for `discuss-phase`, `plan-phase`, `execute-phase`, `verify-work`, `ship`, `review`, `ui-phase`, `code-review`, `map-codebase`, `new-project`.
- `workflows/plan-phase.md` with `subagent_type="gsd-planner"` and `subagent_type="gsd-plan-checker"`.
- `workflows/ui-phase.md` with "Spawn `gsd-ui-researcher`".
- `workflows/code-review.md` with `resolve-model gsd-code-reviewer`.
- `workflows/map-codebase.md` naming `workflows/scan.md`.
- `workflows/scan.md` spawning `gsd-codebase-mapper`.
- `workflows/verify-work/detail/elaboration.md` naming `workflows/diagnose-issues.md`.
- `workflows/diagnose-issues.md` spawning `gsd-debugger`.
- `workflows/orphan.md` spawning `gsd-executor`, referenced by nothing.
- `workflows/new-project.md` with no spawn text.
- `references/agent-contracts.md` with a registry row for `gsd-roadmapper` consumed by `gsd-core/workflows/new-project.md`, and one for `gsd-plan-checker` consumed by `gsd-core/workflows/ui-phase.md`.

Tests in `tests/test_gsd_structure.py` (skip without Node, like `test_resolver.py`):

```python
def test_steps_keep_registry_order_and_drop_command_refs(self):
    s = read_structure(self.core)
    self.assertEqual([(x.point, x.cap_id) for x in s.steps][:3],
                     [('plan:pre', 'research'), ('plan:pre', 'ui'), ('plan:pre', 'pattern-mapper')])
    self.assertNotIn('intel', {x.cap_id for x in s.steps})
    self.assertEqual(next(x for x in s.steps if x.cap_id == 'deep-verify').activation, 'workflow.deep_verify')

def test_schema_defaults_and_version(self):
    s = read_structure(self.core)
    self.assertEqual((s.version, s.schema_defaults['workflow.deep_verify']), ('1.25.0', False))

def test_spawns_follow_references_to_real_commands(self):
    c = read_structure(self.core).commands
    self.assertEqual(c['plan-phase'], ('gsd-plan-checker', 'gsd-planner'))
    self.assertEqual(c['ui-phase'], ('gsd-ui-researcher',))           # contract row ignored: spawns found
    self.assertEqual(c['map-codebase'], ('gsd-codebase-mapper',))     # via scan.md
    self.assertIn('gsd-debugger', c['verify-work'])                   # via diagnose-issues.md
    self.assertNotIn('scan', c); self.assertNotIn('orphan', c)
    self.assertNotIn('gsd-executor', {a for agents in c.values() for a in agents})

def test_contracts_fill_commands_without_spawns(self):
    self.assertEqual(read_structure(self.core).commands['new-project'], ('gsd-roadmapper',))

def test_installation_without_registry_is_a_version_error(self):
    core = install_docs_gsd(self.root / 'old', registry=False)
    with self.assertRaisesRegex(VersionError, 'capability-registry.cjs.*1.25.0'):
        read_structure(core)

def test_bridge_writes_nothing(self):
    before = snapshot(self.root); read_structure(self.core); self.assertEqual(snapshot(self.root), before)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest -n auto tests/test_gsd_structure.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'gsd_cli.gsd_structure'`.

- [ ] **Step 3: Implement the bridge and `read_structure`**

`docs-registry.cjs` reads `{installation}` from stdin JSON, `require`s only `bin/lib/capability-registry.cjs`, and prints `{steps, activation, schema_defaults}`. `steps` are the `byLoopPoint[*].steps` entries in object order, with `ref.agent` or `ref.skill` only. `activation` maps capability id → activationKey. `schema_defaults` maps key → default for keys that have one. Run it like `resolver.run_bridge` does (`node -e`, a temporary working directory, `QUERY_TIMEOUT`, `OUTPUT_LIMIT`), raising `ConfigError` with stderr lines on failure.

Before running Node:
- If the installation directory or its `VERSION` file is missing, raise `VersionError(f'{installation}: no GSD installation')`.
- If `bin/lib/capability-registry.cjs` is missing, raise `VersionError(f'{installation}: gsd-cli docs needs GSD 1.25.0 or later (no bin/lib/capability-registry.cjs)')`.

Command membership, done in Python:
- A file *spawns* `gsd-x` when it matches `subagent_type=?[:=]? ?"?(gsd-[a-z-]+)`, `resolve-model (gsd-[a-z-]+)` or ``[Ss]pawn(?:s|ing)?\W{0,3}(gsd-[a-z-]+)``. Only agents in the catalog count.
- A workflow's command name is its first path component under `workflows/`, without `.md`. A name is *real* when `commands/gsd/<name>.md` exists.
- Spawns of non-real names are credited, transitively, to every real command whose command or workflow files reference `workflows/<name>.md`. Guard against cycles. Unreached names are dropped.
- A real command with no spawns falls back to the commands its contract rows list under "Consumed by" (`gsd-core/workflows/<name>(.md|/…)`). Never take the union.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest -n auto tests/test_gsd_structure.py`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add gsd_cli/data/docs-registry.cjs gsd_cli/gsd_structure.py tests/docs_fixtures.py tests/test_gsd_structure.py
git commit -m "Read GSD workflow structure for blueprint pages"
```

---

### Task 2: Build blueprint views from policy, defaults and GSD

**Files:**
- Create: `gsd_cli/data/docs-workflow.json`, `gsd_cli/docs.py` (views part)
- Test: `tests/test_docs.py`

**Interfaces:**
- Consumes: `GsdStructure`, `Step` (Task 1), `policy.resolve(p, runtime, blueprint, catalog) -> dict` (its `agents[name]` has `phase`, `model`, `effort`, `model_source`, `effort_source`).
- Produces:
  ```python
  @dataclass(frozen=True)
  class AgentView:
      name: str
      phase: str | None
      model: str | None          # None renders as 'GSD default'
      effort: str | None
      set_by: Literal['phase', 'agent']   # 'agent' if either source is under .agents.
      differs: bool              # (model, effort) != the blueprint's phases[phase]; False when model is None

  @dataclass(frozen=True)
  class ReviewerView:
      name: str; cli: str; model: str; effort: str; default: bool

  @dataclass(frozen=True)
  class BlueprintView:
      runtime: str
      name: str
      session_model: str
      session_effort: str
      phases: dict[str, dict]          # the blueprint's phases, policy order
      agents: dict[str, AgentView]
      reviewers: tuple[ReviewerView, ...]   # reviewer_instances order
      structure: GsdStructure
      switches: Switches

  class Switches:
      def __init__(self, defaults: dict, structure: GsdStructure, fallbacks: dict): ...
      def value(self, key: str) -> object        # config.default.json (dotted path) → schema default → fallback → None
      def on(self, condition: str | None) -> bool   # None → True; 'key=value' → equality; 'key' → truthy
      def step_on(self, step: Step) -> bool         # on(step.activation) and on(step.when)

  def load_workflow() -> dict           # parses gsd_cli/data/docs-workflow.json
  def build_views(policy: dict, defaults: dict, structures: dict[str, GsdStructure],
                  catalogs: dict[str, dict]) -> list[BlueprintView]   # runtimes and blueprints in policy order
  ```
- `docs-workflow.json` shape (key names fixed, contents from the spec's core-agent table):
  ```json
  {"gsd": "1.25.0",
   "fallbacks": {"workflow.plan_check": true, "workflow.verifier": true, "workflow.discuss_mode": "discuss"},
   "commands": [{"command": "discuss-phase", "produces": "CONTEXT.md",
                 "core": [{"agent": "gsd-assumptions-analyzer", "note": "assumptions mode",
                           "when": "workflow.discuss_mode=assumptions"},
                          {"agent": "gsd-advisor-researcher", "note": "advisor mode, when USER-PROFILE.md exists"}]}]}
  ```
  Each core entry may also carry `"after": "steps:<point>"`. Execution order between core agents and registry steps is fixed by the renderer (Task 3), not here.

- [ ] **Step 1: Write the failing tests**

```python
def test_differs_compares_values_not_sources(self):
    # policy: high blueprint, planning fable/high, agents.gsd-planner.effort high
    v = self.view('claude', 'high')
    self.assertEqual((v.agents['gsd-planner'].set_by, v.agents['gsd-planner'].differs), ('agent', False))
    self.assertTrue(v.agents['gsd-pattern-mapper'].differs)            # opus/medium under fable/high

def test_agent_without_phase_default_is_gsd_default(self):           # Review Focus 4
    a = self.view('claude', 'high').agents['gsd-unphased']            # catalog entry without phaseType
    self.assertEqual((a.model, a.effort, a.differs), (None, None, False))

def test_switches_read_tracked_defaults_then_schema_then_fallback(self):
    s = Switches({'workflow': {'research': False}}, self.structure, load_workflow()['fallbacks'])
    self.assertEqual((s.value('workflow.research'), s.value('workflow.ui_phase'),
                      s.value('workflow.plan_check'), s.value('workflow.unknown')), (False, True, True, None))
    self.assertTrue(s.on('workflow.discuss_mode=discuss'))
    self.assertFalse(s.step_on(step('ship:post', 'mempalace', activation='mempalace.enabled', when='mempalace.enabled')))

def test_working_config_is_never_read(self):
    (self.project / '.planning/config.json').write_text('{"workflow": {"research": false}}')
    self.assertTrue(self.view('claude', 'high').switches.value('workflow.research'))

def test_reviewers_all_instances_defaults_marked(self):
    r = self.view('claude', 'high').reviewers
    self.assertEqual([x.name for x in r], list(self.policy['runtimes']['claude']['review']['reviewer_instances']))
    self.assertEqual({x.name for x in r if x.default}, set(self.policy['runtimes']['claude']['review']['default_reviewers']))
    self.assertEqual(r[0].effort, self.policy['runtimes']['claude']['review']['effort'][r[0].cli])
```

`self.view(runtime, name)` builds views from the starter policy (`policy.load_default()`), the Task 1 fixture structure and its catalog, plus one extra catalog agent `gsd-unphased` without `phaseType`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest -n auto tests/test_docs.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'gsd_cli.docs'`.

- [ ] **Step 3: Implement `docs-workflow.json`, `Switches`, `load_workflow`, `build_views`**

Use `policy.resolve` per blueprint. `defaults` is the parsed `.planning/config.default.json`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest -n auto tests/test_docs.py`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add gsd_cli/data/docs-workflow.json gsd_cli/docs.py tests/test_docs.py
git commit -m "Build blueprint views for gsd-cli docs"
```

---

### Task 3: Render a blueprint page

**Files:**
- Create: `gsd_cli/docs_render.py` (page part), `tests/golden/docs/claude-high.md`
- Test: `tests/test_docs_render.py`

**Interfaces:**
- Consumes: `BlueprintView`, `AgentView`, `ReviewerView`, `Switches`, `load_workflow()` (Task 2).
- Produces:
  ```python
  FORMAT = 1
  def marker(versions: dict[str, str]) -> str        # exact text in Global Constraints, ends with '\n'
  def parse_marker(text: str) -> dict[str, str] | None  # {'format': '1', 'claude': '1.25.0', ...}; None if absent
  def page_name(runtime: str, blueprint: str) -> str   # 'claude-high.md'
  def render_page(view: BlueprintView, siblings: list[str], versions: dict[str, str]) -> str
  ```

Page layout (spec, "Page content" and "The diagram"):
1. Marker.
2. `# <runtime> <blueprint>`.
3. Navigation: `[Index](README.md) · <runtime>: **high** · [medium](claude-medium.md) · [low](claude-low.md)`.
4. Launch line `` `gsd-cli <runtime> <blueprint>` ``, session `model · effort`, `GSD <version>`.
5. The Mermaid block.
6. The legend.
7. `<details><summary>All agents</summary>` table `| Phase | Agent | Model | Effort | Set by |` (★ after the agent name when `differs`).
8. `## Other commands`.
9. The line naming agents no command starts.

Mermaid, `flowchart TB`. Same structure as the spike:
- session node `S`.
- One subgraph per main command in `docs-workflow.json` order, with ids `discuss`, `plan`, `execute`, `verify` and `ship`, titled `/gsd-<command> → <produces>`.
- `review`, titled `/gsd-review → REVIEWS.md`.
- Edges `S --> discuss -->|CONTEXT.md| plan -->|PLAN.md| execute -->|SUMMARY.md| verify --> ship`.
- `plan -.->|PLAN.md| review`, and `review -.->|"--reviews: replan"| plan`.
- Inside plan: for each plan:pre step whose `consumes` matches another step's `produces`, an edge labelled with the artifact. Each plan:pre product goes to the planner, labelled with the artifact, or dotted and unlabelled when the step is off. Then planner → plan-checker, and plan-checker `-.->|revise, max 3|` planner.
- Execute: drift-gate mapper `-.->` executor. For each wave-post step, executor `-->|each wave|` step `-->` verifier. A step registered at both wave:post and post is drawn once.
- Verify: verify:pre steps `-.->` the `uat` node, `uat -->|gaps|` gap planner `-->` gap checker, and `uat -->` each verify:post step.
- A registry step at a point the renderer does not place goes inside its command's box (`discuss:*` → discuss, `plan:*` → plan, `execute:*` → execute, `verify:*` → verify, `ship:*` → ship) without edges.
- A skill step with agents is a nested subgraph `/gsd-<skill>`; without agents it's a single node.
- A switched-off step or core agent is class `off`, with italic `off: <key>`.
- Node ids: `<scope>_<name>`, with every non-alphanumeric character replaced by `_`.
- `classDef phase fill:#e8f0fe,stroke:#6b8fd6,color:#000`
- `classDef override fill:#fff3cd,stroke:#b8860b,color:#000`
- `classDef reviewer fill:#efe7fb,stroke:#8a63d2,color:#000`
- `classDef reviewer_optional fill:#efe7fb,stroke:#8a63d2,color:#000,stroke-dasharray: 4 4`
- `classDef skill fill:#fff,stroke:#999,color:#000`
- `classDef off fill:#f4f4f4,stroke:#aaa,color:#777,stroke-dasharray: 4 4`
- Optional reviewers carry the italic note `on request`.

- [ ] **Step 1: Write the failing tests**

```python
def test_marker_round_trip(self):
    text = marker({'claude': '1.25.0', 'codex': '1.24.1'})
    self.assertEqual(text, '<!-- gsd-cli docs: generated, do not edit. format=1 claude=1.25.0 codex=1.24.1 -->\n')
    self.assertEqual(parse_marker(text + '# x\n'), {'format': '1', 'claude': '1.25.0', 'codex': '1.24.1'})
    self.assertIsNone(parse_marker('# hand written\n'))

def test_page_navigation_bolds_current_and_links_siblings(self):
    page = render_page(self.view('claude', 'medium'), ['high', 'medium', 'low'], VERSIONS)
    self.assertIn('[Index](README.md) · claude: [high](claude-high.md) · **medium** · [low](claude-low.md)', page)

def test_switched_off_steps_and_core_agents_are_off_class(self):
    page = render_page(self.view('claude', 'high'), ['high'], VERSIONS)   # deep_verify off, plan_check false in defaults
    self.assertRegex(page, r'gsd-behavior-verifier<br/>.*<i>off: workflow.deep_verify</i>"\]:::off')
    self.assertRegex(page, r'gsd-plan-checker<br/>.*<i>off: workflow.plan_check</i>"\]:::off')

def test_reviewers_defaults_solid_others_dashed(self):
    page = render_page(self.view('claude', 'high'), ['high'], VERSIONS)
    self.assertRegex(page, r'rv_astra_review\[".*"\]:::reviewer\n')
    self.assertRegex(page, r'rv_deepseek_review\[".*<i>on request</i>"\]:::reviewer_optional')

def test_labels_escape_mermaid_characters(self):             # Review Focus 5
    page = render_page(self.view_with_model('claude', 'high', 'gsd-planner', 'a"b<c>|#d'), ['high'], VERSIONS)
    self.assertIn('a#quot;b#lt;c#gt;#124;#35;d', page)

def test_unplaced_registry_step_lands_in_its_command_box(self):
    page = render_page(self.view_with_extra_step('verify:post', 'newcap', agent='gsd-verifier'), ['high'], VERSIONS)
    self.assertRegex(page, r'subgraph verify\[[^\n]*\n(?:(?!  end\n).*\n)*?    verify_post_gsd_verifier\[')

def test_page_matches_golden_and_is_deterministic(self):
    page = render_page(self.view('claude', 'high'), ['high', 'medium', 'low'], VERSIONS)
    self.assertEqual(page, render_page(self.view('claude', 'high'), ['high', 'medium', 'low'], VERSIONS))
    self.assertEqual(page, (GOLDEN / 'claude-high.md').read_text())
    self.assertNotIn(str(Path.home()), page)
```

The golden file is written once from the first passing render. It's reviewed by rendering it with `npx -y -p @mermaid-js/mermaid-cli mmdc -i <extracted block> -o /tmp/…png` and checking the picture against the spec before it's committed.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest -n auto tests/test_docs_render.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'gsd_cli.docs_render'`.

The view fixture's `config.default.json` sets `workflow.plan_check` to false and leaves `workflow.deep_verify` unset.

- [ ] **Step 3: Implement `marker`, `parse_marker`, `page_name`, `render_page`**

Escape labels in a single pass (`str.translate`), so the `#` in an inserted entity is never escaped again.

- [ ] **Step 4: Run the tests to verify they pass, then render the golden diagram with mmdc and inspect it**

Run: `python -m pytest -n auto tests/test_docs_render.py`
Expected: all pass. mmdc exits 0, and the PNG shows the command boxes in run order.

- [ ] **Step 5: Commit**

```bash
git add gsd_cli/docs_render.py tests/test_docs_render.py tests/golden/docs/claude-high.md
git commit -m "Render blueprint pages with a command-based workflow diagram"
```

---

### Task 4: Render the index

**Files:**
- Modify: `gsd_cli/docs_render.py`
- Create: `tests/golden/docs/README.md`
- Test: `tests/test_docs_render.py`

**Interfaces:**
- Consumes: `BlueprintView` (Task 2), `marker`, `page_name` (Task 3).
- Produces: `render_index(views: list[BlueprintView], versions: dict[str, str]) -> str`.

Index layout (spec, "Index"):
1. Marker.
2. `# gsd-cli blueprints`.
3. The intro paragraph: what a blueprint is, `gsd-cli claude high`, "generated by `gsd-cli docs`; do not edit", and how to regenerate.
4. `## Overview`.
5. Per runtime `### <runtime> blueprints`, then the table, then a blank line and the note.
6. A final line `Built from GSD <version> (<runtime>)` for each runtime.

The table has a header `| | [`high`](claude-high.md) | … |` and rows `session`, then `discuss`, `research`, `planning`, `execution`, `verification` (as `model · effort`, `GSD default` when absent), then `agents off phase default\*`. The note's exact text:

```
> [!NOTE]
> \* Agents that run with a different model or effort than their phase's default in that blueprint: the highlighted boxes in its diagram and the ★ rows in its agent table. The rest of its agents run exactly at their phase's model and effort.
```

- [ ] **Step 1: Write the failing tests**

```python
def test_index_links_every_blueprint_page(self):
    index = render_index(self.all_views(), VERSIONS)
    for runtime, name in (('claude', 'high'), ('codex', 'xhigh')):
        self.assertIn(f'[`{name}`]({runtime}-{name}.md)', index)

def test_index_counts_and_note(self):
    index = render_index(self.all_views(), VERSIONS)
    self.assertRegex(index, r'\| agents off phase default\\\* \| \d+ \|')
    self.assertEqual(index.count('> [!NOTE]'), 2)

def test_index_matches_golden(self):
    self.assertEqual(render_index(self.all_views(), VERSIONS), (GOLDEN / 'README.md').read_text())
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest -n auto tests/test_docs_render.py`
Expected: FAIL with `ImportError: cannot import name 'render_index'`.

- [ ] **Step 3: Implement `render_index`**

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest -n auto tests/test_docs_render.py`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add gsd_cli/docs_render.py tests/test_docs_render.py tests/golden/docs/README.md
git commit -m "Render the blueprint index for gsd-cli docs"
```

---

### Task 5: Plan, write and check the files

**Files:**
- Modify: `gsd_cli/docs.py`
- Test: `tests/test_docs.py`

**Interfaces:**
- Consumes: `read_structure` (Task 1), `build_views`, `load_workflow` (Task 2), `render_page`, `render_index`, `parse_marker`, `page_name` (Tasks 3–4), `config.locked`, `config.atomic_write`, `config.read_bytes`, `config.read_json`, `config.POLICY`, `config.DEFAULT`, `policy.validate`, `versions.installation_dir`, `resolver.load_catalog`.
- Produces:
  ```python
  DOCS_DIR = '.gsd-cli'

  @dataclass(frozen=True)
  class FileAction:
      path: str                         # relative, e.g. '.gsd-cli/claude-high.md'
      action: Literal['create', 'update', 'remove', 'unchanged']
      content: str | None               # None for remove

  @dataclass(frozen=True)
  class DocsResult:
      files: tuple[FileAction, ...]     # sorted by path
      versions: dict[str, str]          # installed GSD per runtime, policy order
      reason: Literal['ok', 'drift', 'gsd_version_mismatch']
      recorded: dict[str, str]          # versions found in existing markers ({} if none)

  def plan_files(root: Path) -> DocsResult      # reads inputs, renders, compares; never writes
  def generate(root: Path) -> DocsResult        # plan_files under config.locked, then applies actions
  def check(root: Path) -> DocsResult           # plan_files; reason from comparison
  ```

Rules:
- Read every runtime's structure before rendering. Any `VersionError` aborts before planning, so nothing is written.
- A target path holding a file without a marker raises `config.ConfigError(f'{path}: not generated by gsd-cli docs; move it away or delete it')`.
- A marked `<runtime>-<blueprint>.md` whose blueprint no longer exists becomes `remove`.
- Unmarked other files are ignored.
- `check`: if any existing marker records versions different from the installed ones, `reason='gsd_version_mismatch'`. Otherwise `reason='drift'` if any action isn't `unchanged`, else `'ok'`.
- `generate` applies `create`/`update` with `atomic_write(path, content, before=…)` and `remove` with `atomic_write(path, None, before=…)`, creating `.gsd-cli/` if needed.

- [ ] **Step 1: Write the failing tests**

```python
def test_generate_then_check_is_clean(self):
    generate(self.project); self.assertEqual(check(self.project).reason, 'ok')

def test_check_never_writes(self):
    before = self.snapshot(); check(self.project); self.assertEqual(self.snapshot(), before)

def test_policy_edit_is_drift(self):
    generate(self.project); self.edit_policy(lambda p: p['runtimes']['claude']['blueprints']['high']['session'].update(effort='medium'))
    r = check(self.project)
    self.assertEqual((r.reason, [f.path for f in r.files if f.action == 'update']), ('drift', ['.gsd-cli/README.md', '.gsd-cli/claude-high.md']))

def test_gsd_upgrade_is_version_mismatch(self):
    generate(self.project); install_docs_gsd(self.home / '.claude', version='1.26.0')
    r = check(self.project)
    self.assertEqual((r.reason, r.recorded['claude'], r.versions['claude']), ('gsd_version_mismatch', '1.25.0', '1.26.0'))

def test_unmarked_target_blocks_and_writes_nothing(self):          # Review Focus 2
    (self.project / '.gsd-cli').mkdir(); (self.project / '.gsd-cli/README.md').write_text('# ours\n')
    before = self.snapshot()
    with self.assertRaisesRegex(config.ConfigError, r'\.gsd-cli/README\.md: not generated by gsd-cli docs'):
        generate(self.project)
    self.assertEqual(self.snapshot(), before)

def test_removed_blueprint_page_is_deleted_unmarked_files_survive(self):   # Review Focus 3
    generate(self.project); (self.project / '.gsd-cli/notes.md').write_text('mine\n')
    self.edit_policy(lambda p: p['runtimes']['claude']['blueprints'].pop('low'))
    generate(self.project)
    self.assertFalse((self.project / '.gsd-cli/claude-low.md').exists())
    self.assertTrue((self.project / '.gsd-cli/notes.md').exists())
    self.assertNotIn('claude-low.md', (self.project / '.gsd-cli/README.md').read_text())

def test_missing_runtime_installation_writes_nothing(self):          # Review Focus 1
    shutil.rmtree(self.home / '.codex')
    before = self.snapshot()
    with self.assertRaisesRegex(VersionError, 'codex'):
        generate(self.project)
    self.assertEqual(self.snapshot(), before)
```

The project fixture runs `init` with the starter policy, as `test_gsd_cli.GsdCliFixture.initialize` does, but installs `install_docs_gsd` for both runtimes under `self.home`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest -n auto tests/test_docs.py`
Expected: FAIL with `ImportError: cannot import name 'generate'`.

- [ ] **Step 3: Implement `FileAction`, `DocsResult`, `plan_files`, `generate`, `check`**

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest -n auto tests/test_docs.py`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add gsd_cli/docs.py tests/test_docs.py
git commit -m "Write and check gsd-cli docs pages with ownership markers"
```

---

### Task 6: The `docs` command and its JSON envelope

**Files:**
- Modify: `gsd_cli/models.py`, `gsd_cli/cli.py`
- Test: `tests/test_json_output.py`, `tests/test_gsd_cli.py`

**Interfaces:**
- Consumes: `docs.generate`, `docs.check`, `DocsResult` (Task 5).
- Produces:
  ```python
  class DocsFile(Model):
      path: str
      action: Literal['create', 'update', 'remove', 'unchanged']
  class DocsData(Model):
      project: str
      files: list[DocsFile]
      gsd_versions: dict[str, str]
      recorded_gsd_versions: dict[str, str]
      reason: Literal['ok', 'drift', 'gsd_version_mismatch']
  class DocsEnvelope(Envelope[DocsData]):
      command: Literal['docs'] = 'docs'
  ```
  `JSON_COMMANDS` gains `'docs'`. `SCHEMAS['docs'] = DocsEnvelope`.

CLI behaviour:
- `gsd-cli docs` prints one line per file that isn't `unchanged`, e.g. `created .gsd-cli/claude-high.md` (verbs: `created`, `updated`, `removed`), then `Pages are current.` when nothing changed. Exit 0.
- `gsd-cli docs --check` prints the same lines as `would create` / `would update` / `would remove`. On drift it ends with `Pages are out of date; run gsd-cli docs and commit .gsd-cli/.` and exits 1. On a version mismatch it prints `Pages were built from GSD <recorded> (<runtime>), installed is <installed>; run gsd-cli docs and commit .gsd-cli/.` and exits 1.
- `--check --json`: one `DocsEnvelope`. `ok` is true only for `ok`. Otherwise the error is `ErrorInfo(kind='requirements', message=<the same last line>)`, with `data` still present. Exit codes as above.
- `docs --json` without `--check`: `click.UsageError('--json requires --check: gsd-cli docs --check --json')`, exit 2, usage envelope with `command: 'docs'`.

- [ ] **Step 1: Write the failing tests**

```python
def test_docs_json_requires_check(self):
    result = self.run_launcher('docs', '--json')
    self.assertEqual(result.returncode, 2)
    body = self.envelope(result)
    self.assertEqual((body['command'], body['error']['kind']), ('docs', 'usage'))
    self.assertFalse((self.project / '.gsd-cli').exists())

def test_docs_check_json_reports_drift(self):
    self.initialize_docs()
    result = self.run_launcher('docs', '--check', '--json')
    body = self.envelope(result)
    self.assertEqual((result.returncode, body['ok'], body['data']['reason'], body['error']['kind']),
                     (1, False, 'drift', 'requirements'))
    self.assertIn({'path': '.gsd-cli/README.md', 'action': 'create'}, body['data']['files'])

def test_docs_writes_then_check_passes(self):
    self.initialize_docs()
    self.assertEqual(self.run_launcher('docs').returncode, 0)
    result = self.run_launcher('docs', '--check')
    self.assertEqual((result.returncode, result.stdout.strip()), (0, 'Pages are current.'))
```

Also extend the existing schema test so that `docs` is in `gsd-cli schema` output, and the drift envelope validates against `gsd-cli schema docs`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest -n auto tests/test_json_output.py tests/test_gsd_cli.py`
Expected: the new tests FAIL (`No such command 'docs'`).

- [ ] **Step 3: Implement the models and the `docs` command**

- [ ] **Step 4: Run the full suite**

Run: `python -m pytest -n auto tests`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add gsd_cli/models.py gsd_cli/cli.py tests/test_json_output.py tests/test_gsd_cli.py
git commit -m "Add gsd-cli docs command with --check and JSON output"
```

---

### Task 7: Documentation, changelog and a real-project check

**Files:**
- Modify: `README.md` (command list and a short section), `docs/index.md`, `AGENTS.md` (project structure and command list), `CHANGELOG.md` (Unreleased → Added)
- Create: `docs/blueprint-docs.md`

`docs/blueprint-docs.md` covers:
- what the pages show
- that `.gsd-cli/` is committed and owned by `gsd-cli docs`
- the marker
- regenerating after policy, defaults or GSD changes
- the `gsd_version_mismatch` case
- an example GitHub Actions job:
  - checkout
  - setup-node
  - setup-python
  - `pipx install gsd-workflow-cli`
  - `npx -y @opengsd/gsd-core@<version>` for each runtime the policy defines (`--claude --global`, `--codex --global`)
  - `gsd-cli docs --check`

Look up the exact installer flags in the installed GSD's own docs or README before writing them; don't guess.

- [ ] **Step 1: Write the documentation and the changelog entry**

The changelog entry:

```
### Added

- `gsd-cli docs` writes linked Markdown pages for every blueprint into `.gsd-cli/`: an index comparing the blueprints and one page per blueprint with a Mermaid diagram of the GSD workflow, showing which command starts which agent with which model and effort. `gsd-cli docs --check` fails when the committed pages no longer match the policy, the tracked defaults or the installed GSD, so CI can keep them current.
```

- [ ] **Step 2: Generate pages for dpl-examples into a scratch copy and render every diagram**

Run:

```bash
rsync -a --exclude .git ~/projects/ba/dpl-examples/ "$SCRATCH/dpl"
(cd "$SCRATCH/dpl" && python -m gsd_cli docs && python -m gsd_cli docs --check)
```

Then extract each Mermaid block and run `npx -y -p @mermaid-js/mermaid-cli mmdc` on it.

Expected:
- `docs` lists 8 created files.
- `--check` prints `Pages are current.`.
- mmdc renders all 7 diagrams without errors.

Nothing is written to the real `dpl-examples`.

- [ ] **Step 3: Run the full suite**

Run: `python -m pytest -n auto tests`
Expected: all pass.

- [ ] **Step 4: Commit**

```bash
git add README.md docs/index.md docs/blueprint-docs.md AGENTS.md CHANGELOG.md
git commit -m "Document gsd-cli docs and the .gsd-cli pages"
```
