"""Behavioral tests use disposable projects, synthetic evidence and real subprocesses."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

SCRIPT = Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts/store.py'
spec = importlib.util.spec_from_file_location('scroll_store', SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
Store, StoreError = module.Store, module.StoreError


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='scroll-store-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        self.thread = str(uuid.uuid4())
        self.store = Store(str(self.project), self.thread)
        self.batch = None

    def jsonfile(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        return str(path)

    def begin(self, end='msg:end'):
        cov = self.jsonfile('coverage.json', {'start': 'msg:start', 'end': end,
            'previous_compaction': None, 'original_visibility': 'synthetic test, fully visible'})
        self.batch = self.store.execute('begin', coverage_file=cov)['batch_id']
        return self.batch

    def save(self, text='阶段一', **kwargs):
        stage = self.root / 'stage.md'
        handover = self.root / 'handover.md'
        stage.write_text(text, encoding='utf-8')
        handover.write_text('接手：' + text, encoding='utf-8')
        return self.store.execute('save-candidate', batch=self.batch, stage=str(stage), handover=str(handover), **kwargs)

    def review(self, role, verdict='pass', reviewer=None):
        state = self.store.load()
        data = {'thread_id': self.thread, 'batch_id': self.batch,
                'content_hash': state['candidates']['content_hash'], 'message_ref': 'synthetic:review:' + role,
                'role': role, 'verdict': verdict, 'reviewer_id': reviewer or 'synthetic-reviewer-' + role,
                'summary': 'Synthetic evidence; no real agent acceptance claimed.'}
        self.store.execute('record-review', batch=self.batch,
                           review_file=self.jsonfile('review-' + role + '.json', data))
        return data

    def approve(self):
        state = self.store.load()
        data = {'thread_id': self.thread, 'batch_id': self.batch,
                'content_hash': state['candidates']['content_hash'], 'message_ref': 'synthetic:user:approval',
                'decision': 'approve', 'scope': 'both', 'user_text': 'Synthetic approval only'}
        path = self.jsonfile('approval.json', data)
        self.store.execute('record-approval', batch=self.batch, approval_file=path)
        return path

    def ready(self):
        self.begin(); self.save(); self.review('stage'); self.review('handover'); self.approve()

    def test_status_does_not_create_unused_archive(self):
        self.assertEqual(self.store.execute('status')['status'], 'idle')
        self.assertFalse(self.store.root.exists())

    def test_reject_title_and_traversal(self):
        for invalid in ['my-chat', '../escape', 'C:/escape']:
            with self.assertRaises(StoreError):
                Store(str(self.project), invalid)
        with self.assertRaises(StoreError):
            self.store.execute('publish', batch='../../outside')

    def test_candidate_never_publishes_without_reviews_or_user(self):
        self.begin(); self.save()
        with self.assertRaises(StoreError):
            self.store.execute('publish', batch=self.batch)
        self.review('stage'); self.review('handover')
        with self.assertRaises(StoreError):
            self.store.execute('publish', batch=self.batch)
        self.assertIsNone(self.store.load()['published_anchor'])
        self.assertFalse((self.store.home / '接手单元.md').exists())

    def test_end_to_end_repeat_and_second_phase(self):
        self.ready()
        self.store.execute('publish', batch=self.batch)
        old = self.batch
        state = self.store.load()
        self.assertEqual(state['published_anchor'], 'msg:end')
        self.assertEqual(state['phase_number'], 1)
        self.assertTrue(self.store.execute('status')['candidate_integrity'])
        before = self.store.state_path.read_bytes()
        self.assertTrue(self.store.execute('publish', batch=old)['already_published'])
        self.assertEqual(self.store.state_path.read_bytes(), before)
        self.begin('msg:second'); self.save('阶段二')
        self.assertEqual(self.store.load()['published_anchor'], 'msg:end')
        self.assertIn('阶段一', (self.store.home / '接手单元.md').read_text(encoding='utf-8'))
        self.review('stage'); self.review('handover'); self.approve()
        self.store.execute('publish', batch=self.batch)
        self.assertEqual(self.store.load()['phase_number'], 2)
        self.assertEqual(self.store.load()['published_anchor'], 'msg:second')
        self.assertEqual((self.store.home / '阶段单元/阶段-001.md').read_text(encoding='utf-8'), '阶段一')
        self.assertTrue(self.store.execute('publish', batch=old)['already_published'])

    def test_revision_invalidates_both_reviews_and_approval(self):
        self.ready()
        old_approval = str(self.root / 'approval.json')
        self.save('新内容')
        state = self.store.load()
        self.assertEqual(state['reviews'], {})
        self.assertIsNone(state['approval'])
        self.review('stage'); self.review('handover')
        with self.assertRaises(StoreError):
            self.store.execute('record-approval', batch=self.batch, approval_file=old_approval)

    def test_identical_save_preserves_review_and_approval(self):
        self.ready()
        before = self.store.state_path.read_bytes()
        self.assertTrue(self.save()['unchanged'])
        self.assertEqual(before, self.store.state_path.read_bytes())

    def test_external_candidate_or_report_edit_blocks_publish(self):
        for which in ('stage.md', 'coverage.json', 'report'):
            with self.subTest(which=which):
                if self.batch:
                    self.store.execute('cancel', batch=self.batch, reason='test reset')
                self.ready()
                path = self.store.batch_dir(self.batch) / which
                if which == 'report':
                    path = self.store.home / self.store.load()['reviews']['stage']['path']
                old = path.read_bytes()
                path.write_bytes(b'{}' if which.endswith('json') else b'changed')
                with self.assertRaises(StoreError):
                    self.store.execute('publish', batch=self.batch)
                path.write_bytes(old)

    def test_material_survives_source_move_and_manifest_is_bound(self):
        self.begin()
        source = self.root / 'original.txt'; source.write_text('evidence', encoding='utf-8')
        self.store.execute('save-material', batch=self.batch, source=str(source), purpose='test original')
        item = self.store.materials(self.store.load())['items'][0]
        source.rename(self.root / 'moved.txt')
        copy = self.store.home / item['saved_path']
        self.assertEqual(copy.read_text(), 'evidence')
        self.save(); self.review('stage'); self.review('handover'); self.approve()
        copy.write_text('changed')
        with self.assertRaises(StoreError):
            self.store.execute('publish', batch=self.batch)

    def test_added_material_invalidates_approval(self):
        self.ready()
        source = self.root / 'new.txt'; source.write_text('new')
        self.store.execute('save-material', batch=self.batch, source=str(source), purpose='new evidence')
        self.assertIsNone(self.store.load()['approval'])
        self.assertIsNone(self.store.load()['candidates'])
        with self.assertRaises(StoreError):
            self.store.execute('publish', batch=self.batch)

    def test_large_copy_requires_specific_approval(self):
        self.begin()
        source = self.root / 'large.bin'; source.write_bytes(b'x' * (5 * 1024 * 1024 + 1))
        with self.assertRaises(StoreError):
            self.store.execute('save-material', batch=self.batch, source=str(source), purpose='large')
        ref = self.jsonfile('large-approval.json', {'decision': 'copy_material', 'source': str(source),
                    'message_ref': 'synthetic:user:copy', 'user_text': 'copy this synthetic material'})
        self.store.execute('save-material', batch=self.batch, source=str(source), purpose='large', large_approval_file=ref)
        self.assertEqual(len(self.store.materials(self.store.load())['items']), 1)

    def test_separate_reviewers_negative_verdict_and_cross_batch(self):
        self.begin(); self.save(); data = self.review('stage', 'revise', 'same')
        with self.assertRaises(StoreError):
            self.review('handover', reviewer='same')
        self.review('handover')
        with self.assertRaises(StoreError):
            self.approve()
        data.update(thread_id=str(uuid.uuid4()))
        with self.assertRaises(StoreError):
            self.store.execute('record-review', batch=self.batch, review_file=self.jsonfile('wrong.json', data))

    def test_two_autonomous_rounds_then_user_instruction(self):
        self.begin(); self.save()
        for n in range(2):
            self.review('stage', 'revise'); self.save('revision-' + str(n))
        self.review('stage', 'revise')
        with self.assertRaises(StoreError):
            self.save('third autonomous change')
        instruction = self.jsonfile('instruction.json', {'message_ref': 'synthetic:user:change', 'user_text': 'change it'})
        self.save('user requested change', revision_mode='user', instruction_file=instruction)
        self.assertEqual(self.store.load()['revision_rounds'], 2)

    def test_cancel_keeps_published_anchor_and_candidates(self):
        self.ready(); self.store.execute('publish', batch=self.batch)
        self.begin('later'); self.save('cancel me')
        directory = self.store.batch_dir(self.batch)
        self.store.execute('cancel', batch=self.batch, reason='user cancelled synthetic test')
        self.assertEqual(self.store.load()['published_anchor'], 'msg:end')
        self.assertTrue((directory / 'stage.md').exists())
        self.begin('retry')
        self.assertEqual(self.store.load()['phase_number'], 1)

    def crash_publish(self, target_name):
        # Kill the publisher after a real atomic replace, not a fake exception before writing.
        script = """
import importlib.util,os,pathlib,sys
spec=importlib.util.spec_from_file_location('child_store',sys.argv[1]);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
s=m.Store(sys.argv[2],sys.argv[3]);write=s.write
def crash(path,data):
 write(path,data)
 if str(path).endswith(sys.argv[5]):os._exit(91)
s.write=crash
s.execute('publish',batch=sys.argv[4])
"""
        return subprocess.run([sys.executable, '-c', script, str(SCRIPT), str(self.project), self.thread,
                               self.batch, target_name], capture_output=True, timeout=15)

    def test_process_crash_recovery_completes_and_releases_lock(self):
        self.ready()
        proc = self.crash_publish('阶段-001.md')
        self.assertEqual(proc.returncode, 91, proc.stderr)
        self.assertEqual(self.store.execute('status')['status'], 'publishing')
        self.assertIsNone(self.store.load()['published_anchor'])
        with self.assertRaises(StoreError):
            self.store.execute('begin', coverage_file=str(self.root / 'coverage.json'))
        self.store.execute('recover', batch=self.batch)
        self.assertEqual(self.store.load()['phase_number'], 1)
        self.assertEqual(self.store.load()['published_anchor'], 'msg:end')
        self.assertTrue(self.store.execute('recover', batch=self.batch)['already_recovered'])

    def test_crash_after_state_commit_then_recover(self):
        self.ready()
        proc = self.crash_publish('state.json')
        self.assertEqual(proc.returncode, 91)
        self.assertEqual(self.store.execute('status')['status'], 'publishing')
        self.store.execute('recover', batch=self.batch)
        self.assertEqual(self.store.load()['phase_number'], 1)

    def test_partial_publish_can_rollback_then_republish(self):
        self.ready(); self.assertEqual(self.crash_publish('接手单元.md').returncode, 91)
        self.store.execute('recover', batch=self.batch, mode='rollback')
        self.assertFalse((self.store.home / '接手单元.md').exists())
        self.assertIsNone(self.store.load()['published_anchor'])
        self.store.execute('publish', batch=self.batch)
        self.assertEqual(self.store.load()['phase_number'], 1)

    def test_recovery_refuses_external_changes(self):
        self.ready(); self.assertEqual(self.crash_publish('阶段-001.md').returncode, 91)
        formal = self.store.home / '阶段单元/阶段-001.md'
        formal.write_text('user external edit', encoding='utf-8')
        with self.assertRaises(StoreError):
            self.store.execute('recover', batch=self.batch)
        self.assertEqual(formal.read_text(encoding='utf-8'), 'user external edit')

    def test_second_phase_rollback_restores_previous_formal_files(self):
        self.ready(); self.store.execute('publish', batch=self.batch)
        old_handover = (self.store.home / '接手单元.md').read_bytes()
        old_index = (self.store.home / '对话目录.md').read_bytes()
        self.begin('next'); self.save('next'); self.review('stage'); self.review('handover'); self.approve()
        self.assertEqual(self.crash_publish('接手单元.md').returncode, 91)
        self.store.execute('recover', batch=self.batch, mode='rollback')
        self.assertEqual((self.store.home / '接手单元.md').read_bytes(), old_handover)
        self.assertEqual((self.store.home / '对话目录.md').read_bytes(), old_index)
        self.assertFalse((self.store.home / '阶段单元/阶段-002.md').exists())
        self.assertEqual(self.store.load()['published_anchor'], 'msg:end')

    def test_fork_and_resume_keep_separate_mutable_state(self):
        self.begin(); self.save()
        parent_state = self.store.state_path.read_bytes()
        fork = Store(str(self.project), str(uuid.uuid4()))
        fork.execute('begin', coverage_file=str(self.root / 'coverage.json'), forked_from=self.thread)
        self.assertEqual(fork.load()['forked_from'], self.thread)
        self.assertEqual(self.store.state_path.read_bytes(), parent_state)
        resumed = Store(str(self.project), self.thread)
        self.assertEqual(resumed.load(), self.store.load())

    def test_formal_handover_edit_not_overwritten(self):
        self.ready(); self.store.execute('publish', batch=self.batch)
        formal = self.store.home / '接手单元.md'; formal.write_text('external')
        self.begin('next'); self.save('next'); self.review('stage'); self.review('handover'); self.approve()
        with self.assertRaises(StoreError):
            self.store.execute('publish', batch=self.batch)
        self.assertEqual(formal.read_text(), 'external')

    def test_link_destination_rejected(self):
        outside = self.root / 'outside'; outside.mkdir()
        try:
            self.store.root.symlink_to(outside, target_is_directory=True)
        except OSError:
            if os.name != 'nt':
                raise
            # Windows junctions do not require developer-mode symlink privileges.
            result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(self.store.root), str(outside)], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        with self.assertRaises(StoreError):
            self.begin()
        self.assertEqual(list(outside.iterdir()), [])

    def test_two_chats_publish_concurrently_keep_project_index(self):
        self.ready()
        first = (self.thread, self.batch)
        other = Store(str(self.project), str(uuid.uuid4()))
        self.store, self.thread = other, other.thread
        self.ready()
        second = (self.thread, self.batch)
        processes = [subprocess.Popen([sys.executable, str(SCRIPT), '--project', str(self.project),
                    '--thread', tid, 'publish', '--batch', batch], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for tid, batch in (first, second)]
        for proc in processes:
            stdout, stderr = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, (stdout, stderr))
        index = (other.root / '项目目录.md').read_text(encoding='utf-8')
        self.assertIn(first[0], index); self.assertIn(second[0], index)

    def test_same_chat_concurrent_publish_only_once(self):
        self.ready()
        cmd = [sys.executable, str(SCRIPT), '--project', str(self.project), '--thread', self.thread,
               'publish', '--batch', self.batch]
        processes = [subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        for proc in processes:
            out, err = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, (out, err))
        self.assertEqual(self.store.load()['phase_number'], 1)
        self.assertEqual(len(self.store.load()['publications']), 1)

    def test_cli_errors_are_single_json(self):
        for argv, expected in [([], 2), (['--project', str(self.project), '--thread', 'wrong', 'status'], 2)]:
            result = subprocess.run([sys.executable, str(SCRIPT), *argv], capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(result.returncode, expected)
            self.assertFalse(json.loads(result.stdout)['ok'])
            self.assertEqual(result.stderr, '')

    def test_external_indexes_preserved_with_anchor_and_baseline(self):
        self.ready(); self.store.execute('publish', batch=self.batch)
        self.begin('next'); self.save('next'); self.review('stage'); self.review('handover'); self.approve()
        for target in [self.store.home / '对话目录.md', self.store.root / '项目目录.md']:
            with self.subTest(target=target.name):
                original = target.read_bytes()
                edited = original + b'\nSYNTHETIC_EXTERNAL_NOTE_DO_NOT_OVERWRITE\n'
                target.write_bytes(edited)
                state_before = self.store.state_path.read_bytes()
                baseline_before = self.store.project_baseline.read_bytes()
                with self.assertRaises(StoreError):
                    self.store.execute('publish', batch=self.batch)
                self.assertEqual(target.read_bytes(), edited)
                self.assertEqual(self.store.state_path.read_bytes(), state_before)
                self.assertEqual(self.store.project_baseline.read_bytes(), baseline_before)
                self.assertFalse((self.store.home / '阶段单元/阶段-002.md').exists())
                target.write_bytes(original)

    def test_unknown_false_terminal_and_malformed_journals_block_project(self):
        self.ready(); self.assertEqual(self.crash_publish('接手单元.md').returncode, 91)
        journal = json.loads(self.store.journal_path.read_text(encoding='utf-8'))
        other = Store(str(self.project), str(uuid.uuid4()))
        variants = [{**journal, 'status': v} for v in ('pendign', 'committed', 'rolled_back')]
        variants += [{**journal, 'operations': []}, {**journal, 'schema_version': 'bogus'},
                     {**journal, 'operations': None}, {'status': 'pending'}]
        for invalid in variants:
            with self.subTest(invalid=invalid.get('status')):
                content = module.encode(invalid)
                self.store.journal_path.write_bytes(content)
                result = self.store.execute('status')
                self.assertEqual(result['status'], 'journal_conflict')
                self.assertIn(self.thread, result['transaction_issues'])
                for operation in ('recover', 'publish'):
                    with self.assertRaises(StoreError):
                        self.store.execute(operation, batch=self.batch)
                with self.assertRaises(StoreError):
                    other.execute('begin', coverage_file=str(self.root / 'coverage.json'))
                self.assertEqual(self.store.journal_path.read_bytes(), content)
                self.assertIsNone(self.store.load()['published_anchor'])

    def test_invalid_json_journal_status_reports_and_blocks(self):
        self.ready(); self.assertEqual(self.crash_publish('接手单元.md').returncode, 91)
        self.store.journal_path.write_bytes(b'{')
        self.assertEqual(self.store.execute('status')['status'], 'journal_conflict')
        with self.assertRaises(StoreError):
            self.store.execute('recover', batch=self.batch)
        other = Store(str(self.project), str(uuid.uuid4()))
        with self.assertRaises(StoreError):
            other.execute('begin', coverage_file=str(self.root / 'coverage.json'))
        self.assertEqual(self.store.journal_path.read_bytes(), b'{')

    def test_terminal_receipt_mismatch_or_missing_blocks(self):
        self.ready(); self.store.execute('publish', batch=self.batch)
        journal = json.loads(self.store.journal_path.read_text(encoding='utf-8'))
        receipt = self.store.receipt_path(journal)
        data = receipt.read_bytes()
        for corrupt in (b'{}', None):
            with self.subTest(corrupt=corrupt):
                if corrupt is None:
                    receipt.unlink()
                else:
                    receipt.write_bytes(corrupt)
                self.assertEqual(self.store.execute('status')['status'], 'journal_conflict')
                with self.assertRaises(StoreError):
                    self.store.execute('recover', batch=self.batch)
                receipt.write_bytes(data)

    def test_committed_receipt_must_agree_with_publication_state(self):
        self.ready(); self.store.execute('publish', batch=self.batch)
        state = self.store.load()
        state['publications'] = []; state['phase_number'] = 0; state['published_anchor'] = None
        self.store.state_path.write_bytes(module.encode(state))
        self.assertEqual(self.store.execute('status')['status'], 'journal_conflict')
        with self.assertRaises(StoreError):
            self.store.execute('recover', batch=self.batch)

    def test_project_baseline_shared_across_sequential_chats(self):
        first_store, first_thread = self.store, self.thread
        self.ready(); self.store.execute('publish', batch=self.batch)
        first_batch = self.batch
        self.store = Store(str(self.project), str(uuid.uuid4())); self.thread = self.store.thread
        self.ready(); self.store.execute('publish', batch=self.batch)
        second = self.thread
        self.assertTrue(first_store.execute('recover', batch=first_batch)['already_recovered'])
        self.store, self.thread = first_store, first_thread
        self.begin('next'); self.save('next'); self.review('stage'); self.review('handover'); self.approve()
        self.store.execute('publish', batch=self.batch)
        index = (self.store.root / '项目目录.md').read_text(encoding='utf-8')
        self.assertIn(first_thread, index); self.assertIn(second, index)
        baseline = module.read_json(self.store.project_baseline)
        self.assertEqual(baseline['index_sha256'], self.store.file_hash(self.store.root / '项目目录.md'))

    def test_rollback_terminal_allows_later_batches_and_other_chat(self):
        self.ready(); self.assertEqual(self.crash_publish('接手单元.md').returncode, 91)
        old = self.batch
        self.store.execute('recover', batch=old, mode='rollback')
        self.store.execute('cancel', batch=old, reason='user cancelled synthetic rolled-back batch')
        self.begin('later'); self.save('later')
        self.assertTrue(self.store.execute('recover', batch=old)['already_recovered'])
        other = Store(str(self.project), str(uuid.uuid4()))
        other.execute('begin', coverage_file=str(self.root / 'coverage.json'))
        self.assertEqual(self.store.execute('status')['pending_publications'], [])

    def test_baseline_rollback_and_no_premature_update(self):
        self.ready(); self.store.execute('publish', batch=self.batch)
        before = self.store.project_baseline.read_bytes()
        self.begin('next'); self.save('next'); self.review('stage'); self.review('handover'); self.approve()
        self.assertEqual(self.crash_publish('接手单元.md').returncode, 91)
        self.assertEqual(self.store.project_baseline.read_bytes(), before)
        self.store.execute('recover', batch=self.batch, mode='rollback')
        self.assertEqual(self.store.project_baseline.read_bytes(), before)

    def test_baseline_written_then_crash_can_rollback(self):
        self.ready(); self.store.execute('publish', batch=self.batch)
        before = self.store.project_baseline.read_bytes()
        self.begin('next'); self.save('next'); self.review('stage'); self.review('handover'); self.approve()
        self.assertEqual(self.crash_publish('project-baseline.json').returncode, 91)
        self.assertNotEqual(self.store.project_baseline.read_bytes(), before)
        self.assertEqual(self.store.execute('status')['status'], 'publishing')
        self.store.execute('recover', batch=self.batch, mode='rollback')
        self.assertEqual(self.store.project_baseline.read_bytes(), before)

    def test_receipt_written_then_crash_recovery_same_direction(self):
        self.ready()
        original = self.store.write
        def fail_after_receipt(path, data):
            original(path, data)
            if path.parent.name == 'receipts':
                raise OSError('synthetic failure after receipt')
        self.store.write = fail_after_receipt
        with self.assertRaises(OSError):
            self.store.execute('publish', batch=self.batch)
        self.store.write = original
        with self.assertRaises(StoreError):
            self.store.execute('recover', batch=self.batch, mode='rollback')
        self.store.execute('recover', batch=self.batch)
        self.assertTrue(self.store.execute('recover', batch=self.batch)['already_recovered'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
