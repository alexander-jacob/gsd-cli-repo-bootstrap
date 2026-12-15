"""Blueprint views for the generated gsd-cli documentation."""
import json
import os
import stat
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Literal

from . import config, policy, resolver, versions
from .gsd_structure import GsdStructure, Step, read_structure

DOCS_DIR = config.CURRENT.docs
INDEX = 'README.md'
PAGE_MODE = 0o644  # Committed, shared pages: readable like any other tracked file.


@dataclass(frozen=True)
class AgentView:
    name: str
    phase: str | None
    model: str | None
    effort: str | None
    set_by: Literal['phase', 'agent']
    differs: bool


@dataclass(frozen=True)
class ReviewerView:
    name: str
    cli: str
    model: str
    effort: str
    default: bool


class Switches:
    """Workflow switch values from tracked defaults, GSD schema defaults, then fallbacks."""

    def __init__(self, defaults: dict, structure: GsdStructure, fallbacks: dict):
        self.defaults = defaults
        self.structure = structure
        self.fallbacks = fallbacks

    def value(self, key: str) -> object:
        node: object = self.defaults
        for part in key.split('.'):
            if not isinstance(node, dict) or part not in node:
                break
            node = node[part]
        else:
            return node
        if key in self.structure.schema_defaults:
            return self.structure.schema_defaults[key]
        return self.fallbacks.get(key)

    @staticmethod
    def text(value: object) -> str:
        return str(value).lower() if isinstance(value, bool) else str(value)

    def on(self, condition: str | None) -> bool:
        if condition is None:
            return True
        if '=' in condition:
            key, expected = condition.split('=', 1)
            value = self.value(key)
            return value is not None and self.text(value) == expected
        return bool(self.value(condition))

    def step_on(self, step: Step) -> bool:
        return self.on(step.activation) and self.on(step.when)


@dataclass(frozen=True)
class BlueprintView:
    runtime: str
    name: str
    session_model: str
    session_effort: str
    phases: dict[str, dict]
    agents: dict[str, AgentView]
    reviewers: tuple[ReviewerView, ...]
    structure: GsdStructure
    switches: Switches


def load_workflow() -> dict:
    return json.loads(files('gsd_cli').joinpath('data/docs-workflow.json').read_text(encoding='utf-8'))


def agent_view(name: str, agent: dict, phases: dict) -> AgentView:
    sources = (agent.get('model_source'), agent.get('effort_source'))
    set_by = 'agent' if any(s and '.agents.' in s for s in sources) else 'phase'
    model, effort = agent['model'], agent['effort']
    default = phases.get(agent['phase'], {})
    differs = model is not None and (model, effort) != (default.get('model'), default.get('effort'))
    return AgentView(name, agent['phase'], model, effort, set_by, differs)


def build_views(policy_data: dict, defaults: dict, structures: dict[str, GsdStructure],
                catalogs: dict[str, dict]) -> list[BlueprintView]:
    fallbacks = load_workflow()['fallbacks']
    views = []
    for runtime, section in policy_data['runtimes'].items():
        structure = structures[runtime]
        switches = Switches(defaults, structure, fallbacks)
        review = section['review']
        reviewers = tuple(ReviewerView(name, r['cli'], r['model'], review['effort'][r['cli']],
                                       name in review['default_reviewers'])
                          for name, r in review['reviewer_instances'].items())
        for name, blueprint in section['blueprints'].items():
            resolved = policy.resolve(policy_data, runtime, name, catalogs[runtime])
            phases = dict(blueprint['phases'])
            agents = {n: agent_view(n, a, phases) for n, a in resolved['agents'].items()}
            views.append(BlueprintView(runtime, name, blueprint['session']['model'],
                                       blueprint['session']['effort'], phases, agents, reviewers,
                                       structure, switches))
    return views


@dataclass(frozen=True)
class FileAction:
    path: str
    action: Literal['create', 'update', 'remove', 'unchanged']
    content: str | None


@dataclass(frozen=True)
class DocsResult:
    files: tuple[FileAction, ...]
    versions: dict[str, str]
    reason: Literal['ok', 'drift', 'gsd_version_mismatch']
    recorded: dict[str, str]


def read_inputs(root: Path) -> tuple[dict, dict, dict[str, GsdStructure], dict[str, dict]]:
    """Read policy, tracked defaults and every runtime's installed GSD; never the working config."""
    policy_data = config.read_json(root / config.POLICY)
    policy.validate(policy_data)
    defaults = config.read_json(root / config.DEFAULT)
    structures, catalogs = {}, {}
    for runtime in policy_data['runtimes']:
        installation = versions.installation_dir(root, runtime, os.environ, Path.home())
        try:
            structures[runtime] = read_structure(installation)
        except versions.VersionError as exc:
            raise versions.VersionError(f'{runtime}: {exc}') from exc
        catalogs[runtime] = resolver.load_catalog(installation)
    return policy_data, defaults, structures, catalogs


def render_files(views: list[BlueprintView], installed: dict[str, str]) -> dict[str, str]:
    from .docs_render import page_name, render_index, render_page
    rendered = {INDEX: render_index(views, installed)}
    for view in views:
        siblings = [v.name for v in views if v.runtime == view.runtime]
        rendered[page_name(view.runtime, view.name)] = render_page(view, siblings, installed)
    return rendered


def recorded_versions(content: bytes) -> dict[str, str] | None:
    from .docs_render import parse_marker
    fields = parse_marker(content.decode('utf-8', errors='surrogateescape'))
    if fields is None:
        return None
    return {key: value for key, value in fields.items() if key != 'format'}


def stale_pages(directory: Path, targets: dict[str, str]) -> list[str]:
    """Names of regular `<runtime>-<blueprint>.md` files that are no longer targets."""
    if not directory.is_dir() or directory.is_symlink():
        return []
    names = []
    for entry in directory.iterdir():
        name = entry.name
        if name in targets or not name.endswith('.md'):
            continue
        if not any(name.startswith(f'{runtime}-') for runtime in policy.RUNTIMES):
            continue
        if stat.S_ISREG(entry.lstat().st_mode):
            names.append(name)
    return names


def plan(root: Path) -> tuple[DocsResult, dict[str, bytes | None]]:
    policy_data, defaults, structures, catalogs = read_inputs(root)
    installed = {runtime: structures[runtime].version for runtime in policy_data['runtimes']}
    views = build_views(policy_data, defaults, structures, catalogs)
    targets = render_files(views, installed)
    directory = root / DOCS_DIR
    config.safe_path(directory / INDEX)
    actions, before, markers = [], {}, []
    for name in sorted(set(targets) | set(stale_pages(directory, targets))):
        path = f'{DOCS_DIR}/{name}'
        existing = config.read_bytes(directory / name)
        found = recorded_versions(existing) if existing is not None else None
        if name not in targets:
            if found is not None:  # Unmarked extra files are never touched.
                markers.append(found)
                actions.append(FileAction(path, 'remove', None))
                before[path] = existing
            continue
        if existing is not None and found is None:
            raise config.ConfigError(f'{path}: not generated by gsd-cli docs; move it away or delete it')
        content = targets[name]
        if existing is None:
            action = 'create'
        else:
            markers.append(found)
            action = 'unchanged' if existing == content.encode('utf-8', errors='surrogateescape') else 'update'
        actions.append(FileAction(path, action, content))
        before[path] = existing
    # Only runtimes both recorded and installed are compared: a different key
    # set alone changes the content and shows as drift.
    disagreeing = [found for found in markers
                   if any(found[runtime] != version for runtime, version in installed.items() if runtime in found)]
    recorded = disagreeing[0] if disagreeing else markers[0] if markers else {}
    if disagreeing:
        reason = 'gsd_version_mismatch'
    elif any(a.action != 'unchanged' for a in actions):
        reason = 'drift'
    else:
        reason = 'ok'
    return DocsResult(tuple(actions), installed, reason, recorded), before


def plan_files(root: Path) -> DocsResult:
    """Read the inputs, render every file and compare with `.gsd-cli/`; never writes."""
    return plan(root)[0]


def check(root: Path) -> DocsResult:
    return plan_files(root)


def generate(root: Path) -> DocsResult:
    """Write, update and remove generated files atomically under the project lock."""
    with config.locked(root):
        result, before = plan(root)
        changes = [a for a in result.files if a.action != 'unchanged']
        if changes:
            directory = root / DOCS_DIR
            config.safe_path(root / '.gsd-cli')
            config.safe_path(directory)
            directory.mkdir(parents=True, exist_ok=True)
        for action in changes:
            config.atomic_write(root / action.path, action.content, before=before[action.path], mode=PAGE_MODE)
    return result
