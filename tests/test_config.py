"""Synchronization and migration exercise real temporary files and Git indexes."""
import base64
import copy
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from gsd_cli import config, docs
from gsd_cli.policy import PolicyError, load_default
from resolver_fixtures import AGENT_PHASES


class MergeTests(unittest.TestCase):
    def test_merge_preserves_independent_changes_and_deletions(self):
        self.assertEqual(config.merge({'a': 1, 'b': 2}, {'a': None, 'b': 2}, {'a': 1}), {'a': None})
        self.assertEqual(config.merge({}, {'x': {'a': 1}}, {'x': {'b': 2}}), {'x': {'a': 1, 'b': 2}})
        self.assertEqual(config.merge({'a': [1]}, {'a': [2]}, {'a': [2]}), {'a': [2]})

    def test_json_equality_distinguishes_booleans_and_numbers(self):
        for base, remote in [(1, True), (0, False), ({'x': 1}, {'x': True}), ([0], [False])]:
            with self.subTest(base=base):
                merged = config.merge({'v': base}, {'v': base}, {'v': remote})
                self.assertEqual(json.dumps(merged), json.dumps({'v': remote}))
                self.assertEqual(config.changed_paths({'v': base}, {'v': remote}), ['v.x'] if isinstance(base, dict) else ['v'])
        with self.assertRaises(config.ConfigError):
            config.merge(0, False, 2)
        with self.assertRaises(config.ConfigError):
            config.merge({'v': [0]}, {'v': [False]}, {'v': [2]})

    def test_conflicting_values_arrays_and_parent_deletion(self):
        for base, local, default in [({'a': 1}, {'a': 2}, {'a': 3}),
                                     ({'a': [1]}, {'a': [2]}, {'a': [3]}),
                                     ({'a': {'b': 1}}, {}, {'a': {'b': 2}}),
                                     ({'a': None}, {}, {'a': 3})]:
            with self.subTest(base=base), self.assertRaisesRegex(config.ConfigError, 'a'):
                config.merge(base, local, default)


class DiscoverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_bare_planning_found_only_when_allowed(self):
        (self.root / '.planning/codebase').mkdir(parents=True)
        with self.assertRaisesRegex(config.ConfigError, 'expected .planning/config.json, .gsd-cli/policy.json or .gsd-cli/config.default.json'):
            config.discover(self.root)
        self.assertEqual(config.discover(self.root, allow_bare=True), self.root.resolve())

    def test_bare_planning_found_from_subdirectory(self):
        (self.root / '.planning').mkdir()
        (self.root / 'src/pkg').mkdir(parents=True)
        self.assertEqual(config.discover(self.root / 'src/pkg', allow_bare=True), self.root.resolve())

    def test_nearest_bare_planning_wins_over_configured_parent(self):
        (self.root / '.planning').mkdir()
        (self.root / '.planning/config.json').write_text('{}\n')
        (self.root / 'child/.planning').mkdir(parents=True)
        self.assertEqual(config.discover(self.root / 'child', allow_bare=True), (self.root / 'child').resolve())

    def test_bare_planning_above_git_root_is_ignored(self):
        (self.root / '.planning').mkdir()
        repo = self.root / 'repo'
        (repo / 'src').mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        with self.assertRaisesRegex(config.ConfigError, 'gsd-map-codebase or gsd-new-project'):
            config.discover(repo / 'src', allow_bare=True)

    def test_bare_planning_in_home_is_ignored(self):
        (self.root / '.planning').mkdir()
        (self.root / 'app').mkdir()
        with mock.patch.dict('os.environ', {'HOME': str(self.root)}), \
                self.assertRaisesRegex(config.ConfigError, 'gsd-map-codebase or gsd-new-project'):
            config.discover(self.root / 'app', allow_bare=True)

    def test_planning_file_is_not_a_project(self):
        (self.root / '.planning').write_text('')
        with self.assertRaisesRegex(config.ConfigError, 'gsd-map-codebase or gsd-new-project'):
            config.discover(self.root, allow_bare=True)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.environment = mock.patch.dict('os.environ', {
            'HOME': str(self.root), 'CODEX_HOME': str(self.root / '.codex'),
            'CLAUDE_CONFIG_DIR': str(self.root / '.claude'),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.catalog = {'agents': {name: {'phaseType': phase} for name, phase in AGENT_PHASES.items()}}
        installed = tempfile.TemporaryDirectory()
        self.addCleanup(installed.cleanup)
        self.installations = {r: Path(installed.name) / r / 'gsd-core' for r in ('claude', 'codex')}
        for installation in self.installations.values():
            (installation / 'bin/shared').mkdir(parents=True)
            self.put(installation / 'bin/shared/model-catalog.json', self.catalog)
        self.sources = self.installations['claude'].parent / 'agents'
        self.sources.mkdir()
        for name in (*self.catalog['agents'], 'gsd-only-claude'):
            (self.sources / (name + '.md')).write_bytes(
                f'---\r\nname: {name}\r\n---\r\n'.encode() + b'binary body \xff\r\n')
        (self.root / '.planning').mkdir()
        self.working = self.root / '.planning/config.json'
        self.default = self.root / '.gsd-cli/config.default.json'
        self.state = self.root / '.gsd-cli/local/sync.json'
        self.policy_file = self.root / '.gsd-cli/policy.json'
        self.put(self.working, {'custom': {'keep': True}, 'workflow': {'_auto_chain_active': True}})

    def put(self, path, data):
        path.write_text(json.dumps(data) + '\n')

    def get(self, path):
        return json.loads(path.read_text())

    def init(self):
        config.initialize(self.root)
        self.policy = self.get(self.policy_file)

    def sync(self, runtime='codex', blueprint='medium', catalog=None):
        self.put(self.policy_file, self.policy)
        installation = self.installations[runtime]
        self.put(installation / 'bin/shared/model-catalog.json', catalog or self.catalog)
        return config.synchronize(self.root, self.policy, runtime, blueprint, installation)

    def preview(self, runtime='codex', blueprint='medium'):
        self.assertTrue(hasattr(config, 'preview'), 'read-only preview is not implemented')
        installation = self.installations[runtime]
        self.put(installation / 'bin/shared/model-catalog.json', self.catalog)
        return config.preview(self.root, self.policy, runtime, blueprint, installation)

    def file_snapshot(self):
        return {str(p): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.root.rglob('*') if p.is_file()}

    def test_preview_matches_sync_and_captures_without_writes(self):
        self.init()
        self.sync()
        w = self.get(self.working)
        w['from_gsd'] = 2
        self.put(self.working, w)
        d = self.get(self.default)
        d['from_git'] = True
        self.put(self.default, d)
        before = self.file_snapshot()
        preview = self.preview()
        self.assertEqual(self.file_snapshot(), before)
        self.assertIn('from_gsd', preview[1])
        self.assertEqual(preview, self.sync())

    def test_preview_fresh_checkout_without_creating_lock_or_working(self):
        self.init()
        for name in (config.WORKING, config.STATE, config.LOCK):
            (self.root / name).unlink(missing_ok=True)
        before = self.file_snapshot()
        preview = self.preview()
        self.assertEqual(self.file_snapshot(), before)
        self.assertEqual(preview, self.sync())

    def test_preview_refuses_journal_and_held_lock_without_writes(self):
        self.init()
        journal = self.root / config.JOURNAL
        journal.write_text('{}')
        before = self.file_snapshot()
        with self.assertRaisesRegex(config.ConfigError, 'recovery'):
            self.preview()
        self.assertEqual(self.file_snapshot(), before)
        journal.unlink()
        with (self.root / config.LOCK).open('r') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(config.ConfigError, 'process'):
                self.preview()
        self.preview()  # An idle lock file is harmless.

    def test_preview_rejects_conflict_and_changed_policy(self):
        self.init()
        p = copy.deepcopy(self.policy)
        p['gsd']['min_version'] = '2.0.0'
        self.put(self.policy_file, p)
        with self.assertRaisesRegex(config.ConfigError, 'changed'):
            self.preview()
        self.put(self.policy_file, self.policy)
        self.sync()
        w, d = self.get(self.working), self.get(self.default)
        w['custom'], d['custom'] = 'local', 'remote'
        self.put(self.working, w)
        self.put(self.default, d)
        before = self.file_snapshot()
        with self.assertRaisesRegex(config.ConfigError, 'conflict'):
            self.preview()
        self.assertEqual(self.file_snapshot(), before)

    def test_preview_detects_inputs_changed_during_preparation(self):
        self.init()
        original = config.load_state
        def changing(root):
            state = original(root)
            self.put(self.default, {'changed': True})
            return state
        with mock.patch.object(config, 'load_state', side_effect=changing):
            with self.assertRaisesRegex(config.ConfigError, 'changed'):
                self.preview()

    def test_init_preserves_working_and_repeated_policy(self):
        before = self.working.read_bytes()
        self.init()
        self.assertEqual(self.working.read_bytes(), before)
        self.assertNotIn('_auto_chain_active', self.get(self.default)['workflow'])
        self.policy['runtimes']['codex']['blueprints']['medium']['session']['model'] = 'project-model'
        self.put(self.policy_file, self.policy)
        config.initialize(self.root)
        self.assertEqual(self.get(self.policy_file), self.policy)

    def test_switches_keep_default_stable_and_capture_changes(self):
        self.init()
        self.sync()
        before = self.default.read_bytes()
        self.sync('claude', 'high')
        self.assertEqual(self.default.read_bytes(), before)
        working = self.get(self.working)
        working['custom']['keep'] = False
        self.put(self.working, working)
        data, paths, _, _ = self.sync()
        self.assertFalse(self.get(self.default)['custom']['keep'])
        self.assertIn('custom.keep', paths)
        self.assertTrue(data['workflow']['_auto_chain_active'])

    def test_default_edits_and_local_edits_merge(self):
        self.init()
        self.sync()
        default = self.get(self.default)
        default['from_git'] = 1
        self.put(self.default, default)
        working = self.get(self.working)
        working['from_gsd'] = 2
        self.put(self.working, working)
        data, _, _, _ = self.sync()
        self.assertEqual((data['from_git'], data['from_gsd']), (1, 2))

    def test_conflict_does_not_change_files(self):
        self.init()
        self.sync()
        d = self.get(self.default)
        d['custom'] = 'remote'
        self.put(self.default, d)
        w = self.get(self.working)
        w['custom'] = 'local'
        self.put(self.working, w)
        before = [p.read_bytes() for p in (self.default, self.working, self.state)]
        with self.assertRaisesRegex(config.ConfigError, 'custom'):
            self.sync()
        self.assertEqual(before, [p.read_bytes() for p in (self.default, self.working, self.state)])

    def test_removed_owned_entries_and_custom_siblings(self):
        self.init()
        self.sync()
        w = self.get(self.working)
        w['model_overrides']['custom-agent'] = 'custom-model'
        self.put(self.working, w)
        section = self.policy['runtimes']['codex']
        del section['blueprints']['medium']['agents']['gsd-doc-classifier']
        self.catalog['agents']['gsd-doc-classifier']['phaseType'] = 'unknown'
        del section['review']['reviewer_instances']['deepseek-review']
        section['review']['default_reviewers'] = []
        data, _, _, _ = self.sync()
        self.assertNotIn('gsd-doc-classifier', data['model_overrides'])
        self.assertNotIn('deepseek-review', data['review']['reviewer_instances'])
        self.assertEqual(data['model_overrides']['custom-agent'], 'custom-model')
        self.assertEqual(self.get(self.default)['model_overrides'], {'custom-agent': 'custom-model'})

    def test_fresh_checkout_and_missing_baseline_conflict(self):
        self.init()
        self.sync()
        self.state.unlink()
        self.working.unlink()
        self.sync()
        self.assertTrue(self.working.exists())
        self.state.unlink()
        self.put(self.working, {'unknown': True})
        with self.assertRaisesRegex(config.ConfigError, 'baseline'):
            self.sync()

    def test_missing_default_and_managed_default_are_errors(self):
        self.init()
        self.sync()
        d = self.get(self.default)
        self.default.unlink()
        with self.assertRaisesRegex(config.ConfigError, 'config.default.json'):
            self.sync()
        d['model_overrides'] = {'gsd-executor': 'opus'}
        self.put(self.default, d)
        with self.assertRaisesRegex(config.ConfigError, 'model_overrides.gsd-executor'):
            self.sync()

    def test_boolean_default_edit_survives_complete_sync(self):
        self.put(self.working, {'number': 1})
        self.init()
        self.sync()
        d = self.get(self.default)
        d['number'] = True
        self.put(self.default, d)
        data, _, _, _ = self.sync()
        self.assertIs(data['number'], True)
        self.assertIs(self.get(self.default)['number'], True)

    def test_missing_baseline_detects_boolean_number_disagreement(self):
        self.put(self.working, {'number': 1})
        self.init()
        self.sync()
        self.state.unlink()
        d = self.get(self.default)
        d['number'] = True
        self.put(self.default, d)
        with self.assertRaisesRegex(config.ConfigError, 'baseline'):
            self.sync()

    def interrupt_agent_removal(self):
        self.init()
        self.sync('claude')
        self.retired = '.claude/agents/gsd-doc-classifier.md'
        self.remaining = '.claude/agents/gsd-executor.md'
        section = self.policy['runtimes']['claude']['blueprints']['high']
        section['agents'].pop('gsd-doc-classifier', None)
        self.catalog['agents']['gsd-doc-classifier']['phaseType'] = 'unknown'
        original = config.atomic_write
        applied = []
        def interrupt(path, content, **kwargs):
            if path != self.root / config.JOURNAL:
                if applied:
                    raise OSError('interrupt after first target')
                applied.append(path)
            return original(path, content, **kwargs)
        with mock.patch.object(config, 'atomic_write', side_effect=interrupt), self.assertRaises(OSError):
            self.sync('claude', 'high')
        self.assertEqual(len(applied), 1)

    def test_recover_partial_agent_removal(self):
        self.interrupt_agent_removal()
        config.recover(self.root)
        self.assertFalse((self.root / self.retired).exists())
        after = (self.root / self.remaining).read_bytes()
        self.assertIn(b'body \xff\r\n', after)
        expected = self.get(self.working)['model_overrides']['gsd-executor']
        self.assertIn(f'model: {expected}\r\n'.encode(), after)
        owned = self.get(self.state)['claude_agents']
        self.assertNotIn(self.retired, owned)
        self.assertEqual(owned[self.remaining], hashlib.sha256(after).hexdigest())
        self.assertFalse((self.root / config.JOURNAL).exists())

    def test_external_edit_blocks_recovery_before_any_operation(self):
        self.interrupt_agent_removal()
        (self.root / self.retired).write_bytes(b'my edited prompt')
        before = self.file_snapshot()
        with self.assertRaisesRegex(config.ConfigError, 'edited externally'):
            config.recover(self.root)
        self.assertEqual(before, self.file_snapshot())

    def inject_after_first_write(self, operation, change):
        write = config.atomic_write
        injected = []
        def interleave(path, content, **kwargs):
            write(path, content, **kwargs)
            if path != self.root / config.JOURNAL and not injected:
                injected.append(path)
                change()
        with mock.patch.object(config, 'atomic_write', side_effect=interleave), self.assertRaises(config.ConfigError):
            operation()
        self.assertEqual(len(injected), 1)
        self.assertTrue((self.root / config.JOURNAL).exists())

    def test_concurrent_creation_is_preserved_during_launch(self):
        self.init()
        target = self.root / '.claude/agents/gsd-executor.md'
        target.parent.mkdir(parents=True)
        self.inject_after_first_write(lambda: self.sync('claude'), lambda: target.write_bytes(b'new local agent'))
        self.assertEqual(target.read_bytes(), b'new local agent')

    def test_create_never_replaces_a_file_appearing_at_install(self):
        self.init()
        target = self.root / '.claude/agents/gsd-executor.md'
        link = os.link
        def create_before_link(source, destination):
            if destination == target:
                target.write_bytes(b'concurrent create')
            return link(source, destination)
        with mock.patch.object(os, 'link', side_effect=create_before_link), \
                self.assertRaisesRegex(config.ConfigError, 'created externally'):
            self.sync('claude')
        self.assertEqual(target.read_bytes(), b'concurrent create')
        self.assertTrue((self.root / config.JOURNAL).exists())

    def test_concurrent_edit_is_preserved_during_agent_replacement(self):
        self.init()
        self.sync('claude')
        target = self.root / '.claude/agents/gsd-executor.md'
        self.inject_after_first_write(lambda: self.sync('claude', 'high'), lambda: target.write_bytes(b'local edit'))
        self.assertEqual(target.read_bytes(), b'local edit')

    def test_concurrent_edit_is_preserved_during_removal_replay(self):
        self.interrupt_agent_removal()
        target = self.root / self.retired
        self.inject_after_first_write(lambda: config.recover(self.root), lambda: target.write_bytes(b'keep me'))
        self.assertEqual(target.read_bytes(), b'keep me')

    def test_concurrent_git_add_protects_agent_during_removal_replay(self):
        self.git('init', '-q')
        self.interrupt_agent_removal()
        target = self.root / self.retired
        previous = target.read_bytes()
        self.inject_after_first_write(lambda: config.recover(self.root), lambda: self.git('add', '-f', self.retired))
        self.assertEqual(target.read_bytes(), previous)
        self.assertEqual(self.git('ls-files', self.retired).strip(), self.retired)

    def test_concurrent_staging_preserved_during_migration(self):
        self.git('init', '-q')
        self.git('add', config.WORKING)
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'fixture')
        def stage():
            self.put(self.working, {'edited': True})
            self.git('add', config.WORKING)
        self.inject_after_first_write(self.init, stage)
        self.assertEqual(json.loads(self.git('show', ':' + config.WORKING)), {'edited': True})

    def test_recover_visible_postimages_syncs_directories_before_removing_journal(self):
        self.init()
        journal = self.root / config.JOURNAL
        unlink = Path.unlink
        def interrupt(path, *args, **kwargs):
            if path == journal:
                raise OSError('interrupted with final target already visible')
            return unlink(path, *args, **kwargs)
        with mock.patch.object(Path, 'unlink', new=interrupt), self.assertRaises(OSError):
            self.sync('claude')
        synced = []
        with mock.patch.object(config, 'atomic_write', side_effect=AssertionError('unexpected rewrite')), \
                mock.patch.object(config, 'fsync_directory', side_effect=lambda p: synced.append((p, journal.exists()))):
            config.recover(self.root)
        for directory in (self.root, self.root / '.planning', self.root / '.claude', self.root / '.claude/agents'):
            self.assertIn((directory, True), synced)
        self.assertIn((self.root / '.gsd-cli/local', False), synced)

    def test_claude_preview_double_preparation_and_codex_preservation(self):
        self.git('init', '-q')
        self.init()
        original = (self.root / '.gitignore').read_bytes() + b'# comment \xff\r\n'
        (self.root / '.gitignore').write_bytes(original)
        before = self.file_snapshot()
        proposed = self.preview('claude')
        self.assertEqual(before, self.file_snapshot())
        self.assertFalse((self.root / '.claude').exists())
        self.assertEqual(proposed, self.sync('claude'))
        generated = self.root / '.claude/agents/gsd-executor.md'
        self.assertEqual(proposed[3]['gsd-executor']['action'], 'create')
        ignore = self.root / '.gitignore'
        self.assertTrue(ignore.read_bytes().startswith(original))
        self.assertEqual(self.git('check-ignore', str(generated)).strip(), str(generated))
        custom = self.root / '.claude/agents/custom.md'
        custom.write_bytes(b'custom prompt')
        self.assertIn('custom.md', self.git('ls-files', '--others', '--exclude-standard'))
        ignore.write_bytes(b'# my prefix\r\n' + ignore.read_bytes() + b'# my suffix\xff')
        inspected = self.preview('claude')
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (ignore, generated, self.state)}
        self.assertEqual(inspected[3]['gsd-executor']['action'], 'unchanged')
        self.assertEqual(inspected, self.sync('claude'))
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before})
        owned = self.get(self.state)['claude_agents']
        generated.write_bytes(b'edited, preserve across a Codex launch')
        self.assertEqual(self.sync('codex')[3], {})
        self.assertEqual(generated.read_bytes(), b'edited, preserve across a Codex launch')
        self.assertEqual(self.get(self.state)['claude_agents'], owned)
        self.assertEqual(before[ignore], (ignore.read_bytes(), ignore.stat().st_mtime_ns))

    def test_ignore_rules_from_fresh_checkout_do_not_grant_ownership(self):
        self.git('init', '-q')
        self.init()
        self.sync('claude')
        self.git('add', '.gitignore', config.DEFAULT, config.POLICY)
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'fixture')
        with tempfile.TemporaryDirectory() as directory:
            clone = Path(directory)
            self.git('clone', '-q', str(self.root), str(clone))
            self.assertFalse((clone / config.STATE).exists())
            self.assertFalse((clone / '.claude').exists())
            args = (clone, self.policy, 'claude', 'medium', self.installations['claude'])
            plan = config.preview(*args)[3]
            self.assertEqual(plan['gsd-executor']['action'], 'create')
            destination = clone / plan['gsd-executor']['destination']
            destination.parent.mkdir(parents=True)
            destination.write_bytes(b'hand-written file')
            with self.assertRaisesRegex(config.ConfigError, 'Unowned'):
                config.synchronize(*args)
            self.assertEqual(destination.read_bytes(), b'hand-written file')
            destination.unlink()
            config.synchronize(*args)
            self.assertIn(destination.relative_to(clone).as_posix(), config.load_state(clone)['claude_agents'])

    def test_edits_inside_ignore_block_conflict(self):
        self.init()
        self.sync('claude')
        ignore = self.root / '.gitignore'
        ignore.write_bytes(ignore.read_bytes().replace(b'/.claude/agents/gsd-executor.md\n', b''))
        before = self.file_snapshot()
        with self.assertRaisesRegex(config.ConfigError, 'Edited.*.gitignore'):
            self.preview('claude')
        self.assertEqual(self.file_snapshot(), before)

    def test_nested_ignore_conflict_blocks_creation_and_subsequent_refresh(self):
        self.git('init', '-q')
        self.init()
        directory = self.root / '.claude/agents'
        directory.mkdir(parents=True)
        nested = directory / '.gitignore'
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    nested.unlink()
                    self.sync('claude')
                nested.write_text('!gsd-executor.md\n')
                before = self.file_snapshot()
                with self.assertRaisesRegex(config.ConfigError, 'expose.*gsd-executor.md'):
                    self.preview('claude')
                self.assertEqual(self.file_snapshot(), before)

    def test_preparation_rejects_concurrent_agent_and_catalog_changes(self):
        self.init()
        self.sync('claude')
        directory = self.root / '.claude/agents'
        catalog = self.installations['claude'] / 'bin/shared/model-catalog.json'
        for target in (self.sources / 'gsd-executor.md', directory / 'gsd-executor.md',
                       directory / 'duplicate.md', directory / '.gitignore', catalog):
            for write in (False, True):
                with self.subTest(target=target, write=write):
                    original = target.read_bytes() if target.exists() else None
                    def changing(*args):
                        plan = original_plan(*args)
                        target.write_bytes((original or b'') + b'\n')
                        return plan
                    original_plan = config.plan_agents
                    fn = config.synchronize if write else config.preview
                    try:
                        with mock.patch.object(config, 'plan_agents', side_effect=changing), \
                                self.assertRaisesRegex(config.ConfigError, 'changed during preparation'):
                            fn(self.root, self.policy, 'claude', 'high', self.installations['claude'])
                        self.assertFalse((self.root / config.JOURNAL).exists())
                    finally:
                        if original is None:
                            target.unlink()
                        else:
                            target.write_bytes(original)

    def test_codex_recovers_pending_claude_transaction_and_preview_leaves_it_pending(self):
        self.interrupt_agent_removal()
        before = self.file_snapshot()
        with self.assertRaisesRegex(config.ConfigError, 'Pending configuration recovery'):
            self.preview('codex')
        self.assertEqual(self.file_snapshot(), before)
        self.sync('codex')
        self.assertFalse((self.root / config.JOURNAL).exists())
        self.assertFalse((self.root / self.retired).exists())
        self.assertNotIn(self.retired, self.get(self.state)['claude_agents'])
        self.assertEqual(self.get(self.state)['claude_agents'][self.remaining],
                         hashlib.sha256((self.root / self.remaining).read_bytes()).hexdigest())

    def test_invalid_journal_paths_and_unowned_deletions_block_before_replay(self):
        self.interrupt_agent_removal()
        path = self.root / config.JOURNAL
        original = self.get(path)
        for name in ('.claude/agents/../config.md', '.claude/agents/user.md', config.POLICY,
                     '.claude/agents/gsd-never-owned.md'):
            with self.subTest(name=name):
                journal = copy.deepcopy(original)
                journal['files'][name] = journal['files'].pop(self.retired)
                self.put(path, journal)
                before = self.file_snapshot()
                with self.assertRaisesRegex(config.ConfigError, 'recovery|ownership'):
                    config.recover(self.root)
                self.assertEqual(self.file_snapshot(), before)

    def test_recovery_revalidates_git_index_ignore_rules_and_project_identities(self):
        self.git('init', '-q')
        self.interrupt_agent_removal()
        nested = self.root / '.claude/agents/.gitignore'
        collision = nested.parent / 'duplicate.md'
        for issue in ('index', 'ignore', 'identity'):
            with self.subTest(issue=issue):
                if issue == 'index':
                    self.git('add', '-f', self.retired)
                elif issue == 'ignore':
                    nested.write_text('!gsd-executor.md\n')
                else:
                    collision.write_text('---\nname: gsd-executor\n---\nnew agent')
                before = self.file_snapshot()
                with self.assertRaisesRegex(config.ConfigError, 'Git-tracked|expose|Duplicate'):
                    config.recover(self.root)
                self.assertEqual(self.file_snapshot(), before)
                if issue == 'index':
                    self.git('rm', '--cached', self.retired)
                else:
                    (nested if issue == 'ignore' else collision).unlink()
        config.recover(self.root)

    def test_git_directory_exclusion_can_disable_nested_exception(self):
        self.git('init', '-q')
        (self.root / '.git/info/exclude').write_text('/.claude/\n')
        self.init()
        agents = self.root / '.claude/agents'
        agents.mkdir(parents=True)
        (agents / '.gitignore').write_text('!gsd-executor.md\n')
        self.sync('claude')
        generated = '.claude/agents/gsd-executor.md'
        self.assertEqual(self.git('check-ignore', generated).strip(), generated)

    def test_catalog_errors_are_distinct_from_collisions(self):
        self.init()
        catalog = self.installations['claude'] / 'bin/shared/model-catalog.json'
        catalog.unlink()
        with self.assertRaisesRegex(config.CatalogError, 'model-catalog.json'):
            config.preview(self.root, self.policy, 'claude', 'medium', self.installations['claude'])
        self.put(catalog, self.catalog)
        path = self.root / '.claude/agents/gsd-executor.md'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'handwritten')
        with self.assertRaisesRegex(config.ConfigError, 'Unowned') as raised:
            self.preview('claude')
        self.assertNotIsInstance(raised.exception, config.CatalogError)

    def test_v1_replay_preserves_text_preconditions_and_index_migration(self):
        self.git('init', '-q')
        self.git('add', config.WORKING)
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'fixture')
        # Version 1 journals were written only by 3.x, at its old locations.
        default = self.root / config.LEGACY.default
        default.write_bytes(b'{}\r\n')
        journal = self.root / config.LEGACY.journal
        self.put(journal, {'version': 1, 'untrack': True, 'files': {
            config.LEGACY.default: {'before': '{}\n', 'after': '{"new": true}\n'}}})
        config.recover_all(self.root)
        self.assertEqual(self.get(default), {'new': True})
        self.assertFalse(journal.exists())
        self.assertTrue(self.working.exists())
        self.assertEqual(self.git('ls-files', config.WORKING), '')

    def test_recovery_after_partial_write(self):
        self.init()
        self.sync()
        w = self.get(self.working)
        w['new'] = 42
        self.put(self.working, w)
        original = config.atomic_write
        def fail_working(path, content, **kwargs):
            if path == self.working:
                raise OSError('simulated interruption')
            return original(path, content, **kwargs)
        with mock.patch.object(config, 'atomic_write', side_effect=fail_working):
            with self.assertRaises(OSError):
                self.sync('codex', 'high')
        self.assertTrue((self.root / '.gsd-cli/local/journal.json').exists())
        self.sync('codex', 'high')
        self.assertEqual(self.get(self.default)['new'], 42)
        self.assertFalse((self.root / '.gsd-cli/local/journal.json').exists())
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

    def test_recovery_refuses_external_edits(self):
        self.init()
        self.sync()
        original = config.atomic_write
        def fail_working(path, content, **kwargs):
            if path == self.working:
                raise OSError('interruption')
            return original(path, content, **kwargs)
        with mock.patch.object(config, 'atomic_write', side_effect=fail_working), self.assertRaises(OSError):
            self.sync('codex', 'high')
        self.put(self.working, {'external': True})
        with self.assertRaisesRegex(config.ConfigError, 'recovery'):
            self.sync()
        self.assertEqual(self.get(self.working), {'external': True})

    def test_symlink_and_invalid_metadata_are_rejected(self):
        self.init()
        self.sync()
        other = self.root / 'outside.json'
        other.write_text('{}')
        self.working.unlink()
        self.working.symlink_to(other)
        with self.assertRaisesRegex(config.ConfigError, 'symlink'):
            self.sync()
        self.working.unlink()
        self.put(self.state, {'version': 1, 'baseline': {}, 'managed': [['custom']]})
        with self.assertRaisesRegex(config.ConfigError, 'managed'):
            self.sync()

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], text=True, capture_output=True, check=True).stdout

    def test_git_migration_untracks_only_working_and_exposes_default(self):
        self.git('init', '-q')
        self.git('add', '.planning/config.json')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'fixture')
        (self.root / '.gitignore').write_text('.planning/\n')
        self.init()
        self.assertEqual(self.git('ls-files', '.planning/config.json'), '')
        self.assertTrue(self.working.exists())
        for name in ('.gsd-cli/policy.json', '.gsd-cli/config.default.json'):
            self.assertEqual(subprocess.run(['git','check-ignore',name],cwd=self.root,capture_output=True).returncode,1)
        self.assertEqual(self.git('check-ignore', '.planning/config.json').strip(), '.planning/config.json')
        self.assertEqual(self.git('check-ignore', '.planning/STATE.md').strip(), '.planning/STATE.md')

    def test_staged_config_refuses_migration_without_writes(self):
        self.git('init', '-q')
        self.git('add', '.planning/config.json')
        before = self.working.read_bytes()
        with self.assertRaisesRegex(config.ConfigError, 'staged'):
            self.init()
        self.assertFalse(self.default.exists())
        self.assertFalse(self.policy_file.exists())
        self.assertEqual(self.working.read_bytes(), before)

    def test_starter_and_existing_unmanaged_reviewers(self):
        w = self.get(self.working)
        w['model_policy'] = {'runtime_tiers': {'codex': {'sonnet': {'model': 'custom-sol'}}}}
        w['review'] = {'reviewer_instances': {'mine': {'cli': 'codex', 'model': 'custom-review'}}}
        self.put(self.working, w)
        self.init()
        self.assertEqual(self.policy, load_default())
        self.assertEqual(self.policy['schema_version'], 2)
        self.assertEqual(self.get(self.default)['review'], w['review'])
        data, _, _, _ = self.sync()
        self.assertNotIn('model_policy', data)
        self.assertEqual(data['review']['reviewer_instances']['mine'], w['review']['reviewer_instances']['mine'])

    def test_manual_policy_conversion_uses_existing_version_one_metadata(self):
        self.init()
        self.put(self.policy_file, {'schema_version': 1})
        before = self.file_snapshot()
        with self.assertRaisesRegex(PolicyError, 'manually convert'):
            config.initialize(self.root)
        self.assertEqual(self.file_snapshot(), before)
        state = self.get(self.state)
        state['managed'] = [['models', 'execution'], ['model_overrides', 'gsd-retired']]
        self.put(self.state, state)
        working = self.get(self.working)
        working['models'] = {'execution': 'old', 'custom': 'keep'}
        working['model_overrides'] = {'gsd-retired': 'old'}
        self.put(self.working, working)
        self.put(self.policy_file, self.policy)
        self.init()
        data, _, _, _ = self.sync()
        self.assertEqual(data['models'], {'custom': 'keep'})
        self.assertNotIn('gsd-retired', data['model_overrides'])

    def test_switching_catalogs_retires_only_known_seed_values(self):
        original = {'model_overrides': {'gsd-only-codex': 'one', 'gsd-only-claude': 'two', 'gsd-custom': 'keep'}}
        self.put(self.working, original)
        self.init()
        self.assertEqual(self.get(self.default)['model_overrides'], original['model_overrides'])
        codex, claude = copy.deepcopy(self.catalog), copy.deepcopy(self.catalog)
        codex['agents']['gsd-only-codex'] = {'phaseType': 'planning'}
        claude['agents']['gsd-only-claude'] = {'phaseType': 'research'}
        _, captured, _, _ = self.sync('codex', catalog=codex)
        self.assertEqual(captured, [])
        data, captured, _, _ = self.sync('claude', catalog=claude)
        self.assertEqual(captured, [])
        self.assertNotIn('gsd-only-codex', data['model_overrides'])
        self.assertEqual(self.get(self.default)['model_overrides'], {'gsd-custom': 'keep'})
        self.assertEqual(data['model_overrides']['gsd-custom'], 'keep')

    def test_available_catalog_classifies_covered_roles_at_init(self):
        catalog = self.root / '.codex/gsd-core/bin/shared/model-catalog.json'
        catalog.parent.mkdir(parents=True)
        self.put(catalog, {'agents': {'gsd-found': {'phaseType': 'verification'},
                                      'gsd-unknown': {'phaseType': 'other'}}})
        self.put(self.working, {'model_overrides': {'gsd-found': 'old', 'gsd-unknown': 'keep'}})
        self.init()
        self.assertEqual(self.get(self.default)['model_overrides'], {'gsd-unknown': 'keep'})

    def test_fifo_catalog_is_optional_for_init_and_rejected_for_preparation(self):
        catalog = self.root / '.codex/gsd-core/bin/shared/model-catalog.json'
        catalog.parent.mkdir(parents=True)
        os.mkfifo(catalog)
        script = """
import sys
from pathlib import Path
from gsd_cli import config, docs
from gsd_cli.resolver import load_catalog
root = Path(sys.argv[1])
config.initialize(root)
try:
    load_catalog(root / '.codex/gsd-core')
except config.ConfigError as exc:
    print(exc)
"""
        result = subprocess.run([sys.executable, '-c', script, str(self.root)],
                                capture_output=True, text=True, timeout=3, check=True)
        self.assertTrue(self.policy_file.exists())
        self.assertIn(str(catalog), result.stdout)
        self.assertIn('regular file', result.stdout)

    def test_provisional_entry_conflicts_on_edit_or_missing_metadata(self):
        self.put(self.working, {'model_overrides': {'gsd-addition': 'seed'}})
        self.init()
        self.catalog['agents']['gsd-addition'] = {'phaseType': 'planning'}
        for edited in (self.default, self.working):
            with self.subTest(edited=edited):
                original = edited.read_bytes()
                data = self.get(edited)
                data['model_overrides']['gsd-addition'] = 'edited'
                self.put(edited, data)
                with self.assertRaisesRegex(config.ConfigError, 'model_overrides.gsd-addition'):
                    self.preview()
                edited.write_bytes(original)
        self.working.unlink()
        state = self.state.read_bytes()
        self.state.unlink()
        with self.assertRaisesRegex(config.ConfigError, 'model_overrides.gsd-addition'):
            self.preview()
        self.state.write_bytes(state)
        defaults = self.get(self.default)
        del defaults['model_overrides']['gsd-addition']
        self.put(self.default, defaults)
        self.sync()
        self.assertNotIn('provisional', self.get(self.state))

    def test_nested_ignore_exception_allows_init(self):
        self.git('init', '-q')
        (self.root / '.planning/.gitignore').write_text('*\n!config.default.json\n')
        self.init()
        self.assertEqual(subprocess.run(['git', 'check-ignore', '-q', '--no-index', '.gsd-cli/config.default.json'], cwd=self.root).returncode, 1)

    def test_ignore_exception_is_appended_after_overriding_rule(self):
        self.git('init', '-q')
        (self.root / '.gitignore').write_text('!/.gsd-cli/config.default.json\n/.planning/*\n')
        self.init()
        self.assertEqual(subprocess.run(['git', 'check-ignore', '-q', '--no-index', '.gsd-cli/config.default.json'], cwd=self.root).returncode, 1)
        before = (self.root / '.gitignore').read_bytes()
        config.initialize(self.root)
        self.assertEqual((self.root / '.gitignore').read_bytes(), before)

    def test_ignored_policy_exception_is_appended_after_overriding_rule(self):
        self.git('init', '-q')
        (self.root / '.gitignore').write_text('!/.gsd-cli/policy.json\n*.json\n')
        self.init()
        self.assertEqual(subprocess.run(['git', 'check-ignore', '-q', '--no-index', '.gsd-cli/policy.json'], cwd=self.root).returncode, 1)

    def test_subproject_nested_ignore_conflict_before_writes(self):
        self.git('init', '-q')
        subproject = self.root / 'app'
        (subproject / '.planning').mkdir(parents=True)
        (subproject / '.gsd-cli').mkdir()
        self.put(subproject / '.planning/config.json', {})
        (subproject / '.gsd-cli/.gitignore').write_text('policy.json\n')
        with self.assertRaisesRegex(config.ConfigError, 'Nested'):
            config.initialize(subproject)
        self.assertFalse((subproject / '.gsd-cli/policy.json').exists())
        self.assertFalse((subproject / '.gitignore').exists())
        self.assertFalse((subproject / '.gsd-cli/config.default.json').exists())

    def test_ignored_project_ancestor_refuses_init_before_writes(self):
        self.git('init', '-q')
        (self.root / '.gitignore').write_text('/app/\n')
        subproject = self.root / 'app' / 'nested'
        (subproject / '.planning').mkdir(parents=True)
        self.put(subproject / '.planning/config.json', {})
        with self.assertRaisesRegex(config.ConfigError, 'ancestor'):
            config.initialize(subproject)
        self.assertFalse((subproject / '.gsd-cli/policy.json').exists())
        self.assertFalse((subproject / '.gitignore').exists())
        self.assertFalse((subproject / '.gsd-cli/config.default.json').exists())

    def test_hidden_nested_ignore_is_checked_after_planned_reopen(self):
        self.git('init', '-q')
        (self.root / '.gitignore').write_text('.gsd-cli/\n')
        (self.root / '.gsd-cli').mkdir()
        (self.root / '.gsd-cli/.gitignore').write_text('policy.json\n')
        with self.assertRaisesRegex(config.ConfigError, 'Nested'):
            self.init()
        self.assertFalse(self.policy_file.exists())
        self.assertFalse(self.default.exists())

    def test_nested_rule_cannot_expose_private_sync_files(self):
        self.git('init', '-q')
        (self.root / '.planning/.gitignore').write_text('!config.json\n')
        with self.assertRaisesRegex(config.ConfigError, 'Nested'):
            self.init()
        self.assertFalse(self.policy_file.exists())

    def test_generated_ignore_rules_are_trackable_under_wildcard(self):
        self.git('init', '-q')
        (self.root / '.gitignore').write_text('*\n')
        self.init()
        for name in ('.gsd-cli/policy.json', '.gsd-cli/docs/README.md'):
            self.assertFalse(config.ignored(self.root, name), name)
        self.assertTrue(config.ignored(self.root, '.gsd-cli/local/sync.json'))
        self.assertEqual(subprocess.run(['git', 'check-ignore', '-q', '--no-index', '.gitignore'], cwd=self.root).returncode, 1)


class ReadJsonTests(unittest.TestCase):
    def test_non_finite_constants_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            for constant in ('NaN', 'Infinity', '-Infinity'):
                with self.subTest(constant):
                    path.write_text('{"a": {"b": %s}}' % constant)
                    with self.assertRaisesRegex(config.ConfigError, f'{constant} is not valid JSON'):
                        config.read_json(path)
            path.write_text('{"a": 1.5e308, "b": -0.0}')
            self.assertEqual(config.read_json(path), {'a': 1.5e308, 'b': -0.0})


class LayoutTests(ConfigTests):
    """New projects keep every gsd-cli file under .gsd-cli/."""

    def setUp(self):
        super().setUp()
        self.git('init', '-q')

    def fresh_project(self):
        """Replace the fixture project with an empty one, for subtests."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / '.planning').mkdir()
        self.git('init', '-q')
        return self.root

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], text=True, capture_output=True, check=True).stdout

    def test_fresh_init_writes_only_new_layout(self):
        self.init()
        for name in ('.gsd-cli/policy.json', '.gsd-cli/config.default.json', '.gsd-cli/local/sync.json'):
            self.assertTrue((self.root / name).is_file(), name)
        for name in ('gsd-cli.config.json', '.planning/config.default.json',
                     '.planning/.gsd-cli-sync.json', '.planning/.gsd-cli.lock'):
            self.assertFalse((self.root / name).exists(), name)

    def test_fresh_init_ignore_rules(self):
        self.init()
        ignored = lambda name: config.ignored(self.root, name)
        for name in ('.gsd-cli/policy.json', '.gsd-cli/config.default.json', '.gsd-cli/docs/README.md', '.gitignore'):
            self.assertFalse(ignored(name), name)
        for name in ('.planning/config.json', '.gsd-cli/local/sync.json', '.gsd-cli/local/journal.json',
                     '.gsd-cli/local/gsd-cli.lock', '.gsd-cli-tmp-x', '.planning/.gsd-cli-tmp-x',
                     '.gsd-cli/.gsd-cli-tmp-x', '.gsd-cli/docs/.gsd-cli-tmp-x'):
            self.assertTrue(ignored(name), name)
        self.assertNotIn('!/.planning/', (self.root / '.gitignore').read_text().splitlines())

    def test_wholesale_ignored_home_is_reopened_except_local(self):
        (self.root / '.gitignore').write_text('.gsd-cli/\n')
        self.init()
        self.assertFalse(config.ignored(self.root, '.gsd-cli/policy.json'))
        self.assertTrue(config.ignored(self.root, '.gsd-cli/local/sync.json'))

    def test_nested_ignore_conflict_refuses_before_writes(self):
        for nested, content in (('.planning/.gitignore', '!config.json\n'),
                                ('.gsd-cli/.gitignore', 'policy.json\n')):
            with self.subTest(nested=nested):
                self.fresh_project()
                (self.root / nested).parent.mkdir(exist_ok=True)
                (self.root / nested).write_text(content)
                with self.assertRaisesRegex(config.ConfigError, 'Nested ignore rules conflict'):
                    config.initialize(self.root)
                self.assertFalse((self.root / '.gsd-cli/policy.json').exists())

    def test_symlinked_home_directories_are_refused_before_writes(self):
        for name in ('.gsd-cli', '.gsd-cli/local', '.gsd-cli/docs'):
            with self.subTest(name=name):
                self.fresh_project()
                target = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, target, True)
                if name != '.gsd-cli':
                    (self.root / '.gsd-cli').mkdir()
                (self.root / name).symlink_to(target)
                if name == '.gsd-cli/docs':
                    continue  # tests/test_docs.py exercises docs.generate
                with self.assertRaisesRegex(config.ConfigError, 'Refusing symlink'):
                    config.initialize(self.root)
                self.assertFalse((self.root / '.gsd-cli/policy.json').exists())
                self.assertEqual(list(target.iterdir()), [])

    def test_reopened_home_is_reopened_again_after_overriding_rule(self):
        (self.root / '.gitignore').write_text('!/.gsd-cli/\n.gsd-cli/\n')
        self.init()
        self.assertFalse(config.ignored(self.root, '.gsd-cli/policy.json'))
        self.assertTrue(config.ignored(self.root, '.gsd-cli/local/sync.json'))

    def test_sync_recreates_missing_planning_directory(self):
        self.init()
        self.working.unlink()
        self.working.parent.rmdir()
        self.sync()
        self.assertTrue(self.working.is_file())

    def test_interrupted_write_after_planning_creation_resumes(self):
        self.init()
        self.working.unlink()
        self.working.parent.rmdir()
        write = config.atomic_write
        def fail_working(path, content, **kwargs):
            if path == self.working:
                raise OSError('interrupted after .planning creation')
            return write(path, content, **kwargs)
        with mock.patch.object(config, 'atomic_write', side_effect=fail_working), self.assertRaises(OSError):
            self.sync()
        self.assertTrue(self.working.parent.is_dir())
        self.assertTrue((self.root / config.JOURNAL).exists())
        config.recover(self.root)
        self.assertTrue(self.working.is_file())
        self.assertFalse((self.root / config.JOURNAL).exists())

    def test_preview_lock_creates_nothing(self):
        with config.preview_lock(self.root):
            pass
        self.assertFalse((self.root / '.gsd-cli').exists())


class LegacyDetectionTests(ConfigTests):
    OLD = ('gsd-cli.config.json', '.planning/config.default.json', '.planning/.gsd-cli-sync.json',
           '.planning/.gsd-cli-journal.json', '.gsd-cli/README.md')

    def write_old(self, name):
        from gsd_cli import docs_render
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if name.endswith('.md'):
            path.write_text(docs_render.marker({'claude': '1.25.0'}) + '\n# page\n')
        else:
            path.write_text('{}\n')

    def make_legacy(self):
        for name in self.OLD:
            self.write_old(name)

    def test_each_old_file_alone_marks_project_legacy(self):
        for name in self.OLD:
            with self.subTest(name=name):
                self.write_old(name)
                self.assertTrue(config.is_legacy(self.root))
                (self.root / name).unlink()
                self.assertFalse(config.is_legacy(self.root))

    def test_old_lock_alone_is_not_legacy(self):
        (self.root / '.planning/.gsd-cli.lock').touch()
        self.assertFalse(config.is_legacy(self.root))

    def test_unmarked_top_level_markdown_is_not_legacy(self):
        (self.root / '.gsd-cli').mkdir()
        (self.root / '.gsd-cli/NOTES.md').write_text('mine\n')
        self.assertFalse(config.is_legacy(self.root))

    def test_files_map_old_to_new(self):
        self.make_legacy()
        self.assertEqual(config.legacy_files(self.root), {
            'gsd-cli.config.json': '.gsd-cli/policy.json',
            '.planning/config.default.json': '.gsd-cli/config.default.json',
            '.planning/.gsd-cli-sync.json': '.gsd-cli/local/sync.json',
            '.gsd-cli/README.md': '.gsd-cli/docs/README.md'})

    def test_require_current_layout_raises(self):
        self.write_old('gsd-cli.config.json')
        with self.assertRaisesRegex(config.ConfigError, "run 'gsd-cli init'"):
            config.require_current_layout(self.root)

    def test_discover_finds_legacy_project_from_subdirectory(self):
        self.working.unlink()
        self.write_old('gsd-cli.config.json')
        sub = self.root / 'src/pkg'
        sub.mkdir(parents=True)
        self.assertEqual(config.discover(sub), self.root.resolve())


class LegacyRecoveryTests(ConfigTests):
    """A journal left by gsd-cli 3.x is replayed at its old paths before init."""

    MOVES = {config.POLICY: config.LEGACY.policy, config.DEFAULT: config.LEGACY.default,
             config.STATE: config.LEGACY.state}

    def interrupt_sync(self):
        self.init()
        self.sync()
        w = self.get(self.working)
        w['new'] = 42
        self.put(self.working, w)
        original = config.atomic_write
        applied = []
        def interrupt(path, content, **kwargs):
            if path != self.root / config.JOURNAL:
                if applied:
                    raise OSError('interrupt after first target')
                applied.append(path)
            return original(path, content, **kwargs)
        with mock.patch.object(config, 'atomic_write', side_effect=interrupt), self.assertRaises(OSError):
            self.sync('codex', 'high')
        self.assertEqual(len(applied), 1)

    def to_legacy(self, version=2):
        """Rewrite the interrupted transaction as 3.x left it: old paths, old journal."""
        journal = self.get(self.root / config.JOURNAL)
        files = {}
        for name, entry in journal['files'].items():
            if version == 1:
                entry = {key: None if image is None else base64.b64decode(image).decode()
                         for key, image in entry.items()}
            files[self.MOVES.get(name, name)] = entry
        for new, old in self.MOVES.items():
            if (self.root / new).exists():
                os.replace(self.root / new, self.root / old)
        shutil.rmtree(self.root / '.gsd-cli')
        legacy = self.root / config.LEGACY.journal
        self.put(legacy, {'version': version, 'files': files, 'untrack': journal['untrack']})
        return files

    def assert_replayed(self, files, version=2):
        for name, entry in files.items():
            after = entry['after']
            expected = None if after is None else after.encode() if version == 1 else base64.b64decode(after)
            self.assertEqual(config.read_bytes(self.root / name), expected, name)
        self.assertFalse((self.root / config.LEGACY.journal).exists())
        self.assertFalse((self.root / '.gsd-cli').exists())

    def test_legacy_v2_journal_is_replayed_with_legacy_paths_then_removed(self):
        self.interrupt_sync()
        files = self.to_legacy()
        self.assertTrue(set(files) & {config.LEGACY.default, config.LEGACY.state})
        config.recover_all(self.root)
        self.assert_replayed(files)
        self.assertEqual(self.get(self.root / config.LEGACY.default)['new'], 42)

    def test_legacy_v1_journal_is_replayed_with_legacy_paths_then_removed(self):
        self.interrupt_sync()
        files = self.to_legacy(version=1)
        config.recover_all(self.root)
        self.assert_replayed(files, version=1)

    def test_legacy_agent_journal_recovers_owned_agents(self):
        self.interrupt_agent_removal()
        files = self.to_legacy()
        self.assertIn(self.retired, files)
        config.recover_all(self.root)
        self.assert_replayed(files)
        self.assertFalse((self.root / self.retired).exists())
        owned = self.get(self.root / config.LEGACY.state)['claude_agents']
        self.assertNotIn(self.retired, owned)
        self.assertEqual(owned[self.remaining], hashlib.sha256((self.root / self.remaining).read_bytes()).hexdigest())

    def test_legacy_v1_journal_rejects_agent_paths(self):
        self.interrupt_agent_removal()
        self.to_legacy()
        legacy = self.root / config.LEGACY.journal
        journal = self.get(legacy)
        journal['version'] = 1
        journal['files'] = {name: entry for name, entry in journal['files'].items() if config.is_agent_path(name)}
        self.put(legacy, journal)
        before = self.file_snapshot()
        with self.assertRaisesRegex(config.ConfigError, 'Invalid recovery path'):
            config.recover_all(self.root)
        self.assertEqual(self.file_snapshot(), before)

    def test_both_journals_present_refuses_without_changes(self):
        self.interrupt_sync()
        current = self.get(self.root / config.JOURNAL)
        legacy = self.root / config.LEGACY.journal
        self.put(legacy, {**current, 'version': 2})
        before = self.file_snapshot()
        with self.assertRaisesRegex(config.ConfigError, 'Two recovery journals: .planning/.gsd-cli-journal.json '
                                    'and .gsd-cli/local/journal.json; inspect both before init'):
            config.recover_all(self.root)
        self.assertEqual(self.file_snapshot(), before)
        with self.assertRaisesRegex(config.ConfigError, 'Two recovery journals'):
            config.initialize(self.root)
        self.assertTrue(legacy.exists() and (self.root / config.JOURNAL).exists())

    def test_current_location_rejects_v1_and_v2(self):
        self.interrupt_sync()
        path = self.root / config.JOURNAL
        journal = self.get(path)
        self.assertEqual(journal['version'], config.JOURNAL_VERSION)
        for version in (1, 2):
            with self.subTest(version=version):
                self.put(path, {**journal, 'version': version})
                before = self.file_snapshot()
                with self.assertRaisesRegex(config.ConfigError,
                                            'Invalid recovery journal; inspect .gsd-cli/local/journal.json'):
                    config.recover_all(self.root)
                self.assertEqual(self.file_snapshot(), before)

    def test_legacy_location_rejects_v3_and_current_paths(self):
        self.interrupt_sync()
        files = self.to_legacy()
        legacy = self.root / config.LEGACY.journal
        self.put(legacy, {'version': 3, 'files': files, 'untrack': False})
        before = self.file_snapshot()
        with self.assertRaisesRegex(config.ConfigError,
                                    'Invalid recovery journal; inspect .planning/.gsd-cli-journal.json'):
            config.recover_all(self.root)
        self.assertEqual(self.file_snapshot(), before)
        moved = {config.DEFAULT if name == config.LEGACY.default else name: entry for name, entry in files.items()}
        self.put(legacy, {'version': 2, 'files': moved, 'untrack': False})
        with self.assertRaisesRegex(config.ConfigError, 'Invalid recovery path'):
            config.recover_all(self.root)

    def test_initialize_replays_legacy_journal_before_anything_else(self):
        self.interrupt_sync()
        files = self.to_legacy()
        with mock.patch.object(config, 'git_tracked', side_effect=RuntimeError('stop after recovery')), \
                self.assertRaisesRegex(RuntimeError, 'stop after recovery'):
            config.initialize(self.root)
        for name, entry in files.items():
            self.assertEqual(config.read_bytes(self.root / name), base64.b64decode(entry['after']), name)
        self.assertFalse((self.root / config.LEGACY.journal).exists())


class LegacyIgnoreTests(unittest.TestCase):
    def test_removes_rules_only_inside_blocks(self):
        text = ('/.gsd-cli-tmp-*\n\n# gsd-cli project configuration\n!/.planning/\n/.planning/*\n'
                '!/gsd-cli.config.json\n/.planning/config.json\n/.gsd-cli-tmp-*\n')
        self.assertEqual(config.strip_legacy_rules(text),
                         '/.gsd-cli-tmp-*\n\n# gsd-cli project configuration\n!/.planning/\n/.planning/*\n'
                         '/.planning/config.json\n')

    def test_cleans_every_block_and_drops_emptied_ones(self):
        text = ('a\n\n# gsd-cli project configuration\n!/gsd-cli.config.json\n\n'
                '# gsd-cli project configuration\n/.gsd-cli-tmp-*\n/x\n')
        self.assertEqual(config.strip_legacy_rules(text), 'a\n\n# gsd-cli project configuration\n/x\n')

    def test_agent_block_ends_config_block_and_is_untouched(self):
        agents = '# BEGIN gsd-cli generated Claude agents\n/.gsd-cli-tmp-*\n# END gsd-cli generated Claude agents\n'
        text = '# gsd-cli project configuration\n/.gsd-cli-tmp-*\n' + agents
        self.assertEqual(config.strip_legacy_rules(text), agents)
        text = 'x\n\n# gsd-cli project configuration\n/.gsd-cli-tmp-*\n/y\n' + agents
        self.assertEqual(config.strip_legacy_rules(text), 'x\n\n# gsd-cli project configuration\n/y\n' + agents)

    def test_crlf_preserved(self):
        text = 'a\r\n\r\n# gsd-cli project configuration\r\n/.gsd-cli-tmp-*\r\n/x\r\n'
        self.assertEqual(config.strip_legacy_rules(text), 'a\r\n\r\n# gsd-cli project configuration\r\n/x\r\n')
        self.assertEqual(config.strip_legacy_rules('a\r\n\r\n# gsd-cli project configuration\r\n/.gsd-cli-tmp-*\r\n'), 'a\r\n')


class MigrationTests(ConfigTests):
    """init moves a 3.x project into .gsd-cli/ in one recoverable transaction."""

    MOVES = (('gsd-cli.config.json', '.gsd-cli/policy.json'),
             ('.planning/config.default.json', '.gsd-cli/config.default.json'),
             ('.planning/.gsd-cli-sync.json', '.gsd-cli/local/sync.json'),
             ('.gsd-cli/README.md', '.gsd-cli/docs/README.md'))
    IGNORE_3X = ('# gsd-cli project configuration\n!/.planning/\n/.planning/*\n!/.gitignore\n'
                 '!/gsd-cli.config.json\n!/.planning/config.default.json\n/.planning/config.json\n'
                 '/.planning/.gsd-cli-*\n/.planning/.gsd-cli.lock\n/.gsd-cli-tmp-*\n')

    def setUp(self):
        super().setUp()
        self.git('init', '-q')

    def fresh_project(self):
        """Replace the fixture project with an empty one, for subtests."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.working = self.root / '.planning/config.json'
        self.default = self.root / '.gsd-cli/config.default.json'
        self.state = self.root / '.gsd-cli/local/sync.json'
        self.policy_file = self.root / '.gsd-cli/policy.json'
        (self.root / '.planning').mkdir()
        self.put(self.working, {'custom': {'keep': True}, 'workflow': {'_auto_chain_active': True}})
        self.git('init', '-q')

    def legacy_project(self, agents=False):
        """Build the 3.x layout from a current init; returns {old path: JSON or page bytes}."""
        from gsd_cli import docs_render
        self.init()
        ignore = self.IGNORE_3X
        if agents:
            self.sync('claude')
            text = (self.root / '.gitignore').read_text()
            ignore += text[text.index(config.AGENT_BLOCK_START.decode()):]
        old = {}
        for legacy, new in self.MOVES[:3]:
            os.replace(self.root / new, self.root / legacy)
            old[legacy] = self.get(self.root / legacy)
        shutil.rmtree(self.root / '.gsd-cli')
        (self.root / '.gitignore').write_text(ignore)
        (self.root / '.gsd-cli').mkdir()
        page = (docs_render.marker({'claude': '1.25.0'}) + '\n# page\r\n').encode() + b'\xff\n'
        (self.root / '.gsd-cli/README.md').write_bytes(page)
        old['.gsd-cli/README.md'] = page
        (self.root / '.planning/.gsd-cli.lock').touch()
        return old

    def tree(self):
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob('*')
                if p.is_file() and not p.name.endswith('.lock') and '.git' not in p.relative_to(self.root).parts}

    def test_init_migrates_every_file_and_second_init_is_noop(self):
        old = self.legacy_project()
        moved = config.initialize(self.root)
        self.assertEqual(sorted(moved), sorted(self.MOVES))
        for path in old:
            self.assertFalse((self.root / path).exists(), path)
        for legacy, new in self.MOVES[:3]:
            self.assertEqual(self.get(self.root / new), old[legacy], new)
        self.assertEqual((self.root / '.gsd-cli/docs/README.md').read_bytes(), old['.gsd-cli/README.md'])
        self.assertFalse((self.root / '.planning/.gsd-cli.lock').exists())
        self.assertFalse((self.root / config.JOURNAL).exists())
        self.assertFalse(config.is_legacy(self.root))
        before = self.file_snapshot()
        self.assertEqual(config.initialize(self.root), [])
        self.assertEqual(self.file_snapshot(), before)
        rules = (self.root / '.gitignore').read_text().splitlines()
        for rule in config.LEGACY_RULES:
            self.assertNotIn(rule, rules)
        self.assertIn('!/.planning/', rules)
        self.assertIn('/.planning/*', rules)

    def test_migration_keeps_planning_ignored_by_block_rules(self):
        self.legacy_project()
        (self.root / '.gitignore').write_text(self.IGNORE_3X)
        config.initialize(self.root)
        self.assertTrue(config.ignored(self.root, '.planning/STATE.md'))
        text = (self.root / '.gitignore').read_text()
        for rule in config.LEGACY_RULES:
            self.assertNotIn(rule, text.splitlines())
        before = self.file_snapshot()
        self.assertEqual(config.initialize(self.root), [])
        self.assertEqual(self.file_snapshot(), before)

    def test_interrupted_migration_is_completed_by_next_init(self):
        for agents in (False, True):
            with self.subTest(agents=agents):
                self.check_interrupted_migration(agents)

    def check_interrupted_migration(self, agents):
        self.fresh_project()
        self.legacy_project(agents)
        original = config.atomic_write
        journal = lambda: self.root / config.JOURNAL
        writes = []

        def counting(path, content, **kwargs):
            if path != journal():
                writes.append(path)
            return original(path, content, **kwargs)
        with mock.patch.object(config, 'atomic_write', side_effect=counting):
            config.initialize(self.root)
        expected = self.tree()
        self.assertGreaterEqual(len(writes), 5)
        for step in range(len(writes)):
            with self.subTest(step=step):
                self.fresh_project()
                self.legacy_project(agents)
                calls = []

                def interrupt(path, content, **kwargs):
                    if path != journal():
                        if len(calls) == step:
                            raise OSError(f'interrupt before write {step}')
                        calls.append(path)
                    return original(path, content, **kwargs)
                with mock.patch.object(config, 'atomic_write', side_effect=interrupt), \
                        self.assertRaisesRegex(OSError, 'interrupt'):
                    config.initialize(self.root)
                self.assertTrue(journal().exists())
                self.assertEqual(config.initialize(self.root), sorted(self.MOVES))
                self.assertFalse(journal().exists())
                self.assertEqual(self.tree(), expected)

    def test_marked_dot_file_in_legacy_docs_is_not_a_page(self):
        from gsd_cli import docs_render
        self.legacy_project()
        marked = docs_render.marker({'claude': '1.25.0'}).encode() + b'\n# hidden\n'
        for name in ('.x.md', '.md'):
            (self.root / '.gsd-cli' / name).write_bytes(marked)
        self.assertEqual(sorted(config.legacy_files(self.root)), sorted(old for old, _ in self.MOVES))
        config.initialize(self.root)
        for name in ('.x.md', '.md'):
            self.assertEqual((self.root / '.gsd-cli' / name).read_bytes(), marked)
        self.assertFalse(config.is_legacy(self.root))

    def test_migration_stays_legacy_until_all_new_paths_are_written(self):
        self.legacy_project()
        original = config.atomic_write

        def interrupt(path, content, **kwargs):
            if content is None and path != self.root / config.JOURNAL:
                missing = [new for _, new in self.MOVES if not (self.root / new).exists()]
                if missing:
                    raise AssertionError(f'deletion before new paths exist: {missing}')
                raise OSError('interrupt before first deletion')
            return original(path, content, **kwargs)
        with mock.patch.object(config, 'atomic_write', side_effect=interrupt), \
                self.assertRaisesRegex(OSError, 'interrupt'):
            config.initialize(self.root)
        self.assertTrue((self.root / config.JOURNAL).exists())
        self.assertTrue(config.is_legacy(self.root))
        with self.assertRaises(config.ConfigError):
            config.require_current_layout(self.root)

    def test_recover_all_reports_moves_of_replayed_migration(self):
        self.legacy_project()
        original = config.atomic_write

        def interrupt(path, content, **kwargs):
            if path != self.root / config.JOURNAL:
                raise OSError('interrupted')
            return original(path, content, **kwargs)
        with mock.patch.object(config, 'atomic_write', side_effect=interrupt), \
                self.assertRaisesRegex(OSError, 'interrupted'):
            config.initialize(self.root)
        self.assertEqual(config.recover_all(self.root), sorted(self.MOVES))
        self.assertEqual(config.recover_all(self.root), [])

    def test_owned_agents_survive_migration(self):
        old = self.legacy_project(agents=True)
        owned = old['.planning/.gsd-cli-sync.json']['claude_agents']
        self.assertTrue(owned)
        config.initialize(self.root)
        self.assertEqual(self.get(self.state)['claude_agents'], owned)
        self.sync('claude')
        self.assertEqual(self.get(self.state)['claude_agents'], owned)

    def test_identical_old_and_new_removes_old(self):
        old = self.legacy_project()
        (self.root / '.gsd-cli/local').mkdir(parents=True)
        shutil.copyfile(self.root / 'gsd-cli.config.json', self.policy_file)
        (self.root / '.gsd-cli/docs').mkdir()
        (self.root / '.gsd-cli/docs/README.md').write_bytes(old['.gsd-cli/README.md'])
        moved = config.initialize(self.root)
        self.assertEqual(sorted(moved), sorted(self.MOVES[1:3]))
        self.assertFalse((self.root / 'gsd-cli.config.json').exists())
        self.assertFalse((self.root / '.gsd-cli/README.md').exists())
        self.assertEqual(self.get(self.policy_file), old['gsd-cli.config.json'])
        self.assertEqual((self.root / '.gsd-cli/docs/README.md').read_bytes(), old['.gsd-cli/README.md'])

    def test_differing_old_and_new_refuses_and_writes_nothing(self):
        for legacy, new in self.MOVES:
            with self.subTest(old=legacy):
                self.fresh_project()
                self.legacy_project()
                (self.root / new).parent.mkdir(parents=True, exist_ok=True)
                (self.root / new).write_text('{"different": true}\n')
                before = self.tree()
                with self.assertRaisesRegex(config.ConfigError,
                                            f'{legacy} and {new} both exist and differ; keep one and rerun init'):
                    config.initialize(self.root)
                self.assertEqual(self.tree(), before)
                self.assertFalse((self.root / config.JOURNAL).exists())

    def test_unmarked_top_level_file_survives(self):
        self.legacy_project()
        (self.root / '.gsd-cli/NOTES.md').write_text('mine\n')
        moved = config.initialize(self.root)
        self.assertNotIn('.gsd-cli/NOTES.md', dict(moved))
        self.assertEqual((self.root / '.gsd-cli/NOTES.md').read_text(), 'mine\n')
        self.assertFalse((self.root / '.gsd-cli/docs/NOTES.md').exists())

    def test_tracked_working_config_untracked_in_same_init(self):
        self.legacy_project()
        self.git('add', '-f', config.WORKING)
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'fixture')
        moved = config.initialize(self.root)
        self.assertEqual(self.git('ls-files', config.WORKING), '')
        self.assertTrue(self.working.exists())
        self.assertEqual(sorted(moved), sorted(self.MOVES))
        self.assertFalse(config.is_legacy(self.root))

    def test_policy_only_legacy_project_migrates_and_seeds(self):
        policy = load_default()
        self.put(self.root / 'gsd-cli.config.json', policy)
        moved = config.initialize(self.root)
        self.assertEqual(moved, [('gsd-cli.config.json', '.gsd-cli/policy.json')])
        self.assertFalse((self.root / 'gsd-cli.config.json').exists())
        self.assertEqual(self.get(self.policy_file), policy)
        self.assertTrue(self.default.exists())
        self.assertEqual(self.get(self.default)['custom'], {'keep': True})
        self.assertIn('managed', self.get(self.state))

    def test_migrated_policy_is_used_not_reseeded(self):
        self.legacy_project()
        policy = self.get(self.root / 'gsd-cli.config.json')
        policy['gsd']['min_version'] = '1.99.0'
        self.put(self.root / 'gsd-cli.config.json', policy)
        config.initialize(self.root)
        self.assertEqual(self.get(self.policy_file)['gsd']['min_version'], '1.99.0')

    def test_init_holds_old_lock_during_migration(self):
        self.legacy_project()
        before = self.tree()
        with open(self.root / '.planning/.gsd-cli.lock', 'a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(config.ConfigError, 'Another gsd-cli process'):
                config.initialize(self.root)
        self.assertEqual(self.tree(), before)
        self.assertTrue((self.root / '.planning/.gsd-cli.lock').exists())
        self.assertFalse((self.root / '.gsd-cli/local').exists())

    def test_old_lock_is_taken_before_legacy_journal_replay(self):
        order = []
        original_recover = config.recover_all
        real_flock = fcntl.flock

        def flock(handle, operation):
            if operation & fcntl.LOCK_EX:
                order.append(Path(handle.name).relative_to(self.root).as_posix())
            return real_flock(handle, operation)

        def recover(root):
            order.append('recover')
            return original_recover(root)
        self.legacy_project()
        with mock.patch.object(config.fcntl, 'flock', side_effect=flock), \
                mock.patch.object(config, 'recover_all', side_effect=recover):
            config.initialize(self.root)
        self.assertEqual(order[:3], ['.planning/.gsd-cli.lock', config.LOCK, 'recover'])

    def test_init_without_planning_lock_dir_does_not_create_old_lock(self):
        self.init()
        self.assertFalse((self.root / '.planning/.gsd-cli.lock').exists())

    def test_replayed_legacy_journal_is_then_migrated(self):
        old = self.legacy_project()
        policy = old['gsd-cli.config.json']
        replayed = copy.deepcopy(policy)
        replayed['gsd']['min_version'] = '1.98.0'
        before = (self.root / 'gsd-cli.config.json').read_bytes()
        after = config.serialize(replayed).encode()
        (self.root / 'gsd-cli.config.json').write_bytes(after)
        self.put(self.root / config.LEGACY.journal, {
            'version': 2, 'untrack': False,
            'files': {'gsd-cli.config.json': {'before': base64.b64encode(before).decode(),
                                              'after': base64.b64encode(after).decode()}}})
        moved = config.initialize(self.root)
        self.assertIn(('gsd-cli.config.json', '.gsd-cli/policy.json'), moved)
        self.assertEqual(self.get(self.policy_file)['gsd']['min_version'], '1.98.0')
        self.assertFalse((self.root / config.LEGACY.journal).exists())
        self.assertFalse(config.is_legacy(self.root))

    def test_page_paths_and_v3_targets(self):
        for name in ('.gsd-cli/README.md', '.gsd-cli/docs/README.md', '.gsd-cli/docs/a.b.md'):
            self.assertTrue(config.is_page_path(name), name)
        for name in ('.gsd-cli/.hidden.md', '.gsd-cli/docs/../x.md', '.gsd-cli/sub/x.md', '.gsd-cli/x.txt',
                     '.gsd-cli/docs/.md', '.gsd-cli/...md', 'README.md', '.gsd-cli/local/x.md'):
            self.assertFalse(config.is_page_path(name), name)
        for name in (*config.targets(config.CURRENT), config.LEGACY.policy, config.LEGACY.default,
                     config.LEGACY.state, '.gsd-cli/README.md', '.gsd-cli/docs/README.md'):
            self.assertTrue(config.is_v3_target(name), name)
        for name in (config.LEGACY.journal, config.LEGACY.lock, config.JOURNAL, config.LOCK, 'other.json'):
            self.assertFalse(config.is_v3_target(name), name)

    def test_transaction_rejects_other_deletions(self):
        self.init()
        for name in (config.POLICY, config.WORKING, '.gitignore', '.gsd-cli/docs/README.md'):
            with self.subTest(name=name), self.assertRaisesRegex(config.ConfigError, 'Invalid transaction path'):
                config.transaction(self.root, {name: None})

    def test_recovery_rejects_deletion_of_current_targets(self):
        self.init()
        image = base64.b64encode(self.policy_file.read_bytes()).decode()
        self.put(self.root / config.JOURNAL, {'version': 3, 'untrack': False,
                                              'files': {config.POLICY: {'before': image, 'after': None}}})
        with self.assertRaisesRegex(config.ConfigError, 'Invalid recovery image'):
            config.recover_all(self.root)
