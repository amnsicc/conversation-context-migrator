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

