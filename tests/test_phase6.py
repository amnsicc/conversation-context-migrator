"""Public router, explicit management and installer consequences in SYNTHETIC homes."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
import test_hooks as base
import test_compaction_faults as fault_fixtures
import router
import runtime

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('scroll_installer', ROOT/'installer/install.py')
installer = importlib.util.module_from_spec(spec); spec.loader.exec_module(installer)


class RuntimeTests(unittest.TestCase):
    setUp = base.HookTests.setUp
    flush = base.HookTests.flush
    event = base.HookTests.event
    state = base.HookTests.state
    hold = fault_fixtures.CompactionFaultTests.hold
    release = fault_fixtures.CompactionFaultTests.release

    def instruct(self):
        return {'message_ref': 'SYNTHETIC:explicit-call', 'user_text': 'SYNTHETIC enable/disable for program verification'}

    def manage(self, action):
        return runtime.manage(self.store, action, self.instruct())

    def begin(self, **kwargs):
        p = self.root/'coverage.json'
        p.write_bytes(base.hooks.encode({'start': 'SYNTHETIC:start', 'end': 'SYNTHETIC:end',
            'previous_compaction': None, 'original_visibility': 'SYNTHETIC complete source', **kwargs.pop('coverage', {})}))
        return self.store.execute('begin', coverage_file=str(p), **kwargs)['batch_id']

    def test_unused_new_and_old_chats_create_nothing(self):
        for source in ('startup', 'resume'):
            self.assertEqual(router.dispatch(self.event('SessionStart', source=source)), {})
        self.assertFalse(self.store.root.exists())

    def test_monitor_enable_disable_and_other_thread_are_independent(self):
        self.manage('on')
        router.dispatch(self.event('SessionStart', source='resume'))
        self.assertTrue(self.manage('status')['hook_observed'])
        self.assertEqual(router.dispatch(self.event('Stop', session_id=str(uuid.uuid4()))), {})
        self.manage('off'); before = self.store.home.joinpath('.状态/reminder.json').read_bytes()
        self.assertEqual(router.dispatch(self.event('SessionStart', source='resume')), {})
        self.assertEqual(self.store.home.joinpath('.状态/reminder.json').read_bytes(), before)

    def test_children_are_excluded_even_when_parent_is_monitored(self):
        self.manage('on')
        before = installer.files(self.store.home)
        self.assertEqual(router.dispatch(self.event('PostCompact', trigger='auto', agent_id='SYNTHETIC child')), {})
        self.assertEqual(installer.files(self.store.home), before)

    def test_guard_only_no_usage_reminder_and_closes_after_cancel(self):
        self.manage('arm')
        router.dispatch(self.event('PostModelRequest', status='completed', token_usage={'total_tokens': 700000}))
        batch = self.begin(protect_compaction=True)
        router.dispatch(self.event('Stop', stop_hook_active=False))
        self.assertIsNone(self.state()['used'])
        self.assertFalse(self.manage('status')['monitoring'])
        self.store.execute('cancel', batch=batch, reason='SYNTHETIC cancellation')
        self.assertFalse(self.manage('status')['protection'])
        self.assertEqual(router.dispatch(self.event('PostCompact', trigger='manual')), {})

    def test_guard_only_compaction_blocks_until_actual_instruction(self):
        self.manage('arm'); router.dispatch(self.event('SessionStart', source='resume'))
        batch = self.begin(protect_compaction=True)
        router.dispatch(self.event('PreCompact', trigger='auto'))
        output = router.dispatch(self.event('PostCompact', trigger='auto'))
        self.assertIs(output['continue'], False)
        self.manage('off')  # off never acknowledges or cancels current protected work
        with self.assertRaises(base.hooks.StoreError):
            self.store.execute('cancel', batch=batch, reason='SYNTHETIC without ack')
        p = self.root/'instruction.json'; p.write_bytes(base.hooks.encode({
            **self.instruct(), 'decision': 'resume_after_compaction'}))
        self.store.execute('ack-interruption', batch=batch, instruction_file=str(p))
        self.store.execute('cancel', batch=batch, reason='SYNTHETIC after explicit instruction')

    def test_protected_begin_does_not_require_current_receipt(self):
        for receipt in (None, {'runtime_sha256': 'SYNTHETIC stale'}):
            with self.subTest(receipt=receipt):
                if receipt:
                    self.store.write(self.store.home / '.状态/runtime-receipt.json', base.hooks.encode(receipt))
                self.manage('arm')
                self.assertFalse(self.manage('status')['hook_observed'])
                batch = self.begin(protect_compaction=True)
                self.assertTrue(self.store.load()['protect_compaction'])
                self.store.execute('cancel', batch=batch, reason='SYNTHETIC completed test')

    def test_bootstrap_still_requires_scope(self):
        with self.assertRaises(base.hooks.StoreError):
            self.begin(coverage={'mode': 'bootstrap'})
        batch = self.begin(coverage={'mode': 'bootstrap', 'history_sources': ['SYNTHETIC inherited summary'],
            'known_gaps': ['SYNTHETIC earlier raw dialogue unavailable'], 'scope_confirmation': self.instruct()})
        self.assertEqual(self.store.load()['coverage']['mode'], 'bootstrap')
        self.assertEqual(self.store.load()['batch_id'], batch)

    def test_exact_controls_can_reach_model_at_high_occupancy(self):
        self.manage('on'); path, s = self.store.reminder_state(); s['used'] = 700000
        self.store.write(path, base.hooks.encode(s))
        for prompt in ('$context-monitor', '$context-monitor 关闭', '$context-monitor 状态',
                       '$context-monitor 本周期跳过', '$context-scroll', '$context-scroll 整理',
                       '$context-scroll 处理中断'):
            result = router.dispatch(self.event('UserPromptSubmit', prompt=prompt))
            self.assertNotEqual(result.get('decision'), 'block', prompt)
        result = router.dispatch(self.event('UserPromptSubmit', prompt='SYNTHETIC quoted "$context-monitor 关闭"'))
        self.assertEqual(result['decision'], 'block')

    def test_skip_resets_next_compaction_and_monitor_reenable_clears_skip(self):
        self.manage('on'); router.dispatch(self.event('SessionStart', source='startup'))
        self.manage('skip'); self.assertEqual(self.state()['skip_cycle'], 0)
        router.dispatch(self.event('PostCompact', trigger='manual'))
        self.assertIsNone(self.state()['skip_cycle']); self.assertEqual(self.state()['cycle'], 1)
        self.manage('skip'); self.manage('off'); self.manage('on')
        self.assertIsNone(self.state()['skip_cycle'])

    def test_status_unused_is_read_only_and_instruction_is_required(self):
        self.assertFalse(runtime.manage(self.store, 'status')['monitoring'])
        self.assertFalse(self.store.root.exists())
        with self.assertRaises(base.hooks.StoreError):
            runtime.manage(self.store, 'on', {})

    def test_public_router_lock_timeout_keeps_guard_pause_after_monitor_off(self):
        self.manage('arm'); router.dispatch(self.event('SessionStart',source='resume'))
        batch = self.begin(protect_compaction=True)
        holder = self.hold()
        try:
            r = subprocess.run([sys.executable, '-B', str(base.SCRIPTS/'router.py')],
                input=base.hooks.encode(self.event('PostCompact',trigger='auto')),capture_output=True,timeout=12)
            self.assertIs(json.loads(r.stdout)['continue'],False)
        finally:
            self.release(holder)
        self.assertEqual(self.store.execute('status')['status'],'compaction_pending')
        self.manage('off')
        with self.assertRaises(base.hooks.StoreError):
            self.store.execute('cancel',batch=batch,reason='SYNTHETIC cannot bypass public guard')

    def test_preflight_unknown_pause_has_explicit_resolve_path(self):
        self.manage('arm')
        router.dispatch(self.event('SessionStart',source='compact',turn_id=None))
        with self.assertRaises(base.hooks.StoreError):
            self.begin(protect_compaction=True)
        self.manage('resolve')
        batch = self.begin(protect_compaction=True)
        self.assertTrue(self.store.load()['protect_compaction'])
        self.store.execute('cancel',batch=batch,reason='SYNTHETIC resolved preflight')


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='scroll-install-')
        self.addCleanup(self.temp.cleanup); self.root = Path(self.temp.name)
        self.home = self.root/'home'; self.home.mkdir()

    def test_install_preserves_handlers_and_uninstall_restores_exact_bytes(self):
        path = self.home/'hooks.json'; original = b'{"hooks":{"Stop":[{"sentinel":"SYNTHETIC other"}]}}\r\n'
        path.write_bytes(original)
        receipt = installer.install(self.home, self.root/'backup')
        self.assertEqual(json.loads(path.read_bytes())['hooks']['Stop'][0]['sentinel'], 'SYNTHETIC other')
        self.assertTrue((self.home/'skills/context-monitor/SKILL.md').exists())
        self.assertEqual(installer.files(ROOT/'skill/context-scroll'), receipt['skills']['context-scroll']['hashes'])
        installer.uninstall(self.root/'backup/installation.json')
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.home/'skills/context-scroll').exists())

    def test_uninstall_preserves_later_handlers_and_refuses_changed_skill(self):
        installer.install(self.home, self.root/'backup')
        path = self.home/'hooks.json'; value = json.loads(path.read_bytes())
        value['hooks']['Stop'].append({'sentinel': 'SYNTHETIC later handler'})
        path.write_bytes(base.hooks.encode(value))
        skill = self.home/'skills/context-scroll/SKILL.md'; original = skill.read_bytes(); skill.write_bytes(b'external edit')
        with self.assertRaises(base.hooks.StoreError):
            installer.uninstall(self.root/'backup/installation.json')
        self.assertEqual(json.loads(path.read_bytes()), value)
        skill.write_bytes(original); installer.uninstall(self.root/'backup/installation.json')
        self.assertEqual(json.loads(path.read_bytes())['hooks']['Stop'], [{'sentinel': 'SYNTHETIC later handler'}])

    def test_install_refuses_existing_skill(self):
        p = self.home/'skills/context-scroll'; p.mkdir(parents=True); (p/'SKILL.md').write_text('SYNTHETIC keep')
        with self.assertRaises(base.hooks.StoreError):
            installer.install(self.home, self.root/'backup')
        self.assertEqual((p/'SKILL.md').read_text(), 'SYNTHETIC keep')

    def test_installed_monitor_and_public_router_are_executable(self):
        installer.install(self.home, self.root/'backup')
        script = self.home/'skills/context-scroll/scripts/runtime.py'
        project = self.root/'project'; project.mkdir(); thread = str(uuid.uuid4())
        r = subprocess.run([sys.executable, '-B', str(script), '--project', str(project), '--thread', thread, 'status'], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(json.loads(r.stdout)['monitoring'])

if __name__ == '__main__':
    unittest.main(verbosity=2)
