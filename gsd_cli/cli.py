"""Click front end; policy and synchronization remain independent of Click."""
import importlib.metadata
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import NoReturn

import click
import pydantic

from . import config, docs, preview, resolver, sessions
from .models import (JSON_COMMANDS, SCHEMAS, CheckData, CheckEntry, CheckEnvelope, DocsData, DocsEnvelope, DocsFile, ErrorInfo, PolicyData, PolicyEnvelope,
                     PreviewEnvelope, SessionsEnvelope, StatusData, StatusEnvelope, dump, failure)
from .policy import RUNTIMES, PolicyError, load_default, select_blueprint, validate
from .versions import VersionError, check_installation, format_result


def project_policy(root: Path) -> dict:
    if not (root / config.POLICY).exists():
        raise config.ConfigError("Missing project policy; run 'gsd-cli init' to migrate this GSD project")
    policy = config.read_json(root / config.POLICY)
    validate(policy)
    return policy


def package_version() -> str:
    """Installed gsd-cli version from package metadata; 'unknown' when not installed."""
    try:
        return importlib.metadata.version('gsd-workflow-cli')
    except importlib.metadata.PackageNotFoundError:
        return 'unknown'


@click.group(context_settings={'help_option_names': ['-h', '--help']})
@click.version_option(package_version(), '-V', '--version', prog_name='gsd-cli', message='%(prog)s %(version)s')
def cli():
    """Open Claude or Codex with a named project blueprint.

    Usage: gsd-cli RUNTIME BLUEPRINT [--secure] [--config [--details|--json]] [-- CLI_ARGS...]
    Put all child CLI arguments after --.
    """


@cli.command('init')
def init_command():
    """Seed project policy and migrate persistent GSD defaults."""
    root = config.discover(allow_bare=True)
    moved = config.initialize(root)
    click.echo(f'Initialized {root}. Existing project policy and working config are preserved.\n'
               'Review the runtime blueprints in .gsd-cli/policy.json before the first launch.\n'
               'Review and commit .gsd-cli/, .gitignore, and the config.json index removal (if previously tracked).')
    for old, new in moved:
        click.echo(f'Moved {old} -> {new}')
    if moved:
        click.echo('Old paths now show as deleted in Git; commit them together with .gsd-cli/.')


@cli.command('status')
@click.option('--json', 'as_json', is_flag=True, help='Print one machine-readable JSON envelope.')
def status_command(as_json):
    """Read effective configuration, or defaults in a fresh checkout."""
    root = config.discover()
    config.require_current_layout(root)
    path = root / config.WORKING
    if not path.exists():
        path = root / config.DEFAULT
    data = config.read_json(path)
    pending = (root / config.JOURNAL).exists()
    if as_json:
        emit(StatusEnvelope(ok=True, data=StatusData(project=str(root.resolve()), source=str(path),
                                                      pending_recovery=pending, config=data)))
    click.echo(config.serialize({'source': str(path), 'pending_recovery': pending, 'config': data}), nl=False)


@cli.command('check')
@click.argument('runtime', type=click.Choice(RUNTIMES), required=False)
@click.option('--json', 'as_json', is_flag=True, help='Print one machine-readable JSON envelope.')
def check_command(runtime, as_json):
    """Check installed GSD against project requirements (both runtimes by default)."""
    root = config.discover()
    config.require_current_layout(root)
    policy = project_policy(root)
    minimum = policy['gsd']['min_version']
    results = [check_installation(root, rt, minimum) for rt in ((runtime,) if runtime else RUNTIMES)]
    failed = any(not result.ok for result in results)
    message = 'GSD requirements not met. Update or repair the reported installation, then rerun gsd-cli check.'
    if as_json:
        data = CheckData(minimum=minimum, results=[
            CheckEntry(runtime=r.runtime, directory=str(r.directory), installed=r.installed, minimum=r.minimum,
                       ok=r.ok, reason=r.reason, message=r.message) for r in results])
        emit(CheckEnvelope(ok=not failed, data=data,
                           error=ErrorInfo(kind='requirements', message=message) if failed else None))
    for result in results:
        click.echo(format_result(result))
    if failed:
        raise click.ClickException(message)


@cli.command('policy')
@click.option('--json', 'as_json', is_flag=True, help='Print one machine-readable JSON envelope.')
def policy_command(as_json):
    """Validate project policy and show it."""
    root = config.discover()
    config.require_current_layout(root)
    policy = project_policy(root)
    path = root / config.POLICY
    if as_json:
        emit(PolicyEnvelope(ok=True, data=PolicyData(
            project=str(root.resolve()), path=str(path), policy=policy,
            differs_from_shipped=config.changed_paths(load_default(), policy))))
    click.echo(f'Policy valid: {path}')


DOCS_VERBS = {'create': ('created', 'would create'), 'update': ('updated', 'would update'),
              'remove': ('removed', 'would remove')}


def docs_failure_message(result: docs.DocsResult) -> str:
    if result.reason == 'drift':
        return 'Pages are out of date; run gsd-cli docs and commit .gsd-cli/.'
    clauses = [f'Pages were built from GSD {result.recorded[rt]} ({rt}), installed is {result.versions[rt]}'
               for rt in RUNTIMES
               if rt in result.recorded and rt in result.versions and result.recorded[rt] != result.versions[rt]]
    if not clauses:
        return 'Pages were generated with a different GSD version; run gsd-cli docs and commit .gsd-cli/.'
    return '; '.join(clauses) + '; run gsd-cli docs and commit .gsd-cli/.'


@cli.command('docs')
@click.option('--check', 'check_only', is_flag=True, help='Report drift and write nothing.')
@click.option('--json', 'as_json', is_flag=True, help='Print one machine-readable JSON envelope (with --check).')
def docs_command(check_only, as_json):
    """Write linked blueprint pages to .gsd-cli/ (--check: report drift, write nothing)."""
    if as_json and not check_only:
        raise click.UsageError('--json requires --check: gsd-cli docs --check --json')
    root = config.discover()
    config.require_current_layout(root)
    project_policy(root)
    result = docs.check(root) if check_only else docs.generate(root)
    failed = check_only and result.reason != 'ok'
    message = docs_failure_message(result) if failed else None
    if as_json:
        data = DocsData(project=str(root.resolve()), files=[DocsFile(path=f.path, action=f.action) for f in result.files],
                        gsd_versions=result.versions, recorded_gsd_versions=result.recorded, reason=result.reason)
        emit(DocsEnvelope(ok=not failed, data=data,
                          error=ErrorInfo(kind='requirements', message=message) if failed else None))
    changed = [f for f in result.files if f.action != 'unchanged']
    for f in changed:
        click.echo(f'{DOCS_VERBS[f.action][1 if check_only else 0]} {f.path}')
    if failed:
        click.echo(message)
        raise SystemExit(1)
    if not changed:
        click.echo('Pages are current.')


@cli.command('schema')
@click.argument('name', metavar='NAME', required=False)
def schema_command(name):
    """Print the JSON Schema of a machine-readable output."""
    if name is None:
        click.echo('\n'.join(sorted(SCHEMAS)))
    elif name in SCHEMAS:
        click.echo(json.dumps(SCHEMAS[name].model_json_schema(), indent=2, ensure_ascii=True))
    else:
        raise click.UsageError(f'unknown schema {name!r}; choose from {", ".join(sorted(SCHEMAS))}')


@cli.command('sessions', context_settings={'ignore_unknown_options': True, 'allow_extra_args': True})
@click.argument('args', nargs=-1, type=click.UNPROCESSED)
def sessions_command(args):
    """Read recent sessions: [claude|codex] [--pick [N]] [--json]."""
    root = config.discover()
    config.require_current_layout(root)
    runtimes, picking, pick, as_json = sessions.parse_args(list(args))
    if as_json:
        emit(SessionsEnvelope(ok=True, data=sessions.report(root, runtimes, picking, pick)))
    sessions.sessions_command(root, list(args))


RELEASES = 'https://github.com/alexander-jacob/gsd-cli-repo-bootstrap/releases/download'


def tui_extra_message(version: str) -> str:
    """How to add the tui extra; gsd-cli is not on PyPI, so name the release wheel of this version."""
    checkout = "pipx install --force '.[tui]'"
    if version == 'unknown':
        return f"gsd-cli tui needs the tui extra. In the gsd-cli checkout run: {checkout}"
    wheel = f'{RELEASES}/v{version}/gsd_workflow_cli-{version}-py3-none-any.whl'
    return ("gsd-cli tui needs the tui extra. gsd-cli is not on PyPI; reinstall it from its release wheel: "
            f"pipx install --force 'gsd-workflow-cli[tui] @ {wheel}' (or, in a gsd-cli checkout: {checkout})")


@cli.command('tui')
@click.option('--phase', metavar='PHASE', help='Past runs of this phase (default: the current phase).')
def tui_command(phase):
    """Follow live cross-AI reviews and reopen past runs (read-only)."""
    root = config.discover()
    config.require_current_layout(root)
    try:
        from . import tui
    except ImportError as exc:
        if not tui_extra_missing(exc):
            raise
        raise click.ClickException(tui_extra_message(package_version())) from exc
    tui.run_tui(root, phase)


def tui_extra_missing(exc: ImportError) -> bool:
    """Whether an import failure comes from the optional Textual/Rich packages: either
    one of them is missing, or the failure was raised inside one of them. Any other
    ImportError (for example a bug in gsd_cli itself) must surface unchanged."""
    def extra(name: str | None) -> bool:
        return bool(name) and any(name == top or name.startswith(top + '.') for top in ('textual', 'rich'))
    tb = exc.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    raised_in = tb.tb_frame.f_globals.get('__name__') if tb is not None else None
    return extra(exc.name) or extra(raised_in)


def guard_billing(runtime: str, review: dict) -> None:
    adapters = {runtime} | {review['reviewer_instances'][name]['cli'] for name in review['default_reviewers']}
    if 'claude' in adapters and os.environ.get('ANTHROPIC_API_KEY'):
        raise config.ConfigError('Refusing to launch: ANTHROPIC_API_KEY is set; unset it to use Claude subscription authentication')
    if 'codex' in adapters and (os.environ.get('OPENAI_API_KEY') or os.environ.get('CODEX_API_KEY')):
        raise config.ConfigError('Refusing to launch: OPENAI_API_KEY/CODEX_API_KEY is set; unset it to use ChatGPT login')


def guard_project_location(runtime: str, forwarded: list[str]) -> None:
    if runtime != 'codex':
        return
    for arg in forwarded:
        if arg == '--':
            break  # Subsequent tokens are literal child positional arguments.
        if arg == '--cd' or arg.startswith('--cd=') or arg.startswith('-C'):
            raise config.ConfigError('Codex -C/--cd would change the checked GSD project; '
                                     'run gsd-cli from the destination project instead of forwarding a directory switch')


def launch_arguments(runtime: str, resolved: dict, secure: bool, forwarded: list[str]) -> list[str]:
    argv = [runtime, '--model', resolved['model']]
    argv += (['--effort', resolved['effort']] if runtime == 'claude'
             else ['-c', 'model_reasoning_effort=' + resolved['effort']])
    if not secure:
        argv += ['--dangerously-skip-permissions' if runtime == 'claude'
                 else '--dangerously-bypass-approvals-and-sandbox']
    return argv + forwarded


def runtime_command(runtime: str):
    @click.command(runtime, help=f'Open {runtime} with a project blueprint. Omit BLUEPRINT to list its names.')
    @click.argument('blueprint', required=False, metavar='BLUEPRINT')
    @click.option('--secure', is_flag=True, help='Suppress the automatic permission-bypass flag.')
    @click.option('--config', 'show_config', is_flag=True, help='Print effective config and installed GSD model/effort checks, then exit without launching.')
    @click.option('--details', is_flag=True, help='With --config, show resolver evidence and full effective JSON.')
    @click.option('--json', 'as_json', is_flag=True, help='With --config, print one machine-readable JSON envelope.')
    @click.pass_context
    def launch(ctx, blueprint, secure, show_config, details, as_json):
        if details and not show_config:
            raise click.UsageError('--details requires --config')
        if as_json and not show_config:
            raise click.UsageError('--json requires --config')
        if as_json and details:
            raise click.UsageError('--json and --details are mutually exclusive; JSON is always complete')
        forwarded = ctx.obj.get('forwarded', [])
        guard_project_location(runtime, forwarded)
        root = config.discover()
        config.require_current_layout(root)
        policy = project_policy(root)
        selected = select_blueprint(policy, runtime, blueprint)
        argv = launch_arguments(runtime, selected['session'], secure, forwarded)
        version = check_installation(root, runtime, policy['gsd']['min_version'])
        if show_config:
            data, captured, definitions = None, [], {}
            resolved = {**selected['session'], 'review': policy['runtimes'][runtime]['review'], 'agents': {}}
            if version.ok:
                try:
                    data, captured, resolved, definitions = config.preview(root, policy, runtime, blueprint, version.directory)
                except config.CatalogError as exc:
                    inspection = resolver.empty_inspection(version)
                    inspection['diagnostics'].append(str(exc))
                else:
                    inspection = resolver.inspect(root, data, runtime, version.minimum, version=version)
            else:
                inspection = resolver.empty_inspection(version)
                inspection['diagnostics'].append(format_result(version))
            report = preview.report(root, runtime, blueprint, resolved, data, captured, argv, forwarded,
                                    inspection, definitions, secure=secure)
            if as_json:
                complete = report['complete']
                emit(PreviewEnvelope(ok=complete, data=report, error=None if complete else ErrorInfo(
                    kind='incomplete', message='Configuration preview is incomplete; see diagnostics.')))
            color = preview.use_color(click.get_text_stream('stdout'), os.environ)
            click.echo(preview.render(report, details, color), nl=False, color=color)
            if not inspection['complete']:
                raise click.ClickException('Configuration preview is incomplete; see resolver diagnostics above.')
            return
        executable = shutil.which(runtime)
        if executable is None:
            raise config.ConfigError(f"Cannot find CLI '{runtime}' on PATH")
        guard_billing(runtime, policy['runtimes'][runtime]['review'])
        if not version.ok:
            raise config.ConfigError(format_result(version) +
                                     f'; launch blocked. Update or repair this installation, then run gsd-cli check {runtime}.')
        data, captured, resolved, _ = config.synchronize(root, policy, runtime, blueprint, version.directory)
        if captured:
            click.echo('GSD: captured persistent changes: ' + ', '.join(captured), err=True)
        sessions.record_launch(root, runtime, blueprint, resolved['model'], forwarded, data,
                               effort=resolved['effort'], review=resolved['review'], policy=policy)
        click.echo(f"GSD: {runtime}/{blueprint} | model={resolved['model']} | effort={resolved['effort']} | reviewers={','.join(resolved['reviewers'])}", err=True)
        os.chdir(root)
        os.execvpe(executable, argv, {**os.environ, 'GSD_RUNTIME': runtime})
    return launch


for runtime_name in RUNTIMES:
    cli.add_command(runtime_command(runtime_name))


def emit(envelope) -> NoReturn:
    """Print one JSON envelope and exit 0 only when it reports success."""
    sys.stdout.write(dump(envelope))
    sys.stdout.flush()
    raise SystemExit(0 if envelope.ok else 1)


def json_command(args: list[str]) -> str | None:
    """Envelope command name for an invocation: a JSON command, None, or 'preview'."""
    if not args or args[0].startswith('-'):
        return None
    if args[0] in JSON_COMMANDS:
        return args[0]
    return 'preview' if args[0] in RUNTIMES else None


def help_or_version(args: list[str]) -> bool:
    """True when Click will print help or the version for these arguments.

    Mirrors Click's parsing: a short-flag cluster counts only when every letter is valid where it
    stands. Before the command name that is -h and -V; after it, only -h.
    """
    command = next((i for i, a in enumerate(args) if not a.startswith('-')), len(args))
    return (any(a == '--help' or re.fullmatch(r'-h+', a) for a in args)
            or any(a == '--version' or re.fullmatch(r'-[hV]+', a) for a in args[:command]))


def fail_json(args: list[str], kind: str, message: str, code: int) -> NoReturn:
    sys.stdout.write(dump(failure(json_command(args), kind, message)))
    sys.stdout.flush()
    raise SystemExit(code)


def main():
    args = sys.argv[1:]
    if args == ['help']:
        args = ['--help']
    forwarded = []
    has_boundary = '--' in args
    if has_boundary:
        split = args.index('--')
        args, forwarded = args[:split], args[split + 1:]

    json_mode = '--json' in args
    if json_mode and help_or_version(args):
        args, json_mode = [a for a in args if a != '--json'], False  # Help and version win over JSON.
    try:
        if args and not args[0].startswith('-') and args[0] not in cli.commands:
            launch_flags = {'--secure', '--config', '--details', '--json'}
            runtime = next((arg for arg in args[1:] if arg not in launch_flags), None)
            if runtime in RUNTIMES:
                raise click.UsageError(f"Workflow-first syntax was replaced. Use 'gsd-cli {runtime} BLUEPRINT'.")
        if has_boundary and (not args or args[0] not in RUNTIMES):
            raise click.UsageError('forwarding after -- is supported only for runtime launches')
        cli.main(args=args, prog_name='gsd-cli', obj={'forwarded': forwarded, 'json': json_mode}, standalone_mode=False)
    except sessions.SessionsError as exc:
        if json_mode:
            fail_json(args, 'usage', str(exc), 1)
        click.echo(str(exc), err=True)
        raise SystemExit(1) from exc
    except click.ClickException as exc:
        if json_mode:
            usage = isinstance(exc, click.UsageError)
            fail_json(args, 'usage' if usage else 'config', exc.format_message(), exc.exit_code)
        exc.show()
        raise SystemExit(exc.exit_code) from exc
    except pydantic.ValidationError as exc:
        if not json_mode:
            raise
        # Values from unowned config or third-party logs that the output models cannot represent.
        problems = '; '.join(f"{'.'.join(map(str, e['loc'])) or 'value'}: {e['msg']}" for e in exc.errors())
        fail_json(args, 'config', f'Cannot represent the result as JSON: {problems}', 1)
    except (config.ConfigError, PolicyError, VersionError, OSError) as exc:
        if json_mode:
            kind = ('config' if isinstance(exc, config.ConfigError) else 'policy' if isinstance(exc, PolicyError)
                    else 'version' if isinstance(exc, VersionError) else 'os')
            fail_json(args, kind, str(exc), 1)
        click.echo(f'Error: {exc}', err=True)
        raise SystemExit(1) from exc
