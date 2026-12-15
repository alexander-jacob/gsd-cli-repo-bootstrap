"""Project discovery, three-way capture and recoverable per-file replacements.

The POSIX lock covers preparation only. Running AI sessions are not isolated.
"""
import base64
import copy
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .claude_agents import (AgentError, check_agent_path, check_project_identities, check_untracked,
                           is_agent_path, plan_agents, validate_owned)
from .policy import PHASES, RUNTIMES, TRANSIENT, is_agent_name, load_default, resolve, validate
from .versions import installation_dir



@dataclass(frozen=True)
class Layout:
    """Project-relative locations of the files gsd-cli owns."""
    policy: str
    default: str
    state: str
    journal: str
    lock: str
    docs: str


CURRENT = Layout('.gsd-cli/policy.json', '.gsd-cli/config.default.json',
                 '.gsd-cli/local/sync.json', '.gsd-cli/local/journal.json',
                 '.gsd-cli/local/gsd-cli.lock', '.gsd-cli/docs')
LEGACY = Layout('gsd-cli.config.json', '.planning/config.default.json',
                '.planning/.gsd-cli-sync.json', '.planning/.gsd-cli-journal.json',
                '.planning/.gsd-cli.lock', '.gsd-cli')
POLICY, DEFAULT, STATE, JOURNAL, LOCK = (CURRENT.policy, CURRENT.default, CURRENT.state,
                                         CURRENT.journal, CURRENT.lock)
WORKING = '.planning/config.json'
MISSING = object()
JOURNAL_VERSION = 3


def targets(layout: Layout) -> tuple[str, ...]:
    return (layout.policy, layout.default, WORKING, layout.state, '.gitignore')


TARGETS = targets(CURRENT)
LEGACY_JSON = (LEGACY.policy, LEGACY.default, LEGACY.state)


def is_page_path(name: str) -> bool:
    """`.gsd-cli/<n>.md` (3.x page location) or `.gsd-cli/docs/<n>.md`."""
    directory, _, rest = name.rpartition('/')
    return (directory in (LEGACY.docs, CURRENT.docs) and rest.endswith('.md')
            and len(rest) > 3 and not rest.startswith('.'))


def is_legacy_deletion(name: str) -> bool:
    """Paths a version 3 transaction may delete: 3.x JSON files and 3.x page locations."""
    return name in LEGACY_JSON or (is_page_path(name) and name.count('/') == 1)


def is_v3_target(name: str) -> bool:
    """Non-agent paths a version 3 journal may name: current targets plus migration moves."""
    return name in TARGETS or name in LEGACY_JSON or is_page_path(name)


class ConfigError(ValueError):
    """Unsafe, conflicting, or malformed project state."""


class CatalogError(ConfigError):
    """The selected installation cannot supply a usable blueprint catalog."""


LEGACY_MESSAGE = ("This project uses the gsd-cli 3.x layout; run 'gsd-cli init' "
                  "to move gsd-cli files into .gsd-cli/")


def legacy_pages(root: Path) -> list[str]:
    """`.gsd-cli/<name>.md` regular files carrying the docs marker (the 3.x page location)."""
    from .docs_render import parse_marker
    directory = root / LEGACY.docs
    if not directory.is_dir() or directory.is_symlink():
        return []
    pages = []
    for path in sorted(directory.glob('*.md')):
        if path.is_symlink() or not path.is_file() or not is_page_path(f'{LEGACY.docs}/{path.name}'):
            continue
        try:
            content = read_bytes(path)
        except (ConfigError, OSError):
            continue
        if content is not None and parse_marker(content.decode('utf-8', errors='surrogateescape')) is not None:
            pages.append(f'{LEGACY.docs}/{path.name}')
    return pages


def legacy_files(root: Path) -> dict[str, str]:
    """Existing 3.x path -> new path; the journal and lock are handled separately."""
    moves = {old: new for old, new in ((LEGACY.policy, CURRENT.policy), (LEGACY.default, CURRENT.default),
                                       (LEGACY.state, CURRENT.state))
             if (root / old).exists() or (root / old).is_symlink()}
    for page in legacy_pages(root):
        moves[page] = f'{CURRENT.docs}/{page.rsplit("/", 1)[1]}'
    return moves


def is_legacy(root: Path) -> bool:
    journal = root / LEGACY.journal
    return bool(legacy_files(root)) or journal.exists() or journal.is_symlink()


def require_current_layout(root: Path) -> None:
    if is_legacy(root):
        raise ConfigError(LEGACY_MESSAGE)


def discover(start: Path | None = None, allow_bare: bool = False) -> Path:
    """Find the nearest project root; allow_bare (init only) also accepts a config-less .planning/."""
    start = (start or Path.cwd()).resolve()
    roots = (start, *start.parents)
    bare = allow_bare
    if allow_bare:
        # A stray .planning/ above the repository or in $HOME must not capture init.
        toplevel = git(start, 'rev-parse', '--show-toplevel')
        stop = Path(toplevel.stdout.strip()).resolve() if toplevel.returncode == 0 else None
        home = Path.home().resolve()
    for root in roots:
        if any((root / name).exists() for name in (WORKING, DEFAULT, POLICY, LEGACY.default, LEGACY.policy)):
            return root
        if bare and root != home and (root / '.planning').is_dir():
            return root
        if bare and root == stop:
            bare = False
    if allow_bare:
        raise ConfigError('No GSD project found: run a GSD command such as gsd-map-codebase '
                          'or gsd-new-project first to create .planning/')
    raise ConfigError('No GSD project found: expected .planning/config.json, .gsd-cli/policy.json or .gsd-cli/config.default.json')


def safe_path(path: Path) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise ConfigError(f'Refusing symlink: {path}')


def reject_constant(name: str):
    """Python's json accepts NaN and Infinity; strict JSON, GSD and every writer here do not."""
    raise ValueError(f'{name} is not valid JSON')


def read_json(path: Path) -> dict:
    safe_path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError('expected a regular file')
            data = json.load(handle, parse_constant=reject_constant)
    except (OSError, ValueError) as exc:
        raise ConfigError(f'Cannot read {path}: {exc}') from exc
    if not isinstance(data, dict):
        raise ConfigError(f'{path}: expected a JSON object')
    return data


def serialize(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + '\n'


def read_bytes(path: Path) -> bytes | None:
    safe_path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ConfigError(f'Expected regular file: {path}')
        return handle.read()


def read_text(path: Path) -> str | None:
    content = read_bytes(path)
    return content.decode('utf-8', errors='surrogateescape') if content is not None else None


def atomic_write(path: Path, content: str | bytes | None, *, before=MISSING, check=None,
                 mode: int | None = None) -> None:
    """Replace path atomically; `mode` sets the written file's permissions (default: mkstemp's 0600)."""
    if isinstance(content, str):
        content = content.encode('utf-8', errors='surrogateescape')
    if before is MISSING and read_bytes(path) == content:
        return

    def check_target():
        if check:
            check(path)
        if before is not MISSING and read_bytes(path) != before:
            raise ConfigError(f'{path} was edited externally; preserve edits and reconcile the journal')

    if content is None:
        check_target()
        path.unlink()
        fsync_directory(path.parent)
        return
    fd, name = tempfile.mkstemp(prefix='.gsd-cli-tmp-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        check_target()
        if before is None:
            # Installing a new file must never replace one created after the
            # preimage check. Linking the flushed temporary inode is exclusive.
            try:
                os.link(name, path)
            except FileExistsError as exc:
                raise ConfigError(f'{path} was created externally; preserve it and reconcile the journal') from exc
            os.unlink(name)
        else:
            os.replace(name, path)
        fsync_directory(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_home(root: Path) -> None:
    """Create .gsd-cli/ and .gsd-cli/local/, refusing symlinks."""
    for name in ('.gsd-cli', '.gsd-cli/local'):
        directory = root / name
        safe_path(directory)
        if not directory.is_dir():
            directory.mkdir()
            fsync_directory(directory.parent)


@contextmanager
def flocked(path: Path):
    safe_path(path)
    with path.open('a') as handle:
        os.fchmod(handle.fileno(), 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConfigError('Another gsd-cli process is preparing configuration; retry shortly') from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def locked(root: Path, *, legacy: bool = False):
    """Hold the project lock; legacy (init only) first also takes the 3.x lock.

    Lock order is always the 3.x lock, then the current one. The 3.x lock is
    taken only when .planning/ exists (it is never created here) and before
    .gsd-cli/ is created, so a running 3.x process blocks init without changes.
    The 3.x lock file is removed again while still held.
    """
    with ExitStack() as stack:
        if legacy and (root / '.planning').is_dir():
            path = root / LEGACY.lock
            stack.enter_context(flocked(path))
            stack.callback(lambda: path.unlink(missing_ok=True))
        ensure_home(root)
        stack.enter_context(flocked(root / LOCK))
        yield


def json_equal(left, right) -> bool:
    """Compare JSON values without Python's bool/number equivalence."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(json_equal(a, b) for a, b in zip(left, right))
    return left == right


def merge(base, local, default, path=()):
    """Merge JSON trees, treating absent keys distinctly from null."""
    if json_equal(local, default):
        return copy.deepcopy(local) if local is not MISSING else MISSING
    if json_equal(local, base):
        return copy.deepcopy(default) if default is not MISSING else MISSING
    if json_equal(default, base):
        return copy.deepcopy(local) if local is not MISSING else MISSING
    if isinstance(local, dict) and isinstance(default, dict) and (isinstance(base, dict) or base is MISSING):
        b = {} if base is MISSING else base
        result = {}
        for key in sorted(b.keys() | local.keys() | default.keys()):
            value = merge(b.get(key, MISSING), local.get(key, MISSING), default.get(key, MISSING), (*path, key))
            if value is not MISSING:
                result[key] = value
        return result
    raise ConfigError(f'Configuration conflict at {".".join(path) or "<root>"}; reconcile config.json and config.default.json, then retry')


def get_path(data: dict, path: tuple):
    current = data
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return MISSING
        current = current[key]
    return current


def remove_path(data: dict, path: tuple) -> None:
    if len(path) == 1:
        data.pop(path[0], None)
    elif path[0] in data:
        child = data[path[0]]
        if not isinstance(child, dict):
            raise ConfigError(f'{path[0]}: expected object containing managed settings')
        remove_path(child, path[1:])
        if not child:
            del data[path[0]]


def put_path(data: dict, path: tuple, value) -> None:
    for key in path[:-1]:
        if key in data and not isinstance(data[key], dict):
            raise ConfigError(f'{key}: expected object containing managed settings')
        data = data.setdefault(key, {})
    data[path[-1]] = copy.deepcopy(value)


def project(data: dict, paths) -> dict:
    result = copy.deepcopy(data)
    for path in sorted(paths):
        remove_path(result, path)
    return result


def managed_paths(resolved: dict) -> set:
    return set(resolved['values']) | {('runtime',)}


def valid_owned(path: tuple) -> bool:
    return (path == ('runtime',) or path == ('model_policy', 'provider')
            or (len(path) == 3 and path[:2] == ('model_policy', 'runtime_tiers') and path[2] in RUNTIMES)
            or (len(path) == 2 and path[0] == 'models' and path[1] in PHASES)
            or (len(path) == 2 and path[0] == 'model_overrides' and path[1].startswith('gsd-'))
            or (len(path) == 3 and path[:2] == ('effort', 'agent_overrides') and path[2].startswith('gsd-'))
            or (len(path) == 3 and path[:2] == ('review', 'reviewer_instances'))
            or (len(path) == 3 and path[:2] == ('review', 'effort') and path[2] in (*RUNTIMES, 'opencode'))
            or path in (('review', 'default_reviewers'), ('review', 'parallel_lanes')))


def load_state(root: Path, layout: Layout = CURRENT):
    if not (root / layout.state).exists():
        return None
    return validate_state(read_json(root / layout.state))


def validate_state(state: dict) -> dict:
    if not isinstance(state, dict):
        raise ConfigError('Invalid synchronization baseline metadata')
    try:
        validate_owned(state.get('claude_agents', {}))
    except AgentError as exc:
        raise ConfigError(str(exc)) from exc
    if state.get('version') != 1 or not isinstance(state.get('baseline'), dict) or not isinstance(state.get('managed'), list):
        raise ConfigError('Invalid synchronization baseline metadata')
    for path in state['managed']:
        if not isinstance(path, list) or not path or any(not isinstance(k, str) or not k for k in path) or not valid_owned(tuple(path)):
            raise ConfigError('Invalid managed path in synchronization metadata')
    provisional = state.get('provisional', [])
    if not isinstance(provisional, list):
        raise ConfigError('Invalid provisional entries in synchronization metadata')
    for entry in provisional:
        path = entry.get('path') if isinstance(entry, dict) else None
        if (not isinstance(path, list) or not path or not is_agent_name(path[-1])
                or path[:-1] not in (['model_overrides'], ['effort', 'agent_overrides'])
                or 'seed' not in entry):
            raise ConfigError('Invalid provisional agent path in synchronization metadata')
    return state


def changed_paths(before, after, prefix=()) -> list[str]:
    if json_equal(before, after):
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        return [p for k in sorted(before.keys() | after.keys())
                for p in changed_paths(before.get(k, MISSING), after.get(k, MISSING), (*prefix, k))]
    return ['.'.join(prefix)]


def reject_owned(default: dict, paths) -> None:
    found = ['.'.join(p) for p in sorted(paths) if get_path(default, p) is not MISSING]
    if found:
        raise ConfigError('config.default.json contains managed/transient settings: ' + ', '.join(found)
                          + '; reconcile these paths in the shared defaults before retrying')
    # Detect a scalar replacing a container even when no leaf exists.
    project(default, paths)


def git(root: Path, *args):
    return subprocess.run(['git', '-C', str(root), *args], text=True, capture_output=True, check=False)


def git_tracked(root: Path) -> bool:
    result = git(root, 'ls-files', '--error-unmatch', '--', WORKING)
    return result.returncode == 0


def check_staged(root: Path) -> None:
    if git(root, 'diff', '--cached', '--quiet', '--', WORKING).returncode != 0:
        raise ConfigError('config.json has staged changes; commit or unstage them before init migration')


def journal_images(name: str, entry: dict, version: int) -> tuple[bytes | None, bytes | None]:
    if not isinstance(entry, dict) or set(entry) != {'before', 'after'}:
        raise ConfigError(f'Invalid recovery entry for {name}')
    images = []
    for field in ('before', 'after'):
        value = entry[field]
        if value is None and (field == 'before' or is_agent_path(name)
                              or (version == JOURNAL_VERSION and is_legacy_deletion(name))):
            images.append(None)
        elif isinstance(value, str):
            try:
                images.append(value.encode() if version == 1 else base64.b64decode(value, validate=True))
            except ValueError as exc:
                raise ConfigError(f'Invalid recovery image for {name}') from exc
        else:
            raise ConfigError(f'Invalid recovery image for {name}')
    return tuple(images)


def validate_agent_recovery(root: Path, entries: dict, *, resuming: bool, layout: Layout = CURRENT) -> None:
    agent_paths = {name for name in entries if is_agent_path(name)}
    if layout.state in entries:
        images = list(entries[layout.state])
        if images[0] is None and layout == CURRENT and LEGACY.state in entries:
            # Migration moves the 3.x state: its preimage holds the previous
            # ownership. The deletion itself is no ownership transition.
            images[0] = entries[LEGACY.state][0]
        maps = []
        for image in images:
            try:
                state = validate_state(json.loads(image, parse_constant=reject_constant)) if image is not None else {}
            except ValueError as exc:
                raise ConfigError(f'Invalid synchronization metadata in recovery journal: {exc}') from exc
            maps.append(state.get('claude_agents', {}))
        previous, desired = maps
    elif agent_paths:
        previous = desired = (load_state(root, layout) or {}).get('claude_agents', {})
    else:
        return
    # Ownership transitions must be supported by a journal target. Forgetting
    # an already missing file is the sole transition with no file operation.
    changed = {name for name in previous.keys() | desired.keys() if previous.get(name) != desired.get(name)}
    for name in changed | agent_paths:
        check_agent_path(root / name)
        if name not in entries:
            if name in desired or read_bytes(root / name) is not None:
                raise ConfigError(f'Invalid ownership transition in recovery journal: {name}')
            continue
        before, after = entries[name]
        if before is not None and hashlib.sha256(before).hexdigest() != previous.get(name):
            raise ConfigError(f'Recovery preimage has no matching ownership: {name}')
        digest = hashlib.sha256(after).hexdigest() if after is not None else None
        if digest != desired.get(name) or before is None and after is None:
            raise ConfigError(f'Invalid recovery postimage or ownership: {name}')
    if not (changed or agent_paths):
        return
    check_untracked(root, changed | agent_paths)
    if resuming:
        # While the launcher was offline, a previously unchanged agent may
        # have been edited, tracked or shadowed by a newly declared identity.
        check_untracked(root, desired.keys() - (changed | agent_paths))
        check_project_identities(root, desired)
        for name in desired.keys() - entries.keys():
            content = read_bytes(root / name)
            if content is None or hashlib.sha256(content).hexdigest() != desired[name]:
                raise ConfigError(f'Cannot resume recovery: {name} was edited externally')
        current_ignore = read_bytes(root / '.gitignore') or b''
        final_ignore = entries['.gitignore'][1] if '.gitignore' in entries else current_ignore
        agent_ignore_block(final_ignore, desired, desired)
        validate_agent_ignores(root, agent_git(root), final_ignore, desired, current_ignore == final_ignore)


def journal_moves(entries: dict) -> list[tuple[str, str]]:
    """The 3.x (old, new) pairs a replayed journal moved: legacy deletions whose new path it created."""
    moves = {LEGACY.policy: POLICY, LEGACY.default: DEFAULT, LEGACY.state: STATE}
    moved = []
    for name, (_, after) in entries.items():
        if after is not None or not is_legacy_deletion(name):
            continue
        new = moves.get(name) or f'{CURRENT.docs}/{name.rsplit("/", 1)[1]}'
        if new in entries and entries[new][0] is None:
            moved.append((name, new))
    return sorted(moved)


def recover(root: Path, layout: Layout = CURRENT) -> list[tuple[str, str]]:
    """Replay the journal at `layout`; returns the 3.x (old, new) pairs it moved."""
    # 3.x wrote versions 1 and 2 at its old journal location; the current
    # location only ever holds JOURNAL_VERSION.
    path = root / layout.journal
    safe_path(path)
    if not path.exists():
        return []
    journal = read_json(path)
    files = journal.get('files')
    version = journal.get('version')
    accepted = (1, 2) if layout == LEGACY else (JOURNAL_VERSION,)
    if (type(version) is not int or version not in accepted or not isinstance(files, dict)
            or not files or type(journal.get('untrack')) is not bool):
        raise ConfigError(f'Invalid recovery journal; inspect {layout.journal}')
    entries = {}
    for name, entry in files.items():
        allowed = is_v3_target(name) if layout == CURRENT else name in targets(layout)
        if not allowed and not (version >= 2 and is_agent_path(name)):
            raise ConfigError(f'Invalid recovery path: {name}')
        entries[name] = journal_images(name, entry, version)
    moved = journal_moves(entries) if layout == CURRENT else []
    apply_transaction(root, entries, version, journal['untrack'], resuming=True, layout=layout)
    return moved


def recover_all(root: Path) -> list[tuple[str, str]]:
    """Replay a journal left by gsd-cli 3.x, then one at the current location.

    Returns the 3.x (old, new) pairs an interrupted migration's journal moved."""
    present = [(root / layout.journal).exists() or (root / layout.journal).is_symlink()
               for layout in (LEGACY, CURRENT)]
    if all(present):
        raise ConfigError(f'Two recovery journals: {LEGACY.journal} and {CURRENT.journal}; '
                          'inspect both before init')
    recover(root, LEGACY)
    return recover(root, CURRENT)


def apply_transaction(root: Path, entries: dict, version: int, untrack: bool, *,
                      resuming: bool, check_inputs=None, layout: Layout = CURRENT) -> None:
    journal_path = root / layout.journal
    agents = {name for name in entries if is_agent_path(name)}
    index = None
    if agents:
        result = git(root, 'rev-parse', '--git-path', 'index')
        index = root / (result.stdout.rstrip('\n') if result.returncode == 0 else '.git/index')
        index_stamp = file_stamp(index)

    def check_agent_target(path):
        nonlocal index_stamp
        try:
            check_agent_path(path)
            current = file_stamp(index)
            if current != index_stamp:
                check_untracked(root, agents)
                index_stamp = current
        except AgentError as exc:
            raise ConfigError(str(exc)) from exc

    try:
        if version >= 2:
            validate_agent_recovery(root, entries, resuming=resuming, layout=layout)
    except AgentError as exc:
        raise ConfigError(str(exc)) from exc
    # Check every target before the first write, including partially replayed
    # postimages. Version one used Python's universal-newline text reads.
    pending = []
    for name, (before, after) in entries.items():
        raw = current = read_bytes(root / name)
        if version == 1 and current is not None:
            current = current.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
        if current == after and (resuming or before == after):
            continue
        if current != before:
            if not resuming:
                raise ConfigError(f'{name} changed during preparation; retry')
            raise ConfigError(f'Cannot resume recovery: {name} was edited externally; preserve edits and reconcile the journal')
        pending.append((name, raw, after))
    if untrack and git_tracked(root):
        check_staged(root)
    if not resuming:
        files = {name: {key: base64.b64encode(image).decode('ascii') if image is not None else None
                        for key, image in zip(('before', 'after'), pair)} for name, pair in entries.items()}
        journal = serialize({'version': version, 'files': files, 'untrack': untrack})
        if check_inputs:
            check_inputs()
        if journal_path.exists():
            raise ConfigError('Pending configuration journal; recover before starting a transaction')
        atomic_write(journal_path, journal, before=None)
    for name, before, after in pending:
        if is_agent_path(name):
            check_agent_path(root / name)
            for directory in (root / '.claude', root / '.claude/agents'):
                if not directory.exists():
                    directory.mkdir()
                    fsync_directory(directory.parent)
        elif name == WORKING and not (root / '.planning').exists():
            # A fresh checkout need not track anything under .planning/ any more.
            safe_path(root / '.planning')
            (root / '.planning').mkdir()
            fsync_directory(root)
        elif name.startswith(CURRENT.docs + '/') and not (root / CURRENT.docs).exists():
            # Migrated pages: .gsd-cli/ itself exists under the lock.
            safe_path(root / CURRENT.docs)
            (root / CURRENT.docs).mkdir()
            fsync_directory((root / CURRENT.docs).parent)
        atomic_write(root / name, after, before=before, check=check_agent_target if name in agents else None)
    if untrack and git_tracked(root):
        check_staged(root)
        result = git(root, 'rm', '--cached', '--', WORKING)
        if result.returncode:
            raise ConfigError(f'Cannot untrack config.json; recovery retained: {result.stderr.strip()}')
    if resuming:
        # A visible postimage may have survived an interruption between its
        # rename/unlink and its directory fsync. Persist directory creation
        # as well, even when every target already matched the journal.
        parents = {(root / name).parent for name in entries}
        if agents:
            parents.update((root, root / '.claude'))
        if any(name.startswith(CURRENT.docs + '/') for name in entries):
            parents.add(root / '.gsd-cli')
        for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
            if parent.is_dir():
                fsync_directory(parent)
    journal_path.unlink()
    fsync_directory(journal_path.parent)


def transaction(root: Path, contents: dict, untrack=False, *, check_inputs=None) -> None:
    entries = {}
    for name, content in contents.items():
        if is_agent_path(name):
            check_agent_path(root / name)
            if isinstance(content, tuple):
                entries[name] = content
                continue
        elif not is_v3_target(name) or (content is None and not is_legacy_deletion(name)):
            raise ConfigError(f'Invalid transaction path or deletion: {name}')
        after = content.encode('utf-8', errors='surrogateescape') if isinstance(content, str) else content
        before = read_bytes(root / name)
        if before != after:
            entries[name] = (before, after)
    if not entries and not untrack:
        if check_inputs:
            check_inputs()
        return
    if not entries:
        # An index-only recovery still records the shared default precondition.
        entries[DEFAULT] = (read_bytes(root / DEFAULT),) * 2
    apply_transaction(root, entries, JOURNAL_VERSION, untrack, resuming=False, check_inputs=check_inputs)


def prepare(default: dict, working: dict | None, state: dict | None,
            resolved: dict) -> tuple[dict, dict, dict, list[str]]:
    """Calculate a launch transaction without modifying inputs or files."""
    current = managed_paths(resolved)
    previous = {tuple(p) for p in state['managed']} if state else set()
    excluded = current | previous | set(TRANSIENT)
    # Init may predate the selected runtime's catalog. Release only leaves
    # copied from the old working config, with their original values intact.
    default = copy.deepcopy(default)
    provisional = []
    for entry in (state or {}).get('provisional', []):
        path = tuple(entry['path'])
        if path not in current:
            provisional.append(entry)
            continue
        sources = [get_path(source, path) for source in (default, working) if source is not None]
        if all(value is MISSING for value in sources):
            continue
        if any(not json_equal(value, entry['seed']) for value in sources):
            raise ConfigError(f'Configuration conflict at {".".join(path)}; remove the edited seed '
                              'from config.json and config.default.json to accept blueprint management')
        remove_path(default, path)
    reject_owned(default, excluded)
    local = project(working, excluded) if working is not None else default
    if state is None:
        if not json_equal(local, default):
            raise ConfigError('No synchronization baseline and persistent configs differ; reconcile config.json with config.default.json before retrying')
        baseline = default
    else:
        baseline = project(state['baseline'], excluded)
    merged = merge(baseline, local, default)
    data = copy.deepcopy(merged)
    if working is not None:
        for path in TRANSIENT:
            value = get_path(working, path)
            if value is not MISSING:
                put_path(data, path, value)
    for path, value in resolved['values'].items():
        put_path(data, path, value)
    metadata = {'version': 1, 'baseline': merged, 'managed': sorted(current)}
    if provisional:
        metadata['provisional'] = provisional
    return data, merged, metadata, changed_paths(default, merged)


@dataclass
class AgentGit:
    toplevel: Path
    git_dir: Path
    index: Path
    exclude: Path
    global_exclude: Path

    def ancestor_ignores(self, root: Path) -> list[Path]:
        return [self.toplevel / parent / '.gitignore' for parent in root.absolute().relative_to(self.toplevel).parents]


def agent_git(root: Path) -> AgentGit | None:
    result = git(root, 'rev-parse', '--show-toplevel', '--absolute-git-dir', '--git-path', 'index',
                 '--git-path', 'info/exclude')
    if result.returncode:
        return None
    paths = [root.absolute() / path for path in result.stdout.splitlines()]
    configured = git(root, 'config', '--path', '--get', 'core.excludesFile')
    xdg = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    global_exclude = root / configured.stdout.rstrip('\n') if configured.returncode == 0 else xdg / 'git/ignore'
    return AgentGit(*paths, global_exclude)


def file_stamp(path: Path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def input_stamps(root: Path, runtime: str, installation: Path, repository: AgentGit | None) -> dict:
    paths = [root / name for name in (POLICY, DEFAULT, WORKING, STATE, LOCK, JOURNAL)]
    catalog = installation / 'bin/shared/model-catalog.json'
    try:
        check_agent_path(catalog)
    except AgentError as exc:
        raise CatalogError(str(exc)) from exc
    paths.append(catalog)
    if runtime == 'claude':
        paths.extend(root / name for name in ('.gitignore', '.claude/.gitignore', '.claude/agents/.gitignore'))
        # A newly added definition in any nested directory can introduce a
        # duplicate identity even when its filename does not match the role.
        for directory in (installation.parent / 'agents', root / '.claude/agents'):
            check_agent_path(directory)
            paths.append(directory)
            for current, dirs, files in os.walk(directory):
                paths.extend(Path(current) / d for d in dirs)
                paths.extend(Path(current) / f for f in files if f.endswith('.md'))
    for path in paths:
        safe_path(path)
    if repository:
        paths.extend((repository.index, repository.exclude, repository.global_exclude))
        paths.extend(repository.ancestor_ignores(root))
    return {path: file_stamp(path) for path in paths}


@contextmanager
def preview_lock(root: Path):
    """Probe an existing lock without creating or modifying a lock file."""
    safe_path(root / LOCK)
    try:
        handle = (root / LOCK).open('r')
    except FileNotFoundError:
        yield
        return
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConfigError('Another gsd-cli process is preparing configuration; retry shortly') from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def prepare_project(root: Path, policy: dict, runtime: str, blueprint: str,
                    installation: Path, *, write: bool) -> tuple[dict, list[str], dict, dict]:
    from .resolver import load_catalog  # resolver uses config.read_json

    repository = agent_git(root) if runtime == 'claude' else None
    before = input_stamps(root, runtime, installation, repository)
    if before[root / JOURNAL] is not None:
        raise ConfigError('Pending configuration recovery; preview cannot recover or write project files')

    def check_inputs():
        if before != input_stamps(root, runtime, installation, repository):
            raise ConfigError('Project configuration or installation changed during preparation; retry')

    if not json_equal(read_json(root / POLICY), policy):
        raise ConfigError('Project policy changed during preparation; retry')
    try:
        catalog = load_catalog(installation)
    except ConfigError as exc:
        raise CatalogError(str(exc)) from exc
    resolved = resolve(policy, runtime, blueprint, catalog)
    default = read_json(root / DEFAULT)
    working = read_json(root / WORKING) if before[root / WORKING] is not None else None
    state = load_state(root) or {}
    data, merged, metadata, captured = prepare(default, working, state or None, resolved)
    contents = {DEFAULT: serialize(merged), WORKING: serialize(data)}
    changes, evidence = {}, {}
    if runtime == 'claude':
        plan = plan_agents(root, installation, resolved['agents'], state.get('claude_agents', {}))
        changes, evidence = plan.changes, plan.evidence
        metadata['claude_agents'] = plan.owned
        original = read_bytes(root / '.gitignore') or b''
        candidate = agent_ignore_block(original, state.get('claude_agents'), plan.owned)
        if candidate != original:
            contents['.gitignore'] = candidate
        validate_agent_ignores(root, repository, candidate, plan.owned, candidate == original)
    elif 'claude_agents' in state:
        metadata['claude_agents'] = state['claude_agents']
    contents[STATE] = serialize(metadata)
    if write:
        contents.update(changes)
        transaction(root, contents, check_inputs=check_inputs)
    else:
        check_inputs()
    return data, captured, resolved, evidence


def preview(root: Path, policy: dict, runtime: str, blueprint: str,
            installation: Path) -> tuple[dict, list[str], dict, dict]:
    with preview_lock(root):
        try:
            return prepare_project(root, policy, runtime, blueprint, installation, write=False)
        except AgentError as exc:
            raise ConfigError(str(exc)) from exc


def synchronize(root: Path, policy: dict, runtime: str, blueprint: str,
                installation: Path) -> tuple[dict, list[str], dict, dict]:
    with locked(root):
        recover(root)
        try:
            return prepare_project(root, policy, runtime, blueprint, installation, write=True)
        except AgentError as exc:
            raise ConfigError(str(exc)) from exc


def initial_paths(root: Path, policy: dict) -> set:
    """Classify old generated settings independently of the first launch."""
    from .resolver import load_catalog  # resolver uses config.read_json

    paths = {('runtime',), ('model_policy', 'provider'), ('review', 'default_reviewers'),
             ('review', 'parallel_lanes')}
    paths.update(('models', phase) for phase in PHASES)
    for runtime, section in policy['runtimes'].items():
        paths.add(('model_policy', 'runtime_tiers', runtime))
        review = section['review']
        paths.update(('review', 'reviewer_instances', name) for name in review['reviewer_instances'])
        paths.update(('review', 'effort', adapter) for adapter in review['effort'])
        agents = {name for blueprint in section['blueprints'].values() for name in blueprint.get('agents', {})}
        directory = installation_dir(root, runtime, os.environ, Path.home())
        try:
            catalog = load_catalog(directory)
        except ConfigError:
            # Installation validation belongs to launch. An unavailable catalog
            # leaves its unknown working-config entries provisional.
            pass
        else:
            agents.update(name for name, entry in catalog['agents'].items() if entry.get('phaseType') in PHASES)
        for name in agents:
            paths.update((('model_overrides', name), ('effort', 'agent_overrides', name)))
    return paths


def provisional_entries(baseline: dict) -> list:
    entries = []
    for prefix in (('model_overrides',), ('effort', 'agent_overrides')):
        values = get_path(baseline, prefix)
        if isinstance(values, dict):
            entries.extend({'path': [*prefix, name], 'seed': value}
                           for name, value in sorted(values.items()) if is_agent_name(name))
    return entries


def seed_settings(defaults: dict, existing: dict) -> dict:
    result = copy.deepcopy(defaults)
    for key, value in existing.items():
        result[key] = seed_settings(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else copy.deepcopy(value)
    return result


def ignored(root: Path, name: str) -> bool:
    # With -v, Git also prints matching NEGATED rules and returns zero.
    # -q gives the effective exclusion status needed here.
    return git(root, 'check-ignore', '-q', '--no-index', '--', name).returncode == 0


AGENT_BLOCK_START = b'# BEGIN gsd-cli generated Claude agents'
AGENT_BLOCK_END = b'# END gsd-cli generated Claude agents'


def agent_ignore_block(original: bytes, previous: dict | None, desired: dict) -> bytes:
    lines = original.splitlines(keepends=True)
    slots = [(i, line.rstrip(b'\r\n')) for i, line in enumerate(lines)
             if line.rstrip(b'\r\n') in (AGENT_BLOCK_START, AGENT_BLOCK_END)]
    if slots:
        if [marker for _, marker in slots] != [AGENT_BLOCK_START, AGENT_BLOCK_END]:
            raise ConfigError('Malformed generated Claude agent block in .gitignore')
        start, end = (i for i, _ in slots)
        rules = [line.rstrip(b'\r\n').decode('ascii', errors='replace') for line in lines[start+1:end]]
        if (any(not r.startswith('/') or not is_agent_path(r[1:]) for r in rules)
                or rules != sorted(set(rules))):
            raise ConfigError('Edited generated Claude agent rules in .gitignore')
        existing = [r[1:] for r in rules]
    else:
        start = end = len(lines)
        existing = []
    if previous is not None and existing != sorted(previous):
        raise ConfigError('Edited generated Claude agent block in .gitignore; reconcile the owned path list')
    if existing == sorted(desired):
        return original
    newline = b'\r\n' if lines and lines[0].endswith(b'\r\n') else b'\n'
    block = b''
    if desired:
        block = newline.join([AGENT_BLOCK_START, *(b'/' + p.encode() for p in sorted(desired)),
                              AGENT_BLOCK_END, b''])
    prefix = b''.join(lines[:start])
    if block and prefix and not prefix.endswith(b'\n'):
        prefix += newline
    return prefix + block + b''.join(lines[end+1:])


def validate_agent_ignores(root: Path, repository: AgentGit | None, candidate: bytes, owned: dict,
                           already_present: bool) -> None:
    if not owned or repository is None:
        return

    def check(directory, *options):
        # One invocation for all roles, irrespective of catalog size.
        paths = b'\0'.join(path.encode() for path in owned) + b'\0'
        result = subprocess.run(['git', '-C', str(directory), *options, 'check-ignore', '--no-index', '-z', '--stdin'],
                                input=paths, capture_output=True)
        if result.returncode not in (0, 1):
            raise ConfigError(f'Cannot validate generated Claude agent rules: {os.fsdecode(result.stderr)}')
        hidden = {os.fsdecode(name) for name in result.stdout.split(b'\0') if name}
        exposed = sorted(owned.keys() - hidden)
        if exposed:
            raise ConfigError('Git rules expose generated Claude agents: ' + ', '.join(exposed))

    if already_present:
        check(root)
        return
    # Evaluate the proposed worktree against this repository's actual config
    # and info/exclude. A parent directory exclusion can disable nested rules.
    with tempfile.TemporaryDirectory(prefix='gsd-agent-ignore-') as directory:
        scratch = Path(directory)
        relative = root.absolute().relative_to(repository.toplevel)
        probe = scratch / relative
        (probe / '.claude/agents').mkdir(parents=True)
        (probe / '.gitignore').write_bytes(candidate)
        nested = [root.absolute() / name for name in ('.claude/.gitignore', '.claude/agents/.gitignore')]
        for path in repository.ancestor_ignores(root) + nested:
            content = read_bytes(path)
            if content is not None:
                (scratch / path.relative_to(repository.toplevel)).write_bytes(content)
        check(probe, '--git-dir', str(repository.git_dir), '--work-tree', str(scratch))



CONFIG_BLOCK_HEADER = '# gsd-cli project configuration'
LEGACY_RULES = ('!/gsd-cli.config.json', '!/.planning/config.default.json',
                '/.planning/.gsd-cli-*', '/.planning/.gsd-cli.lock', '/.gsd-cli-tmp-*')


def strip_legacy_rules(text: str) -> str:
    """Remove 3.x rules from gsd-cli configuration blocks; an emptied block goes with its leading blank line."""
    lines = text.splitlines(keepends=True)
    result: list[str] = []
    index = 0
    while index < len(lines):
        if lines[index].strip() != CONFIG_BLOCK_HEADER:
            result.append(lines[index])
            index += 1
            continue
        end = index + 1
        while end < len(lines) and lines[end].strip() and not lines[end].lstrip().startswith('#'):
            end += 1
        kept = [line for line in lines[index + 1:end] if line.strip() not in LEGACY_RULES]
        if kept:
            result.append(lines[index])
            result.extend(kept)
        elif result and not result[-1].strip():
            result.pop()
        index = end
    return ''.join(result)


def ignore_text(root: Path) -> str:
    original = strip_legacy_rules(read_text(root / '.gitignore') or '')
    lines = original.splitlines()
    additions = []
    # Reopen rules must follow earlier rules, even when their text already exists.
    if ignored(root, '.gsd-cli'):
        additions.append('!/.gsd-cli/')
    # Generated pages are tracked too: a broad rule such as `*` would hide them.
    if ignored(root, '.gsd-cli/docs'):
        additions.append('!/.gsd-cli/docs/')
    if ignored(root, '.gsd-cli/docs/README.md'):
        additions.append('!/.gsd-cli/docs/*.md')
    for name in ('.gitignore', POLICY, DEFAULT):
        rule = '!/' + name
        if rule not in lines or ignored(root, name):
            additions.append(rule)
    for rule in ('/.gsd-cli/local/', '.gsd-cli-tmp-*', '/.planning/config.json'):
        if rule not in lines:
            additions.append(rule)
    return original + ('\n' if original and not original.endswith('\n') else '') + ('\n# gsd-cli project configuration\n' + '\n'.join(additions) + '\n' if additions else '')


NESTED_IGNORES = ('.planning/.gitignore', '.gsd-cli/.gitignore', '.gsd-cli/docs/.gitignore')


def validate_ignores(root: Path, candidate: str) -> None:
    repository = git(root, 'rev-parse', '--show-toplevel')
    if repository.returncode:
        return
    prefix = git(root, 'rev-parse', '--show-prefix').stdout.strip().rstrip('/')
    if prefix and ignored(Path(repository.stdout.strip()), prefix):
        raise ConfigError('An ignored project ancestor hides launcher configuration; unignore the project in ancestor Git rules before init')
    # Evaluate the proposed rules without writing the project or touching its
    # index. Nested ignore files may be hidden by the CURRENT parent exclusion,
    # then become authoritative once the directory is reopened. Mirror them.
    with tempfile.TemporaryDirectory(prefix='gsd-ignore-check-') as directory:
        probe = Path(directory)
        result = git(probe, 'init', '-q', '--template=')
        if result.returncode:
            raise ConfigError('Cannot validate ignore rules: ' + result.stderr.strip())
        (probe / '.planning').mkdir()
        (probe / '.gsd-cli/local').mkdir(parents=True)
        (probe / '.gsd-cli/docs').mkdir()
        (probe / '.gitignore').write_bytes(candidate.encode('utf-8', errors='surrogateescape'))
        for name in NESTED_IGNORES:
            nested = read_text(root / name)
            if nested is not None:
                (probe / name).write_bytes(nested.encode('utf-8', errors='surrogateescape'))
        hidden = [name for name in (POLICY, DEFAULT, '.gsd-cli/docs/README.md', '.gitignore') if ignored(probe, name)]
        exposed = [name for name in (WORKING, STATE, JOURNAL, LOCK, '.gsd-cli-tmp-probe', '.planning/.gsd-cli-tmp-probe',
                                     '.gsd-cli/.gsd-cli-tmp-probe', '.gsd-cli/docs/.gsd-cli-tmp-probe')
                   if not ignored(probe, name)]
        if hidden or exposed:
            raise ConfigError('Nested ignore rules conflict with the gsd-cli layout: '
                              f'hidden tracked files {hidden}; exposed local files {exposed}. '
                              'Allow .gsd-cli/ inputs and ignore .gsd-cli/local/ before init')


def migration_entries(root: Path) -> tuple[dict[str, bytes | None], list[tuple[str, str]]]:
    """Transaction contents moving the 3.x layout, and the sorted (old, new) pairs moved.

    Old paths are deleted. A page's new path receives its old bytes; init
    rewrites policy, defaults and state itself. Checks every pair first.
    """
    contents, moved = {}, []
    for old, new in sorted(legacy_files(root).items()):
        content = read_bytes(root / old)
        existing = read_bytes(root / new)
        if existing is not None and existing != content:
            raise ConfigError(f'{old} and {new} both exist and differ; keep one and rerun init')
        contents[old] = None
        if existing is None:
            moved.append((old, new))
            if is_page_path(new):
                contents[new] = content
    return contents, moved


def initialize(root: Path) -> list[tuple[str, str]]:
    """Seed or migrate the project; returns the 3.x (old, new) paths moved, including those of a resumed migration."""
    if not (root / '.planning').is_dir():
        raise ConfigError('Initialize GSD first: .planning directory is missing')
    with locked(root, legacy=True):
        resumed = recover_all(root)
        migration, moved = migration_entries(root)
        moved = sorted({*resumed, *moved})

        def source(new: str, old: str) -> Path:
            return root / (new if (root / new).exists() else old)

        if git_tracked(root):
            check_staged(root)
        working = read_json(root / WORKING) if (root / WORKING).exists() else {}
        policy_path = source(POLICY, LEGACY.policy)
        policy = read_json(policy_path) if policy_path.exists() else load_default()
        validate(policy)
        existing_state = load_state(root) if (root / STATE).exists() else load_state(root, LEGACY)
        paths = ({tuple(path) for path in existing_state['managed']} if existing_state is not None
                 else initial_paths(root, policy))
        provisional = []
        default_path = source(DEFAULT, LEGACY.default)
        if default_path.exists():
            default = read_json(default_path)
            reject_owned(default, paths | set(TRANSIENT))
            if existing_state is None and working and not json_equal(project(working, paths | set(TRANSIENT)), default):
                raise ConfigError('Existing config.default.json differs; reconcile before init')
            baseline = existing_state['baseline'] if existing_state else default
        else:
            if existing_state:
                raise ConfigError('Restore missing config.default.json before init')
            baseline = project(working, paths | set(TRANSIENT))
            provisional = provisional_entries(baseline)
            default = seed_settings(policy['gsd_defaults'], baseline)
            reject_owned(default, paths | set(TRANSIENT))
        state = existing_state or {'version': 1, 'baseline': baseline, 'managed': sorted(paths)}
        if provisional:
            state['provisional'] = provisional
        ignores = ignore_text(root)
        validate_ignores(root, ignores)
        # Apply order is insertion order: every new-path write precedes the 3.x
        # deletions, so the project stays legacy until the last new file exists.
        contents = {**{name: data for name, data in migration.items() if data is not None},
                    POLICY: serialize(policy), DEFAULT: serialize(default),
                    STATE: serialize(state), '.gitignore': ignores,
                    **{name: None for name, data in migration.items() if data is None}}
        transaction(root, contents, untrack=git_tracked(root))
    return moved
