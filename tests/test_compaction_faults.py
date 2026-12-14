"""SYNTHETIC events, reviews, approvals and instructions; real locks/process death."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
import uuid

import test_hooks as base
SCRIPTS, hooks = base.SCRIPTS, base.hooks


class CompactionFaultTests(unittest.TestCase):
    setUp = base.HookTests.setUp
    flush = base.HookTests.flush
    event = base.HookTests.event
    call = base.HookTests.call
    state = base.HookTests.state

    def js(self, name, value):
        p = self.root/name
        p.write_bytes(hooks.encode(value))
        return str(p)

    def begin(self, store=None):
        store = store or self.store
        return store.execute('begin', coverage_file=self.js('coverage.json', {
            'start': 'SYNTHETIC:start', 'end': 'SYNTHETIC:end',
            'previous_compaction': None, 'original_visibility': 'SYNTHETIC source'}))['batch_id']

    def marker(self, label):
        self.records.append({'type': 'compacted', 'payload': {'id': 'SYNTHETIC:'+label}})
        self.flush()

    def ack(self, batch):
        return self.store.execute('ack-interruption', batch=batch, instruction_file=self.js('instruction.json', {
            'decision': 'resume_after_compaction', 'message_ref': 'SYNTHETIC:instruction',
            'user_text': 'SYNTHETIC ONLY: continue program test, not human approval'}))

    def interruption(self):
        return hooks.read_json(self.store.interruption_path)

    def pair(self, label):
        self.turn = str(uuid.uuid4())
        self.call('PreCompact', trigger='manual'); self.marker(label)
        self.call('PostCompact', trigger='manual')
        self.call('SessionStart', source='compact', turn_id=None)

    def test_protected_begin_without_receipt_then_compaction_still_pauses(self):
        self.assertFalse((self.store.home / '.状态/runtime-receipt.json').exists())
        coverage = dict(start='SYNTHETIC:start', end='SYNTHETIC:end',
                        previous_compaction=None, original_visibility='SYNTHETIC source')
        batch = self.store.execute('begin', coverage_file=self.js('coverage.json', coverage),
                                   protect_compaction=True)['batch_id']
        self.assertTrue(hooks.read_json(self.store.state_path)['protect_compaction'])
        self.pair('protected-without-receipt')
        self.assertEqual(self.interruption()['status'], 'awaiting_user')
        with self.assertRaisesRegex(hooks.StoreError, 'Compaction interrupted'):
            self.store.execute('begin', coverage_file=self.js('coverage.json', coverage),
                               protect_compaction=True)
        self.ack(batch)

    def test_fallback_duplicate_preserves_second_ack_and_real_third_resets(self):
        batch = self.begin(); self.pair('first'); self.ack(batch)
        self.turn = str(uuid.uuid4()); key = self.turn+':manual'
        self.call('PreCompact', trigger='manual'); self.marker('second')
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.state()['post_compact'], key)
        self.ack(batch); approved = self.store.interruption_path.read_bytes()
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.store.interruption_path.read_bytes(), approved)
        self.assertEqual(self.state()['cycle'], 2)
        self.assertEqual(self.interruption()['compact_key'], key)
        self.pair('third')
        self.assertEqual(self.state()['cycle'], 3)
        self.assertEqual(self.interruption()['status'], 'awaiting_user')

    def test_marker_only_unassociated_late_post_pauses_until_new_evidence(self):
        batch = self.begin(); self.marker('first')
        self.call('SessionStart', source='compact', turn_id=None)
        key = self.interruption()['compact_key']; self.assertTrue(key.startswith('log:'))
        self.ack(batch)
        self.call('PostCompact', trigger='auto')
        self.assertTrue(self.state()['cycle_uncertain'])
        self.assertIsNone(self.state()['skip_cycle'])
        self.assertEqual(self.interruption()['status'], 'awaiting_user')
        self.assert_blocked(batch)
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertTrue(self.state()['cycle_uncertain'])
        self.assertEqual(self.state()['cycle'], 1)
        self.marker('second'); self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.state()['cycle'], 2)
        self.assertFalse(self.state()['cycle_uncertain'])
        self.assertNotEqual(self.interruption()['compact_key'], key)

    def test_new_precompact_supersedes_unpaired_old_post(self):
        batch = self.begin()
        self.call('PreCompact', trigger='auto'); self.marker('first'); self.call('PostCompact', trigger='auto')
        self.ack(batch)
        self.turn = str(uuid.uuid4()); self.call('PreCompact', trigger='auto'); self.marker('second')
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.state()['cycle'], 2)
        self.assertEqual(self.interruption()['compact_key'], self.turn+':auto')

    def test_new_post_identity_is_not_replaced_by_stale_transcript_marker(self):
        batch = self.begin(); self.pair('first'); self.ack(batch)
        # A later PostCompact can arrive before its transcript marker is visible.
        # Its new turn+trigger remains authoritative, even without a new PreCompact.
        self.turn = str(uuid.uuid4()); key = self.turn+':auto'
        self.call('PostCompact', trigger='auto')
        self.assertEqual(self.interruption()['compact_key'], key)
        self.assertEqual(self.state()['cycle'], 2)
        self.ack(batch); before = self.store.interruption_path.read_bytes()
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.store.interruption_path.read_bytes(), before)
        self.assertEqual(self.state()['cycle'], 2)

    def test_old_marker_replay_does_not_revert_new_ack(self):
        batch = self.begin(); self.pair('first'); old = list(self.records)
        self.ack(batch); self.pair('second'); self.ack(batch)
        before = self.store.interruption_path.read_bytes()
        self.records = old; self.flush()
        self.call('SessionStart', source='compact', turn_id=None, trigger='SYNTHETIC replay')
        self.assertEqual(self.store.interruption_path.read_bytes(), before)
        self.assertEqual(self.state()['cycle'], 2)

    def test_stale_pre_without_current_evidence_is_not_reused(self):
        batch = self.begin(); self.pair('first'); self.ack(batch)
        # A used pre from an old cycle is not a new completion identity.
        p = self.store.home/'.状态/reminder.json'; s = self.state()
        self.assertEqual(s['pre_compact'], s['post_compact'])
        s.update(awaiting_compact_start=False)
        p.write_bytes(hooks.encode(s)); self.records = [self.meta]; self.flush()
        out = self.call('SessionStart', source='compact', turn_id=None)
        self.assertIs(out['continue'], False)
        self.assertTrue(self.state()['cycle_uncertain'])
        self.assertEqual(self.interruption()['compact_key'], 'compact_identity_missing')

    def ready_crash(self):
        batch = self.begin()
        stage = self.root/'stage.md'; hand = self.root/'hand.md'
        stage.write_text('SYNTHETIC stage'); hand.write_text('SYNTHETIC handover')
        self.store.execute('save-candidate', batch=batch, stage=str(stage), handover=str(hand))
        self.store.execute('prepare-publication', batch=batch)
        common = {'thread_id': self.thread, 'batch_id': batch,
                  'content_hash': self.store.load()['candidates']['content_hash'], 'message_ref': 'SYNTHETIC:fixture'}
        for role in ('stage', 'handover'):
            self.store.execute('record-review', batch=batch, review_file=self.js(role+'.json', {
                **common, 'role': role, 'reviewer_id': 'SYNTHETIC:'+role, 'verdict': 'pass', 'summary': 'SYNTHETIC ONLY'}))
        self.store.execute('record-approval', batch=batch, approval_file=self.js('approval.json', {
            **common, 'scope': 'both', 'decision': 'approve', 'user_text': 'SYNTHETIC ONLY, not human approval'}))
        code = """import os,sys
sys.path.insert(0,sys.argv[1]); from store import Store
s=Store(sys.argv[2],sys.argv[3]); write=s.write
def crash(p,d):
 write(p,d)
 if p==s.state_path: os._exit(91)
s.write=crash
s.execute('publish',batch=sys.argv[4])
"""
        r = subprocess.run([sys.executable, '-B', '-c', code, str(SCRIPTS), str(self.root), self.thread, batch],
                           capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 91, r.stderr)
        self.assertEqual(self.store.load()['status'], 'published')
        self.assertEqual(hooks.read_json(self.store.journal_path)['status'], 'pending')
        return batch

    def assert_blocked(self, batch):
        for op in ('recover', 'publish', 'cancel'):
            with self.subTest(operation=op), self.assertRaises(hooks.StoreError):
                self.store.execute(op, batch=batch, reason='SYNTHETIC cannot bypass')

    def test_pending_after_state_commit_requires_ack_then_complete_once(self):
        batch = self.ready_crash(); anchor = self.store.load()['published_anchor']
        self.call('PreCompact', trigger='auto'); self.marker('pending'); self.call('PostCompact', trigger='auto')
        self.assertEqual(self.store.execute('status')['status'], 'interrupted')
        self.assert_blocked(batch); self.ack(batch)
        self.store.execute('recover', batch=batch)
        self.assertTrue(self.store.execute('recover', batch=batch)['already_recovered'])
        self.assertTrue(self.store.execute('publish', batch=batch)['already_published'])
        self.assertEqual(self.store.load()['phase_number'], 1)
        self.assertEqual(self.store.load()['published_anchor'], anchor)

    def test_pending_after_state_commit_requires_ack_then_rollback(self):
        batch = self.ready_crash(); self.marker('pending'); self.call('PostCompact', trigger='auto')
        self.assert_blocked(batch); self.ack(batch)
        self.store.execute('recover', batch=batch, mode='rollback')
        self.assertEqual(self.store.load()['phase_number'], 0)
        self.assertIsNone(self.store.load()['published_anchor'])
        self.assertFalse((self.store.home/'阶段单元/阶段-001.md').exists())
        self.assertTrue(self.store.execute('recover', batch=batch, mode='rollback')['already_recovered'])
        self.store.execute('publish', batch=batch)
        self.assertEqual(self.store.load()['phase_number'], 1)

    def test_conflicting_same_batch_journal_gets_pause_not_false_closed(self):
        batch = self.ready_crash(); j = hooks.read_json(self.store.journal_path)
        j['status'] = 'committed'; self.store.journal_path.write_bytes(hooks.encode(j))
        self.marker('conflict'); self.call('PostCompact', trigger='auto')
        self.assertEqual(self.interruption()['batch_id'], batch)
        self.assert_blocked(batch); self.ack(batch)
        with self.assertRaises(hooks.StoreError):
            self.store.execute('recover', batch=batch)

    def test_completed_batch_cannot_be_reopened_and_peer_issue_not_misattributed(self):
        batch = self.ready_crash(); self.store.execute('recover', batch=batch)
        # A different chat's active batch is not this completed publication.
        peer = hooks.Store(str(self.root), str(uuid.uuid4())); self.begin(peer)
        self.marker('after-complete'); self.call('PostCompact', trigger='auto')
        self.assertFalse(self.store.interruption_path.exists())
        with self.assertRaises(hooks.StoreError):
            self.ack(batch)
        self.begin()
        peer.execute('cancel', batch=peer.load()['batch_id'], reason='SYNTHETIC parallel chat')

    def hold(self):
        code = """import sys
sys.path.insert(0,sys.argv[1]); from store import Store
with Store(sys.argv[2],sys.argv[3]).locked():
 print('LOCKED',flush=True); sys.stdin.readline()
"""
        p = subprocess.Popen([sys.executable, '-B', '-c', code, str(SCRIPTS), str(self.root), self.thread],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.stdout.readline().strip(), b'LOCKED')
        return p

    def release(self, p):
        p.stdin.write(b'RELEASE\n'); p.stdin.flush(); _, err = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0, err)

    def timeout_event(self, event):
        cfg = self.js('config.json', self.config)
        p = self.hold(); before = self.store.state_path.read_bytes()
        start = time.monotonic()
        try:
            r = subprocess.run([sys.executable, '-B', str(SCRIPTS/'hooks.py'), '--config', cfg],
                               input=hooks.encode(event), capture_output=True, timeout=12)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIs(json.loads(r.stdout)['continue'], False)
            self.assertLess(time.monotonic()-start, 8)
            self.assertEqual(self.store.state_path.read_bytes(), before)
        finally:
            self.release(p)

    def test_real_lock_timeout_durably_pauses_and_ack_drains_before_save(self):
        batch = self.begin(); self.marker('locked')
        event = self.event('PostCompact', trigger='auto'); self.timeout_event(event)
        self.assertEqual(self.store.execute('status')['status'], 'compaction_pending')
        self.assertEqual(len(self.store.pending_compactions()), 1)
        self.assert_blocked(batch)
        self.assertEqual(self.store.execute('status')['status'], 'interrupted')
        self.ack(batch); approved = self.store.interruption_path.read_bytes()
        self.h.handle(event)
        self.assertEqual(self.store.interruption_path.read_bytes(), approved)
        self.assertEqual(self.state()['cycle'], 1)
        self.store.execute('cancel', batch=batch, reason='SYNTHETIC after ack')

    def test_sessionstart_timeout_can_be_acknowledged_directly_with_no_redelivery(self):
        batch = self.begin(); self.call('PreCompact', trigger='auto'); self.marker('fallback-locked')
        self.timeout_event(self.event('SessionStart', source='compact', turn_id=None))
        self.assertEqual(self.store.execute('status')['status'], 'compaction_pending')
        self.ack(batch)
        self.assertEqual(self.interruption()['status'], 'acknowledged')
        self.assertEqual(self.state()['cycle'], 1)
        self.store.execute('cancel', batch=batch, reason='SYNTHETIC after ack')

    def test_repeated_locked_delivery_is_one_pending_event(self):
        batch = self.begin(); self.marker('locked')
        event = self.event('PostCompact', trigger='auto')
        self.timeout_event(event); self.timeout_event(event)
        self.assertEqual(len(self.store.pending_compactions()), 1)
        self.ack(batch); self.assertEqual(self.state()['cycle'], 1)

    def test_partial_or_changed_inbox_blocks_without_overwriting_it(self):
        batch = self.begin()
        p = self.store.home/'.状态/compact-inbox'/('0'*64+'.json')
        self.store.mkdir(p.parent); p.write_bytes(b'{')
        status = self.store.execute('status')
        self.assertEqual(status['status'], 'compaction_pending')
        self.assertTrue(status['pending_compactions'][0]['error'])
        self.assert_blocked(batch)
        self.assertEqual(p.read_bytes(), b'{')

    def test_pending_status_is_read_only_and_other_chat_can_work(self):
        self.begin(); self.store.queue_compaction(self.event('PostCompact', trigger='auto'), None)
        before = {str(p): p.read_bytes() for p in self.store.home.rglob('*') if p.is_file()}
        self.assertEqual(self.store.execute('status')['status'], 'compaction_pending')
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.store.home.rglob('*') if p.is_file()})
        peer = hooks.Store(str(self.root), str(uuid.uuid4())); batch = self.begin(peer)
        peer.execute('cancel', batch=batch, reason='SYNTHETIC independent chat work')


if __name__ == '__main__':
    unittest.main(verbosity=2)
