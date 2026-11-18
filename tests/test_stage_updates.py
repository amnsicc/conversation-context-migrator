"""Compression stages updated by real transactions; all reports/approval are SYNTHETIC."""
from unittest.mock import patch
from urllib.parse import unquote
import unittest
import test_store as base


class StageUpdateTests(unittest.TestCase):
    def setUp(self):
        self.t = base.StoreTests('test_status_does_not_create_unused_archive')
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def begin(self, key='SYNTHETIC:first-visible', start='SYNTHETIC:U1', end='SYNTHETIC:U8', **extra):
        cov = {'start': start, 'end': end, 'previous_compaction': None,
               'original_visibility': 'SYNTHETIC complete raw fixture', 'stage_key': key, **extra}
        path = self.t.jsonfile('stage-coverage.json', cov)
        self.t.batch = self.t.store.execute('begin', coverage_file=path)['batch_id']
        return self.t.batch

    def publish(self, text='SYNTHETIC phase content'):
        t = self.t
        t.save(text)
        t.store.execute('prepare-publication', batch=t.batch)
        t.review('stage'); t.review('handover'); t.approve()
        t.store.execute('publish', batch=t.batch)

    def stage(self, n=1):
        return self.t.store.home / f'阶段单元/阶段-{n:03d}.md'

    def test_three_updates_one_stage_old_bytes_retained_and_index_unique(self):
        t = self.t
        for i in range(3):
            batch = self.begin(end=f'SYNTHETIC:U{8+i}')
            self.publish(f'SYNTHETIC accumulated revision {i}')
            self.assertEqual(t.store.load()['phase_number'], 1)
            self.assertEqual(len(list(self.stage().parent.glob('*.md'))), 1)
            if i:
                self.assertEqual((t.store.home / f'.恢复备份/{batch}/0').read_text(encoding='utf-8'),
                                 f'SYNTHETIC accumulated revision {i-1}')
            self.assertTrue(t.store.execute('status')['candidate_integrity'])
            self.assertFalse(t.store.pending())
        self.assertEqual(len(t.store.load()['publications']), 3)
        self.assertEqual((t.store.home/'对话目录.md').read_text(encoding='utf-8').count('[阶段001]'), 1)

    def test_no_approval_preserves_both_formal_files_and_anchor(self):
        t = self.t; self.begin(); self.publish('SYNTHETIC old')
        old = {p: p.read_bytes() for p in (self.stage(), t.store.home/'接手单元.md')}
        anchor = t.store.load()['published_anchor']
        self.begin(end='SYNTHETIC:U20'); t.save('SYNTHETIC new')
        t.store.execute('prepare-publication', batch=t.batch)
        t.review('stage'); t.review('handover')
        with self.assertRaises(base.StoreError):
            t.store.execute('publish', batch=t.batch)
        self.assertEqual(t.store.load()['published_anchor'], anchor)
        for p, data in old.items(): self.assertEqual(p.read_bytes(), data)

    def test_new_compaction_creates_next_stage_without_filling_unsaved_tail(self):
        t = self.t; self.begin(end='SYNTHETIC:U8'); self.publish('SYNTHETIC through U8 only')
        self.begin(key='SYNTHETIC:compact-at-U15', start='SYNTHETIC:U16',
                   end='SYNTHETIC:U22', previous_compaction='SYNTHETIC:compact-at-U15')
        self.publish('SYNTHETIC U16-U22; U9-U15 unavailable')
        self.assertEqual(t.store.load()['phase_number'], 2)
        self.assertEqual(self.stage().read_text(encoding='utf-8'), 'SYNTHETIC through U8 only')
        self.assertIn('U9-U15 unavailable', self.stage(2).read_text(encoding='utf-8'))

    def test_reject_changed_start_changed_boundary_and_reopening_older_stage(self):
        self.begin(); self.publish()
        for kwargs in ({'start':'SYNTHETIC:U9'}, {'previous_compaction':'SYNTHETIC:different'}):
            with self.assertRaises(base.StoreError): self.begin(**kwargs)
        self.begin(key='SYNTHETIC:compact-2', start='SYNTHETIC:U20', previous_compaction='SYNTHETIC:compact-2')
        self.publish()
        with self.assertRaises(base.StoreError): self.begin()

    def test_key_change_requires_compaction_boundary(self):
        self.begin(); self.publish()
        with self.assertRaises(base.StoreError): self.begin(key='SYNTHETIC:not-a-compression')

    def test_new_compaction_observation_cannot_reuse_old_stage_key(self):
        t = self.t; path, r = t.store.reminder_state()
        r['post_compact'] = 'SYNTHETIC:compact-A'; t.store.write(path, base.module.encode(r))
        self.begin(); self.publish()
        r['post_compact'] = 'SYNTHETIC:compact-B'; t.store.write(path, base.module.encode(r))
        with self.assertRaises(base.StoreError): self.begin()
        self.begin(key='SYNTHETIC:compact-B', start='SYNTHETIC:U20', previous_compaction='SYNTHETIC:compact-B')
        self.publish()
        self.assertEqual(t.store.load()['phase_number'], 2)

    def test_stale_hook_observation_does_not_block_source_located_new_compaction(self):
        t = self.t; path, r = t.store.reminder_state()
        r['post_compact'] = 'SYNTHETIC:compact-A'; t.store.write(path, base.module.encode(r))
        self.begin(); self.publish()
        self.begin(key='SYNTHETIC:source-located-B', start='SYNTHETIC:U20',
                   previous_compaction='SYNTHETIC:source-located-B')
        self.publish()
        self.assertEqual(t.store.load()['phase_number'], 2)

    def test_first_new_observation_after_publication_requires_new_stage(self):
        t = self.t; self.begin(); self.publish()
        path, r = t.store.reminder_state()
        r['post_compact'] = 'SYNTHETIC:first-observed-compaction'
        t.store.write(path, base.module.encode(r))
        with self.assertRaises(base.StoreError): self.begin()

    def test_same_stage_target_links_resolve_and_cancel_keeps_formal_bytes(self):
        t = self.t; self.begin(); self.publish('SYNTHETIC old')
        self.begin(end='SYNTHETIC:U25')
        stage=t.root/'links-stage.md'; hand=t.root/'links-hand.md'
        stage.write_text('[hand](handover.md)\n',encoding='utf-8')
        hand.write_text('[stage](stage.md)\n',encoding='utf-8')
        t.store.execute('save-candidate',batch=t.batch,stage=str(stage),handover=str(hand))
        t.store.execute('prepare-publication',batch=t.batch)
        plan=t.store.load()['publication_plan']
        self.assertEqual(plan['outputs']['stage']['target'],'阶段单元/阶段-001.md')
        self.assertIn('阶段-001.md', unquote((t.store.home/plan['outputs']['handover']['path']).read_text(encoding='utf-8')))
        t.store.execute('cancel',batch=t.batch,reason='SYNTHETIC cancellation')
        self.assertEqual(self.stage().read_text(encoding='utf-8'),'SYNTHETIC old')

    def test_real_process_exit_during_replacement_can_complete(self):
        t=self.t; self.begin(); self.publish('SYNTHETIC old')
        self.begin(end='SYNTHETIC:U40'); t.save('SYNTHETIC through U40')
        t.store.execute('prepare-publication',batch=t.batch)
        t.review('stage'); t.review('handover'); t.approve()
        plan=t.store.load()['publication_plan']
        expected={r:(t.store.home/p['path']).read_bytes() for r,p in plan['outputs'].items()}
        self.assertEqual(t.crash_publish('阶段-001.md').returncode,91)
        self.assertTrue(t.store.execute('status')['pending_publications'])
        t.store.execute('recover',batch=t.batch,mode='complete')
        for role,p in plan['outputs'].items():
            self.assertEqual((t.store.home/p['target']).read_bytes(),expected[role])
        self.assertEqual(t.store.load()['phase_number'],1)

    def test_unknown_compaction_blocks_even_unprotected_keyed_begin(self):
        t = self.t; path, r = t.store.reminder_state()
        r['cycle_uncertain'] = True; t.store.write(path, base.module.encode(r))
        with self.assertRaises(base.StoreError): self.begin()

    def test_legacy_adoption_requires_exact_latest_batch_and_preserves_old_start(self):
        t = self.t; t.ready(); t.store.execute('publish', batch=t.batch); old = t.batch
        with self.assertRaises(base.StoreError):
            self.begin(start='msg:start', replace_batch='b-'+'0'*32)
        with self.assertRaises(base.StoreError): self.begin(replace_batch=old)
        self.begin(start='msg:start', replace_batch=old); self.publish('SYNTHETIC adopted stage')
        self.assertEqual(t.store.load()['phase_number'], 1)
        self.assertEqual(t.store.load()['publications'][-1]['replaces_batch'], old)
        with self.assertRaises(base.StoreError): t.begin()

    def test_legacy_adoption_after_cancel_uses_published_coverage(self):
        t = self.t; t.ready(); t.store.execute('publish', batch=t.batch); old = t.batch
        t.begin('SYNTHETIC:different-draft'); t.store.execute('cancel', batch=t.batch, reason='SYNTHETIC cancel')
        self.begin(start='msg:start', replace_batch=old); self.publish()
        self.assertEqual(t.store.load()['phase_number'], 1)

    def test_external_stage_edit_rejected_before_overwrite(self):
        t = self.t; self.begin(); self.publish()
        self.stage().write_text('SYNTHETIC external edit', encoding='utf-8')
        with self.assertRaises(base.StoreError): self.begin()
        self.assertEqual(self.stage().read_text(encoding='utf-8'), 'SYNTHETIC external edit')

    def test_replacement_crash_rollback_retry_keeps_exact_approved_bytes(self):
        t = self.t; self.begin(); self.publish('SYNTHETIC old')
        old = self.stage().read_bytes(); old_hand = (t.store.home/'接手单元.md').read_bytes()
        self.begin(end='SYNTHETIC:U30'); t.save('SYNTHETIC new through U30')
        t.store.execute('prepare-publication', batch=t.batch)
        t.review('stage'); t.review('handover'); t.approve()
        approved = {r:(t.store.home / p['path']).read_bytes() for r,p in t.store.load()['publication_plan']['outputs'].items()}
        write = t.store.write
        def fail(path, data):
            if path == t.store.home/'接手单元.md': raise OSError('SYNTHETIC crash after stage replacement')
            return write(path, data)
        with patch.object(t.store, 'write', side_effect=fail):
            with self.assertRaises(OSError): t.store.execute('publish', batch=t.batch)
        self.assertEqual(self.stage().read_bytes(), approved['stage'])
        t.store.execute('recover', batch=t.batch, mode='rollback')
        self.assertEqual(self.stage().read_bytes(), old)
        self.assertEqual((t.store.home/'接手单元.md').read_bytes(), old_hand)
        t.store.execute('publish', batch=t.batch)
        self.assertEqual(self.stage().read_bytes(), approved['stage'])
        self.assertEqual((t.store.home/'接手单元.md').read_bytes(), approved['handover'])
        self.assertEqual(t.store.load()['phase_number'], 1)

    def test_old_committed_receipt_valid_after_same_stage_revision(self):
        t = self.t; self.begin(); self.publish('SYNTHETIC old')
        journal = base.module.read_json(t.store.journal_path)
        old_batch = t.batch
        self.begin(end='SYNTHETIC:U20'); self.publish('SYNTHETIC new')
        t.store.verify_terminal(journal)
        self.assertTrue(t.store.execute('publish', batch=old_batch)['already_published'])
        self.stage().write_text('SYNTHETIC bad edit', encoding='utf-8')
        with self.assertRaises(base.StoreError): t.store.verify_terminal(journal)

    def test_revision_invalidates_reports_and_approval_in_replacement_batch(self):
        t = self.t; self.begin(); self.publish('SYNTHETIC old')
        self.begin(end='SYNTHETIC:U20'); t.save('SYNTHETIC first draft')
        t.store.execute('prepare-publication', batch=t.batch)
        t.review('stage'); t.review('handover'); t.approve()
        t.save('SYNTHETIC corrected draft')
        self.assertIsNone(t.store.load()['approval'])
        self.assertEqual(t.store.load()['reviews'], {})
        with self.assertRaises(base.StoreError): t.store.execute('publish', batch=t.batch)
        self.assertEqual(self.stage().read_text(encoding='utf-8'), 'SYNTHETIC old')


if __name__ == '__main__':
    unittest.main()
