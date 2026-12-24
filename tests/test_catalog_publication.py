"""Real CLI and disposable SYNTHETIC review/approval fixtures."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import test_store as base


class FusionCase(unittest.TestCase):
    def setUp(self):
        self.t = t = base.StoreTests('test_status_does_not_create_unused_archive')
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.batch = None

    def cli(self, operation, *args, code=0):
        t = self.t
        result = subprocess.run([sys.executable, '-B', str(base.SCRIPT), '--project', str(t.project),
                                 '--thread', t.thread, operation, *map(str, args)],
                                env=dict(os.environ, PYTHONIOENCODING='utf-8'),
                                capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(result.returncode, code, (operation, result.stdout, result.stderr))
        return json.loads(result.stdout)

    def begin(self, start='U1', end='U10', previous=None, unit=None):
        coverage = dict(unit_model='incremental_v1', start='SYNTHETIC:' + start,
                        end='SYNTHETIC:' + end, previous_successful_anchor=previous,
                        previous_unit_id=unit, previous_compaction=None, original_visibility='SYNTHETIC')
        self.batch = self.cli('begin', '--coverage-file', self.t.jsonfile('coverage.json', coverage))['batch_id']

    def save(self, summary='SYNTHETIC directory', code=0):
        t = self.t
        metadata = dict(chat=dict(title='SYNTHETIC chat', summary=summary, tags=['topic'], keywords=[]),
                        stage=dict(summary='SYNTHETIC stage', tags=[]),
                        handover=dict(summary='SYNTHETIC handover', tags=[]), materials=[], material_ids=[],
                        topic_handling=[], source_refs=['SYNTHETIC:U1'])
        for role in ('stage', 'handover'):
            (t.root / f'{role}.md').write_text(f'SYNTHETIC {role}: {summary}\nSYNTHETIC second line\n', encoding='utf-8')
        return self.cli('save-candidate', '--batch', self.batch, '--stage', t.root / 'stage.md',
                        '--handover', t.root / 'handover.md', '--metadata',
                        t.jsonfile('metadata.json', metadata), code=code)

    def prepare(self):
        return self.cli('prepare-publication', '--batch', self.batch)['candidates']

    def review(self, role, candidate, *, reviewer=None, missing=False, code=0):
        items = candidate['publication_plan']['artifacts']
        data = dict(thread_id=self.t.thread, batch_id=self.batch, content_hash=candidate['content_hash'],
                    message_ref='SYNTHETIC:review:' + role, role=role, verdict='pass',
                    reviewer_id=reviewer or 'SYNTHETIC-agent-' + role, summary='SYNTHETIC fixture',
                    covered_artifacts=[dict(artifact_id=x['artifact_id'], sha256=x['sha256'])
                                       for x in items if x['semantic_owner'] == role and not missing])
        self.cli('record-review', '--batch', self.batch, '--review-file',
                 self.t.jsonfile('review.json', data), code=code)

    def approve(self, candidate, code=0):
        data = dict(thread_id=self.t.thread, batch_id=self.batch, content_hash=candidate['content_hash'],
                    message_ref='SYNTHETIC:user', user_text='SYNTHETIC approve full set',
                    decision='approve', scope='both')
        self.cli('record-approval', '--batch', self.batch, '--approval-file',
                 self.t.jsonfile('approval.json', data), code=code)

    def approved(self, summary='SYNTHETIC directory'):
        self.save(summary)
        candidate = self.prepare()
        self.review('stage', candidate)
        self.review('handover', candidate)
        self.approve(candidate)
        return candidate


class CatalogPublicationTests(FusionCase):
    def test_explicit_leave_legacy_publishes_only_to_new_archive(self):
        t = self.t
        legacy = t.project / '对话上下文迁移'
        legacy.mkdir()
        original = {'上下文单元索引.md': b'SYNTHETIC old index\r\n',
                    '旧接手.md': b'SYNTHETIC old handover\r\n'}
        for name, payload in original.items():
            (legacy / name).write_bytes(payload)
        coverage = dict(unit_model='incremental_v1', mode='first_visible', start='SYNTHETIC:U1',
                        end='SYNTHETIC:U10', previous_compaction=None,
                        previous_successful_anchor=None, previous_unit_id=None,
                        original_visibility='SYNTHETIC current scope')
        def command(value, code=0):
            return self.cli('begin', '--coverage-file', t.jsonfile('coverage.json', value), code=code)

        self.assertIn('legacy', command(coverage, code=3)['error'].lower())
        malformed = dict(decision='leave_in_place', message_ref=' ', user_text='SYNTHETIC skip upgrade')
        command(dict(coverage, legacy_archive_instruction=malformed), code=2)
        self.assertIsNone(t.store.load())
        instruction = dict(malformed, message_ref='SYNTHETIC:user')
        untracked = t.store.root / '项目目录.md'
        untracked.write_bytes(b'SYNTHETIC untracked new target')
        result = command(dict(coverage, legacy_archive_instruction=instruction), code=3)
        self.assertIn('Untracked project', result['error'])
        self.assertEqual(untracked.read_bytes(), b'SYNTHETIC untracked new target')
        untracked.unlink()
        self.batch = command(dict(coverage, legacy_archive_instruction=instruction))['batch_id']
        self.assertEqual(t.store.load()['coverage']['legacy_archive_instruction'], instruction)
        self.approved()
        self.assertEqual(self.cli('publish', '--batch', self.batch)['status'], 'published')
        self.assertTrue((t.store.home / '蒸馏单元/蒸馏-001.md').is_file())
        self.assertTrue((t.store.root / '项目目录.md').is_file())
        self.assertEqual({p.name: p.read_bytes() for p in legacy.iterdir()}, original)

    def test_bootstrap_requires_structured_scope_confirmation(self):
        coverage = dict(unit_model='incremental_v1', start='SYNTHETIC:U1', end='SYNTHETIC:U10',
                        previous_successful_anchor=None, previous_unit_id=None, previous_compaction=None,
                        original_visibility='SYNTHETIC partial', mode='bootstrap',
                        history_sources=[dict(kind='inherited_summary', locator='SYNTHETIC:source',
                                              scope='SYNTHETIC first section')],
                        known_gaps=['SYNTHETIC original missing'],
                        scope_confirmation=dict(message_ref='SYNTHETIC:user', user_text='SYNTHETIC approve range'))
        for override in (dict(scope_confirmation=[]),
                         dict(scope_confirmation=dict(message_ref=True, user_text=True)),
                         dict(history_sources='SYNTHETIC bad'), dict(history_sources=[{}]),
                         dict(known_gaps=True), dict(known_gaps=[False])):
            with self.subTest(override=override):
                request = self.t.jsonfile('coverage.json', dict(coverage, **override))
                result = self.cli('begin', '--coverage-file', request, code=2)
                self.assertFalse(result['ok'])
                self.assertIsNone(self.t.store.load())
        request = self.t.jsonfile('coverage.json', coverage)
        result = self.cli('begin', '--coverage-file', request)
        self.assertEqual(result['distill_assignment']['number'], 1)
        self.assertIsNone(self.t.store.load()['published_anchor'])

    def test_two_distillations_without_compaction_create_two_fixed_units(self):
        self.begin()
        candidate = self.approved()
        t = self.t
        reviewed = {a['target']: (t.store.home / a['path']).read_bytes()
                    for a in candidate['publication_plan']['artifacts'] if a.get('target')}
        first = self.cli('publish', '--batch', self.batch)['publication']
        for target, expected in reviewed.items():
            self.assertEqual((t.store.root / target).read_bytes(), expected)
        unit1 = t.store.home / '蒸馏单元/蒸馏-001.md'
        first_bytes = unit1.read_bytes()
        first_handover = (t.store.home / '接手单元.md').read_bytes()
        self.begin('U11', 'U20', 'SYNTHETIC:U10', first['unit_id'])
        self.approved('SYNTHETIC second directory')
        self.cli('publish', '--batch', self.batch)
        self.assertTrue(self.cli('publish', '--batch', self.batch)['already_published'])
        self.assertEqual(unit1.read_bytes(), first_bytes)
        self.assertNotEqual((t.store.home / '接手单元.md').read_bytes(), first_handover)
        self.assertTrue((t.store.home / '蒸馏单元/蒸馏-002.md').is_file())
        self.assertEqual(t.store.load()['published_anchor'], 'SYNTHETIC:U20')

    def test_material_metadata_edit_invalidates_both_reviews(self):
        self.begin()
        candidate = self.approved()
        path = self.t.store.batch_dir(self.batch) / 'metadata.json'
        data = json.loads(path.read_text(encoding='utf-8'))
        data['materials'].append({'material_id': 'SYNTHETIC-changed'})
        path.write_text(json.dumps(data), encoding='utf-8')
        self.cli('publish', '--batch', self.batch, code=3)
        self.assertIsNone(self.t.store.load()['published_anchor'])
        self.assertTrue(candidate['content_hash'])

    def test_review_coverage_identity_and_revision_limit(self):
        self.begin()
        self.save()
        candidate = self.prepare()
        self.approve(candidate, code=3)
        self.review('stage', candidate, missing=True, code=3)
        self.review('stage', candidate, reviewer='SYNTHETIC-same')
        self.review('handover', candidate, reviewer='SYNTHETIC-same', code=3)
        self.review('handover', candidate, reviewer='SYNTHETIC-same ', code=2)
        self.review('handover', candidate, reviewer='SYNTHETIC-same\u200b', code=2)
        for revision in (1, 2):
            self.save(f'SYNTHETIC revision {revision}')
            new = self.prepare()
            self.review('stage', candidate, code=3)
            self.review('stage', new)
            candidate = new
        self.save('SYNTHETIC third revision', code=3)

    def test_cancel_does_not_use_number(self):
        self.begin()
        self.cli('publish', '--batch', self.batch, code=3)
        self.cli('cancel', '--batch', self.batch, '--reason', 'SYNTHETIC test')
        self.begin(end='U11')
        self.assertEqual(self.t.store.load()['distill_assignment']['number'], 1)
        self.assertIsNone(self.t.store.load()['published_anchor'])
