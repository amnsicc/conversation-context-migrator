"""SYNTHETIC tests for the ordinary Markdown inheritance route."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
import inheritance as api
from catalog import render_directories
from s2_fixture import A, B, C, edge, material, put, read, request
from store import encode


class DirectoryInheritanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.a, self.b, self.c = [self.root / name for name in 'abc']
        self.source = put(self.a, 'pa', A)
        self.linked = put(self.b, 'pb', B)
        self.unrelated = put(self.c, 'pc', C)
        edge(self.source[0], self.linked[0], 1)
        for row in (self.source, self.linked, self.unrelated):
            self.render(row)
        self.site = self.root / 'site'
        self.request = request(self.c, self.source[2], project_roots=[str(self.c), str(self.b)])
        self.path = self.a / '上下文维护' / '项目目录.md'

    def render(self, row):
        value, path, _ = row
        path.write_bytes(encode(value))
        (path.parent.parent / '项目目录.md').write_bytes(render_directories(value, None)['项目目录.md'])

    def test_reverse_related_markdown_without_candidate_pages(self):
        result = api.create_preflight(self.request, self.site, directory=True)
        self.assertEqual([d['project_id'] for d in result['directories']], ['pa', 'pb'])
        self.assertNotIn('first_cursor', result)
        self.assertNotIn('SYNTHETIC unit synopsis', str(result))
        key = result['directories'][0]['parts'][0]['part_id']
        text = api.read_directory_part(self.site, key)
        self.assertEqual(text, self.path.read_bytes())
        self.assertNotIn('SYNTHETIC正文'.encode(), text)
        status = api.preflight_status(self.site)
        self.assertEqual(status['body_reads'], 0)
        self.assertEqual(status['events_recorded'], 0)

    def test_out_of_date_directory_is_rejected(self):
        result = api.create_preflight(self.request, self.site, directory=True)
        self.path.write_bytes(self.path.read_bytes() + b'changed')
        with self.assertRaisesRegex(api.Conflict, 'Directory'):
            api.read_directory_part(self.site, result['directories'][0]['parts'][0]['part_id'])

    def test_ready_tiers_need_directory_delivery_and_accept_path(self):
        result = api.create_preflight(self.request, self.site, directory=True)
        tier = dict(unit_reads=[read(str(self.source[2]), 'lines', start=1, end=2)], material_entries=[])
        data = dict(preflight_hash=result['preflight_hash'], tiers=dict.fromkeys(api.TIERS, tier))
        with self.assertRaises(api.Conflict):
            api.save_tiers(self.site, data)
        for row in result['directories']:
            for part in row['parts']:
                api.read_directory_part(self.site, part['part_id'])
        proposal = api.save_tiers(self.site, data)
        self.assertEqual(proposal['status'], 'ready')
        self.assertEqual(proposal['tiers']['recommended']['unit_reads'][0]['item_id'], 'pa:unit-pa')

    def test_combined_budget_requires_partial_consent(self):
        self.request['context']['window_tokens'] = 30000
        other = self.b / '上下文维护/项目目录.md'
        other.write_bytes(other.read_bytes() + ('资料说明\n' * 3200).encode())
        result = api.create_preflight(self.request, self.site, directory=True)
        self.assertEqual(result['entry_budget']['status'], 'fit')
        self.assertEqual(result['budget']['status'], 'caution')
        key = result['directories'][0]['parts'][0]['part_id']
        self.assertEqual(api.read_directory_part(self.site, key)['status'], 'needs_decision')
        consent = dict(preflight_hash=result['preflight_hash'], omitted_projects=['pb'],
                       undelivered_parts=[part['part_id'] for part in result['directories'][1]['parts']],
                       unscanned_roots=[], instruction_ref='SYNTHETIC:partial',
                       user_text='SYNTHETIC: read only the entry project')
        self.assertEqual(api.read_directory_part(self.site, key, partial=consent), self.path.read_bytes())
        tier = dict(unit_reads=[read(str(self.source[2]))], material_entries=[])
        data = dict(preflight_hash=result['preflight_hash'], tiers=dict.fromkeys(api.TIERS, tier))
        with self.assertRaisesRegex(api.Conflict, 'partial scope'):
            api.save_tiers(self.site, data)
        proposal = api.save_tiers(self.site, dict(data, partial_acceptance=consent))
        self.assertTrue(proposal['partial'])
        self.assertEqual(proposal['undelivered_parts'], consent['undelivered_parts'])

    def test_available_newline_keeps_a_short_markdown_link_whole(self):
        self.request['directory_part_bytes'] = 36
        prefix = b'a' * 20 + b'\n'
        link = b'[registered material](evidence.txt)\n'
        self.path.write_bytes(prefix + link)

        result = api.create_preflight(self.request, self.site, directory=True)
        parts = result['directories'][0]['parts']
        chunks = [api.read_directory_part(self.site, part['part_id']) for part in parts]

        self.assertEqual(chunks, [prefix, link])

    def test_utf8_parts_reconstruct_directory_and_count_redelivery(self):
        self.request['directory_part_bytes'] = 80
        self.path.write_bytes(self.path.read_bytes() + ('目录字节' * 65).encode())
        result = api.create_preflight(self.request, self.site, directory=True)
        first = result['directories'][0]
        output = b''.join(api.read_directory_part(self.site, part['part_id']) for part in first['parts'])
        self.assertEqual(output, self.path.read_bytes())
        before = api.preflight_status(self.site)['budget']['added_upper']
        api.read_directory_part(self.site, first['parts'][0]['part_id'])
        self.assertGreater(api.preflight_status(self.site)['budget']['added_upper'], before)

    def test_choose_material_by_directory_path_and_budget_the_new_scope(self):
        card = material(self.a, 'M01', 'v1', 'SYNTHETIC material\n')
        self.source[0]['materials'].append(card)
        self.source[0]['chats'][0]['material_ids'].append('M01')
        self.render(self.source)
        info = api.create_preflight(self.request, self.site, directory=True)
        for row in info['directories']:
            for part in row['parts']:
                api.read_directory_part(self.site, part['part_id'])
        tier = dict(unit_reads=[read(str(self.source[2]))], material_entries=[])
        proposal = api.save_tiers(self.site, dict(preflight_hash=info['preflight_hash'],
                                                 tiers=dict.fromkeys(api.TIERS, tier)))
        self.assertEqual(proposal['tiers']['recommended']['unlisted_attached_material_count'], 1)
        selected = api.select_scope(self.site, dict(preflight_hash=info['preflight_hash'],
                                                    tiers_hash=proposal['tiers_hash'], tier='recommended',
                                                    user_text='SYNTHETIC: also read the named material',
                                                    instruction_ref='SYNTHETIC:choice',
                                                    add=[read(card['source_path'])]), self.request['context'])
        self.assertEqual(selected['status'], 'planned')
        self.assertIn('material:M01:v1', selected['selected_ids'])
        self.assertGreater(len(selected['costs']), len(proposal['tiers']['recommended']['costs']))
