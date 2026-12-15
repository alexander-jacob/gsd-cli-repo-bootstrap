import copy
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_gsd_cli as fixtures
from docs_fixtures import install_docs_gsd
from gsd_cli import config, policy, resolver
from gsd_cli.docs import Switches, build_views, check, generate, load_workflow
from gsd_cli.gsd_structure import GsdStructure, Step, read_structure
from gsd_cli.versions import VersionError


def step(point, cap_id, agent=None, skill=None, when=None, activation=None):
    return Step(point, cap_id, agent, skill, (), (), when, activation)


@unittest.skipUnless(shutil.which('node'), 'Node is needed for the registry bridge')
class DocsViewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'
        (self.project / '.planning').mkdir(parents=True)
        self.core = install_docs_gsd(self.root / 'cfg')
        self.structure = read_structure(self.core)
        catalog = resolver.load_catalog(self.core)
        catalog = copy.deepcopy(catalog)
        catalog['agents']['gsd-unphased'] = {'routingTier': 'light'}
        self.catalog = catalog
        self.policy = policy.load_default()

    def view(self, runtime, name, defaults=None):
        if defaults is None:
            path = self.project / '.gsd-cli/config.default.json'
            defaults = json.loads(path.read_text()) if path.exists() else {}
        views = build_views(self.policy, defaults, {'claude': self.structure, 'codex': self.structure},
                            {'claude': self.catalog, 'codex': self.catalog})
        return next(v for v in views if (v.runtime, v.name) == (runtime, name))

    def test_views_follow_policy_order(self):
        views = build_views(self.policy, {}, {'claude': self.structure, 'codex': self.structure},
                            {'claude': self.catalog, 'codex': self.catalog})
        expected = [(r, b) for r, s in self.policy['runtimes'].items() for b in s['blueprints']]
        self.assertEqual([(v.runtime, v.name) for v in views], expected)

    def test_differs_compares_values_not_sources(self):
        v = self.view('claude', 'high')
        self.assertEqual((v.agents['gsd-planner'].set_by, v.agents['gsd-planner'].differs), ('agent', False))
        self.assertTrue(v.agents['gsd-pattern-mapper'].differs)
        self.assertEqual(v.agents['gsd-executor'].set_by, 'phase')

    def test_agent_without_phase_default_is_gsd_default(self):
        a = self.view('claude', 'high').agents['gsd-unphased']
        self.assertEqual((a.model, a.effort, a.differs), (None, None, False))

    def test_switches_read_tracked_defaults_then_schema_then_fallback(self):
        s = Switches({'workflow': {'research': False}}, self.structure, load_workflow()['fallbacks'])
        self.assertEqual((s.value('workflow.research'), s.value('workflow.ui_phase'),
                          s.value('workflow.plan_check'), s.value('workflow.unknown')), (False, True, True, None))
        self.assertTrue(s.on('workflow.discuss_mode=discuss'))
        self.assertTrue(s.on(None))
        self.assertFalse(s.on('workflow.research'))
        self.assertFalse(s.step_on(step('ship:post', 'mempalace', activation='mempalace.enabled',
                                        when='mempalace.enabled')))
        self.assertTrue(s.step_on(step('plan:pre', 'ui', activation='workflow.ui_phase')))

    def test_working_config_is_never_read(self):
        (self.project / '.planning/config.json').write_text('{"workflow": {"research": false}}')
        self.assertTrue(self.view('claude', 'high').switches.value('workflow.research'))

    def test_reviewers_all_instances_defaults_marked(self):
        r = self.view('claude', 'high').reviewers
        review = self.policy['runtimes']['claude']['review']
        self.assertEqual([x.name for x in r], list(review['reviewer_instances']))
        self.assertEqual({x.name for x in r if x.default}, set(review['default_reviewers']))
        self.assertEqual(r[0].effort, review['effort'][r[0].cli])

    def test_workflow_table_covers_main_commands(self):
        w = load_workflow()
        self.assertEqual([c['command'] for c in w['commands']],
                         ['discuss-phase', 'plan-phase', 'execute-phase', 'verify-work', 'ship'])
        self.assertEqual(w['commands'][-1]['core'], [])


@unittest.skipUnless(shutil.which('node'), 'Node is needed for the registry bridge')
class DocsFilesTests(fixtures.GsdCliFixture):
    def setUp(self):
        super().setUp()
        for runtime in ('claude', 'codex'):
            install_docs_gsd(self.home / f'.{runtime}')
        result = self.run_launcher('init')
        self.assertEqual(result.returncode, 0, result.stderr)
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        home = mock.patch.object(Path, 'home', return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def edit_policy(self, change):
        data = self.policy()
        change(data)
        self.put_policy(data)

    def docs(self):
        return self.project / '.gsd-cli/docs'

    def test_symlinked_docs_directory_is_refused(self):
        target = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, target, True)
        self.docs().symlink_to(target)
        with self.assertRaisesRegex(config.ConfigError, 'Refusing symlink'):
            generate(self.project)
        self.assertEqual(list(target.iterdir()), [])

    def test_generate_then_check_is_clean(self):
        result = generate(self.project)
        self.assertEqual([(f.path, f.action) for f in result.files],
                         [('.gsd-cli/docs/README.md', 'create')] +
                         [(f'.gsd-cli/docs/{r}-{b}.md', 'create') for r in ('claude', 'codex')
                          for b in ('high', 'low', 'medium')])
        self.assertEqual(result.versions, {'claude': '1.25.0', 'codex': '1.25.0'})
        self.assertEqual(result.recorded, {})
        on_disk = (self.docs() / 'claude-high.md').read_text()
        self.assertEqual(on_disk, next(f.content for f in result.files if f.path == '.gsd-cli/docs/claude-high.md'))
        self.assertTrue(on_disk.startswith('<!-- gsd-cli docs: generated, do not edit. '
                                           'format=1 claude=1.25.0 codex=1.25.0 -->\n'))
        r = check(self.project)
        self.assertEqual((r.reason, {f.action for f in r.files}), ('ok', {'unchanged'}))
        self.assertEqual(r.recorded, {'claude': '1.25.0', 'codex': '1.25.0'})

    def test_written_pages_are_world_readable(self):
        generate(self.project)
        modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in self.docs().iterdir()}
        self.assertEqual(set(modes.values()), {0o644}, modes)
        (self.docs() / 'claude-high.md').chmod(0o600)  # An update must not inherit a narrower mode.
        self.edit_policy(lambda p: p['runtimes']['claude']['blueprints']['high']['session'].update(effort='medium'))
        result = generate(self.project)
        self.assertIn(('.gsd-cli/docs/claude-high.md', 'update'), [(f.path, f.action) for f in result.files])
        self.assertEqual(stat.S_IMODE((self.docs() / 'claude-high.md').stat().st_mode), 0o644)

    def test_check_never_writes(self):
        before = self.snapshot()
        r = check(self.project)
        self.assertEqual(r.reason, 'drift')
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.docs().exists())
        generate(self.project)
        self.edit_policy(lambda p: p['runtimes']['claude']['blueprints'].pop('low'))
        before = self.snapshot()
        r = check(self.project)
        self.assertIn(('.gsd-cli/docs/claude-low.md', 'remove'), [(f.path, f.action) for f in r.files])
        self.assertEqual(self.snapshot(), before)

    def test_policy_edit_is_drift(self):
        generate(self.project)
        self.edit_policy(lambda p: p['runtimes']['claude']['blueprints']['high']['session'].update(effort='medium'))
        r = check(self.project)
        self.assertEqual((r.reason, [f.path for f in r.files if f.action == 'update']),
                         ('drift', ['.gsd-cli/docs/README.md', '.gsd-cli/docs/claude-high.md']))

    def test_missing_and_stale_page_is_drift(self):
        generate(self.project)
        (self.docs() / 'codex-low.md').unlink()
        r = check(self.project)
        self.assertEqual((r.reason, [(f.path, f.action) for f in r.files if f.action != 'unchanged']),
                         ('drift', [('.gsd-cli/docs/codex-low.md', 'create')]))

    def test_gsd_upgrade_is_version_mismatch(self):
        generate(self.project)
        install_docs_gsd(self.home / '.claude', version='1.26.0')
        r = check(self.project)
        self.assertEqual((r.reason, r.recorded['claude'], r.versions['claude']),
                         ('gsd_version_mismatch', '1.25.0', '1.26.0'))
        generate(self.project)
        self.assertEqual(check(self.project).reason, 'ok')

    def test_different_runtime_keys_are_drift_not_version_mismatch(self):
        # The policy requires every runtime, so a key set can only differ in
        # markers written for another runtime set; only shared keys are compared.
        generate(self.project)
        for page, old, new in (('README.md', ' codex=1.25.0', ''),
                               ('claude-high.md', 'codex=1.25.0', 'codex=1.25.0 opencode=9.9.9')):
            path = self.docs() / page
            path.write_text(path.read_text().replace(old, new, 1))
        r = check(self.project)
        self.assertEqual((r.reason, r.recorded), ('drift', {'claude': '1.25.0'}))
        self.assertEqual([f.path for f in r.files if f.action != 'unchanged'],
                         ['.gsd-cli/docs/README.md', '.gsd-cli/docs/claude-high.md'])
        page = self.docs() / 'codex-low.md'
        page.write_text(page.read_text().replace('codex=1.25.0', 'codex=1.24.0', 1))
        self.assertEqual(check(self.project).reason, 'gsd_version_mismatch')
        generate(self.project)
        self.assertEqual(check(self.project).reason, 'ok')

    def test_disagreeing_markers_are_version_mismatch(self):
        generate(self.project)
        page = self.docs() / 'codex-low.md'
        page.write_text(page.read_text().replace('claude=1.25.0', 'claude=1.24.0', 1))
        r = check(self.project)
        # The first disagreeing marker is recorded, not the agreeing README.
        self.assertEqual((r.reason, r.recorded), ('gsd_version_mismatch', {'claude': '1.24.0', 'codex': '1.25.0'}))

    def test_codex_home_selects_the_installation(self):
        install_docs_gsd(self.root / 'elsewhere', version='1.27.0')
        os.environ['CODEX_HOME'] = str(self.root / 'elsewhere')
        self.assertEqual(check(self.project).versions, {'claude': '1.25.0', 'codex': '1.27.0'})

    def test_unmarked_target_blocks_and_writes_nothing(self):
        self.docs().mkdir()
        (self.docs() / 'README.md').write_text('# ours\n')
        before = self.snapshot()
        with self.assertRaisesRegex(config.ConfigError, r'\.gsd-cli/docs/README\.md: not generated by gsd-cli docs'):
            generate(self.project)
        self.assertEqual(self.snapshot(), before)
        with self.assertRaisesRegex(config.ConfigError, r'\.gsd-cli/docs/README\.md: not generated by gsd-cli docs'):
            check(self.project)

    def test_removed_blueprint_page_is_deleted_unmarked_files_survive(self):
        generate(self.project)
        (self.docs() / 'notes.md').write_text('mine\n')
        (self.docs() / 'claude-mine.md').write_text('mine\n')
        self.edit_policy(lambda p: p['runtimes']['claude']['blueprints'].pop('low'))
        result = generate(self.project)
        self.assertIn(('.gsd-cli/docs/claude-low.md', 'remove', None),
                      [(f.path, f.action, f.content) for f in result.files])
        self.assertFalse((self.docs() / 'claude-low.md').exists())
        self.assertEqual((self.docs() / 'notes.md').read_text(), 'mine\n')
        self.assertEqual((self.docs() / 'claude-mine.md').read_text(), 'mine\n')
        self.assertNotIn('claude-low.md', (self.docs() / 'README.md').read_text())
        self.assertNotIn('claude-low.md', (self.docs() / 'claude-high.md').read_text())
        self.assertEqual(check(self.project).reason, 'ok')

    def test_missing_runtime_installation_writes_nothing(self):
        shutil.rmtree(self.home / '.codex')
        before = self.snapshot()
        with self.assertRaisesRegex(VersionError, r'codex: .*\.codex/gsd-core'):
            generate(self.project)
        self.assertEqual(self.snapshot(), before)

    def test_installation_without_registry_writes_nothing(self):
        generate(self.project)
        install_docs_gsd(self.home / '.claude', version='1.24.0', registry=False)
        before = self.snapshot()
        with self.assertRaisesRegex(VersionError, r'claude: .*capability-registry'):
            generate(self.project)
        self.assertEqual(self.snapshot(), before)

    def test_working_config_does_not_change_pages(self):
        generate(self.project)
        before = self.snapshot()
        (self.project / '.planning/config.json').write_text('{"workflow": {"research": false}}')
        self.assertEqual(check(self.project).reason, 'ok')
        defaults = config.read_json(self.project / config.DEFAULT)
        defaults.setdefault('workflow', {})['research'] = False
        (self.project / config.DEFAULT).write_text(json.dumps(defaults))
        r = check(self.project)
        self.assertEqual(r.reason, 'drift')
        page = next(f.content for f in r.files if f.path == '.gsd-cli/docs/claude-high.md')
        self.assertNotEqual(page, before['.gsd-cli/docs/claude-high.md'].decode())


if __name__ == '__main__':
    unittest.main()
