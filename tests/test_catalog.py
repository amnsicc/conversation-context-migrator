import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
from catalog import chat_key, empty_chat, validate_catalog, render_directories
from s2_fixture import material as make_material
from store import Store
from tempfile import TemporaryDirectory

A = '00000000-0000-4000-8000-000000000001'
B = '00000000-0000-4000-8000-000000000002'
D = '00000000-0000-4000-8000-000000000003'


class CatalogTests(unittest.TestCase):
    def test_new_distill_metadata_drops_input_costs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(str(root), A)
            card = make_material(root, 'M01', 'v1', 'SYNTHETIC text')
            card['cost_estimates'] = [dict(kind='estimated', lower=0, upper=100)]
            meta = dict(chat=dict(title='SYNTHETIC', summary=None, tags=[], keywords=[]),
                        stage=dict(summary=None, tags=[]), handover=dict(summary=None, tags=[]),
                        materials=[card], material_ids=['M01'], topic_handling=[],
                        source_refs=['SYNTHETIC source'])
            checked = store.validate_metadata(meta)
            self.assertNotIn('cost_estimates', checked['materials'][0])
            self.assertIn('cost_estimates', card)

    def fixture(self):
        ca, cb, cd = [empty_chat('p1', t, 'SYNTHETIC') for t in (A, B, D)]
        return dict(schema_version='inheritance-1', revision=1, project_id='p1',
                    project_root=str(Path.cwd()), chats=[ca, cb, cd], materials=[],
                    known_projects=[], edges=[
                        dict(source_chat_key=chat_key('p1', A), receiver_chat_key=chat_key('p1', B),
                             event_refs=['SYNTHETIC-1']),
                        dict(source_chat_key=chat_key('p1', B), receiver_chat_key=chat_key('p1', A),
                             event_refs=['SYNTHETIC-2'])])

    def test_empty_handover_chat_and_two_way_edges_are_valid(self):
        value = validate_catalog(self.fixture())
        self.assertIsNone(value['chats'][0]['handover'])
        self.assertEqual(len(value['edges']), 2)
        rendered = render_directories(value, chat_key('p1', A))
        self.assertIn(D, rendered['项目目录.md'].decode())
        chat = rendered[f'{A}/对话目录.md'].decode()
        self.assertIn('尚无正式接手', chat)
        self.assertIn('SYNTHETIC-2', chat)

    def test_material_versions_and_participation_are_independent(self):
        data = self.fixture()
        path = str(Path.cwd() / '材料 含空格.txt')
        material = dict(material_id='SYNTHETIC-material', version_id='v1', source_path=path,
                        saved_path=None, sha256='0' * 64, bytes=23, media_type='text/plain',
                        summary='SYNTHETIC earlier finding', known_scope='SYNTHETIC full',
                        summary_sources=['SYNTHETIC:U1'], topics=['facts'], unit_ids=[], purpose='SYNTHETIC review',
                        participation=dict(level='deep', facts=['SYNTHETIC used in decision'],
                                           source_refs=['SYNTHETIC:U2']),
                        validity=dict(status='superseded', reason='SYNTHETIC newer version',
                                      source_refs=['SYNTHETIC:U3']), read_options=[], cost_estimates=[])
        data['materials'] = [material, dict(material, version_id='v2', sha256='1' * 64,
                                            validity=dict(status='unknown', reason='SYNTHETIC unverified',
                                                          source_refs=[]))]
        data['chats'][0]['material_ids'] = [material['material_id']]
        result = validate_catalog(data)
        self.assertEqual([m['sha256'] for m in result['materials']], ['0' * 64, '1' * 64])
        self.assertEqual(result['materials'][0]['participation']['level'], 'deep')
        self.assertEqual(result['materials'][0]['validity']['status'], 'superseded')
        chat = data['chats'][0]
        chat['material_ids'].append(material['material_id'])
        with self.assertRaises(ValueError):
            validate_catalog(data)
        chat['material_ids'].pop()
        alias = path.swapcase() if os.name == 'nt' else str(Path.cwd() / 'alias' / '..' / Path(path).name)
        data['materials'].append(dict(material, material_id='SYNTHETIC-alias', source_path=alias))
        with self.assertRaises(ValueError):
            validate_catalog(data)
        data['materials'].pop()
        for missing in ('facts', 'source_refs'):
            with self.subTest(missing=missing):
                saved = material['participation'][missing]
                material['participation'][missing] = []
                try:
                    with self.assertRaisesRegex(ValueError, 'Participation'):
                        validate_catalog(data)
                finally:
                    material['participation'][missing] = saved
        material['participation'] = dict(level='unknown', facts=[], source_refs=[])
        self.assertEqual(validate_catalog(data)['materials'][0]['participation']['level'], 'unknown')
        material['bytes'] = True
        with self.assertRaises(ValueError):
            validate_catalog(data)

    def test_bad_types_and_duplicate_chat_rejected(self):
        for name, replacement in [('revision', True), ('materials', {}), ('edges', [None])]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_catalog({**self.fixture(), name: replacement})
        data = self.fixture()
        data['chats'].append(data['chats'][0])
        with self.assertRaises(ValueError):
            validate_catalog(data)
