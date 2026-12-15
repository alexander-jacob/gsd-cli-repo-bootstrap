import dataclasses
import shutil
import tempfile
import unittest
from pathlib import Path
from docs_fixtures import install_docs_gsd
from gsd_cli import policy, resolver
from gsd_cli.docs import build_views
from gsd_cli.docs_render import (PHASE_ROWS, agents_table, marker, page_name, parse_marker, render_index,
                                  render_page)
from gsd_cli.gsd_structure import Step, read_structure

GOLDEN = Path(__file__).parent / 'golden/docs'
VERSIONS = {'claude': '1.25.0', 'codex': '1.25.0'}
DEFAULTS = {'workflow': {'plan_check': False}}


class MarkerTests(unittest.TestCase):
    def test_marker_round_trip(self):
        text = marker({'claude': '1.25.0', 'codex': '1.24.1'})
        self.assertEqual(text, '<!-- gsd-cli docs: generated, do not edit. format=1 claude=1.25.0 codex=1.24.1 -->\n')
        self.assertEqual(parse_marker(text + '# x\n'), {'format': '1', 'claude': '1.25.0', 'codex': '1.24.1'})
        self.assertIsNone(parse_marker('# hand written\n'))

    def test_marker_only_counts_on_the_first_line(self):
        self.assertIsNone(parse_marker('# x\n' + marker(VERSIONS)))

    def test_page_name(self):
        self.assertEqual(page_name('claude', 'high'), 'claude-high.md')


@unittest.skipUnless(shutil.which('node'), 'Node is needed for the registry bridge')
class RenderPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        core = install_docs_gsd(Path(cls.temp.name) / 'cfg')
        cls.structure = read_structure(core)
        cls.catalog = resolver.load_catalog(core)
        cls.policy = policy.load_default()

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def view(self, runtime, name, structure=None):
        structure = structure or self.structure
        views = build_views(self.policy, DEFAULTS, {'claude': structure, 'codex': structure},
                            {'claude': self.catalog, 'codex': self.catalog})
        return next(v for v in views if (v.runtime, v.name) == (runtime, name))

    def all_views(self):
        return build_views(self.policy, DEFAULTS, {'claude': self.structure, 'codex': self.structure},
                           {'claude': self.catalog, 'codex': self.catalog})

    def view_with_model(self, runtime, name, agent, model):
        view = self.view(runtime, name)
        agents = dict(view.agents)
        agents[agent] = dataclasses.replace(agents[agent], model=model)
        return dataclasses.replace(view, agents=agents)

    def view_with_extra_step(self, point, cap_id, agent=None, skill=None):
        extra = Step(point, cap_id, agent, skill, (), (), None, None)
        structure = dataclasses.replace(self.structure, steps=self.structure.steps + (extra,))
        return self.view('claude', 'high', structure)

    def test_page_navigation_bolds_current_and_links_siblings(self):
        page = render_page(self.view('claude', 'medium'), ['high', 'medium', 'low'], VERSIONS)
        self.assertIn('[Index](README.md) · claude: [high](claude-high.md) · **medium** · [low](claude-low.md)', page)

    def test_switched_off_steps_and_core_agents_are_off_class(self):
        page = render_page(self.view('claude', 'high'), ['high'], VERSIONS)   # deep_verify off, plan_check false in defaults
        self.assertRegex(page, r'gsd-behavior-verifier<br/>.*<i>off: workflow.deep_verify</i>"\]:::off')
        self.assertRegex(page, r'gsd-plan-checker<br/>.*<i>off: workflow.plan_check</i>"\]:::off')
        self.assertRegex(page, r'gsd-assumptions-analyzer<br/>.*'
                               r'<i>off: workflow.discuss_mode is not assumptions</i>"\]:::off')

    def test_other_agents_of_a_main_command_are_drawn_in_its_box(self):
        page = render_page(self.view('claude', 'high'), ['high'], VERSIONS)   # verify-work credits gsd-debugger
        self.assertRegex(page, r'subgraph verify\[[^\n]*\n(?:(?!  end\n).*\n)*?'
                               r'    verify_gsd_debugger\["gsd-debugger<br/>[^"]*<i>also started</i>"\]:::phase')
        self.assertNotIn('`gsd-debugger`', page.split('## Other commands', 1)[1])

    def test_reviewers_defaults_solid_others_dashed(self):
        page = render_page(self.view('claude', 'high'), ['high'], VERSIONS)
        self.assertRegex(page, r'rv_astra_review\[".*"\]:::reviewer\n')
        self.assertRegex(page, r'rv_deepseek_review\[".*<i>on request</i>"\]:::reviewer_optional')

    def test_labels_escape_mermaid_characters(self):             # Review Focus 5
        page = render_page(self.view_with_model('claude', 'high', 'gsd-planner', 'a"b<c>|#d'), ['high'], VERSIONS)
        self.assertIn('a#quot;b#lt;c#gt;#124;#35;d', page)

    def test_gsd_default_instead_of_none(self):
        view = self.view('claude', 'high')
        agents = dict(view.agents)
        agents['gsd-planner'] = dataclasses.replace(agents['gsd-planner'], model=None, effort=None, differs=False)
        page = render_page(dataclasses.replace(view, agents=agents), ['high'], VERSIONS)
        self.assertIn('gsd-planner<br/>GSD default', page)
        self.assertIn('| planning | `gsd-planner` | GSD default | GSD default |', page)
        self.assertNotIn('None', page)

    def test_unplaced_registry_step_lands_in_its_command_box(self):
        page = render_page(self.view_with_extra_step('verify:post', 'newcap', agent='gsd-verifier'), ['high'], VERSIONS)
        self.assertRegex(page, r'subgraph verify\[[^\n]*\n(?:(?!  end\n).*\n)*?    verify_post_gsd_verifier\[')

    def test_step_at_wave_and_post_is_drawn_once(self):
        page = render_page(self.view('claude', 'high'), ['high'], VERSIONS)
        self.assertEqual(page.count('subgraph execute_wave_post_code_review['), 1)
        self.assertNotIn('execute_post_code_review', page)

    def test_other_commands_and_unstarted_agents(self):
        page = render_page(self.view('claude', 'high'), ['high'], VERSIONS)
        other = page.split('## Other commands', 1)[1]
        rows = [line.split(' | ')[0] for line in other.splitlines() if line.startswith('| `/gsd-')]
        self.assertEqual(rows, ['| `/gsd-map-codebase`', '| `/gsd-new-project`'])
        self.assertIn('`gsd-codebase-mapper` opus · medium ★', other)
        self.assertIn('Not started by any command: `gsd-debug-session-manager`', other)
        self.assertNotIn('gsd-mempalace-curator`', other)

    def test_agent_table_follows_fixed_phase_order_not_policy_order(self):
        view = self.view('claude', 'high')
        reversed_view = dataclasses.replace(view, phases=dict(reversed(list(view.phases.items()))))
        self.assertEqual(agents_table(reversed_view), agents_table(view))
        phases = [row.split(' | ')[0].lstrip('| ') for row in agents_table(reversed_view)[2:]]
        seen = list(dict.fromkeys(phases))
        known = [p for p in seen if p in PHASE_ROWS]
        self.assertEqual(known, [p for p in PHASE_ROWS if p in known])
        self.assertEqual(seen[:len(known)], known)

    def test_page_matches_golden_and_is_deterministic(self):
        page = render_page(self.view('claude', 'high'), ['high', 'medium', 'low'], VERSIONS)
        self.assertEqual(page, render_page(self.view('claude', 'high'), ['high', 'medium', 'low'], VERSIONS))
        self.assertEqual(page, (GOLDEN / 'claude-high.md').read_text())
        self.assertNotIn(str(Path.home()), page)

    def test_index_links_every_blueprint_page(self):
        index = render_index(self.all_views(), VERSIONS)
        for runtime, name in (('claude', 'high'), ('codex', 'high')):
            self.assertIn(f'[`{name}`]({runtime}-{name}.md)', index)

    def test_index_counts_and_note(self):
        index = render_index(self.all_views(), VERSIONS)
        self.assertRegex(index, r'\| agents off phase default\\\* \| \d+ \|')
        self.assertEqual(index.count('> [!NOTE]'), 2)

    def test_index_version_lines_are_list_items(self):
        index = render_index(self.all_views(), VERSIONS)
        self.assertIn('\n- Built from GSD 1.25.0 (claude)\n- Built from GSD 1.25.0 (codex)\n', index)

    def test_index_matches_golden(self):
        index = render_index(self.all_views(), VERSIONS)
        self.assertEqual(index, render_index(self.all_views(), VERSIONS))
        self.assertEqual(index, (GOLDEN / 'README.md').read_text())


if __name__ == '__main__':
    unittest.main()
