"""Smoke tests for gsd-cli; no network or real model calls are made."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


LAUNCHER = Path(__file__).resolve().parents[1] / "gsd-cli"


class GsdCliFixture(unittest.TestCase):
    """Temporary project, stub CLIs and launcher helpers; defines no tests so subclasses run only their own."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        (self.project / ".planning").mkdir(parents=True)
        self.config_path = self.project / ".planning" / "config.json"
        self.config_path.write_text(
            json.dumps({"runtime": "opencode", "custom": {"keep": True}}),
            encoding="utf-8",
        )
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "cli-invocation.json"
        stub = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ['GSD_TEST_LOG']).write_text(json.dumps({
  'program': Path(sys.argv[0]).name,
  'args': sys.argv[1:],
  'runtime': os.environ.get('GSD_RUNTIME'),
  'cwd': os.getcwd()
}))
"""
        for name in ("codex", "claude"):
            cli = self.bin / name
            cli.write_text(stub, encoding="utf-8")
            cli.chmod(0o755)
        self.env = os.environ.copy()
        for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "GSD_RUNTIME", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            self.env.pop(key, None)
        self.env["PATH"] = str(self.bin) + os.pathsep + self.env.get("PATH", "")
        self.env["GSD_TEST_LOG"] = str(self.log)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env["HOME"] = str(self.home)
        self.env["XDG_STATE_HOME"] = str(self.root / "state")
        self.env["TZ"] = "UTC"

    def run_launcher(self, *args, cwd=None, env=None):
        return subprocess.run(
            [sys.executable, str(LAUNCHER), *args],
            cwd=cwd or self.project,
            env=env or self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def invocation(self):
        return json.loads(self.log.read_text(encoding="utf-8"))

    def launches(self):
        path = self.root / "state" / "gsd-cli" / "launches.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def initialize(self):
        # Only launcher tests need installed-GSD fixtures. Session reader tests
        # reuse setUp and intentionally test missing resolver installations.
        from resolver_fixtures import install_resolver
        for runtime in ('claude', 'codex'):
            install_resolver(self.home / f'.{runtime}')
        result = self.run_launcher("init")
        self.assertEqual(result.returncode, 0, result.stderr)

    def initialize_docs(self):
        from docs_fixtures import install_docs_gsd
        for runtime in ('claude', 'codex'):
            install_docs_gsd(self.home / f'.{runtime}')
        result = self.run_launcher("init")
        self.assertEqual(result.returncode, 0, result.stderr)

    def policy(self):
        return json.loads((self.project / '.gsd-cli/policy.json').read_text())

    def put_policy(self, policy):
        (self.project / '.gsd-cli').mkdir(exist_ok=True)
        (self.project / '.gsd-cli/policy.json').write_text(json.dumps(policy))

    def snapshot(self):
        return {str(p.relative_to(self.project)): p.read_bytes() for p in self.project.rglob('*') if p.is_file() and p.name != 'gsd-cli.lock'}


class GsdCliTestCase(GsdCliFixture):
    def make_legacy_project(self):
        result = self.run_launcher("init")
        self.assertEqual(result.returncode, 0, result.stderr)
        for new, old in ((".gsd-cli/policy.json", "gsd-cli.config.json"),
                         (".gsd-cli/config.default.json", ".planning/config.default.json"),
                         (".gsd-cli/local/sync.json", ".planning/.gsd-cli-sync.json")):
            (self.project / new).rename(self.project / old)
        for lock in self.project.rglob("gsd-cli.lock"):
            lock.unlink()
        import shutil
        shutil.rmtree(self.project / ".gsd-cli")

    def assert_refused(self, args, **kwargs):
        before = self.snapshot()
        dirs = sorted(str(p.relative_to(self.project)) for p in self.project.rglob("*") if p.is_dir())
        result = self.run_launcher(*args, **kwargs)
        self.assertNotEqual(result.returncode, 0, args)
        self.assertIn("run 'gsd-cli init'", result.stdout + result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(sorted(str(p.relative_to(self.project)) for p in self.project.rglob("*") if p.is_dir()), dirs)
        self.assertEqual(list(self.project.rglob("*.lock")), [])
        return result

    def test_every_non_init_command_refuses_legacy_layout_without_writes(self):
        self.make_legacy_project()
        for args in (['status'], ['status', '--json'], ['check'], ['policy'], ['policy', '--json'],
                     ['sessions'], ['sessions', '--json'], ['docs'], ['docs', '--check', '--json'],
                     ['claude', 'medium', '--config'], ['codex', 'medium', '--config', '--json'],
                     ['claude', 'medium'], ['codex', 'medium']):
            with self.subTest(args=args):
                result = self.assert_refused(args)
                if '--json' in args:
                    envelope = json.loads(result.stdout)
                    self.assertFalse(envelope['ok'])
                    self.assertEqual(envelope['error']['kind'], 'config')

    def test_init_migrates_legacy_project_and_status_then_succeeds(self):
        self.make_legacy_project()
        result = self.run_launcher("init")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Moved gsd-cli.config.json -> .gsd-cli/policy.json", result.stdout)
        self.assertIn("Moved .planning/config.default.json -> .gsd-cli/config.default.json", result.stdout)
        self.assertIn("Old paths now show as deleted in Git; commit them together with .gsd-cli/.", result.stdout)
        self.assertFalse((self.project / "gsd-cli.config.json").exists())
        status = self.run_launcher("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        again = self.run_launcher("init")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotIn("Moved", again.stdout)

    def test_init_resuming_interrupted_migration_reports_moves(self):
        from unittest import mock
        from gsd_cli import config
        self.make_legacy_project()
        original = config.atomic_write
        writes = []

        def interrupt(path, content, **kwargs):
            if path != self.project.resolve() / config.JOURNAL:
                if writes:
                    raise OSError("interrupted")
                writes.append(path)
            return original(path, content, **kwargs)
        with mock.patch.object(config, "atomic_write", side_effect=interrupt), self.assertRaises(OSError):
            config.initialize(self.project.resolve())
        self.assertTrue((self.project / config.JOURNAL).exists())
        result = self.run_launcher("init")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Moved gsd-cli.config.json -> .gsd-cli/policy.json", result.stdout)
        self.assertIn("Old paths now show as deleted in Git; commit them together with .gsd-cli/.", result.stdout)
        self.assertFalse((self.project / "gsd-cli.config.json").exists())

    def test_tui_refuses_legacy_layout(self):
        if importlib.util.find_spec("textual") is None:
            self.skipTest("tui extra not installed")
        self.make_legacy_project()
        self.assert_refused(['tui'])

    def test_tui_without_textual_explains_extra(self):
        blocked = self.root / "blocked"
        (blocked / "textual").mkdir(parents=True)
        (blocked / "textual" / "__init__.py").write_text('raise ImportError("blocked")\n', encoding="utf-8")
        env = {**self.env, "PYTHONPATH": os.pathsep.join(filter(None, [str(blocked), self.env.get("PYTHONPATH")]))}
        result = self.run_launcher("tui", env=env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("gsd-cli tui needs the tui extra", result.stderr)
        self.assertIn("pipx install --force", result.stderr)
        self.assertNotIn("pipx install 'gsd-workflow-cli[tui]'", result.stderr)

    def test_tui_extra_message_names_the_release_wheel(self):
        from gsd_cli.cli import tui_extra_message
        url = ("https://github.com/alexander-jacob/gsd-cli-repo-bootstrap/releases/download/"
               "v3.2.0/gsd_workflow_cli-3.2.0-py3-none-any.whl")
        self.assertEqual(
            tui_extra_message('3.2.0'),
            "gsd-cli tui needs the tui extra. gsd-cli is not on PyPI; reinstall it from its release wheel: "
            f"pipx install --force 'gsd-workflow-cli[tui] @ {url}' "
            "(or, in a gsd-cli checkout: pipx install --force '.[tui]')")

    def test_tui_extra_message_without_installed_version_points_to_checkout(self):
        from gsd_cli.cli import tui_extra_message
        self.assertEqual(
            tui_extra_message('unknown'),
            "gsd-cli tui needs the tui extra. In the gsd-cli checkout run: pipx install --force '.[tui]'")

    @unittest.skipUnless(importlib.util.find_spec("textual"), "tui extra not installed")
    def test_tui_does_not_mask_other_import_errors(self):
        code = ("import sys; sys.modules['gsd_cli.review_streams'] = None; "
                "from gsd_cli.cli import main; main()")
        repo = str(LAUNCHER.parent)
        env = {**self.env, "PYTHONPATH": os.pathsep.join(filter(None, [repo, self.env.get("PYTHONPATH")]))}
        result = subprocess.run([sys.executable, "-c", code, "tui"], cwd=self.project, env=env,
                                capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("needs the tui extra", result.stderr)
        self.assertIn("gsd_cli.review_streams", result.stderr)

    def test_tui_outside_project_fails(self):
        empty = self.root / "empty"
        empty.mkdir()
        result = self.run_launcher("tui", cwd=empty)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("No GSD project found", result.stderr)

    def test_init_seeds_complete_policy_without_changing_working(self):
        before = self.config_path.read_bytes()
        self.initialize()
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.policy()['schema_version'], 2)
        self.assertEqual(json.loads((self.project / '.gsd-cli/config.default.json').read_text())['custom'], {'keep': True})

    def test_init_on_bare_planning_from_subdirectory(self):
        self.config_path.unlink()
        (self.project / '.planning/codebase').mkdir()
        (self.project / 'src').mkdir()
        result = self.run_launcher('init', cwd=self.project / 'src')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.policy()['schema_version'], 2)
        self.assertTrue((self.project / '.gsd-cli/config.default.json').exists())
        self.assertTrue((self.project / '.gitignore').exists())
        self.assertFalse(self.config_path.exists())
        self.assertFalse((self.project / 'src/.gsd-cli/policy.json').exists())

    def test_status_still_requires_config_on_bare_planning(self):
        self.config_path.unlink()
        result = self.run_launcher('status')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('expected .planning/config.json, .gsd-cli/policy.json or .gsd-cli/config.default.json', result.stderr)

    def test_runtime_requires_its_own_blueprint(self):
        self.initialize()
        p = self.policy()
        codex = p['runtimes']['codex']['blueprints']
        codex['xhigh'] = codex.pop('medium')
        codex['xhigh']['session']['model'] = 'my-model'
        self.put_policy(p)
        before = self.snapshot()
        for runtime, args, names in [('claude', [], 'high, low, medium'),
                                     ('claude', ['xhigh'], 'high, low, medium'),
                                     ('codex', [], 'high, low, xhigh')]:
            result = self.run_launcher(runtime, *args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(names, result.stderr)
            self.assertEqual(self.snapshot(), before)
            self.assertFalse((self.root / 'state').exists())
        nested = self.project / 'src'
        nested.mkdir()
        result = self.run_launcher('codex', 'xhigh', cwd=nested)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.invocation()['cwd'], str(self.project))
        self.assertEqual(self.invocation()['args'][:4], ['--model', 'my-model', '-c', 'model_reasoning_effort=medium'])
        self.assertEqual(self.launches()[-1]['blueprint'], 'xhigh')

    def test_starter_launch_arguments_and_snapshots(self):
        self.initialize()
        policy = self.policy()
        models = {'claude': ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-fable-5-2'],
                  'codex': ['gpt-6-luna', 'gpt-6.1-sol', 'gpt-6-astra']}
        for runtime, names in models.items():
            for blueprint, model in zip(('low', 'medium', 'high'), names):
                with self.subTest(runtime=runtime, blueprint=blueprint):
                    result = self.run_launcher(runtime, blueprint)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    flags = (['--effort', blueprint, '--dangerously-skip-permissions'] if runtime == 'claude'
                             else ['-c', 'model_reasoning_effort=' + blueprint, '--dangerously-bypass-approvals-and-sandbox'])
                    self.assertEqual(self.invocation()['args'], ['--model', model, *flags])
                    self.assertEqual(self.invocation()['runtime'], runtime)
                    launch = self.launches()[-1]
                    self.assertEqual(launch['blueprint'], blueprint)
                    self.assertEqual(launch['session_effort'], blueprint)
                    self.assertEqual(launch['policy'], policy)
                    self.assertEqual(launch['config'], self.config())
                    self.assertEqual(launch['review'], policy['runtimes'][runtime]['review'])
                    self.assertEqual(self.config()['review']['default_reviewers'], launch['review']['default_reviewers'])

    def test_exact_forwarding_boundary_and_secure(self):
        self.initialize()
        forwarded = ['--help', '--secure', '--model', 'override', '--', '~high', 'with spaces']
        for runtime, flags in [('claude', ['--model', 'claude-opus-5-5', '--effort', 'medium']),
                               ('codex', ['--model', 'gpt-6.1-sol', '-c', 'model_reasoning_effort=medium'])]:
            result = self.run_launcher(runtime, 'medium', '--secure', '--', *forwarded)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.invocation()['args'], flags + forwarded)
            self.assertEqual(self.launches()[-1]['forwarded_args'], forwarded)

    def test_help_and_errors_never_write(self):
        self.initialize()
        before = self.snapshot()
        for args in [('--help',), ('init', '--help'), ('claude', '--help'), ('codex', 'medium', '--help')]:
            result = self.run_launcher(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.snapshot(), before)
        for args in [('codex', 'medium', '--unknown'), ('codex', 'medium', 'huge'), ('codex', 'plan')]:
            result = self.run_launcher(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.run_launcher('claude', '--help', cwd=self.root).returncode, 0)
        self.put_policy({'broken': True})
        self.assertEqual(self.run_launcher('--help').returncode, 0)
        self.assertEqual(self.run_launcher('init', '--help').returncode, 0)
        self.assertEqual(self.run_launcher('--help', cwd=self.root).returncode, 0)

    def test_workflow_first_migration_hint_stops_at_forwarding_boundary(self):
        for args, runtime in [
            (('plan', 'codex', '--secure'), 'codex'),
            (('plan', '--secure', 'codex'), 'codex'),
            (('custom', '--config', '--details', 'claude', '--', 'codex'), 'claude'),
            (('plan', '--config', '--json', 'codex'), 'codex'),
        ]:
            with self.subTest(args=args):
                result = self.run_launcher(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(f'gsd-cli {runtime} BLUEPRINT', result.stdout + result.stderr)
        for args in [('plan', '--secure', '--', 'codex'), ('plan', '--unknown', 'codex'),
                     ('plan', 'other', 'codex')]:
            with self.subTest(args=args):
                result = self.run_launcher(*args)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn('Workflow-first', result.stderr)

    def test_invalid_option_combinations_do_not_prepare(self):
        self.initialize()
        before = self.snapshot()
        for options in [('--json',), ('--details',), ('--config', '--json', '--details')]:
            result = self.run_launcher('claude', 'low', *options)
            self.assertEqual(result.returncode, 2, result.stderr)
            if '--json' in options:
                envelope = json.loads(result.stdout)
                self.assertFalse(envelope['ok'])
                self.assertEqual(envelope['error']['kind'], 'usage')
            self.assertEqual(self.snapshot(), before)
            self.assertFalse((self.root / 'state').exists())

    def test_version_one_policy_requires_manual_conversion_before_launch(self):
        self.initialize()
        self.put_policy({'schema_version': 1, 'workflows': {}})
        before = self.snapshot()
        result = self.run_launcher('claude', 'medium')
        self.assertEqual(result.returncode, 1)
        self.assertIn('MIGRATION.md', result.stderr)
        for args in (('check',), ('policy',), ('claude', 'medium', '--config')):
            with self.subTest(args=args):
                plain = self.run_launcher(*args)
                structured = self.run_launcher(*args, '--json')
                self.assertEqual((plain.returncode, structured.returncode), (1, 1))
                self.assertIn('MIGRATION.md', plain.stderr)
                error = json.loads(structured.stdout)['error']
                self.assertEqual(error['kind'], 'policy')
                self.assertIn('MIGRATION.md', error['message'])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.log.exists())
        self.assertFalse((self.root / 'state').exists())

    def test_broken_selected_local_install_never_falls_back_at_launch(self):
        self.initialize()
        local = self.project / '.codex' / 'gsd-core'
        local.mkdir(parents=True)
        before = self.snapshot()
        result = self.run_launcher('codex', 'low')
        self.assertEqual(result.returncode, 1)
        self.assertIn(str(local), result.stderr)
        self.assertIn('launch blocked', result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.log.exists())
        self.assertFalse((self.root / 'state').exists())

    def test_incomplete_policy_does_not_fall_back_or_write(self):
        self.initialize()
        p = self.policy()
        del p['runtimes']['codex']['blueprints']['low']['phases']['execution']
        self.put_policy(p)
        before = self.snapshot()
        result = self.run_launcher('codex', 'medium')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('runtimes.codex', result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.log.exists())

    def test_capture_default_stability_and_read_only_status(self):
        self.initialize()
        self.assertEqual(self.run_launcher('codex', 'medium').returncode, 0)
        default = self.project / '.gsd-cli/config.default.json'
        before = default.read_bytes()
        self.assertEqual(self.run_launcher('claude', 'medium').returncode, 0)
        self.assertEqual(default.read_bytes(), before)
        w = self.config()
        w['workflow']['research'] = False
        self.config_path.write_text(json.dumps(w))
        before = self.snapshot()
        self.assertEqual(self.run_launcher('status').returncode, 0)
        self.assertEqual(self.snapshot(), before)
        result = self.run_launcher('codex', 'medium')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('workflow.research', result.stderr)
        self.assertFalse(json.loads(default.read_text())['workflow']['research'])

    def test_fresh_checkout_works_without_working_or_baseline(self):
        self.initialize()
        self.config_path.unlink()
        (self.project / '.gsd-cli/local/sync.json').unlink()
        self.assertEqual(self.run_launcher('status').returncode, 0)
        result = self.run_launcher('codex', 'medium')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.config_path.exists())

    def test_missing_executable_no_changes_or_launch_log(self):
        self.initialize()
        (self.bin / 'codex').unlink()
        env = {**self.env, 'PATH': str(self.bin)}
        before = self.snapshot()
        result = self.run_launcher('codex', 'medium', env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Cannot find CLI', result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / 'state/gsd-cli/launches.jsonl').exists())

    def test_billing_guards_follow_custom_reviewer_adapters(self):
        self.initialize()
        p = self.policy()
        review = p['runtimes']['codex']['review']
        review['reviewer_instances']['custom'] = {'cli': 'claude', 'model': 'custom'}
        review['default_reviewers'] = ['custom']
        self.put_policy(p)
        before = self.snapshot()
        for key in ('ANTHROPIC_API_KEY', 'OPENAI_API_KEY', 'CODEX_API_KEY'):
            result = self.run_launcher('codex', 'medium', env={**self.env, key: 'test-only'})
            self.assertNotEqual(result.returncode, 0, key)
            self.assertIn('Refusing', result.stderr)
            self.assertEqual(self.snapshot(), before)

    def test_unselected_adapter_does_not_trigger_billing_guard(self):
        self.initialize()
        p = self.policy()
        p['runtimes']['claude']['review']['default_reviewers'] = []
        self.put_policy(p)
        result = self.run_launcher('claude', 'medium', env={**self.env, 'OPENAI_API_KEY': 'test-only'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.config()['review']['default_reviewers'], [])

    def test_launch_log_failure_warns_and_launches(self):
        self.initialize()
        state = self.root / 'state'
        state.write_text('blocked')
        result = self.run_launcher('codex', 'medium')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('could not write launch log', result.stderr)
        self.assertTrue(self.log.exists())

    def test_legacy_project_requires_explicit_init(self):
        before = self.snapshot()
        result = self.run_launcher('codex', 'medium')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('gsd-cli init', result.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_check_reports_both_runtimes_read_only_and_fails_if_one_is_old(self):
        self.initialize()
        (self.home / '.codex/gsd-core/VERSION').write_text('1.18.0\n')
        before = self.snapshot()
        result = self.run_launcher('check')
        self.assertEqual(result.returncode, 1, result.stderr)
        for value in ('claude', 'codex', '1.25.0', '1.18.0', 'PASS', 'FAIL', str(self.home / '.codex/gsd-core')):
            self.assertIn(value, result.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.log.exists())
        self.assertFalse((self.root / 'state').exists())
        self.assertEqual(self.run_launcher('check', 'claude').returncode, 0)
        self.assertEqual(self.run_launcher('check', 'codex').returncode, 1)

    def test_unsupported_gsd_blocks_before_capture_recovery_logs_or_exec(self):
        self.initialize()
        (self.project / '.gsd-cli/local/gsd-cli.lock').unlink()
        w = self.config()
        w['pending_capture'] = True
        self.config_path.write_text(json.dumps(w))
        # A pending journal must not be replayed or even parsed by this failure.
        (self.project / '.gsd-cli/local/journal.json').write_text('pending recovery')
        (self.home / '.codex/gsd-core/VERSION').write_text('1.18.0')
        before = self.snapshot()
        for extra in ((), ('--secure',)):
            result = self.run_launcher('codex', 'medium', *extra)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('1.18.0', result.stderr)
            self.assertIn('1.25.0', result.stderr)
            self.assertIn('gsd-cli check codex', result.stderr)
            self.assertEqual(self.snapshot(), before)
            self.assertFalse((self.project / '.gsd-cli/local/gsd-cli.lock').exists())
            self.assertFalse(self.log.exists())
            self.assertFalse((self.root / 'state').exists())
        result = self.run_launcher('check')
        self.assertEqual(result.returncode, 1)
        self.assertIn('1.18.0', result.stdout)
        self.assertEqual(self.snapshot(), before)

    def test_check_does_not_require_cli_executables_or_node(self):
        self.initialize()
        env = {**self.env, 'PATH': ''}
        before = self.snapshot()
        plain = self.run_launcher('check', env=env)
        structured = self.run_launcher('check', '--json', env=env)
        self.assertEqual((plain.returncode, structured.returncode), (0, 0))
        self.assertIn('PASS', plain.stdout)
        self.assertEqual([(row['runtime'], row['ok']) for row in json.loads(structured.stdout)['data']['results']],
                         [('claude', True), ('codex', True)])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.log.exists())
        self.assertFalse((self.root / 'state').exists())

    def test_missing_malformed_and_incomplete_gsd_block_launch(self):
        self.initialize()
        version = self.home / '.codex/gsd-core/VERSION'
        before = self.snapshot()
        for content in (None, 'invalid', '1.25.0-rc.1'):
            if content is None:
                version.unlink()
            else:
                version.write_text(content)
            result = self.run_launcher('codex', 'medium')
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(self.snapshot(), before)
            self.assertFalse(self.log.exists())
        version.write_text('1.25.0')
        (self.home / '.codex/gsd-core/bin/gsd-tools.cjs').unlink()
        self.assertEqual(self.run_launcher('codex', 'medium').returncode, 1)
        self.assertEqual(self.snapshot(), before)

    def test_project_floor_is_authoritative_and_old_other_runtime_does_not_block(self):
        self.initialize()
        p = self.policy()
        p['gsd'] = {'min_version': '1.18.0'}
        self.put_policy(p)
        (self.home / '.codex/gsd-core/VERSION').write_text('1.18.0')
        (self.home / '.claude/gsd-core/VERSION').write_text('1.0.0')
        result = self.run_launcher('codex', 'medium')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.policy()['gsd']['min_version'], '1.18.0')

    def test_check_from_descendant_honors_relative_override(self):
        self.initialize()
        from test_versions import install_gsd
        selected = install_gsd(self.project / 'config-root', '1.18.0')
        nested = self.project / 'src'
        nested.mkdir()
        env = {**self.env, 'CODEX_HOME': 'config-root'}
        result = self.run_launcher('check', 'codex', cwd=nested, env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn(str(selected), result.stdout)
        self.assertIn('1.18.0', result.stdout)

    def test_docs_writes_then_check_passes(self):
        self.initialize_docs()
        first = self.run_launcher('docs')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn('created .gsd-cli/docs/README.md', first.stdout)
        result = self.run_launcher('docs', '--check')
        self.assertEqual((result.returncode, result.stdout.strip()), (0, 'Pages are current.'))
        self.assertEqual(self.run_launcher('docs').stdout.strip(), 'Pages are current.')

    def test_docs_check_reports_drift_and_version_mismatch(self):
        from docs_fixtures import install_docs_gsd
        self.initialize_docs()
        result = self.run_launcher('docs', '--check')
        self.assertEqual(result.returncode, 1)
        self.assertIn('would create .gsd-cli/docs/README.md', result.stdout)
        self.assertIn('Pages are out of date; run gsd-cli docs and commit .gsd-cli/.', result.stdout)
        self.assertEqual(self.run_launcher('docs').returncode, 0)
        install_docs_gsd(self.home / '.claude', '1.26.0')
        result = self.run_launcher('docs', '--check')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Pages were built from GSD 1.25.0 (claude), installed is 1.26.0; '
                      'run gsd-cli docs and commit .gsd-cli/.', result.stdout)

    def test_docs_check_names_a_non_first_disagreeing_marker(self):
        self.initialize_docs()
        self.assertEqual(self.run_launcher('docs').returncode, 0)
        page = self.project / '.gsd-cli/docs/codex-low.md'
        page.write_text(page.read_text().replace('claude=1.25.0', 'claude=1.24.0', 1))
        result = self.run_launcher('docs', '--check')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Pages were built from GSD 1.24.0 (claude), installed is 1.25.0; '
                      'run gsd-cli docs and commit .gsd-cli/.', result.stdout)

    def test_docs_mismatch_message_without_clause_falls_back(self):
        from gsd_cli.cli import docs_failure_message
        from gsd_cli.docs import DocsResult
        result = DocsResult((), {'claude': '1.25.0'}, 'gsd_version_mismatch', {})
        self.assertEqual(docs_failure_message(result), 'Pages were generated with a different GSD version; '
                                                       'run gsd-cli docs and commit .gsd-cli/.')

    def test_old_project_policy_requires_explicit_version_field(self):
        self.initialize()
        p = self.policy()
        p.pop('gsd', None)
        self.put_policy(p)
        before = self.snapshot()
        for args in [('codex', 'medium'), ('check',), ('init',)]:
            result = self.run_launcher(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('gsd.min_version', result.stderr)
            self.assertEqual(self.snapshot(), before)

    def test_maintenance_commands_remain_available_with_old_gsd(self):
        self.initialize()
        (self.home / '.codex/gsd-core/VERSION').write_text('1.0.0')
        (self.home / '.claude/gsd-core/VERSION').write_text('1.0.0')
        for args in [('init',), ('status',), ('sessions',), ('--help',), ('check', '--help')]:
            result = self.run_launcher(*args)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_forwarded_codex_directory_switches_block_before_writes(self):
        self.initialize()
        from test_versions import install_gsd
        destination = self.root / 'other-project'
        install_gsd(destination / '.codex', '1.18.0')
        before = self.snapshot()
        for forwarded in (['-C', str(destination)], ['--cd', str(destination)],
                          ['-C' + str(destination)], ['-C=' + str(destination)],
                          ['--cd=' + str(destination)]):
            with self.subTest(forwarded=forwarded):
                result = self.run_launcher('codex', 'medium', '--', *forwarded)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn('destination project', result.stderr)
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(self.log.exists())
                self.assertFalse((self.root / 'state').exists())

    def test_literal_child_prompt_directory_flags_still_forward_unchanged(self):
        self.initialize()
        forwarded = ['--', '-C', 'literal prompt', '--cd=also-literal']
        result = self.run_launcher('codex', 'medium', '--', *forwarded)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.invocation()['args'][-len(forwarded):], forwarded)
