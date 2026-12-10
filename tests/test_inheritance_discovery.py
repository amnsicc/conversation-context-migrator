import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
from catalog import discover_catalogs, empty_chat
from inheritance import Conflict, acknowledge_page, create_preflight, preflight_status, read_metadata_page
from store import encode
from s2_fixture import A, B, C, D, edge, material, put, request


class TestDiscovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.projects = [self.root / key for key in ('甲 项目', '乙 项目', '丙 项目')]
        self.entries = [put(p, f'p{i}', t) for i, (p, t) in enumerate(zip(self.projects, (A, B, C)))]
        self.output = self.root / 'preflight'

    def test_cycle_visits_project_once_and_includes_isolated_entry(self):
        (a, pa, ua), (b, pb, _), (c, pc, _) = self.entries
        edge(a, b, 1)
        edge(b, a, 2)
        edge(c, a, 3)
        isolated = empty_chat('p2', D, 'SYNTHETIC')
        c['chats'].append(isolated)
        card = material(self.projects[0], 'M01', 'v1', 'SYNTHETIC material body')
        a['materials'].append(card)
        b['materials'].append(card)
        for data, path in ((a, pa), (b, pb), (c, pc)):
            path.write_bytes(encode(data))
        result = discover_catalogs(ua, [self.projects[0] / '.', self.projects[2]])
        self.assertEqual(result['project_count'], 3)
        self.assertIn(isolated['chat_key'], result['chat_keys'])
        self.assertEqual(len(result['edges']), 3)
        self.assertTrue(all(edge['missing_event_refs'] == edge['event_refs'] for edge in result['edges']))
        self.assertEqual(len([w for w in result['warnings'] if w['kind'] == 'missing_event']), 3)
        self.assertEqual(len(result['materials']), 1)
        self.assertEqual(len(result['materials'][0]['registrations']), 2)
        self.assertEqual(result['body_reads'], 0)

    def test_missing_entry_is_not_a_complete_catalog(self):
        with self.assertRaises((ValueError, OSError)):
            discover_catalogs(Path.cwd() / 'SYNTHETIC missing', [])

    def test_pages_ack_and_version_change(self):
        a, path, unit = self.entries[0]
        a['chats'].extend(empty_chat('p0', f'00000000-0000-4000-8000-{n:012d}', 'SYNTHETIC')
                          for n in range(200, 210))
        path.write_bytes(encode(a))
        q = request(self.projects[1], unit, page_max_bytes=1800, project_roots=[str(self.projects[2])])
        overview = create_preflight(q, self.output)
        self.assertGreater(overview['page_count'], 2)
        self.assertEqual(overview['delivered_pages'], [])
        cursor = None
        ids = []
        while True:
            page = read_metadata_page(self.output, cursor)
            self.assertEqual(page['status'], 'delivered_metadata')
            self.assertNotIn('SYNTHETIC正文', str(page))
            ids.append(page['page_id'])
            receipt = dict(preflight_hash=overview['preflight_hash'], page_id=page['page_id'],
                           instruction_ref='SYNTHETIC:processed', processed=True)
            acknowledge_page(self.output, receipt)
            cursor = page['next_cursor']
            if cursor is None:
                break
        self.assertEqual(len(set(ids)), overview['page_count'])
        self.assertEqual(preflight_status(self.output)['status'], 'complete')
        a['revision'] += 1
        path.write_bytes(encode(a))
        self.assertEqual(preflight_status(self.output)['status'], 'stale')
        with self.assertRaises(Conflict):
            read_metadata_page(self.output, None)

    def test_oversize_and_unknown_are_not_complete(self):
        _, _, unit = self.entries[0]
        q = request(self.projects[1], unit, page_max_bytes=10)
        q['profile'].pop('metadata_byte_bound_basis')
        overview = create_preflight(q, self.output)
        self.assertEqual(overview['budget']['status'], 'unknown')
        self.assertTrue(overview['oversized_pages'])
        refusal = read_metadata_page(self.output, None)
        self.assertEqual(refusal['status'], 'needs_decision')
        self.assertEqual(refusal['delivered_pages'], [])

    def test_pending_dependency_is_not_scanned(self):
        _, _, unit = self.entries[0]
        tx = unit.parent / '.继承/transactions' / ('i-' + '1' * 32)
        tx.mkdir(parents=True)
        (tx / 'started.json').write_bytes(b'{}')
        with self.assertRaisesRegex(ValueError, 'transaction'):
            create_preflight(request(self.projects[1], unit), self.output)
        self.assertFalse(self.output.exists())

    def test_complete_response_and_repeat_charge(self):
        _, _, unit = self.entries[0]
        q = request(self.projects[1], unit)
        q['profile']['wrapper_estimate'] = {'lower': 0, 'upper': 0, 'basis': 'SYNTHETIC external wrapper'}
        overview = create_preflight(q, self.output)
        page = read_metadata_page(self.output, None)
        repeat = read_metadata_page(self.output, None)
        size = lambda response: len(encode(dict(response, ok=True)))
        self.assertGreaterEqual(page['budget']['added_upper'], size(overview) + size(page))
        self.assertGreaterEqual(repeat['budget']['added_upper'], size(overview) + size(page) + size(repeat))
        self.assertGreater(repeat['budget']['added_upper'], page['budget']['added_upper'])
        q['context']['window_tokens'] = (q['context']['used_tokens'] + q['reserve_tokens']
                                         + size(overview) + size(page) - 20)
        tight = self.root / 'tight'
        create_preflight(q, tight)
        self.assertEqual(read_metadata_page(tight, None)['status'], 'needs_decision')

    def test_unknown_approval_is_bound_to_one_delivery(self):
        a, path, unit = self.entries[0]
        a['chats'].extend(empty_chat('p0', f'00000000-0000-4000-8000-{n:012d}', 'SYNTHETIC')
                          for n in range(401, 411))
        path.write_bytes(encode(a))
        q = request(self.projects[1], unit, page_max_bytes=1800,
                    partial_acceptance=dict(user_text='SYNTHETIC: first page only', instruction_ref='SYNTHETIC:user'))
        q['profile'].pop('metadata_byte_bound_basis')
        create_preflight(q, self.output)
        decision = read_metadata_page(self.output, None)
        self.assertEqual(decision['status'], 'needs_decision')
        approval = {key: decision[key] for key in ('preflight_hash', 'page_id', 'delivery_label')}
        approval.update(unknown_items=decision['budget']['unknown_items'],
                        instruction_ref='SYNTHETIC:approve page only', user_text='SYNTHETIC accept first page')
        first = read_metadata_page(self.output, None, approval=approval)
        self.assertEqual(first['status'], 'delivered_metadata')
        self.assertEqual(read_metadata_page(self.output, first['next_cursor'])['status'], 'needs_decision')
        with self.assertRaisesRegex(ValueError, 'exact page delivery'):
            read_metadata_page(self.output, None, approval=approval)

    def test_status_response_is_charged_and_large_overview_is_compact(self):
        _, _, unit = self.entries[0]
        q = request(self.projects[1], unit)
        q['profile']['wrapper_estimate'] = {'lower': 0, 'upper': 0, 'basis': 'SYNTHETIC external wrapper'}
        notice = create_preflight(q, self.output)
        status = preflight_status(self.output)
        page = read_metadata_page(self.output, None)
        total = sum(len(encode(dict(response, ok=True))) for response in (notice, status, page))
        self.assertGreaterEqual(page['budget']['added_upper'], total)
        q['context']['window_tokens'] = q['context']['used_tokens'] + q['reserve_tokens'] + 850
        compact = create_preflight(q, self.root / 'compact')
        self.assertEqual(compact['reason'], 'overview_budget')
        self.assertLessEqual(len(encode(dict(compact, ok=True))), 850)
        self.assertGreater(compact['unreturned_page_count'], 0)

    def test_refused_page_cost_is_charged_to_next_page(self):
        a, path, unit = self.entries[0]
        a['chats'][0]['summary'] = 'SYNTHETIC oversize 摘要' * 200
        path.write_bytes(encode(a))
        q = request(self.projects[1], unit, page_max_bytes=1900)
        q['profile']['wrapper_estimate'] = {'lower': 0, 'upper': 0, 'basis': 'SYNTHETIC external wrapper'}
        report = create_preflight(q, self.output)
        refused = read_metadata_page(self.output, report['oversized_pages'][0])
        self.assertEqual(refused['reason'], 'oversize_page')
        following = read_metadata_page(self.output, refused['next_cursor'])
        self.assertEqual(following['status'], 'delivered_metadata')
        total = sum(len(encode(dict(response, ok=True))) for response in (report, refused, following))
        self.assertGreaterEqual(following['budget']['added_upper'], total)
        q['context']['window_tokens'] = q['context']['used_tokens'] + q['reserve_tokens'] + 200
        tiny = create_preflight(q, self.root / 'tiny')
        self.assertEqual(tiny['status'], 'preflight_budget_exceeded')
        self.assertLessEqual(len(encode(dict(tiny, ok=True))), 200)

    def test_cli_rejected_cursor_counts_toward_next_page_budget(self):
        _, _, unit = self.entries[0]
        q = request(self.projects[1], unit)
        wrapper = 5
        q['profile']['wrapper_estimate'] = {
            'lower': wrapper, 'upper': wrapper, 'basis': 'SYNTHETIC wrapper',
        }
        script = Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts/inheritance.py'

        def invoke(path, *options, code=0, project=None):
            result = subprocess.run(
                [sys.executable, '-B', str(script), '--project', str(project or self.projects[1]),
                 '--thread', D, 'page', '--preflight', str(path), *options],
                capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, code, result.stderr)
            return json.loads(result.stdout), len(result.stdout) + wrapper

        old = self.root / 'old'
        previous = create_preflight(q, old)
        baseline, _ = invoke(old)
        foreign_cursor = previous['first_cursor']

        for tight in (False, True):
            with self.subTest(tight=tight):
                site = self.root / f'current-{tight}'
                if tight:
                    q['context']['window_tokens'] = (q['context']['used_tokens'] + q['reserve_tokens']
                                                     + baseline['budget']['added_upper'] + 75)
                report = create_preflight(q, site)
                actual = len(encode(dict(report, ok=True))) + wrapper
                if tight:
                    control = self.root / 'control'
                    create_preflight(q, control)
                    self.assertEqual(invoke(control)[0]['status'], 'delivered_metadata')
                invoke(site, project=self.projects[2], code=3)
                self.assertFalse((site / 'progress.json').exists())
                for _ in range(3):
                    error, cost = invoke(site, '--cursor', foreign_cursor, code=2)
                    self.assertFalse(error['ok'])
                    self.assertIn('belongs to no frozen page', error['error'])
                    actual += cost
                page, cost = invoke(site)
                if tight:
                    self.assertEqual(page['status'], 'needs_decision')
                else:
                    self.assertEqual(page['status'], 'delivered_metadata')
                    self.assertGreaterEqual(page['budget']['added_upper'], actual + cost)
