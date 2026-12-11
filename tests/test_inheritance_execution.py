"""SYNTHETIC source publication and execution using isolated projects."""
import json
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
import inheritance as api
import test_store as base
from test_catalog_publication import FusionCase
from s2_fixture import read, request
from store import Store, encode, digest


class ExecutionTests(FusionCase):
    def setUp(self):
        super().setUp()
        self.begin()
        self.approved('允许段')
        self.cli('publish', '--batch', self.batch)
        source = self.t.store
        self.unit = source.home / '接手单元.md'
        receiver = base.StoreTests('test_status_does_not_create_unused_archive')
        receiver.setUp()
        self.addCleanup(receiver.doCleanups)
        self.receiver = Store(str(receiver.project), '00000000-0000-4000-8000-000000000104')
        self.root = receiver.root / 'site'
        q = request(receiver.project, self.unit)
        q['host_thread'] = q['context']['thread_id'] = self.receiver.thread
        self.context = q['context']
        overview = api.create_preflight(q, self.root)
        cursor = overview['first_cursor']
        while cursor:
            page = api.read_metadata_page(self.root, cursor)
            api.acknowledge_page(self.root, dict(preflight_hash=page['preflight_hash'], page_id=page['page_id'],
                                              processed=True, instruction_ref='SYNTHETIC:ack'))
            cursor = page['next_cursor']
        frozen, checksum = api._load(self.root)
        self.key = frozen['discovery']['entry_ids'][0]
        tier = dict(unit_reads=[read(self.key, 'lines', start=1, end=1)], material_entries=[])
        tiers = api.save_tiers(self.root, dict(preflight_hash=checksum, tiers=dict.fromkeys(api.TIERS, tier)))
        self.choice = dict(preflight_hash=checksum, tiers_hash=tiers['tiers_hash'], tier='recommended',
                           instruction_ref='SYNTHETIC:select', user_text='SYNTHETIC only first line')
        self.plan = api.select_scope(self.root, self.choice, self.context)

    def fetch(self, **overrides):
        return api.read_selected(self.root, self.plan['selection_id'], self.key, dict(self.context, **overrides))

    def confirm(self, result, **overrides):
        actual = dict(message_ref=self.choice['instruction_ref'], user_text=self.choice['user_text'],
                      origin_agent='SYNTHETIC-reader', complete=True, tool_ref='SYNTHETIC:output',
                      delivered_hash=result['delivered_hash'], end_token=result['z_end_token'])
        return api.record_read(self.receiver, result['receipt_file'], 'SYNTHETIC-event', dict(actual, **overrides))

    def test_selected_section_only_is_delivered_and_recorded(self):
        result = self.fetch()
        self.assertIn('允许段', result['text'])
        self.assertNotIn('second line', result['text'])
        self.assertFalse(self.receiver.event_path('SYNTHETIC-event').exists())
        with self.assertRaises(api.Conflict):
            self.confirm(result, complete=False)
        with self.assertRaises(api.Conflict):
            self.confirm(result, end_token='truncated')
        self.confirm(result)
        event = json.loads(self.receiver.event_path('SYNTHETIC-event').read_bytes())
        self.assertEqual(event['actual_range'], dict(kind='lines', start=1, end=1))
        self.assertEqual(event['read_mode'], 'direct_text')
        self.assertTrue(self.confirm(result)['already_recorded'])
        self.assertNotIn('text', self.fetch())
        status = api.preflight_status(self.root)
        self.assertEqual(status['events_recorded'], 1)
        self.assertEqual(status['current_visibility'], 'unknown')

    def test_budget_scope_and_version(self):
        for override in (dict(model='other'), dict(intent='other'), dict(compacted=True),
                         dict(read_option=dict(mode='text', range=dict(kind='full')))):
            with self.assertRaises(api.Conflict):
                self.fetch(**override)
        blocked = self.fetch(window_tokens=10)
        self.assertEqual(blocked['status'], 'needs_decision')
        self.assertNotIn('text', blocked)
        self.unit.write_bytes(b'changed')
        with self.assertRaises(api.Conflict):
            self.fetch()

    def test_failed_registration_reuses_confirmed_ticket(self):
        result = self.fetch()
        with patch.object(self.receiver, 'commit_inheritance', side_effect=OSError('SYNTHETIC fault')):
            with self.assertRaises(OSError):
                self.confirm(result)
        self.assertEqual(self.fetch()['status'], 'confirmed')
        self.assertEqual(self.confirm(result)['status'], 'recorded')

    def test_changed_selection_cannot_expand_read(self):
        path = self.root / (self.plan['selection_id'] + '.selection.json')
        changed = json.loads(path.read_bytes())
        changed['resolved_items'][0]['read_option']['range']['end'] = 2
        path.write_bytes(encode(changed))
        with self.assertRaises(api.Conflict):
            self.fetch()

    def test_partial_delivery_retry_and_replaced_selection(self):
        first = self.fetch()
        retry = self.fetch(retry_ref='SYNTHETIC: incomplete result')
        with self.assertRaises(api.Conflict):
            self.confirm(first)
        self.confirm(retry)
        self.assertEqual(self.fetch()['status'], 'recorded')
        with self.assertRaises(api.Conflict):
            self.fetch(retry_ref='SYNTHETIC: registration already complete')
        changed = api.select_scope(self.root, self.choice, self.context)
        self.assertNotEqual(changed['selection_id'], self.plan['selection_id'])
        with self.assertRaises(api.Conflict):
            self.fetch()

    def test_delegated_summary_requires_real_payload_and_separate_origin(self):
        frozen, checksum = api._load(self.root)
        row = read(self.key, 'lines', start=1, end=1)
        row['read_option']['mode'] = 'delegate_summary'
        tiers = api.save_tiers(self.root, dict(preflight_hash=checksum, tiers=dict.fromkeys(
            api.TIERS, dict(unit_reads=[row], material_entries=[]))))
        self.choice['tiers_hash'] = tiers['tiers_hash']
        decision = api.select_scope(self.root, self.choice, self.context)
        self.choice['risk_acceptance'] = dict(preflight_hash=checksum, scope_hash=decision['scope_hash'],
            unknown_items=decision['budget']['unknown_items'], user_text='SYNTHETIC accept unknown',
            instruction_ref='SYNTHETIC:risk')
        self.plan = api.select_scope(self.root, self.choice, self.context)
        blocked = self.fetch(window_tokens=500)
        self.assertEqual(blocked['status'], 'needs_decision')
        tool = self.fetch()
        self.assertEqual(tool['status'], 'tool_required')
        self.assertNotIn('text', tool)
        payload = self.root / 'summary.txt'
        payload.write_bytes(b'SYNTHETIC summary only')
        tool['delivered_hash'] = digest(payload.read_bytes())
        self.confirm(tool, delegate_id='SYNTHETIC-subreader', payload_path=str(payload),
                     limitations='SYNTHETIC only first line', actual_range=row['read_option']['range'])
        event = json.loads(self.receiver.event_path('SYNTHETIC-event').read_bytes())
        self.assertEqual(event['read_mode'], 'delegate_summary')
        self.assertEqual(event['delegation']['source_range'], row['read_option']['range'])
