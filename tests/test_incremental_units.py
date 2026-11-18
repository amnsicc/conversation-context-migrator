"""SYNTHETIC allocation fixtures, independent of compression."""
import unittest

import test_store as base


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        fixture = base.StoreTests('test_status_does_not_create_unused_archive')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.store = fixture.store

    def test_next_assignment_uses_successful_anchor_not_compaction(self):
        coverage = dict(unit_model='incremental_v1', start='SYNTHETIC:U1', end='SYNTHETIC:U10',
                        previous_successful_anchor=None, previous_unit_id=None, previous_compaction=None)
        first = self.store.assign_distillation(None, coverage)
        self.assertEqual(first['number'], 1)
        previous = dict(unit_model='incremental_v1', number=1, unit_id='SYNTHETIC-first',
                        anchor='SYNTHETIC:U10')
        state = dict(publications=[previous], published_anchor='SYNTHETIC:U10',
                     distill_number=1, status='cancelled')
        second = self.store.assign_distillation(state, dict(
            coverage, start='SYNTHETIC:U11', end='SYNTHETIC:U20',
            previous_successful_anchor='SYNTHETIC:U10', previous_unit_id='SYNTHETIC-first'))
        self.assertEqual(second['number'], 2)
        self.assertEqual(second['previous_anchor'], 'SYNTHETIC:U10')
        self.assertEqual(second['target'], '蒸馏单元/蒸馏-002.md')
        with self.assertRaises(base.StoreError):
            self.store.assign_distillation(state, coverage)
        with self.assertRaises(base.StoreError):
            self.store.assign_distillation(state, dict(
                coverage, start='SYNTHETIC:U10', end='SYNTHETIC:U11',
                previous_successful_anchor='SYNTHETIC:U10', previous_unit_id='SYNTHETIC-first'))
