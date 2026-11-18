"""SYNTHETIC ack/skip/events. Receipt equality is not proof of compaction identity."""
import json
import unittest
import uuid
import test_compaction_faults as fixtures

hooks = fixtures.hooks

class IdentityEvidenceTests(unittest.TestCase):
    setUp = fixtures.CompactionFaultTests.setUp
    flush = fixtures.CompactionFaultTests.flush
    event = fixtures.CompactionFaultTests.event
    call = fixtures.CompactionFaultTests.call
    state = fixtures.CompactionFaultTests.state
    js = fixtures.CompactionFaultTests.js
    begin = fixtures.CompactionFaultTests.begin
    marker = fixtures.CompactionFaultTests.marker
    ack = fixtures.CompactionFaultTests.ack
    pair = fixtures.CompactionFaultTests.pair
    interruption = fixtures.CompactionFaultTests.interruption
    assert_blocked = fixtures.CompactionFaultTests.assert_blocked

    def skip(self):
        # Exact production control, submitted only as a SYNTHETIC program event.
        self.call('UserPromptSubmit', prompt=hooks.SKIP)
        self.assertEqual(self.state()['skip_cycle'], self.state()['cycle'])

    def unknown(self, batch):
        self.assertTrue(self.state()['cycle_uncertain'])
        self.assertIsNone(self.state()['skip_cycle'])
        self.assertEqual(self.interruption()['status'], 'awaiting_user')
        self.assert_blocked(batch)

    def start_marker_only(self):
        batch = self.begin(); self.marker('SYNTHETIC first')
        self.call('SessionStart', source='compact', turn_id=None)
        self.ack(batch); self.skip()
        return batch

    def test_marker_only_plus_unassociated_post_cannot_inherit_skip_or_ack(self):
        batch = self.start_marker_only(); old_key = self.state()['post_compact']
        self.turn = str(uuid.uuid4()); self.call('PostCompact', trigger='auto')
        self.unknown(batch)
        self.assertEqual(self.state()['cycle'], 1)
        self.assertEqual(self.state()['post_compact'], old_key)  # no invented new identity/count
        self.ack(batch); self.store.execute('cancel', batch=batch, reason='SYNTHETIC explicit handling')

    def test_missing_identity_after_different_root_task_gets_new_pause(self):
        batch = self.begin(); pauses = []
        for number in range(2):
            turn = str(uuid.uuid4())
            self.records.append({'type': 'event_msg', 'payload': {'type': 'task_started',
                'turn_id': turn, 'root_turn_id': turn}}); self.flush()
            self.call('SessionStart', source='compact', turn_id=None)
            self.unknown(batch); pauses.append(self.interruption()['pause_notification'])
            self.ack(batch); self.skip()
        self.assertNotEqual(*pauses)
        self.assertEqual(self.state()['cycle'], 0)

    def test_identical_missing_input_without_context_cannot_reuse_old_receipt(self):
        batch = self.begin()
        self.call('SessionStart', source='compact', turn_id=None)
        first_pause = self.interruption()['pause_notification']
        self.ack(batch); self.skip()
        output = self.call('SessionStart', source='compact', turn_id=None)
        self.assertIn('无法核定', output['stopReason'])
        self.unknown(batch)
        self.assertNotEqual(self.interruption()['pause_notification'], first_pause)
        self.ack(batch); self.store.execute('cancel', batch=batch, reason='SYNTHETIC explicit handling')

    def test_proven_post_and_marker_duplicates_preserve_current_ack_and_skip(self):
        batch = self.begin(); self.pair('known'); self.ack(batch); self.skip()
        before = self.store.interruption_path.read_bytes()
        self.call('PostCompact', trigger='manual')
        self.call('SessionStart', source='compact', turn_id=None)
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.store.interruption_path.read_bytes(), before)
        self.assertFalse(self.state()['cycle_uncertain'])
        self.assertEqual(self.state()['skip_cycle'], 1)
        self.assertEqual(self.state()['cycle'], 1)

    def test_pre_bound_fallback_and_late_post_preserve_ack_and_skip(self):
        batch = self.begin(); self.call('PreCompact', trigger='auto'); self.marker('SYNTHETIC fallback')
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.state()['post_compact'], self.turn+':auto')
        self.ack(batch); self.skip(); before = self.store.interruption_path.read_bytes()
        self.call('PostCompact', trigger='auto')
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.store.interruption_path.read_bytes(), before)
        self.assertEqual(self.state()['cycle'], 1)
        self.assertEqual(self.state()['skip_cycle'], 1)

    def test_unresolved_post_receipt_cannot_bypass_a_later_pause(self):
        batch = self.start_marker_only(); self.turn = str(uuid.uuid4())
        self.call('PostCompact', trigger='auto'); self.unknown(batch)
        first_pause = self.interruption()['pause_notification']
        self.ack(batch); self.skip()
        self.call('PostCompact', trigger='auto'); self.unknown(batch)
        self.assertNotEqual(self.interruption()['pause_notification'], first_pause)

    def test_fresh_pre_post_after_uncertain_event_can_resolve_and_resume(self):
        batch = self.start_marker_only(); self.turn = str(uuid.uuid4())
        self.call('PostCompact', trigger='auto'); self.unknown(batch)
        self.call('PreCompact', trigger='auto'); self.marker('SYNTHETIC reliable second')
        self.call('PostCompact', trigger='auto')
        self.assertFalse(self.state()['cycle_uncertain'])
        self.assertEqual(self.state()['cycle'], 2)
        self.assertEqual(self.interruption()['compact_key'], self.turn+':auto')
        self.assert_blocked(batch); self.ack(batch)
        before = self.store.interruption_path.read_bytes()
        self.call('PostCompact', trigger='auto'); self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.store.interruption_path.read_bytes(), before)
        self.store.execute('cancel', batch=batch, reason='SYNTHETIC resolved')

    def test_known_old_marker_does_not_erase_unknown_pause_or_reopen_its_ack(self):
        batch = self.start_marker_only(); self.turn = str(uuid.uuid4())
        self.call('PostCompact', trigger='auto'); self.unknown(batch)
        pause = self.store.interruption_path.read_bytes()
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.store.interruption_path.read_bytes(), pause)
        self.ack(batch); before = self.store.interruption_path.read_bytes()
        self.call('SessionStart', source='compact', turn_id=None)
        self.assertEqual(self.store.interruption_path.read_bytes(), before)

    def test_delivery_receipts_do_not_claim_random_delivery_ids_are_compaction_ids(self):
        batch = self.begin()
        self.call('SessionStart', source='compact', turn_id=None); self.unknown(batch)
        inbox = list((self.store.home/'.状态/compact-inbox').glob('*.json'))
        self.assertEqual(len(inbox), 1)
        notification = json.loads(inbox[0].read_bytes())
        self.assertIn('delivery_id', notification)
        receipt = hooks.read_json(self.store.home/'.状态/compact-receipts'/inbox[0].name)
        self.assertIs(receipt['identity_known'], False)
        self.assertEqual(self.interruption()['compact_key'], 'compact_identity_missing')
        self.assertEqual(self.state()['compactions'], [])

    def test_identity_poor_post_can_be_acknowledged_and_followed_by_reliable_event(self):
        batch = self.begin()
        self.call('PostCompact', trigger='auto', turn_id=None); self.unknown(batch)
        first = self.interruption()['pause_notification']
        self.ack(batch); self.skip()
        self.call('PostCompact', trigger='auto', turn_id=None); self.unknown(batch)
        self.assertNotEqual(self.interruption()['pause_notification'], first)
        self.ack(batch)
        self.call('PreCompact', trigger='auto'); self.marker('SYNTHETIC reliable first')
        self.call('PostCompact', trigger='auto')
        self.assertFalse(self.state()['cycle_uncertain'])
        self.assertEqual(self.state()['cycle'], 1)
        self.ack(batch); self.store.execute('cancel', batch=batch, reason='SYNTHETIC explicit handling')

if __name__ == '__main__':
    unittest.main(verbosity=2)
