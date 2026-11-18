"""Prepared bytes must be reviewed/approved before exact publication (synthetic records)."""
import json
from pathlib import Path
import re
import unittest
from urllib.parse import unquote
import test_store as base


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.t = base.StoreTests('test_status_does_not_create_unused_archive')
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def drafts(self):
        t = self.t
        t.begin()
        material = t.root / 'data with space.txt'; material.write_text('material')
        t.store.execute('save-material', batch=t.batch, source=str(material), purpose='synthetic material')
        item = t.store.materials(t.store.load())['items'][0]
        stage = t.root / 'stage.md'; handover = t.root / 'handover.md'
        stage.write_text('# stage\n<a id="t01"></a>\n[handover](handover.md#t01)\n'
            '[material](../../' + item['saved_path'] + ')\n`[literal](missing.txt)`\n'
            '```text\n[example](also-missing.txt)\n```\n[remote](https://example.com/a)\n', encoding='utf-8')
        handover.write_text('# handover\n<a id="t01"></a>\n[stage](stage.md#t01)\n'
                           '[m][source]\n[source]: ../../' + item['saved_path'] + '\n', encoding='utf-8')
        t.store.execute('save-candidate', batch=t.batch, stage=str(stage), handover=str(handover))
        return t

    def prepare(self, t):
        return t.store.execute('prepare-publication', batch=t.batch)

    def checks_and_approval(self, t):
        t.review('stage'); t.review('handover'); t.approve()

    def test_exact_prepared_bytes_published_with_working_links(self):
        t = self.drafts(); self.prepare(t); self.checks_and_approval(t)
        plan = t.store.load()['publication_plan']
        expected = {role: (t.store.home / item['path']).read_bytes() for role, item in plan['outputs'].items()}
        t.store.execute('publish', batch=t.batch)
        for role, item in plan['outputs'].items():
            target = t.store.home / item['target']
            self.assertEqual(target.read_bytes(), expected[role])
            text = target.read_text(encoding='utf-8')
            self.assertIn('material' if role == 'stage' else '[m]', text)
            # Only generated live links, not deliberately literal code examples.
            for raw in re.findall(r'\]\(([^)]+)\)', text.split('`[literal]')[0]):
                if raw.startswith('https:'):
                    continue
                dest = unquote(raw.split('#')[0])
                self.assertTrue((target.parent / dest).is_file(), raw)
        self.assertTrue(t.store.execute('status')['candidate_integrity'])

    def test_preparation_invalidates_preparationless_reviews_and_approval(self):
        t = self.drafts(); self.checks_and_approval(t)
        old = t.store.load()['candidates']['content_hash']
        self.prepare(t)
        state = t.store.load()
        self.assertNotEqual(state['candidates']['content_hash'], old)
        self.assertEqual(state['reviews'], {}); self.assertIsNone(state['approval'])
        with self.assertRaises(base.StoreError):
            t.store.execute('publish', batch=t.batch)

    def test_linked_drafts_cannot_publish_without_preparation(self):
        t = self.drafts(); self.checks_and_approval(t)
        with self.assertRaises(base.StoreError):
            t.store.execute('publish', batch=t.batch)
        self.assertFalse((t.store.home / '接手单元.md').exists())

    def test_prepared_tamper_blocks_review_approval_and_publish(self):
        t = self.drafts(); self.prepare(t); self.checks_and_approval(t)
        path = t.store.home / t.store.load()['publication_plan']['outputs']['stage']['path']
        path.write_text('edited after approval')
        self.assertFalse(t.store.execute('status')['candidate_integrity'])
        with self.assertRaises(base.StoreError):
            t.store.execute('publish', batch=t.batch)

    def test_identical_prepare_keeps_valid_reports_and_approval(self):
        t = self.drafts(); self.prepare(t); self.checks_and_approval(t)
        before = t.store.state_path.read_bytes()
        self.assertTrue(self.prepare(t)['unchanged'])
        self.assertEqual(t.store.state_path.read_bytes(), before)

    def test_revision_discards_plan_and_both_old_reports(self):
        t = self.drafts(); self.prepare(t); self.checks_and_approval(t)
        t.save('changed')
        s = t.store.load()
        self.assertIsNone(s['publication_plan']); self.assertEqual(s['reviews'], {})
        self.prepare(t)
        self.assertEqual(t.store.load()['revision_rounds'], 1)

    def test_missing_link_and_unsupported_html_stop_before_review(self):
        t = self.t; t.begin()
        for text in ['[bad](absent.md)', '<a href="absent.md">bad</a>', '[bad](a b.md)', '```text\nnever closed']:
            t.save(text)
            with self.assertRaises(base.StoreError):
                self.prepare(t)
            self.assertIsNone(t.store.load()['publication_plan'])

    def test_prepared_crash_complete_and_rollback(self):
        t = self.drafts(); self.prepare(t); self.checks_and_approval(t)
        self.assertEqual(t.crash_publish('接手单元.md').returncode, 91)
        t.store.execute('recover', batch=t.batch, mode='rollback')
        self.assertFalse((t.store.home / '接手单元.md').exists())
        t.store.execute('publish', batch=t.batch)
        self.assertEqual(t.store.load()['phase_number'], 1)
        self.assertTrue(t.store.execute('status')['candidate_integrity'])

    def test_no_user_approval_leaves_prepared_outputs_unpublished(self):
        t = self.drafts(); self.prepare(t); t.review('stage'); t.review('handover')
        self.assertEqual(t.store.load()['status'], 'awaiting_approval')
        with self.assertRaises(base.StoreError):
            t.store.execute('publish', batch=t.batch)
        self.assertIsNone(t.store.load()['published_anchor'])

    def test_second_batch_prepared_plan_survives_publication(self):
        t = self.drafts(); self.prepare(t); self.checks_and_approval(t)
        t.store.execute('publish', batch=t.batch)
        t.begin('second'); t.save('second current state'); self.prepare(t); self.checks_and_approval(t)
        t.store.execute('publish', batch=t.batch)
        self.assertEqual(t.store.load()['phase_number'], 2)
        self.assertEqual(t.store.load()['publication_plan']['outputs']['stage']['target'], '阶段单元/阶段-002.md')
        self.assertTrue(t.store.execute('status')['candidate_integrity'])

    def test_absolute_local_material_path_rebased_without_reading_contents(self):
        t = self.t; t.begin()
        source = t.root / 'source.txt'; source.write_text('data')
        # URI escaping represents spaces; the destination is computed from the final stage location.
        url = source.as_posix().replace(' ', '%20')
        t.save('[source](' + url + ')'); self.prepare(t)
        plan = t.store.load()['publication_plan']
        output = (t.store.home / plan['outputs']['stage']['path']).read_text(encoding='utf-8')
        link = re.search(r'\]\(([^)]+)\)', output)[1]
        self.assertEqual((t.store.home / plan['outputs']['stage']['target']).parent.joinpath(unquote(link)).resolve(), source)


if __name__ == '__main__':
    unittest.main(verbosity=2)
