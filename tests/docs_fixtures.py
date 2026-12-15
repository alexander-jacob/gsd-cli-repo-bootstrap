"""Installed-GSD double with a capability registry, commands and workflows."""
import json
from pathlib import Path
from resolver_fixtures import AGENT_PHASES
from test_versions import install_gsd

EXTRA_PHASES = {
    'gsd-phase-researcher': 'research',
    'gsd-ui-researcher': 'research',
    'gsd-ui-checker': 'verification',
    'gsd-code-reviewer': 'verification',
    'gsd-behavior-verifier': 'verification',
    'gsd-advisor-researcher': 'research',
    'gsd-debug-session-manager': 'execution',
}

COMMANDS = ('discuss-phase', 'plan-phase', 'execute-phase', 'verify-work', 'ship', 'review',
            'ui-phase', 'code-review', 'map-codebase', 'new-project')

REGISTRY = r'''
const step = (point, capId, ref, produces, consumes, when) =>
  ({capId, point, ref, produces, consumes, when, onError: 'skip'});
exports.byLoopPoint = {
  'plan:pre': {steps: [
    step('plan:pre', 'intel', {command: 'intel api-surface'}, [], [], 'intel.enabled'),
    step('plan:pre', 'research', {agent: 'gsd-phase-researcher'}, ['RESEARCH.md'], ['CONTEXT.md'], 'workflow.research'),
    step('plan:pre', 'ui', {skill: 'ui-phase'}, ['UI-SPEC.md'], ['CONTEXT.md'], 'workflow.ui_phase'),
    step('plan:pre', 'pattern-mapper', {agent: 'gsd-pattern-mapper'}, ['PATTERNS.md'], ['RESEARCH.md'], 'workflow.pattern_mapper'),
  ], contributions: [], gates: []},
  'execute:wave:post': {steps: [
    step('execute:wave:post', 'code-review', {skill: 'code-review'}, ['REVIEW.md'], [], 'workflow.code_review'),
  ], contributions: [], gates: []},
  'execute:post': {steps: [
    step('execute:post', 'code-review', {skill: 'code-review'}, ['REVIEW.md'], ['SUMMARY.md'], 'workflow.code_review'),
  ], contributions: [], gates: []},
  'verify:pre': {steps: [
    step('verify:pre', 'deep-verify', {agent: 'gsd-behavior-verifier'}, [], ['PLAN.md'], 'workflow.deep_verify'),
  ], contributions: [], gates: []},
  'ship:post': {steps: [
    step('ship:post', 'mempalace', {agent: 'gsd-mempalace-curator'}, [], ['UAT.md'], 'mempalace.enabled'),
  ], contributions: [], gates: []},
};
exports.capabilities = [
  {id: 'deep-verify', activationKey: 'workflow.deep_verify'},
  {id: 'mempalace', activationKey: 'mempalace.enabled'},
];
exports.configSchema = {
  'workflow.research': {default: true},
  'workflow.ui_phase': {default: true},
  'workflow.pattern_mapper': {default: true},
  'workflow.code_review': {default: true},
  'workflow.deep_verify': {default: false},
  'mempalace.enabled': {default: false},
  'workflow.no_default': {type: 'string'},
};
'''

CONTRACTS = '''# Agent Contracts

| Agent | Role | Completion Markers | Consumed by | Kind |
|-------|------|--------------------|-------------|------|
| gsd-roadmapper | Roadmap | `## ROADMAP CREATED` | `gsd-core/workflows/new-project.md` | sentinel-match |
| gsd-plan-checker | Plan check | `## VERIFICATION PASSED` | `gsd-core/workflows/ui-phase.md` | sentinel-match |
'''

WORKFLOWS = {
    'plan-phase.md': 'Task(subagent_type="gsd-planner")\nTask(subagent_type="gsd-plan-checker")\n',
    'ui-phase.md': 'Spawn `gsd-ui-researcher` for the UI contract.\n',
    'code-review.md': 'node gsd-tools resolve-model gsd-code-reviewer\n',
    'map-codebase.md': 'Run workflows/scan.md for each focus area.\n',
    'scan.md': 'Spawn `gsd-codebase-mapper` per area.\n',
    'verify-work/detail/elaboration.md': 'On failure follow workflows/diagnose-issues.md.\n',
    'diagnose-issues.md': 'Spawning gsd-debugger for each gap.\n',
    'orphan.md': 'Spawn `gsd-executor` for tasks.\n',
    'new-project.md': 'Initialise the project interactively.\n',
}


def install_docs_gsd(directory: Path, version='1.25.0', *, registry=True) -> Path:
    core = install_gsd(directory, version)
    (core / 'VERSION').write_text(version + '\n')
    shared = core / 'bin/shared'
    shared.mkdir(parents=True, exist_ok=True)
    phases = {**AGENT_PHASES, **EXTRA_PHASES}
    (shared / 'model-catalog.json').write_text(json.dumps({'agents': {
        name: {'phaseType': phase, 'routingTier': 'heavy'} for name, phase in phases.items()}}))
    lib = core / 'bin/lib'
    lib.mkdir(parents=True, exist_ok=True)
    if registry:
        (lib / 'capability-registry.cjs').write_text(REGISTRY)
    elif (lib / 'capability-registry.cjs').exists():
        (lib / 'capability-registry.cjs').unlink()
    commands = directory / 'commands/gsd'
    commands.mkdir(parents=True, exist_ok=True)
    for name in COMMANDS:
        (commands / f'{name}.md').write_text(f'---\nname: gsd-{name}\n---\nExecute workflows/{name}.md end to end.\n')
    for relative, text in WORKFLOWS.items():
        path = core / 'workflows' / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    references = core / 'references'
    references.mkdir(exist_ok=True)
    (references / 'agent-contracts.md').write_text(CONTRACTS)
    return core
