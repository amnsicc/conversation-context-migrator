"""SYNTHETIC deliveries and range authorizations in disposable projects."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from test_catalog_publication import FusionCase
import test_store as base


class InheritanceEventTests(FusionCase):
    def receipt(self, source, suffix='1', actual=None):
        path = source.home / '接手单元.md'
        c = json.loads((source.root / '.状态/catalog.json').read_text(encoding='utf-8'))
        chat = next(chat for chat in c['chats'] if chat['thread_id'] == source.thread)
        actual = actual or dict(kind='lines', start=1, end=1)
        body = path.read_bytes()
        sha = hashlib.sha256(body).hexdigest()
        selected = b''.join(body.splitlines(keepends=True)[actual['start'] - 1:actual['end']])
        instruction = dict(message_ref='SYNTHETIC:user:' + suffix, user_text='SYNTHETIC read first line')
        receipt = dict(receipt_id='SYNTHETIC-receipt-' + suffix, preflight_id='SYNTHETIC-preflight',
                       selection_hash='1' * 64, source_chat_key=chat['chat_key'],
                       source_unit_id=chat['handover']['unit_id'], source_project_root=str(source.project),
                       source_path=str(path), source_sha256=sha, actual_range=actual, read_mode='direct_text',
                       delivered_hash=hashlib.sha256(selected).hexdigest(), delivered_at='2026-11-18T00:00:00Z', origin_agent='SYNTHETIC-agent')
        delivery = self.t.jsonfile('delivery-' + suffix + '.json',
                                   dict(schema_version='delivery-1', receipt=receipt.copy(),
                                        receiver_thread=self.t.thread, receiver_project=str(self.t.project),
                                        approved_range=dict(kind='lines', start=1, end=1),
                                        instruction_ref=instruction['message_ref']))
        receipt['delivery_ref'] = delivery
        return receipt, instruction

    def fixture_source(self):
        original = self.t
        peer = base.StoreTests('test_status_does_not_create_unused_archive')
        peer.setUp()
        self.addCleanup(peer.doCleanups)
        self.t = peer
        self.begin()
        self.approved()
        self.cli('publish', '--batch', self.batch)
        self.t = original
        self.batch = None
        return peer.store

    def test_inherit_registers_chat_before_first_distillation(self):
        source = self.fixture_source()
        receipt, instruction = self.receipt(source)
        store = self.t.store
        result = store.commit_inheritance(receipt, 'SYNTHETIC-event-1', instruction)
        event = result['event']
        self.assertEqual(event['source_sha256'], receipt['source_sha256'])
        self.assertEqual(event['actual_range'], dict(kind='lines', start=1, end=1))
        self.assertEqual(result['edge']['event_refs'], ['SYNTHETIC-event-1'])
        self.assertIsNone(store.load())
        self.assertFalse((store.home / '接手单元.md').exists())
        self.begin()
        self.approved()
        self.cli('publish', '--batch', self.batch)
        self.assertEqual(store.load()['distill_number'], 1)

    def test_inherit_keeps_existing_handover_bytes(self):
        source = self.fixture_source()
        self.begin()
        self.approved()
        self.cli('publish', '--batch', self.batch)
        store = self.t.store
        path = store.home / '接手单元.md'
        before = path.read_bytes()
        state = store.state_path.read_bytes()
        receipt, instruction = self.receipt(source)
        store.commit_inheritance(receipt, 'SYNTHETIC-event-1', instruction)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(store.state_path.read_bytes(), state)
        self.assertTrue(store.commit_inheritance(receipt, 'SYNTHETIC-event-1', instruction)['already_recorded'])

    def test_inherit_makes_approved_baseline_stale(self):
        source = self.fixture_source()
        self.begin()
        self.approved()
        store = self.t.store
        receipt, instruction = self.receipt(source)
        store.commit_inheritance(receipt, 'SYNTHETIC-event-1', instruction)
        self.cli('publish', '--batch', self.batch, code=3)
        candidate = self.prepare()
        self.review('stage', candidate)
        self.review('handover', candidate)
        self.approve(candidate)
        self.cli('publish', '--batch', self.batch)
        catalog = json.loads((store.root / '.状态/catalog.json').read_text(encoding='utf-8'))
        self.assertEqual(catalog['edges'][0]['event_refs'], ['SYNTHETIC-event-1'])

    def test_stale_reprepare_survives_failed_output_or_state_write(self):
        source = self.fixture_source()
        self.begin()
        self.approved()
        self.approved('SYNTHETIC revision 1')
        old = self.approved('SYNTHETIC revision 2')
        store = self.t.store
        receipt, instruction = self.receipt(source)
        store.commit_inheritance(receipt, 'SYNTHETIC-event-1', instruction)
        state = store.state_path.read_bytes()
        old_files = {store.home / artifact['path']: artifact['sha256']
                     for artifact in old['publication_plan']['artifacts']}
        write = store.write

        for target in ('stage', 'handover', 'chat_directory', 'project_directory', 'catalog',
                       'artifacts.json', 'state.json'):
            with self.subTest(target=target):
                def interrupt(path, data):
                    if path.name == target:
                        raise OSError('SYNTHETIC reprepare I/O failure')
                    write(path, data)

                with patch.object(store, 'write', side_effect=interrupt):
                    with self.assertRaisesRegex(OSError, 'SYNTHETIC reprepare I/O failure'):
                        store.execute('prepare-publication', batch=self.batch)
                self.assertEqual(store.state_path.read_bytes(), state)
                self.assertEqual({p: store.file_hash(p) for p in old_files}, old_files)

        candidate = self.prepare()
        self.assertNotEqual(candidate['content_hash'], old['content_hash'])
        self.assertEqual(store.load()['revision_rounds'], 2)
        self.review('stage', old, code=3)
        self.review('stage', candidate)
        self.review('handover', candidate)
        self.approve(candidate)
        self.cli('publish', '--batch', self.batch)

    def test_concurrent_events_aggregate_and_preserve_source(self):
        source = self.fixture_source()
        store = self.t.store
        first, first_instruction = self.receipt(source, '1')
        second, second_instruction = self.receipt(source, '2')
        before = {p.relative_to(source.root): p.read_bytes() for p in source.root.rglob('*') if p.is_file()}
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(store.commit_inheritance, first, 'SYNTHETIC-1', first_instruction)
            b = pool.submit(store.commit_inheritance, second, 'SYNTHETIC-2', second_instruction)
            a.result()
            b.result()
        after = {p.relative_to(source.root): p.read_bytes() for p in source.root.rglob('*') if p.is_file()}
        self.assertEqual(after, before)
        data = json.loads((store.root / '.状态/catalog.json').read_text(encoding='utf-8'))
        self.assertEqual(len(data['edges']), 1)
        self.assertEqual(set(data['edges'][0]['event_refs']), {'SYNTHETIC-1', 'SYNTHETIC-2'})
        with self.assertRaisesRegex(base.StoreError, 'conflicts'):
            store.commit_inheritance(second, 'SYNTHETIC-1', second_instruction)
        ambiguous = dict(first, actual_range=dict(first['actual_range'], start=True))
        with self.assertRaisesRegex(base.StoreError, 'conflicts'):
            store.commit_inheritance(ambiguous, 'SYNTHETIC-1', first_instruction)
        reference = first.pop('delivery_ref')
        with self.assertRaises(base.StoreError):
            store.commit_inheritance(first, 'SYNTHETIC-scan', first_instruction)
        first['delivery_ref'] = reference

    def test_reverse_direction_and_source_version_change(self):
        original = self.t
        source = self.fixture_source()
        receiver = original.store
        receipt, instruction = self.receipt(source, 'original')
        receiver.commit_inheritance(receipt, 'SYNTHETIC-original', instruction)
        self.begin()
        self.approved('SYNTHETIC first receiver version')
        previous = self.cli('publish', '--batch', self.batch)['publication']
        source_fixture = base.StoreTests('test_status_does_not_create_unused_archive')
        source_fixture.store = source
        source_fixture.root = source.project.parent
        source_fixture.project = source.project
        source_fixture.thread = source.thread
        self.t = source_fixture
        reverse, reverse_instruction = self.receipt(receiver, 'reverse')
        reversed_event = source.commit_inheritance(reverse, 'SYNTHETIC-reverse', reverse_instruction)
        self.assertEqual(reversed_event['edge']['source_chat_key'],
                         reversed_event['event']['source_chat_key'])
        self.t = original
        self.begin('U11', 'U20', 'SYNTHETIC:U10', previous['unit_id'])
        self.approved('SYNTHETIC second receiver version')
        self.cli('publish', '--batch', self.batch)
        self.t = source_fixture
        new_receipt, next_instruction = self.receipt(receiver, 'reverse-next')
        added = source.commit_inheritance(new_receipt, 'SYNTHETIC-reverse-next', next_instruction)
        self.assertEqual(added['edge']['event_refs'], ['SYNTHETIC-reverse', 'SYNTHETIC-reverse-next'])
        self.assertNotEqual(reverse['source_unit_id'], new_receipt['source_unit_id'])
        self.assertNotEqual(reverse['source_sha256'], new_receipt['source_sha256'])
        self.assertTrue(source.commit_inheritance(reverse, 'SYNTHETIC-reverse',
                                                  reverse_instruction)['already_recorded'])

    def test_case_sensitive_event_ids_and_windows_device_names_have_distinct_files(self):
        source = self.fixture_source()
        receipt, instruction = self.receipt(source)
        store = self.t.store
        ids = ['SYNTHETIC-Event', 'SYNTHETIC-event', 'NUL']
        for event_id in ids:
            result = store.commit_inheritance(receipt, event_id, instruction)
            self.assertEqual(result['event']['event_id'], event_id)
        paths = list((store.home / '.继承/events').glob('*.json'))
        self.assertEqual(len(paths), len(ids))
        self.assertEqual(set(json.loads(path.read_bytes())['event_id'] for path in paths), set(ids))
        for event_id in ids:
            self.assertTrue(store.commit_inheritance(receipt, event_id, instruction)['already_recorded'])
        value = json.loads((store.root / '.状态/catalog.json').read_bytes())
        self.assertEqual(value['edges'][0]['event_refs'], ids)

    def test_inherit_rejects_unrelated_payload_for_direct_modes(self):
        source = self.fixture_source()
        for mode, span in [('direct_text', dict(kind='pages', start=50, end=60)),
                           ('direct_image', dict(kind='full'))]:
            with self.subTest(mode=mode):
                receipt, instruction = self.receipt(source, mode)
                ref = receipt['delivery_ref']
                delivery = json.loads(Path(ref).read_bytes())
                payload = self.t.root / 'unrelated.txt'
                payload.write_bytes(b'SYNTHETIC unrelated payload')
                receipt.update(actual_range=span, read_mode=mode,
                               delivered_hash=hashlib.sha256(payload.read_bytes()).hexdigest())
                delivery.update(receipt={k: v for k, v in receipt.items() if k != 'delivery_ref'},
                                approved_range=span, payload_path=str(payload))
                self.t.jsonfile('delivery-' + mode + '.json', delivery)
                with self.assertRaises(base.StoreError):
                    self.t.store.commit_inheritance(receipt, 'SYNTHETIC-' + mode, instruction)
                self.assertFalse((self.t.store.root / '.状态/catalog.json').exists())

    def test_inherit_rejects_out_of_scope_delivery(self):
        source = self.fixture_source()
        receipt, instruction = self.receipt(source, actual=dict(kind='lines', start=1, end=2))
        with self.assertRaises(base.StoreError):
            self.t.store.commit_inheritance(receipt, 'SYNTHETIC-event-1', instruction)
