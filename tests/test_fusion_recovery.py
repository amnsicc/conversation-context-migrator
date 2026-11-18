"""SYNTHETIC fault injection across the exact 0.3 write targets."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
import unittest

import test_store as base
import test_inheritance_events as inherit


class RecoveryTests(unittest.TestCase):
    receipt = inherit.InheritanceEventTests.receipt
    def core_source(self, t, previous=None):
        store = t.store
        coverage = dict(unit_model='incremental_v1',
                        start='SYNTHETIC:U11' if previous else 'SYNTHETIC:U1',
                        end='SYNTHETIC:U20' if previous else 'SYNTHETIC:U10',
                        previous_successful_anchor=previous['anchor'] if previous else None,
                        previous_unit_id=previous['unit_id'] if previous else None,
                        previous_compaction=None, original_visibility='SYNTHETIC')
        batch = store.execute('begin', coverage_file=t.jsonfile('cover.json', coverage))['batch_id']
        meta = dict(chat=dict(title='SYNTHETIC', summary='SYNTHETIC', tags=[], keywords=[]),
                    stage=dict(summary='SYNTHETIC', tags=[]), handover=dict(summary='SYNTHETIC', tags=[]),
                    materials=[], material_ids=[], topic_handling=[], source_refs=['SYNTHETIC:U1'])
        t.batch = batch
        t.save(coverage['end'], metadata=t.jsonfile('meta.json', meta))
        snap = store.execute('prepare-publication', batch=batch)['candidates']
        for role in ('stage', 'handover'):
            report = dict(thread_id=t.thread, batch_id=batch, content_hash=snap['content_hash'],
                          message_ref='SYNTHETIC:' + role, reviewer_id='SYNTHETIC-agent-' + role,
                          role=role, verdict='pass', summary='SYNTHETIC',
                          covered_artifacts=[dict(artifact_id=a['artifact_id'], sha256=a['sha256'])
                                             for a in snap['publication_plan']['artifacts'] if a['semantic_owner'] == role])
            store.execute('record-review', batch=batch, review_file=t.jsonfile('review.json', report))
        t.approve()
        return batch

    def new_fixture(self):
        t = base.StoreTests('test_status_does_not_create_unused_archive')
        t.setUp()
        self.addCleanup(t.doCleanups)
        return t

    def trial(self, kind, receiver=None):
        t = receiver or self.new_fixture()
        self.t = t
        store = t.store
        if kind == 'distill':
            ref = self.core_source(t)
            journal_patterns = [store.batch_dir(ref) / '.发布快照/journal.json']
            act = lambda: store.execute('publish', batch=ref)
            recover = lambda tx, mode: store.execute('recover', batch=tx, mode=mode)
            targets = [f'{t.thread}/蒸馏单元/蒸馏-001.md', f'{t.thread}/接手单元.md',
                       f'{t.thread}/对话目录.md', '项目目录.md', '.状态/catalog.json',
                       '.状态/project-baseline.json', f'{t.thread}/.状态/state.json']
        else:
            source = self.source
            receipt, instruction = self.receipt(source)
            act = lambda: store.commit_inheritance(receipt, 'SYNTHETIC-fault', instruction)
            recover = store.recover_inheritance
            journal_patterns = None
            key = sha256(b'SYNTHETIC-fault').hexdigest()
            targets = [f'{t.thread}/.继承/events/e-{key}.json', f'{t.thread}/对话目录.md',
                       '项目目录.md', '.状态/catalog.json', '.状态/project-baseline.json']

        def journal():
            paths = journal_patterns or list(store.home.glob('.继承/transactions/*/journal.json'))
            self.assertEqual(len(paths), 1)
            return json.loads(paths[0].read_text(encoding='utf-8'))

        return store, act, recover, targets, journal

    def shared_source(self):
        t = self.new_fixture()
        batch = self.core_source(t)
        t.store.execute('publish', batch=batch)
        self.source = t.store
        self.source_fixture = t

    def test_each_target_fault_before_and_after_complete_or_rollback(self):
        self.shared_source()
        for kind, count in [('distill', 7), ('inherit', 5)]:
            for i in range(count):
                for when in ('before', 'after'):
                    for mode in ('complete', 'rollback'):
                        with self.subTest(kind=kind, index=i, when=when, mode=mode):
                            store, act, recover, targets, read_journal = self.trial(kind)
                            wanted = store.root / targets[i]
                            before = [store.file_hash(store.root / target) for target in targets]
                            real_write = store.write

                            def fail(path, data):
                                if path == wanted and when == 'before':
                                    raise OSError('SYNTHETIC target fault before write')
                                real_write(path, data)
                                if path == wanted and when == 'after':
                                    raise OSError('SYNTHETIC target fault after write')

                            with patch.object(store, 'write', side_effect=fail), self.assertRaisesRegex(OSError, 'SYNTHETIC'):
                                act()
                            journal = read_journal()
                            self.assertEqual(journal['status'], 'pending')
                            self.assertEqual([op['target'] for op in journal['operations']], targets)
                            self.assertIn(kind + ' pending recovery', store.transaction_issues()[store.thread])
                            receiver = base.Store(str(store.project), '00000000-0000-4000-8000-000000000003')
                            with self.assertRaises(base.StoreError):
                                receiver.execute('begin', coverage_file='unused')
                            ref = journal['transaction_ref']
                            recover(ref, mode)
                            finished = read_journal()
                            store.verify_fusion_terminal(finished)
                            expected = [op['after'] for op in journal['operations']] if mode == 'complete' else before
                            self.assertEqual([store.file_hash(store.root / target) for target in targets], expected)
                            self.assertFalse(store.pending())

    def test_process_exit_leaves_recoverable_journal(self):
        self.shared_source()
        script = """
import json, os, sys
from pathlib import Path
from store import Store
request = json.loads(sys.argv[1])
class Crash(Store):
    def write(self, path, data):
        if path == Path(request['target']) and request['when'] == 'before':
            os._exit(77)
        super().write(path, data)
        if path == Path(request['target']) and request['when'] == 'after':
            os._exit(77)
store = Crash(request['project'], request['thread'])
if request['kind'] == 'distill':
    store.execute('publish', batch=request['batch'])
else:
    store.commit_inheritance(request['receipt'], 'SYNTHETIC-fault', request['instruction'])
"""
        for kind, count in [('distill', 7), ('inherit', 5)]:
            for index in range(count):
                for when, mode in [('before', 'rollback'), ('after', 'complete')]:
                    with self.subTest(kind=kind, index=index, when=when, mode=mode):
                        store, _, recover, targets, read_journal = self.trial(kind)
                        request = dict(kind=kind, project=str(store.project), thread=store.thread,
                                       target=str(store.root / targets[index]), when=when)
                        if kind == 'distill':
                            request['batch'] = self.t.batch
                        else:
                            request['receipt'], request['instruction'] = self.receipt(self.source)
                        before = [store.file_hash(store.root / target) for target in targets]
                        result = subprocess.run([sys.executable, '-B', '-c', script, json.dumps(request)],
                                                cwd=base.SCRIPT.parent, capture_output=True)
                        self.assertEqual(result.returncode, 77, result.stderr)
                        journal = read_journal()
                        self.assertEqual(journal['status'], 'pending')
                        recover(journal['transaction_ref'], mode)
                        expected = [op['after'] for op in journal['operations']] if mode == 'complete' else before
                        self.assertEqual([store.file_hash(store.root / target) for target in targets], expected)
                        self.assertFalse(store.pending())

    @unittest.skipUnless(os.name == 'nt', 'Windows byte-range locking')
    def test_contender_can_wait_on_empty_project_lock(self):
        import msvcrt
        t = self.new_fixture()
        path = t.store.root / '.locks/project.lock'
        path.parent.mkdir(parents=True)

        def contender():
            with t.store.locked():
                return True

        with ThreadPoolExecutor(max_workers=1) as pool, path.open('a+b') as held:
            msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
            future = pool.submit(contender)
            try:
                with self.assertRaises(TimeoutError):
                    future.result(timeout=0.3)
            finally:
                held.seek(0)
                msvcrt.locking(held.fileno(), msvcrt.LK_UNLCK, 1)
            self.assertTrue(future.result(timeout=2))

    def test_pending_distillation_rechecks_bound_main_reports(self):
        store, act, recover, targets, read_journal = self.trial('distill')
        state = store.load()
        report = store.home / state['reviews']['stage']['path']
        real_write = store.write

        def fail(path, data):
            if path == store.root / targets[1]:
                raise OSError('SYNTHETIC interrupt after fixed unit')
            real_write(path, data)

        with patch.object(store, 'write', side_effect=fail), self.assertRaises(OSError):
            act()
        journal = read_journal()
        original = report.read_bytes()
        modified = dict(json.loads(original), verdict='insufficient')
        report.write_bytes(base.module.encode(modified))
        with self.assertRaisesRegex(base.StoreError, 'Evidence file missing/changed'):
            recover(journal['transaction_ref'], 'complete')
        self.assertEqual(journal, read_journal())
        self.assertIsNone(store.load()['published_anchor'])
        self.assertEqual(json.loads(report.read_bytes())['verdict'], 'insufficient')
        report.write_bytes(original)
        self.assertEqual(recover(journal['transaction_ref'], 'complete')['status'], 'committed')

    def test_rolled_back_receipt_can_register_after_handover_version_changes(self):
        self.shared_source()
        store, act, recover, targets, read_journal = self.trial('inherit')
        original = self.source.load()['publications'][-1]
        late_receipt, late_instruction = self.receipt(self.source, 'SYNTHETIC-late')
        real_write = store.write

        def fail(path, data):
            if path == store.root / targets[1]:
                raise OSError('SYNTHETIC interrupt after immutable event')
            real_write(path, data)

        with patch.object(store, 'write', side_effect=fail), self.assertRaises(OSError):
            act()
        journal = read_journal()
        event = json.loads((store.root / targets[0]).read_bytes())
        recover(journal['transaction_ref'], 'rollback')
        Path(event['delivery_ref']).unlink()
        batch = self.core_source(self.source_fixture, original)
        successor = self.source.execute('publish', batch=batch)['publication']
        self.assertNotEqual(original['formal_hashes']['接手单元.md'], successor['formal_hashes']['接手单元.md'])
        newest_bytes = (self.source.home / '接手单元.md').read_bytes()
        result = act()
        for field in ('source_sha256', 'source_unit_id', 'actual_range', 'delivered_hash'):
            self.assertEqual(result['event'][field], event[field])
        self.assertTrue(act()['already_recorded'])
        late = store.commit_inheritance(late_receipt, 'SYNTHETIC-late', late_instruction)
        self.assertEqual(late['event']['source_sha256'], event['source_sha256'])
        self.assertNotEqual(late['event']['source_sha256'], successor['formal_hashes']['接手单元.md'])
        self.assertEqual((self.source.home / '接手单元.md').read_bytes(), newest_bytes)

    def test_pending_distillation_waits_for_compaction_ack_after_state_write(self):
        for mode in ('complete', 'rollback'):
            with self.subTest(mode=mode):
                store, act, recover, targets, read_journal = self.trial('distill')
                real_write = store.write

                def fail(path, data):
                    real_write(path, data)
                    if path == store.root / targets[-1]:
                        raise OSError('SYNTHETIC interrupt after state write')

                with patch.object(store, 'write', side_effect=fail), self.assertRaises(OSError):
                    act()
                self.assertEqual(store.load()['status'], 'published')
                journal = read_journal()
                ref = journal['transaction_ref']
                store.queue_compaction(dict(hook_event_name='PostCompact', turn_id='SYNTHETIC-turn', trigger='auto'),
                                       'SYNTHETIC-marker')
                with self.assertRaisesRegex(base.StoreError, 'Compaction interrupted'):
                    recover(ref, mode)
                self.assertEqual(store.execute('status')['interruption']['status'], 'awaiting_user')
                instruction = self.t.jsonfile('SYNTHETIC-ack.json', dict(
                    decision='resume_after_compaction', message_ref='SYNTHETIC:ack', user_text='SYNTHETIC resume'))
                store.execute('ack-interruption', batch=ref, instruction_file=instruction)
                result = recover(ref, mode)
                self.assertEqual(result['status'], 'committed' if mode == 'complete' else 'rolled_back')
                self.assertFalse(store.pending())

    def test_start_marker_write_failure_can_resume_before_first_target(self):
        store, act, recover, targets, read_journal = self.trial('distill')
        write = store.write

        def interrupt(path, data):
            if path.name == 'started.json':
                raise OSError('SYNTHETIC interruption before start marker')
            write(path, data)

        with patch.object(store, 'write', side_effect=interrupt), self.assertRaises(OSError):
            act()
        journal = read_journal()
        self.assertFalse((store.root / targets[0]).exists())
        self.assertIn('distill pending recovery', store.transaction_issues()[store.thread])
        self.assertEqual(recover(journal['transaction_ref'], 'complete')['status'], 'committed')
        self.assertFalse(store.pending())

    def test_missing_started_journal_blocks_new_project_writes(self):
        self.shared_source()
        for kind in ('distill', 'inherit'):
            with self.subTest(kind=kind):
                store, act, recover, targets, read_journal = self.trial(kind)
                write = store.write

                def interrupt(path, data):
                    if path == store.root / targets[1]:
                        raise OSError('SYNTHETIC interruption after first target')
                    write(path, data)

                with patch.object(store, 'write', side_effect=interrupt), self.assertRaises(OSError):
                    act()
                journal = read_journal()
                ref = journal['transaction_ref']
                path = store.fusion_location(kind, ref) / 'journal.json'
                original = path.read_bytes()
                path.unlink()
                immutable = store.root / targets[0]
                effect = immutable.read_bytes()
                self.assertEqual(store.execute('status')['status'], 'journal_conflict')
                peer = base.Store(str(store.project), '00000000-0000-4000-8000-000000000003')
                with self.assertRaisesRegex(base.StoreError, 'Pending publication'):
                    peer.execute('begin', coverage_file='unused')
                with self.assertRaisesRegex(base.StoreError, 'Missing'):
                    recover(ref, 'complete')
                self.assertEqual(immutable.read_bytes(), effect)
                if kind == 'inherit':
                    receipt, instruction = self.receipt(self.source, 'another')
                    with self.assertRaisesRegex(base.StoreError, 'Pending project transaction'):
                        store.commit_inheritance(receipt, 'SYNTHETIC-another', instruction)
                marker = path.with_name('started.json')
                start = marker.read_bytes()
                marker.unlink()
                self.assertEqual(store.execute('status')['status'], 'journal_conflict')
                with self.assertRaisesRegex(base.StoreError, 'Pending publication'):
                    peer.execute('begin', coverage_file='unused')
                self.assertEqual(immutable.read_bytes(), effect)
                path.write_bytes(original)
                marker.write_bytes(start)
                self.assertEqual(recover(ref, 'complete')['status'], 'committed')
                self.assertFalse(store.pending())

    def test_recovery_refuses_drift_in_another_chats_formal_files(self):
        self.shared_source()
        for kind in ('distill', 'inherit'):
            for mode in ('complete', 'rollback'):
                with self.subTest(kind=kind, mode=mode):
                    peer = self.new_fixture()
                    peer_batch = self.core_source(peer)
                    peer.store.execute('publish', batch=peer_batch)
                    receiver = self.new_fixture()
                    receiver.project = peer.project
                    receiver.store = base.Store(str(peer.project), receiver.thread)
                    store, act, recover, targets, read_journal = self.trial(kind, receiver)
                    write = store.write

                    def interrupt(path, data):
                        if path == store.root / targets[1]:
                            raise OSError('SYNTHETIC interrupt before second target')
                        write(path, data)

                    with patch.object(store, 'write', side_effect=interrupt), self.assertRaises(OSError):
                        act()
                    journal = read_journal()
                    name = '接手单元.md' if mode == 'complete' else '对话目录.md'
                    external = peer.store.home / name
                    original = external.read_bytes()
                    external.write_bytes(b'SYNTHETIC another chat was edited')
                    hashes = {p: store.file_hash(store.root / p) for p in targets}
                    with self.assertRaisesRegex(base.StoreError, 'Project dependency changed'):
                        recover(journal['transaction_ref'], mode)
                    self.assertEqual(read_journal(), journal)
                    self.assertEqual({p: store.file_hash(store.root / p) for p in targets}, hashes)
                    self.assertEqual(external.read_bytes(), b'SYNTHETIC another chat was edited')
                    external.write_bytes(original)
                    outcome = 'committed' if mode == 'complete' else 'rolled_back'
                    self.assertEqual(recover(journal['transaction_ref'], mode)['status'], outcome)

    def test_publish_rejects_edit_between_formal_check_and_backup(self):
        t = self.new_fixture()
        store = t.store
        first = self.core_source(t)
        publication = store.execute('publish', batch=first)['publication']
        second = self.core_source(t, publication)
        target = store.home / '接手单元.md'
        start = store.start_fusion_transaction

        def edit_then_start(*args, **kwargs):
            target.write_bytes(b'SYNTHETIC intervening edit')
            return start(*args, **kwargs)

        with patch.object(store, 'start_fusion_transaction', side_effect=edit_then_start):
            with self.assertRaisesRegex(base.StoreError, 'changed'):
                store.execute('publish', batch=second)
        self.assertEqual(target.read_bytes(), b'SYNTHETIC intervening edit')
        self.assertEqual(store.load()['published_anchor'], publication['anchor'])
        self.assertFalse((store.batch_dir(second) / '.发布快照/journal.json').exists())

    def test_recover_rejects_edit_after_transaction_preflight(self):
        for mode in ('complete', 'rollback'):
            with self.subTest(mode=mode):
                store, act, recover, targets, read_journal = self.trial('distill')
                target = store.root / targets[1]
                write = store.write

                def interrupt(path, data):
                    if path == target:
                        raise OSError('SYNTHETIC interrupted before handover write')
                    write(path, data)

                with patch.object(store, 'write', side_effect=interrupt), self.assertRaises(OSError):
                    act()
                journal = read_journal()
                check = store.check_fusion_snapshot_effect

                def check_then_edit(value):
                    check(value)
                    target.write_bytes(b'SYNTHETIC intervening edit')

                with patch.object(store, 'check_fusion_snapshot_effect', side_effect=check_then_edit):
                    with self.assertRaisesRegex(base.StoreError, 'changed externally'):
                        recover(journal['transaction_ref'], mode)
                self.assertEqual(read_journal(), journal)
                self.assertEqual(target.read_bytes(), b'SYNTHETIC intervening edit')
                self.assertIsNone(store.load()['published_anchor'])

    def test_rollback_preserves_an_edit_after_its_last_target_observation(self):
        self.shared_source()
        store, act, recover, targets, read_journal = self.trial('inherit')
        event, directory = (store.root / rel for rel in targets[:2])
        write = store.write
        file_hash = store.file_hash

        def interrupt(path, data):
            if path == store.root / targets[2]:
                raise OSError('SYNTHETIC interrupt after event and directory')
            write(path, data)

        with patch.object(store, 'write', side_effect=interrupt), self.assertRaises(OSError):
            act()
        journal = read_journal()
        edited = False

        def edit_after_observation(path):
            nonlocal edited
            observed = file_hash(path)
            if path == event and observed and not directory.exists() and not edited:
                edited = True
                event.write_bytes(b'SYNTHETIC untracked edit at rollback boundary')
            return observed

        with patch.object(store, 'file_hash', side_effect=edit_after_observation):
            with self.assertRaisesRegex(base.StoreError, 'changed externally'):
                recover(journal['transaction_ref'], 'rollback')
        self.assertTrue(edited)
        self.assertEqual(event.read_bytes(), b'SYNTHETIC untracked edit at rollback boundary')
        self.assertEqual(read_journal(), journal)

    def test_replacement_preserves_edit_after_the_final_guard_observation(self):
        t = self.new_fixture()
        store = t.store
        first = self.core_source(t)
        publication = store.execute('publish', batch=first)['publication']
        second = self.core_source(t, publication)
        handover = store.home / '接手单元.md'
        file_hash = store.file_hash
        edited = False

        def edit_after_guard_hash(path):
            nonlocal edited
            observed = file_hash(path)
            if path == handover and store._fusion_write_guard and not edited:
                edited = True
                handover.write_bytes(b'SYNTHETIC untracked edit at replacement boundary')
            return observed

        with patch.object(store, 'file_hash', side_effect=edit_after_guard_hash):
            with self.assertRaisesRegex(base.StoreError, 'changed externally'):
                store.execute('publish', batch=second)
        self.assertTrue(edited)
        self.assertEqual(handover.read_bytes(), b'SYNTHETIC untracked edit at replacement boundary')
        self.assertEqual(store.load()['published_anchor'], publication['anchor'])

    def test_recovery_can_resume_after_displacing_a_preexisting_file(self):
        for mode in ('complete', 'rollback'):
            with self.subTest(mode=mode):
                t = self.new_fixture()
                store = t.store
                first = self.core_source(t)
                publication = store.execute('publish', batch=first)['publication']
                second = self.core_source(t, publication)
                target = store.home / '接手单元.md'
                original = target.read_bytes()
                install = store.install_without_replacing

                def interrupt(source, destination):
                    if destination == target:
                        raise OSError('SYNTHETIC interrupted between move and installation')
                    install(source, destination)

                with patch.object(store, 'install_without_replacing', side_effect=interrupt):
                    with self.assertRaisesRegex(OSError, 'SYNTHETIC interrupted'):
                        store.execute('publish', batch=second)
                self.assertFalse(target.exists())
                result = store.execute('recover', batch=second, mode=mode)
                self.assertEqual(result['status'], 'committed' if mode == 'complete' else 'rolled_back')
                if mode == 'rollback':
                    self.assertEqual(target.read_bytes(), original)
                else:
                    self.assertNotEqual(target.read_bytes(), original)
                self.assertFalse(store.pending())

    def test_recover_checks_target_again_immediately_before_replacement(self):
        store, act, recover, targets, read_journal = self.trial('distill')
        target = store.root / targets[1]
        write = store.write

        def interrupt(path, data):
            if path == target:
                raise OSError('SYNTHETIC interrupted before handover write')
            write(path, data)

        with patch.object(store, 'write', side_effect=interrupt), self.assertRaises(OSError):
            act()
        journal = read_journal()

        def edit_then_write(path, data):
            if path == target:
                target.write_bytes(b'SYNTHETIC late edit')
            write(path, data)

        with patch.object(store, 'write', side_effect=edit_then_write):
            with self.assertRaisesRegex(base.StoreError, 'changed externally before replacement'):
                recover(journal['transaction_ref'], 'complete')
        self.assertEqual(read_journal(), journal)
        self.assertEqual(target.read_bytes(), b'SYNTHETIC late edit')
        self.assertIsNone(store.load()['published_anchor'])

    def test_rolled_back_distillation_only_allows_a_later_owned_unit(self):
        store, act, recover, targets, read_journal = self.trial('distill')
        fixed = store.root / targets[0]
        write = store.write

        def interrupt(path, data):
            write(path, data)
            if path == fixed:
                raise OSError('SYNTHETIC interrupt after fixed unit')

        with patch.object(store, 'write', side_effect=interrupt), self.assertRaises(OSError):
            act()
        ref = read_journal()['transaction_ref']
        leftover = fixed.read_bytes()
        recover(ref, 'rollback')
        self.assertFalse(fixed.exists())
        fixed.write_bytes(leftover)
        with self.assertRaisesRegex(base.StoreError, 'Rolled-back distillation target'):
            recover(ref, 'rollback')
        self.assertEqual(store.execute('status')['status'], 'journal_conflict')
        self.assertEqual(fixed.read_bytes(), leftover)

        fixed.unlink()
        self.assertTrue(recover(ref, 'rollback')['already_recovered'])
        store.execute('cancel', batch=ref, reason='SYNTHETIC abandon original')
        next_ref = self.core_source(self.t)
        with patch.object(store, 'write', side_effect=interrupt), self.assertRaises(OSError):
            store.execute('publish', batch=next_ref)
        self.assertIn('distill pending recovery', store.transaction_issues()[store.thread])
        self.assertEqual(recover(next_ref, 'complete')['status'], 'committed')
        self.assertTrue(recover(ref, 'rollback')['already_recovered'])
        self.assertEqual(store.load()['distill_number'], 1)
        self.assertFalse(store.pending())

    def test_terminal_inheritance_recovery_refuses_mutable_external_edit(self):
        self.shared_source()
        store, act, recover, targets, read_journal = self.trial('inherit')
        act()
        journal = read_journal()
        ref = journal['transaction_ref']
        self.assertTrue(recover(ref, 'complete')['already_recovered'])
        directory = store.root / targets[1]
        directory.write_bytes(b'SYNTHETIC external edit')
        with self.assertRaisesRegex(base.StoreError, 'directory changed'):
            recover(ref, 'complete')
        self.assertEqual(directory.read_bytes(), b'SYNTHETIC external edit')
        self.assertEqual(journal, read_journal())

    def test_rolled_back_inheritance_can_register_the_same_receipt_again(self):
        self.shared_source()
        store, act, recover, targets, read_journal = self.trial('inherit')
        real_write = store.write

        def fail(path, data):
            if path == store.root / targets[1]:
                raise OSError('SYNTHETIC interrupt after event')
            real_write(path, data)

        with patch.object(store, 'write', side_effect=fail), self.assertRaises(OSError):
            act()
        old = read_journal()
        target = store.root / targets[0]
        rolled_back_bytes = target.read_bytes()
        recover(old['transaction_ref'], 'rollback')
        self.assertFalse(target.exists())
        registered = act()
        self.assertFalse(store.pending())
        self.assertTrue(act()['already_recorded'])
        self.assertNotEqual(registered['transaction_ref'], old['transaction_ref'])
        self.assertTrue(recover(old['transaction_ref'], 'rollback')['already_recovered'])
        # Restoring the rejected original bytes must still raise a conflict.
        target.write_bytes(rolled_back_bytes)
        self.assertIn(store.thread, store.pending())

    def test_modified_target_and_snapshot_preserve_pending(self):
        self.shared_source()
        for kind in ('distill', 'inherit'):
            for damage in ('target', 'snapshot'):
                with self.subTest(kind=kind, damage=damage):
                    store, act, recover, targets, read_journal = self.trial(kind)
                    real_write = store.write

                    def fail(path, data):
                        if path == store.root / targets[1]:
                            raise OSError('SYNTHETIC journal left pending')
                        real_write(path, data)

                    with patch.object(store, 'write', side_effect=fail), self.assertRaises(OSError):
                        act()
                    journal = read_journal()
                    path = store.root / journal['operations'][0][damage]
                    path.write_bytes(b'SYNTHETIC outside edit')
                    for mode in ('complete', 'rollback'):
                        with self.assertRaisesRegex(base.StoreError, 'changed'):
                            recover(journal['transaction_ref'], mode)
                    self.assertEqual(read_journal(), journal)
                    self.assertEqual(path.read_bytes(), b'SYNTHETIC outside edit')
