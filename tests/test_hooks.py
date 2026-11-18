"""Root identity, usage, cycle and stop behavior; synthetic event replay only."""
import importlib.util
import json
from pathlib import Path
import sys
import subprocess
import os
import tempfile
import unittest
import uuid

SCRIPTS = Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'
sys.path.insert(0, str(SCRIPTS))
import hooks


class HookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='scroll-hook-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.thread = str(uuid.uuid4())
        self.turn = str(uuid.uuid4())
        self.transcript = self.root / 'transcript.jsonl'
        self.meta = {'type': 'session_meta', 'payload': {'id': self.thread, 'source': 'exec', 'cwd': str(self.root)}}
        self.records = [self.meta]
        self.flush()
        self.config = {'schema_version': '0.1', 'enabled': True, 'manual_resend': True,
                       'project': str(self.root), 'threads': [self.thread]}
        self.h = hooks.Hooks(self.config)
        self.store = hooks.Store(str(self.root), self.thread)

    def flush(self):
        self.transcript.write_text(''.join(json.dumps(r) + '\n' for r in self.records), encoding='utf-8')

    def event(self, name, **values):
        return {'hook_event_name': name, 'session_id': self.thread, 'cwd': str(self.root),
                'transcript_path': str(self.transcript), 'turn_id': self.turn, 'model': 'synthetic', **values}

    def call(self, name, **values):
        return self.h.handle(self.event(name, **values))

    def state(self):
        return hooks.read_json(self.store.home / '.状态/reminder.json')

    def usage(self, used, window=760000):
        self.records += [{'type': 'token_usage_record', 'payload': {'turn_id': self.turn,
                            'root_turn_id': self.turn, 'thread_id': self.thread, 'model': 'synthetic', 'usage': {'total_tokens': used}}},
                         {'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {
                             'last_token_usage': {'total_tokens': used}, 'model_context_window': window}}}]
        self.flush()
        self.call('PreModelRequest')
        return self.call('PostModelRequest', status='completed', token_usage={'total_tokens': used})

    def test_disabled_and_foreign_threads_create_no_archive(self):
        self.config['enabled'] = False
        self.assertEqual(hooks.Hooks(self.config).handle(self.event('Stop')), {})
        self.assertFalse(self.store.root.exists())
        self.config['enabled'] = True
        self.assertEqual(self.call('Stop', session_id=str(uuid.uuid4())), {})
        self.assertFalse(self.store.root.exists())

    def test_subagent_with_parent_session_id_ignored(self):
        self.meta['payload']['source'] = {'subagent': {'agent_path': '/root/child'}}
        self.flush()
        self.assertEqual(self.call('PostModelRequest', status='completed', token_usage={'total_tokens': 500000}), {})
        self.assertFalse(self.store.root.exists())

    def test_mismatching_metadata_id_and_explicit_agent_ignored(self):
        self.assertEqual(self.call('Stop', agent_id='child'), {})
        self.meta['payload']['id'] = str(uuid.uuid4()); self.flush()
        self.assertEqual(self.call('Stop'), {})
        self.assertFalse(self.store.root.exists())

    def test_prepare_threshold_once_and_no_continuation_loop(self):
        self.usage(399999)
        self.assertEqual(self.call('Stop', stop_hook_active=False), {})
        self.usage(400000)
        output = self.call('Stop', stop_hook_active=False)
        self.assertEqual(output['decision'], 'block'); self.assertIn('准备线', output['reason'])
        self.assertEqual(self.call('UserPromptSubmit', prompt=output['reason']), {})
        self.assertEqual(self.call('Stop', stop_hook_active=True), {})
        self.assertEqual(self.call('Stop', stop_hook_active=False), {})

    def test_organize_threshold_blocks_and_preserves_text_with_resend_notice(self):
        self.usage(475000); self.call('Stop', stop_hook_active=False)
        output = self.call('UserPromptSubmit', prompt='原工作请求，带图片')
        self.assertEqual(output['decision'], 'block')
        self.assertIn('重新发送原文字和附件', output['reason'])
        saved = hooks.read_json(self.store.home / '.状态/blocked' / (self.turn + '.json'))
        self.assertEqual(saved['prompt'], '原工作请求，带图片')
        self.assertIn('not supplied', saved['attachments'])

    def test_skip_only_current_cycle_and_reset_compact_pair_idempotent(self):
        self.usage(500000)
        self.call('UserPromptSubmit', prompt=hooks.SKIP)
        self.assertEqual(self.call('UserPromptSubmit', prompt='继续原业务'), {})
        self.call('PreCompact', trigger='manual')
        post = self.call('PostCompact', trigger='manual')
        self.assertIs(post['continue'], False)
        self.assertEqual(self.state()['cycle'], 1)
        self.call('SessionStart', source='compact', turn_id=None)
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.state()['cycle'], 1)
        self.assertIsNone(self.state()['skip_cycle'])
        self.turn = str(uuid.uuid4()); self.usage(475000)
        self.assertEqual(self.call('UserPromptSubmit', prompt='新周期业务')['decision'], 'block')

    def test_normal_usage_drop_is_not_compaction(self):
        self.usage(500000); self.call('UserPromptSubmit', prompt=hooks.SKIP)
        self.usage(10000)
        self.assertEqual(self.state()['cycle'], 0)
        self.assertEqual(self.state()['skip_cycle'], 0)

    def test_exact_controls_pass_but_quoted_examples_do_not_bypass(self):
        self.usage(475000)
        for control in (hooks.START, hooks.STATUS, '/compact'):
            self.assertEqual(self.call('UserPromptSubmit', prompt=control), {})
        self.assertEqual(self.call('UserPromptSubmit', prompt='请执行别的事情，示例是“' + hooks.START + '”')['decision'], 'block')

    def test_health_initial_missing_then_real_window_and_50k_step(self):
        self.assertIn('读数暂缺', self.call('SessionStart', source='startup')['systemMessage'])
        self.usage(100000)
        self.assertIsNone(self.state()['health_warning']); self.assertIsNone(self.state()['notice'])
        self.usage(149999); self.assertEqual(self.state()['health_at'], 100000)
        self.usage(150000); self.assertEqual(self.state()['health_at'], 150000)
        self.usage(150001, window=475000)
        self.assertIn('偏小', self.state()['health_warning'])

    def test_failed_missing_and_stale_post_events_do_not_replace_valid_usage(self):
        self.usage(420000)
        self.call('PostModelRequest', status='failed', token_usage=None)
        self.assertEqual(self.state()['used'], 420000)
        self.call('PostModelRequest', status='completed', token_usage={'total_tokens': True})
        self.assertEqual(self.state()['used'], 420000)
        self.call('PostModelRequest', turn_id=str(uuid.uuid4()), status='completed', token_usage={'total_tokens': 600000})
        self.assertEqual(self.state()['used'], 420000)

    def test_usage_adapter_does_not_cross_compaction_or_task_boundary(self):
        self.usage(420000)
        self.records += [{'type': 'compacted', 'payload': {}, 'timestamp': 'synthetic'}]
        self.flush()
        self.assertIsNone(hooks.recent_usage(hooks.tail_records(self.transcript), self.turn))
        self.records += [{'type': 'event_msg', 'payload': {'type': 'task_started'}}]; self.flush()
        self.assertIsNone(hooks.recent_usage(hooks.tail_records(self.transcript), self.turn))

    def test_resume_state_and_different_thread_isolation(self):
        self.usage(500000); self.call('UserPromptSubmit', prompt=hooks.SKIP)
        another = hooks.Hooks(dict(self.config)); another.handle(self.event('SessionStart', source='resume'))
        self.assertEqual(self.state()['skip_cycle'], 0)
        self.assertEqual(self.state()['cycle'], 0)

    def test_interruption_blocks_store_until_actual_instruction_recorded(self):
        coverage = self.root / 'coverage.json'; coverage.write_bytes(hooks.encode({
            'start': 'synthetic:start', 'end': 'synthetic:end', 'previous_compaction': None, 'original_visibility': 'synthetic'}))
        batch = self.store.execute('begin', coverage_file=str(coverage))['batch_id']
        self.call('PreCompact', trigger='auto'); self.call('PostCompact', trigger='auto')
        self.assertEqual(self.store.execute('status')['status'], 'interrupted')
        with self.assertRaises(hooks.StoreError):
            self.store.execute('cancel', batch=batch, reason='not enough to bypass interruption')
        instruction = self.root / 'instruction.json'; instruction.write_bytes(hooks.encode({
            'decision': 'resume_after_compaction', 'message_ref': 'SYNTHETIC:instruction', 'user_text': 'SYNTHETIC continue'}))
        self.store.execute('ack-interruption', batch=batch, instruction_file=str(instruction))
        self.assertEqual(self.store.execute('status')['status'], 'drafting')
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(hooks.read_json(self.store.interruption_path)['status'], 'acknowledged')

    def test_ack_without_instruction_does_not_clear_interruption(self):
        coverage = self.root / 'coverage.json'; coverage.write_bytes(hooks.encode({
            'start': 'a', 'end': 'b', 'previous_compaction': None, 'original_visibility': 'synthetic'}))
        batch = self.store.execute('begin', coverage_file=str(coverage))['batch_id']
        self.call('PreCompact', trigger='auto'); self.call('PostCompact', trigger='auto')
        bad = self.root / 'bad.json'; bad.write_text('{}')
        with self.assertRaises(hooks.StoreError):
            self.store.execute('ack-interruption', batch=batch, instruction_file=str(bad))
        self.assertEqual(self.store.execute('status')['status'], 'interrupted')

    def test_unknown_root_turn_cannot_inject_child_usage(self):
        self.call('PostModelRequest', status='completed', token_usage={'total_tokens': 700000})
        self.assertIsNone(self.state()['used'])
        self.records += [{'type': 'turn_context', 'payload': {'turn_id': self.turn, 'root_turn_id': str(uuid.uuid4())}}]
        self.flush()
        self.call('PostModelRequest', status='completed', token_usage={'total_tokens': 700000})
        self.assertIsNone(self.state()['used'])

    def test_blocked_turn_is_not_silently_overwritten(self):
        self.usage(500000)
        self.call('UserPromptSubmit', prompt='original')
        path = self.store.home / '.状态/blocked' / (self.turn + '.json')
        original = path.read_bytes()
        with self.assertRaises(hooks.StoreError):
            self.call('UserPromptSubmit', prompt='changed under same turn')
        self.assertEqual(path.read_bytes(), original)

    def test_startup_can_read_last_completed_usage_before_new_task_start(self):
        self.usage(500000)
        self.records += [{'type': 'event_msg', 'payload': {'type': 'task_started'}}]; self.flush()
        previous = hooks.recent_usage(hooks.tail_records(self.transcript), session=self.thread)
        self.assertEqual(previous['used'], 500000)
        self.assertIsNone(hooks.recent_usage(hooks.tail_records(self.transcript), self.turn, self.thread))

    def test_missing_compact_identity_stops_and_does_not_reuse_old_skip(self):
        self.usage(500000); self.call('UserPromptSubmit', prompt=hooks.SKIP)
        result = self.call('SessionStart', source='compact', turn_id=None)
        self.assertIs(result['continue'], False)
        self.assertIsNone(self.state()['skip_cycle'])
        self.assertIsNone(self.state()['window'])
        self.assertEqual(self.call('UserPromptSubmit', prompt='new work')['decision'], 'block')

    def test_completed_missing_usage_queues_diagnostic_without_fake_new_count(self):
        self.usage(100000)
        self.call('PostModelRequest', status='completed', token_usage=None)
        self.assertEqual(self.state()['used'], 100000)
        self.assertIn('缺少有效占用', self.state()['notice'])

    def test_test_thresholds_do_not_override_production_without_test_flag(self):
        config = {**self.config, 'test_limits': {'prepare': 1, 'organize': 2, 'health_step': 1, 'minimum_window': 1}}
        self.assertEqual(hooks.Hooks(config).limits['organize'], 475000)
        with self.assertRaises(hooks.StoreError):
            hooks.Hooks({**config, 'manual_resend': False})

    def test_preview_is_inactive_and_quoted_command_runs_without_installing(self):
        output = self.root / "preview O'Brien $literal"
        r = subprocess.run([sys.executable, '-B', str(SCRIPTS/'prepare_hooks.py'), '--project', str(self.root),
                            '--thread', self.thread, '--output', str(output)], capture_output=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        config = hooks.read_json(output/'context-scroll-hook.json')
        self.assertFalse(config['enabled'])
        self.assertFalse((self.root/'.codex/hooks.json').exists())
        self.assertFalse(self.store.root.exists())
        preview = hooks.read_json(output/'hooks-preview.json')
        command = preview['hooks']['Stop'][0]['hooks'][0]['command']
        invocation = ['powershell', '-NoProfile', '-NonInteractive', '-Command', command] if os.name == 'nt' else ['sh', '-c', command]
        r = subprocess.run(invocation, input=hooks.encode(self.event('Stop')), capture_output=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {})
        self.assertFalse(self.store.root.exists())

    def test_runtime_corrupt_state_reports_stop_instead_of_auto_repair(self):
        self.call('SessionStart', source='startup')
        path = self.store.home / '.状态/reminder.json'
        path.write_bytes(b'{')
        config = self.root/'config.json'; config.write_bytes(hooks.encode(self.config))
        r = subprocess.run([sys.executable, '-B', str(SCRIPTS/'hooks.py'), '--config', str(config)],
                           input=hooks.encode(self.event('PostCompact', trigger='auto')), capture_output=True, timeout=10)
        self.assertEqual(r.returncode, 0)
        self.assertIs(json.loads(r.stdout)['continue'], False)
        self.assertEqual(path.read_bytes(), b'{')

    def test_changed_model_does_not_reuse_old_model_window_at_resume(self):
        self.usage(100000)
        self.call('SessionStart', source='resume', model='different-model')
        self.assertIsNone(self.state()['window'])
        self.assertIn('读数暂缺', self.state()['health_warning'])

    def test_stop_missing_fresh_window_invalidates_cache_and_warns_once(self):
        self.usage(100000)
        self.records += [{'type': 'event_msg', 'payload': {'type': 'task_started'}}]; self.flush()
        output = self.call('Stop', stop_hook_active=False)
        self.assertIn('读数暂缺', output['reason'])
        self.assertIsNone(self.state()['window'])
        self.assertEqual(self.call('Stop', stop_hook_active=False), {})


if __name__ == '__main__':
    unittest.main(verbosity=2)
