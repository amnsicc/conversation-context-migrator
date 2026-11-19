import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
from budget import assess_budget, estimate_text


class TestBudget(unittest.TestCase):
    def test_unknown_is_not_zero(self):
        result = estimate_text('SYNTHETIC文本', None, {'target_model': 'unverified'})
        self.assertEqual(result['kind'], 'unknown')
        self.assertIsNone(result['upper'])

    def test_cost_crosses_available_range(self):
        result = assess_budget([dict(lower=80, upper=120)],
                               dict(window_tokens=1000, used_tokens=850, freshness='fresh'), 50)
        self.assertEqual(result['status'], 'caution')
        self.assertEqual(result['compaction_safety'], 'unknown')

    def test_observation_rejects_stale_cross_thread_and_model_changes(self):
        from datetime import datetime, timedelta, timezone
        import json
        import tempfile
        from budget import observe_context
        from s2_fixture import A, B

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'rollout.jsonl'
            now = datetime.now(timezone.utc)
            rows = [dict(type='session_meta', payload=dict(id=A)),
                    dict(type='turn_context', payload=dict(turn_id='turn-1', model='SYNTHETIC-model')),
                    dict(type='token_usage_record', payload=dict(turn_id='turn-1', root_turn_id='turn-1',
                         thread_id=A, model='SYNTHETIC-model', usage=dict(total_tokens=850))),
                    dict(type='event_msg', timestamp=now.isoformat(), payload=dict(type='token_count',
                         info=dict(last_token_usage=dict(total_tokens=850), model_context_window=1000)))]
            profile = dict(target_model='SYNTHETIC-model', transcript_path=path.name, observation_max_age_seconds=60)

            def write():
                path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

            write()
            self.assertEqual(observe_context(path.parent, A, profile)['used_tokens'], 850)
            self.assertEqual(observe_context(path.parent, A, profile)['freshness'], 'fresh')
            self.assertEqual(observe_context(path.parent, B, profile)['freshness'], 'unknown')
            self.assertEqual(observe_context(path.parent, A, dict(profile, target_model='other'))['freshness'], 'unknown')
            rows[-1]['timestamp'] = (now - timedelta(minutes=2)).isoformat()
            write()
            self.assertEqual(observe_context(path.parent, A, profile)['freshness'], 'stale')
            rows.append(dict(type='compacted', payload={}))
            write()
            self.assertEqual(observe_context(path.parent, A, profile)['freshness'], 'unknown')

    def test_verified_callable_counts_only_its_specified_basis(self):
        calls = []
        def count(text):
            calls.append(text)
            return {'SYNTHETIC 字': 11}[text]
        profile = dict(target_model='SYNTHETIC', tokenizer_id='literal-synthetic', tokenizer_verified=True,
                       source_sha256='1' * 64, read_option={'mode': 'text', 'range': {'kind': 'full'}})
        result = estimate_text('SYNTHETIC 字', count, profile)
        self.assertEqual((result['kind'], result['upper']), ('exact_text', 11))
        self.assertEqual(result['source_sha256'], '1' * 64)
        self.assertEqual(calls, ['SYNTHETIC 字'])
        self.assertEqual(estimate_text('SYNTHETIC 字', count, dict(profile, source_sha256=None))['kind'], 'unknown')
        self.assertEqual(estimate_text('SYNTHETIC 字', count, dict(profile, read_option=None))['kind'], 'unknown')
        self.assertEqual(len(calls), 1)
        with self.assertRaises(ValueError):
            assess_budget([], {'freshness': 'fresh'}, True)
        self.assertEqual(assess_budget([{'lower': 1, 'upper': None}],
                         {'freshness': 'fresh', 'window_tokens': 100, 'used_tokens': 0}, 0)['status'], 'unknown')
