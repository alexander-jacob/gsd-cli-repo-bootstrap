import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from docs_fixtures import install_docs_gsd
from gsd_cli import policy, resolver
from gsd_cli.docs import Switches, build_views, load_workflow
from gsd_cli.gsd_structure import GsdStructure, Step, read_structure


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
            path = self.project / '.planning/config.default.json'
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


if __name__ == '__main__':
    unittest.main()
