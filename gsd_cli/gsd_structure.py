"""Read the workflow structure of an installed GSD for documentation."""
import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from .config import ConfigError
from .resolver import OUTPUT_LIMIT, QUERY_TIMEOUT, load_catalog
from .versions import VersionError, parse_version, read_version

SPAWN_PATTERNS = (
    re.compile(r'subagent_type=?[:=]? ?"?(gsd-[a-z-]+)'),
    re.compile(r'resolve-model (gsd-[a-z-]+)'),
    re.compile(r'[Ss]pawn(?:s|ing)?\W{0,3}(gsd-[a-z-]+)'),
)
MINIMUM_TEXT = '1.25.0'
MINIMUM = parse_version(MINIMUM_TEXT)
CONTRACT_ROW = re.compile(r'^\|\s*(gsd-[a-z-]+)\s*\|(.*)$', re.MULTILINE)
CONSUMER = re.compile(r'gsd-core/workflows/([A-Za-z0-9_.-]+?)(?:\.md|/)')


@dataclass(frozen=True)
class Step:
    point: str
    cap_id: str
    agent: str | None
    skill: str | None
    produces: tuple[str, ...]
    consumes: tuple[str, ...]
    when: str | None
    activation: str | None


@dataclass(frozen=True)
class GsdStructure:
    version: str
    phases: dict[str, str | None]
    steps: tuple[Step, ...]
    schema_defaults: dict[str, object]
    commands: dict[str, tuple[str, ...]]


def run_registry_bridge(installation: Path) -> dict:
    node = shutil.which('node')
    if not node:
        raise FileNotFoundError('Node is unavailable')
    bridge = files('gsd_cli').joinpath('data/docs-registry.cjs').read_text(encoding='utf-8')
    with tempfile.TemporaryDirectory(prefix='gsd-cli-docs-') as temp:
        try:
            completed = subprocess.run([node, '-e', bridge], input=json.dumps({'installation': str(installation)}),
                                       cwd=temp, text=True, capture_output=True, timeout=QUERY_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise ConfigError(f'GSD registry reader timed out after {QUERY_TIMEOUT} seconds') from exc
    stderr = completed.stderr.strip().splitlines()

    def fail(message):
        error = ConfigError(message)
        error.stderr = stderr
        return error

    if completed.returncode:
        last = next((line.strip() for line in reversed(stderr) if line.strip()), None)
        detail = f': {last}' if last else ''
        raise fail(f'GSD registry reader exited {completed.returncode}{detail}')
    if len(completed.stdout) > OUTPUT_LIMIT:
        raise fail('GSD registry output exceeds the limit')
    try:
        payload = json.loads(completed.stdout)
    except ValueError as exc:
        raise fail(str(exc)) from exc
    if (not isinstance(payload, dict) or not isinstance(payload.get('steps'), list)
            or not isinstance(payload.get('activation'), dict)
            or not isinstance(payload.get('schema_defaults'), dict)):
        raise fail('Malformed GSD registry response')
    return payload


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''


def spawned_agents(text: str, known: set[str]) -> set[str]:
    found = set()
    for pattern in SPAWN_PATTERNS:
        found.update(m.group(1) for m in pattern.finditer(text))
    return found & known


def read_commands(installation: Path, known: set[str]) -> dict[str, tuple[str, ...]]:
    real: dict[str, str] = {}
    directory = installation / 'commands/gsd'
    if directory.is_dir():
        for path in sorted(directory.glob('*.md')):
            real[path.stem] = read_text(path)
    workflows = installation / 'workflows'
    groups: dict[str, list[str]] = {}
    if workflows.is_dir():
        for path in sorted(workflows.rglob('*.md')):
            relative = path.relative_to(workflows)
            name = relative.parts[0].removesuffix('.md')
            groups.setdefault(name, []).append(read_text(path))
    spawns = {name: set().union(*(spawned_agents(t, known) for t in texts)) for name, texts in groups.items()}
    referencing: dict[str, set[str]] = {}
    for name in groups:
        needle = f'workflows/{name}.md'
        referencing[name] = ({c for c, t in real.items() if needle in t}
                             | {n for n, texts in groups.items() if n != name and any(needle in t for t in texts)})
    contracts = read_text(installation / 'references/agent-contracts.md')
    contract_agents: dict[str, set[str]] = {}
    for row in CONTRACT_ROW.finditer(contracts):
        if row.group(1) not in known:
            continue
        for consumer in CONSUMER.finditer(row.group(2)):
            contract_agents.setdefault(consumer.group(1), set()).add(row.group(1))

    def reached(command: str) -> set[str]:
        # Names whose workflows lead to this command, walking references backwards.
        seen: set[str] = set()
        stack = [command]
        while stack:
            name = stack.pop()
            if name in seen:
                continue
            seen.add(name)
            for other in groups:
                if other not in seen and referencing.get(other) and name in referencing[other]:
                    stack.append(other)
        return seen

    commands = {}
    for command in sorted(real):
        agents: set[str] = set()
        for name in reached(command):
            agents |= spawns.get(name, set())
        if not agents:
            agents = set(contract_agents.get(command, set()))
        commands[command] = tuple(sorted(agents))
    return commands


def read_structure(installation: Path) -> GsdStructure:
    version_file = installation / 'VERSION'
    if not installation.is_dir() or not version_file.is_file():
        raise VersionError(f'{installation}: no GSD installation')
    if not (installation / 'bin/lib/capability-registry.cjs').is_file():
        raise VersionError(f'{installation}: gsd-cli docs needs GSD {MINIMUM_TEXT} or later '
                           '(no bin/lib/capability-registry.cjs)')
    try:
        version = read_version(version_file)
        parsed = parse_version(version)
    except (UnicodeError, VersionError) as exc:
        raise VersionError(f'{installation}: VERSION is not a valid GSD version: {exc}') from exc
    if parsed < MINIMUM:
        raise VersionError(f'{installation}: gsd-cli docs needs GSD {MINIMUM_TEXT} or later (VERSION is {version})')
    catalog = load_catalog(installation)
    phases = {name: meta.get('phaseType') for name, meta in sorted(catalog['agents'].items())}
    payload = run_registry_bridge(installation)
    activation = payload['activation']
    steps = tuple(Step(point=s['point'], cap_id=s['cap_id'], agent=s.get('agent'), skill=s.get('skill'),
                       produces=tuple(s.get('produces') or ()), consumes=tuple(s.get('consumes') or ()),
                       when=s.get('when'), activation=activation.get(s['cap_id']))
                  for s in payload['steps'])
    return GsdStructure(version=version, phases=phases, steps=steps,
                        schema_defaults=payload['schema_defaults'],
                        commands=read_commands(installation, set(phases)))
