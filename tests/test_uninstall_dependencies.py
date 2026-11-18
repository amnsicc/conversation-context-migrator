"""P6-R1 regression. Every installation and external edit is in a SYNTHETIC home."""
import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import test_phase6 as baseline

installer = baseline.installer
StoreError = baseline.base.hooks.StoreError


class UninstallDependencyTests(unittest.TestCase):
    setUp = baseline.InstallerTests.setUp

    def install(self):
        installer.install(self.home, self.root/'backup')
        self.registration = self.home/'hooks.json'
        self.receipt = self.root/'backup/installation.json'

    def edit(self, change):
        value = json.loads(self.registration.read_bytes())
        change(value)
        self.registration.write_bytes(installer.encode(value))

    def snapshot(self):
        return {'registration':self.registration.read_bytes(), 'receipt':self.receipt.read_bytes(),
                'skills':installer.files(self.home/'skills')}

    def assert_rejected_without_changes(self):
        before = self.snapshot()
        with self.assertRaises(StoreError):
            installer.uninstall(self.receipt)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue((self.home/'skills/context-scroll/scripts/router.py').is_file())
        self.assertFalse((self.root/'backup/uninstall-progress.json').exists())
        self.assertFalse((self.root/'backup/retired-context-scroll').exists())

    def test_timeout_only_external_edit_refuses_before_any_mutation(self):
        self.install()
        self.edit(lambda value:value['hooks']['Stop'][0]['hooks'][0].update(timeout=9))
        self.assert_rejected_without_changes()

    def test_resolving_timeout_conflict_permits_exact_uninstall(self):
        self.install(); saved = json.loads(self.receipt.read_bytes())['entry']
        self.edit(lambda value:value['hooks']['Stop'][0]['hooks'][0].update(timeout=9))
        self.assert_rejected_without_changes()
        self.edit(lambda value:value['hooks']['Stop'].__setitem__(0,saved))
        self.assertEqual(installer.uninstall(self.receipt)['status'],'uninstalled')
        self.assertFalse(self.registration.exists())
        self.assertFalse((self.home/'skills/context-scroll').exists())

    def test_added_handler_that_depends_on_package_refuses(self):
        self.install()
        command='python "'+str(self.home/'skills/context-scroll/scripts/runtime.py')+'" status'
        self.edit(lambda value:value['hooks']['Stop'].append({'hooks':[{'type':'command','command':command}]}))
        self.assert_rejected_without_changes()

    def test_added_other_event_and_windows_only_dependency_refuse(self):
        self.install()
        command=str(self.home/'skills/context-monitor/SKILL.md').upper().replace('\\','/')
        self.edit(lambda value:value['hooks'].update(CustomEvent=[{'hooks':[{'commandWindows':command}]}]))
        self.assert_rejected_without_changes()

    def test_changed_group_shape_and_new_sibling_handler_refuse(self):
        self.install()
        self.edit(lambda value:value['hooks']['Stop'][0].update(matcher='SYNTHETIC changed matcher'))
        self.assert_rejected_without_changes()

    def test_duplicate_owned_group_is_ambiguous_and_preserved(self):
        self.install()
        self.edit(lambda value:value['hooks']['Stop'].append(copy.deepcopy(value['hooks']['Stop'][0])))
        self.assert_rejected_without_changes()

    def test_relative_variable_package_dependency_refuses(self):
        self.install()
        self.edit(lambda value:value['hooks']['Stop'].append({'hooks':[{
            'type':'command','command':'python "$CODEX_HOME/skills/context-scroll/scripts/runtime.py" status'}]}))
        self.assert_rejected_without_changes()

    def test_inline_user_hook_dependency_refuses_without_changing_toml(self):
        self.install()
        config=self.home/'config.toml'
        config.write_text("[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype='command'\ncommand='python skills/context-scroll/scripts/runtime.py status'\n",encoding='utf-8')
        before=config.read_bytes(); self.assert_rejected_without_changes()
        self.assertEqual(config.read_bytes(),before)

    def test_before_registration_dependency_also_blocks_exact_restore_branch(self):
        self.registration=self.home/'hooks.json'
        self.registration.write_bytes(installer.encode({'hooks':{'Stop':[{'hooks':[{
            'command':'python skills/context-scroll/scripts/runtime.py status'}]}]}}))
        self.install()
        self.assert_rejected_without_changes()

    def test_retired_destination_conflict_is_detected_before_config_change(self):
        self.install(); retired=self.root/'backup/retired-context-monitor'; retired.mkdir()
        before=self.snapshot()
        with self.assertRaises(StoreError):
            installer.uninstall(self.receipt)
        self.assertEqual(self.snapshot(),before)

    def test_real_io_failure_retains_plan_and_retry_finishes_remaining_move(self):
        self.install(); original_move=installer.shutil.move; calls=[]
        def move(source,target):
            calls.append(source)
            if len(calls)==2:
                raise OSError('SYNTHETIC move failure after first actual move')
            return original_move(source,target)
        with patch.object(installer.shutil,'move',side_effect=move):
            with self.assertRaises(OSError):
                installer.uninstall(self.receipt)
        self.assertNotEqual(json.loads(self.receipt.read_bytes())['status'],'uninstalled')
        progress=json.loads((self.root/'backup/uninstall-progress.json').read_bytes())
        self.assertEqual(progress['status'],'uninstalling')
        self.assertTrue(progress['registration_before_hex'])
        result=installer.uninstall(self.receipt)
        self.assertEqual(result['status'],'uninstalled')
        self.assertFalse((self.home/'skills/context-scroll').exists())
        self.assertFalse((self.home/'skills/context-monitor').exists())
        self.assertFalse(self.registration.exists())
        before=self.receipt.read_bytes()
        self.assertEqual(installer.uninstall(self.receipt)['status'],'uninstalled')
        self.assertEqual(self.receipt.read_bytes(),before)

    def test_independent_later_handler_survives_explicit_dependency_removal(self):
        self.install()
        other={'hooks':[{'type':'command','command':'python other.py','timeout':9}]}
        self.edit(lambda value:value['hooks']['Stop'].extend([copy.deepcopy(value['hooks']['Stop'][0]),other]))
        self.assert_rejected_without_changes()
        self.edit(lambda value:value['hooks']['Stop'].pop(1))
        installer.uninstall(self.receipt)
        self.assertEqual(json.loads(self.registration.read_bytes())['hooks']['Stop'],[other])


if __name__=='__main__':
    unittest.main(verbosity=2)
