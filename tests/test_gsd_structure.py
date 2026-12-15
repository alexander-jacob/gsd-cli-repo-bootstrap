import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from docs_fixtures import install_docs_gsd
from gsd_cli import gsd_structure
from gsd_cli.config import ConfigError
from gsd_cli.gsd_structure import read_structure, run_registry_bridge
from gsd_cli.versions import VersionError


def snapshot(root):
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in Path(root).rglob('*') if p.is_file()}


class RegistryBridgeErrorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def fake_node(self, body):
        node = self.root / 'node'
        node.write_text('#!/bin/sh\n' + body + '\n')
        node.chmod(0o755)
        patcher = mock.patch.object(gsd_structure.shutil, 'which', return_value=str(node))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_hanging_reader_is_a_config_error(self):
        self.fake_node('exec sleep 30')
        with mock.patch.object(gsd_structure, 'QUERY_TIMEOUT', 0.5):
            with self.assertRaisesRegex(ConfigError, r'^GSD registry reader timed out after 0\.5 seconds$'):
                run_registry_bridge(self.root)

    def test_failing_reader_names_its_last_stderr_line(self):
        self.fake_node('echo first >&2; echo "Error: registry broke" >&2; echo >&2; exit 1')
        with self.assertRaisesRegex(ConfigError, r'^GSD registry reader exited 1: Error: registry broke$'):
            run_registry_bridge(self.root)

    def test_failing_reader_without_stderr_names_the_exit_code(self):
        self.fake_node('exit 3')
        with self.assertRaisesRegex(ConfigError, r'^GSD registry reader exited 3$'):
            run_registry_bridge(self.root)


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

    def test_invalid_version_is_a_version_error_naming_the_installation(self):
        for value in ('', '1.25.0 beta', '1.25.0=x', 'v1.25.0'):
            with self.subTest(value=value):
                (self.core / 'VERSION').write_text(value + '\n')
                with self.assertRaisesRegex(VersionError, rf'^{re.escape(str(self.core))}: VERSION is not a valid GSD version: '):
                    read_structure(self.core)

    def test_version_below_minimum_with_registry_is_a_version_error(self):
        core = install_docs_gsd(self.root / 'old', version='1.24.0')
        with self.assertRaisesRegex(VersionError, rf'^{re.escape(str(core))}: gsd-cli docs needs GSD 1\.25\.0 or later '
                                                  r'\(VERSION is 1\.24\.0\)$'):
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
