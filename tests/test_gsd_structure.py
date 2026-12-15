import shutil
import tempfile
import unittest
from pathlib import Path
from docs_fixtures import install_docs_gsd
from gsd_cli.gsd_structure import read_structure
from gsd_cli.versions import VersionError


def snapshot(root):
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in Path(root).rglob('*') if p.is_file()}


@unittest.skipUnless(shutil.which('node'), 'Node is needed for the registry bridge')
class GsdStructureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.core = install_docs_gsd(self.root / 'cfg')

    def test_steps_keep_registry_order_and_drop_command_refs(self):
        s = read_structure(self.core)
        self.assertEqual([(x.point, x.cap_id) for x in s.steps][:3],
                         [('plan:pre', 'research'), ('plan:pre', 'ui'), ('plan:pre', 'pattern-mapper')])
        self.assertNotIn('intel', {x.cap_id for x in s.steps})
        self.assertEqual(next(x for x in s.steps if x.cap_id == 'deep-verify').activation, 'workflow.deep_verify')

    def test_schema_defaults_and_version(self):
        s = read_structure(self.core)
        self.assertEqual((s.version, s.schema_defaults['workflow.deep_verify']), ('1.25.0', False))
        self.assertNotIn('workflow.no_default', s.schema_defaults)

    def test_spawns_follow_references_to_real_commands(self):
        c = read_structure(self.core).commands
        self.assertEqual(c['plan-phase'], ('gsd-plan-checker', 'gsd-planner'))
        self.assertEqual(c['ui-phase'], ('gsd-ui-researcher',))
        self.assertEqual(c['map-codebase'], ('gsd-codebase-mapper',))
        self.assertIn('gsd-debugger', c['verify-work'])
        self.assertNotIn('scan', c)
        self.assertNotIn('orphan', c)
        self.assertNotIn('gsd-executor', {a for agents in c.values() for a in agents})

    def test_contracts_fill_commands_without_spawns(self):
        self.assertEqual(read_structure(self.core).commands['new-project'], ('gsd-roadmapper',))

    def test_installation_without_registry_is_a_version_error(self):
        core = install_docs_gsd(self.root / 'old', registry=False)
        with self.assertRaisesRegex(VersionError, 'GSD 1.25.0.*capability-registry.cjs'):
            read_structure(core)

    def test_user_commands_beside_the_installation_are_not_gsd_commands(self):
        user = self.root / 'cfg/commands/gsd'
        user.mkdir(parents=True)
        (user / 'mine.md').write_text('Spawn `gsd-executor` via workflows/orphan.md\n')
        self.assertNotIn('mine', read_structure(self.core).commands)

    def test_missing_installation_is_a_version_error(self):
        with self.assertRaisesRegex(VersionError, 'no GSD installation'):
            read_structure(self.root / 'nowhere')

    def test_reinstall_overwrites_in_place(self):
        install_docs_gsd(self.root / 'cfg', '1.26.0')
        self.assertEqual(read_structure(self.core).version, '1.26.0')

    def test_bridge_writes_nothing(self):
        before = snapshot(self.root)
        read_structure(self.core)
        self.assertEqual(snapshot(self.root), before)
