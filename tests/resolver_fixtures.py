"""Small installed-GSD double; exercises the real Node bridge without AI CLIs."""
import json
from pathlib import Path
from test_versions import install_gsd


AGENT_PHASES = {
    'gsd-assumptions-analyzer': 'discuss',
    'gsd-codebase-mapper': 'research',
    'gsd-debugger': 'execution',
    'gsd-doc-classifier': 'research',
    'gsd-doc-verifier': 'verification',
    'gsd-executor': 'execution',
    'gsd-integration-checker': 'verification',
    'gsd-intel-updater': 'research',
    'gsd-mempalace-curator': 'research',
    'gsd-nyquist-auditor': 'verification',
    'gsd-pattern-mapper': 'planning',
    'gsd-plan-checker': 'verification',
    'gsd-planner': 'planning',
    'gsd-research-synthesizer': 'research',
    'gsd-roadmapper': 'planning',
    'gsd-security-auditor': 'verification',
    'gsd-user-profiler': 'research',
    'gsd-verifier': 'verification',
}


PROJECT_CONTEXT = r'''
const path = require('path');
exports.resolveProjectContext = function(start, opts = {}) {
  const root = path.resolve(opts.explicit || start);
  return {projectRoot: root, worktreeRoot: root, planningRoot: path.join(root, '.planning'),
          provenance: {source: opts.explicit ? 'explicit' : 'walk-up', layout: 'filesystem'}};
};
exports.requireRoot = function(ctx, verb) {
  if (ctx === null || typeof ctx !== 'object' || typeof ctx.projectRoot !== 'string')
    throw new TypeError(`${verb}: a ProjectContext is required (resolveProjectContext); got ${typeof ctx}`);
  return ctx.projectRoot;
};
'''


def install_resolver(directory: Path, model='fixture-model', *, legacy=False) -> Path:
    """Install a resolver double.

    By default it follows GSD 1.25's contract: config and command exports take
    a ProjectContext built by project-context.cjs and reject a bare path.
    legacy=True keeps the older contract, which takes the project directory.
    """
    install_gsd(directory)
    core = directory / 'gsd-core'
    lib = core / 'bin/lib'
    lib.mkdir(parents=True, exist_ok=True)
    shared = core / 'bin/shared'
    shared.mkdir(parents=True, exist_ok=True)
    (shared / 'model-catalog.json').write_text(json.dumps({'agents': {
        name: {'phaseType': phase, 'routingTier': 'heavy'} for name, phase in AGENT_PHASES.items()
    }}))
    # Invoking the public CLI would mutate the installation. The bridge must
    # require the command module directly instead.
    (core / 'bin/gsd-tools.cjs').write_text("require('fs').writeFileSync(__dirname + '/BOOTSTRAP-RAN', 'bad');")
    if legacy:
        root = '((cwd) => cwd)'
    else:
        (lib / 'project-context.cjs').write_text(PROJECT_CONTEXT)
        root = "require('./project-context.cjs').requireRoot"
    (lib / 'config-loader.cjs').write_text(r'''
const fs = require('fs'), path = require('path');
const ROOT = ROOT_FN;
exports.loadConfigResolved = function(ctx, opts) {
  const cwd = ROOT(ctx, 'loadConfigResolved');
  const file = path.join(cwd, '.planning/config.json');
  let data = JSON.parse(fs.readFileSync(file));
  let source = 'root';
  if (process.env.GSD_WORKSTREAM) {
    const w = path.join(cwd, '.planning/workstreams', process.env.GSD_WORKSTREAM, 'config.json');
    if (fs.existsSync(w)) { data = {...data, ...JSON.parse(fs.readFileSync(w))}; source = 'workstream'; }
  }
  if (!opts || opts.persist !== false) fs.writeFileSync(file, JSON.stringify(data));
  return {config: {...data, runtime: process.env.GSD_RUNTIME}, source, degraded: false};
};
'''.replace('ROOT_FN', root))
    (lib / 'commands.cjs').write_text(r'''
const fs = require('fs');
const loader = require('./config-loader.cjs');
const ROOT = ROOT_FN;
exports.cmdResolveExecution = function(ctx, agent, raw, opts) {
  ROOT(ctx, 'cmdResolveExecution');
  if (raw !== false || opts.host !== process.env.GSD_RUNTIME) throw Error('incorrect query contract');
  const c = loader.loadConfigResolved(ctx).config;
  if (c.fail_agent === agent) throw Error('fixture query failed');
  if (c.malformed_result) { fs.writeSync(1, '{}'); return; }
  const effort = c.effort?.agent_overrides?.[agent] || 'medium';
  fs.writeSync(1, JSON.stringify({
    model: c.model_overrides?.[agent] || MODEL,
    profile: 'balanced', effort, effort_rendered: effort,
    effort_param: effort === 'inherit' ? null : 'reasoning_effort',
    effort_propagation: effort === 'inherit' ? null : 'spawn',
    effort_requested: effort, effort_clamped: false, effort_clamp_reason: null,
    effort_effective: effort, effort_effective_source: 'resolved',
    fast_mode: false, fast_mode_supported: false,
    host: opts.host, effort_surface: 'spawn', effort_argv: [],
    effort_argv_string: '', effort_argv_value: effort
  }));
};
'''.replace('MODEL', json.dumps(model)).replace('ROOT_FN', root))
    if directory.name == '.claude':
        agents = directory / 'agents'
        agents.mkdir(exist_ok=True)
        for role in AGENT_PHASES:
            (agents / f'{role}.md').write_text(
                f'---\nname: {role}\nmodel: sonnet\neffort: high\n---\nFixture prompt for {role}.\n')
    return core
