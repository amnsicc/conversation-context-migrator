import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


def module(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[1] / 'skill/context-scroll/scripts' / (name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


h = module('conversation_history')

THREAD = '11111111-1111-1111-1111-111111111111'


def message(role, text, sec, **extra):
    return {'timestamp': f'2026-01-01T00:00:{sec:02}Z', 'type': 'response_item',
            'payload': {'type': 'message', 'role': role, 'content': [{'type': 'input_text' if role == 'user' else 'output_text', 'text': text}], **extra}}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.report = self.project / 'SYNTHETIC' / '.state' / 'history-test.json'

    def tearDown(self):
        self.temp.cleanup()

    def log(self, rows, suffix='', identity=THREAD):
        path = self.sessions / ('rollout-' + THREAD + suffix + '.jsonl')
        meta = {'type': 'session_meta', 'payload': {'id': identity}}
        path.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in [meta, *rows]) + '\n', encoding='utf-8')
        return path

    def prepare(self, path, line, **kw):
        self.end_ref = str(path.resolve()) + '#L' + str(line)
        return h.prepare(self.sessions, THREAD, self.end_ref, self.report, **kw)

    def ack_all(self):
        state = h.load_verified(self.report)
        for i in range(len(state['chunks'])):
            result = h.read_chunk(self.report, i)
            h.acknowledge(self.report, i, result['ack_token'])

    def test_recover_early_assistant_and_cutoff_not_summary_or_tools(self):
        path = self.log([message('user', 'old question', 1), message('assistant', 'early original retained', 2),
                         {'type': 'compacted', 'timestamp': '2026-01-01T00:00:03Z', 'payload': {'summary': 'not the original'}},
                         {'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': 'not chat'}},
                         message('assistant', 'hidden reasoning', 4, channel='analysis'), message('user', 'distill all', 5),
                         message('assistant', 'self-generated recovery output', 6)])
        report = self.prepare(path, 7)
        self.assertEqual(report['messages'], 3)
        texts = [h.read_chunk(self.report, i)['text'] for i in range(report['chunks'])]
        self.assertEqual(texts, ['old question', 'early original retained', 'distill all'])
        self.ack_all()
        with self.assertRaises(ValueError):
            h.validate_coverage(self.report, THREAD, self.end_ref)
        h.review(self.report, 'compaction', 'Earlier original messages checked in retained prefix')
        self.assertFalse(h.validate_coverage(self.report, THREAD, self.end_ref)['partial'])

    def test_false_filename_identity_and_no_log_are_gaps(self):
        self.log([message('user', 'foreign', 1)], identity='different-thread')
        result = h.inventory(self.sessions, THREAD)
        self.assertFalse(result['files'])
        self.assertIn('candidate_rejected', [x['kind'] for x in result['gaps']])
        with self.assertRaises(ValueError):
            h.prepare(self.sessions, THREAD, 'fake#L1', self.report)

    def test_real_repeated_text_preserved_event_mirror_not_duplicated(self):
        event = {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'repeat'}}
        path = self.log([message('user', 'repeat', 1), event, message('user', 'repeat', 2), event,
                         message('user', 'all', 3)])
        report = self.prepare(path, 6)
        self.assertEqual(report['messages'], 3)
        self.assertFalse(report['gaps'])

    def test_event_only_repetition_is_not_silently_lost(self):
        event = {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'repeat'}}
        path = self.log([message('user', 'repeat', 1), event, event, message('user', 'all', 3)])
        report = self.prepare(path, 5)
        self.assertIn('event_without_canonical_message', [x['kind'] for x in report['gaps']])

    def test_multiple_logs_need_review_and_stable_id_dedup(self):
        self.log([message('user', 'question', 1, id='stable1')], '-a')
        path = self.log([message('user', 'question', 1, id='stable1'), message('user', 'all', 3)], '-b')
        report = self.prepare(path, 3)
        self.assertEqual(report['messages'], 2)
        self.ack_all()
        with self.assertRaises(ValueError):
            h.validate_coverage(self.report, THREAD, self.end_ref)
        h.review(self.report, 'overlap', 'Stable message identity and continuation checked')
        self.assertEqual(h.validate_coverage(self.report, THREAD, self.end_ref)['messages'], 2)

    def test_unread_chunk_blocks_and_large_message_is_split(self):
        path = self.log([message('assistant', 'abcdefghijklm', 1), message('user', 'all', 2)])
        report = self.prepare(path, 3, chunk_chars=4)
        self.assertEqual(report['chunks'], 5)
        out = h.read_chunk(self.report, 0)
        h.acknowledge(self.report, 0, out['ack_token'])
        with self.assertRaises(ValueError):
            h.validate_coverage(self.report, THREAD, self.end_ref)
        self.ack_all()
        self.assertEqual(h.validate_coverage(self.report, THREAD, self.end_ref)['chunks'], 5)

    def test_append_allowed_but_rewrite_fails(self):
        path = self.log([message('user', 'all', 1)])
        self.prepare(path, 2)
        self.ack_all()
        with path.open('a', encoding='utf-8') as f:
            f.write(json.dumps(message('assistant', 'after fixed request', 2)) + '\n')
        self.assertEqual(h.validate_coverage(self.report, THREAD, self.end_ref)['messages'], 1)
        path.write_text(path.read_text(encoding='utf-8').replace('all', 'bad'), encoding='utf-8')
        with self.assertRaises(ValueError):
            h.validate_coverage(self.report, THREAD, self.end_ref)

    def test_gaps_require_user_scope_decision_and_partial_status(self):
        path = self.log([message('user', 'all', 1)])
        with path.open('a', encoding='utf-8') as f:
            f.write('{broken}\n')
        self.prepare(path, 2)
        self.ack_all()
        with self.assertRaises(ValueError):
            h.validate_coverage(self.report, THREAD, self.end_ref)
        h.review(self.report, 'partial', 'Explicit user message accepts missing damaged record')
        with self.assertRaises(ValueError):
            h.validate_coverage(self.report, THREAD, self.end_ref)
        self.assertTrue(h.validate_coverage(self.report, THREAD, self.end_ref, partial=True)['partial'])

    def test_removed_manifest_chunk_cannot_make_reading_complete(self):
        path = self.log([message('assistant', 'early message', 1), message('user', 'all', 2)])
        self.prepare(path, 3)
        state = h.load_verified(self.report)
        state['chunks'].pop(0)
        state['acknowledged'] = [0]
        h.save(self.report, state)
        with self.assertRaises(ValueError):
            h.validate_coverage(self.report, THREAD, self.end_ref)

    def test_deleted_gap_is_rederived_from_original(self):
        path = self.log([message('user', 'all', 1)])
        with path.open('a', encoding='utf-8') as f:
            f.write('{broken}\n')
        self.prepare(path, 2)
        self.ack_all()
        state = h.load_verified(self.report)
        state['gaps'] = []
        h.save(self.report, state)
        with self.assertRaises(ValueError):
            h.validate_coverage(self.report, THREAD, self.end_ref)

    def test_deleted_early_source_is_rediscovered(self):
        earlier = self.log([message('assistant', 'early original', 1)], '-early')
        path = self.log([message('user', 'all', 2)], '-last')
        self.prepare(path, 2)
        self.ack_all()
        h.review(self.report, 'overlap', 'Two retained continuation segments checked')
        state = h.load_verified(self.report)
        for key in ('files', 'snapshots'):
            state[key] = [f for f in state[key] if f['path'] != str(earlier)]
        state['chunks'] = [f for f in state['chunks'] if f['path'] != str(earlier)]
        state['messages'] = 1
        state['acknowledged'] = [0]
        h.save(self.report, state)
        with self.assertRaises(ValueError):
            h.validate_coverage(self.report, THREAD, self.end_ref)

    def test_timestamp_conflict_not_silently_omitted(self):
        path = self.log([message('assistant', 'early physically but future timestamp', 9), message('user', 'all', 2)])
        report = self.prepare(path, 3)
        self.assertIn('future_timestamp_before_end_anchor', [g['kind'] for g in report['gaps']])
        self.ack_all()
        with self.assertRaises(ValueError):
            h.validate_coverage(self.report, THREAD, self.end_ref)

    def test_analysis_phase_without_channel_never_exports(self):
        path = self.log([message('assistant', 'private chain of thought', 1, phase='analysis'), message('user', 'all', 2)])
        report = self.prepare(path, 3)
        self.assertEqual(report['messages'], 1)
        self.assertEqual(h.read_chunk(self.report, 0)['text'], 'all')


    def test_final_answer_and_message_id_variants_are_preserved(self):
        path = self.log([message('assistant','old',1,id='one',phase='final_answer'),
                         message('assistant','new',2,id='two',phase='final'),
                         message('user','stop',3,id='three')])
        self.prepare(path,4)
        self.ack_all()
        state=h.load_verified(self.report)
        self.assertEqual([part['message_id'] for part in state['chunks']], ['one','two','three'])
        request=dict(report=str(self.report), thread=THREAD, end_ref=self.end_ref)
        coverage=h.coverage_for_incremental(request,THREAD,None)
        self.assertEqual(coverage['start'],str(path.resolve())+'#L2')
        h.verify_incremental(coverage, THREAD)
        with self.assertRaises(ValueError):
            h.verify_incremental(dict(coverage,end='changed'), THREAD)

    def test_foreign_log_coverage_is_rechecked_by_host_begin(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
        from store import Store, StoreError, encode
        path = self.log([message('user','source text',1),message('user','end',2)])
        self.prepare(path,3)
        self.ack_all()
        host = '00000000-0000-4000-8000-000000000309'
        coverage = h.coverage_for_incremental(dict(report=str(self.report),thread=THREAD,
            end_ref=self.end_ref,host_start='SYNTHETIC:start',host_end='SYNTHETIC:end'),host,None)
        self.assertEqual(coverage['source_thread'],THREAD)
        self.assertEqual(coverage['host_thread'],host)
        self.assertEqual(coverage['end'],'SYNTHETIC:end')
        location = self.root/'coverage.json'
        location.write_bytes(encode(coverage))
        self.project.mkdir(exist_ok=True)
        store=Store(str(self.project),host)
        store.execute('begin',coverage_file=str(location))
        self.assertFalse(Store(str(self.project),THREAD).state_path.exists())
        path.write_bytes(path.read_bytes().replace(b'source text',b'changed old'))
        with self.assertRaises(StoreError):
            store.check_source_coverage(coverage)
