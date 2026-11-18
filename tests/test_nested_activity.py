"""Remaining R1: active targets inside labels must not silently escape preparation.

Program publishing records, where used, are SYNTHETIC, never human approval.
"""
import base64
import re
import unittest
from urllib.parse import unquote
import test_publication_edges as edges
import test_store as base


class NestedActivityTests(unittest.TestCase):
    def setUp(self):
        self.c = edges.PublicationEdgeTests('test_nested_label_link_and_image_point_to_saved_material_after_publish')
        self.c.setUp()
        self.addCleanup(self.c.doCleanups)

    def assert_refused_intact(self, t, text):
        t.save(text)
        directory = t.store.batch_dir(t.batch)
        paths = [t.store.state_path, directory / 'stage.md', directory / 'handover.md', directory / 'materials.json']
        before = {str(p): p.read_bytes() for p in paths}
        with self.assertRaisesRegex(base.StoreError, 'Active link/image inside a label unsupported'):
            t.store.execute('prepare-publication', batch=t.batch)
        self.assertEqual({str(p): p.read_bytes() for p in paths}, before)
        self.assertIsNone(t.store.load()['publication_plan'])
        self.assertFalse((directory / '.待发布').exists())
        self.assertFalse((t.store.home / '接手单元.md').exists())
        self.assertIsNone(t.store.load()['published_anchor'])

    def test_linked_real_png_refused_before_plan_and_preserves_both_candidates(self):
        t, document_url = self.c.material()
        png = t.root / 'preview.png'
        png.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='))
        t.store.execute('save-material', batch=t.batch, source=str(png), purpose='SYNTHETIC real PNG target')
        item = t.store.materials(t.store.load())['items'][-1]
        image_url = '../../' + item['saved_path']
        self.assertTrue((t.store.batch_dir(t.batch) / image_url).is_file())
        self.assertTrue((t.store.home / item['saved_path']).read_bytes().startswith(b'\x89PNG\r\n\x1a\n'))
        self.assert_refused_intact(t, '[![预览](' + image_url + ')](' + document_url + ')\n')

    def test_inner_inline_link_refused_instead_of_rebasing_only_outer_target(self):
        t, url = self.c.material()
        self.assert_refused_intact(t, '[外层 [材料](' + url + ')](' + url + ')\n')

    def test_reference_and_shortcut_activity_inside_label_refused(self):
        t, url = self.c.material()
        for text in ['[![预览][img]](' + url + ')\n[img]: ' + url + '\n',
                     '[外层 [材料][src]](' + url + ')\n[src]: ' + url + '\n',
                     '[外层 [材料]](' + url + ')\n[材料]: ' + url + '\n',
                     '[外层 [SRC]](' + url + ')\n[src]: ' + url + '\n',
                     '[外层 [材&#26009;]](' + url + ')\n[材料]: ' + url + '\n']:
            with self.subTest(text=text):
                self.assert_refused_intact(t, text)

    def test_deep_plain_labels_and_standalone_image_still_publish_working_targets(self):
        t, url = self.c.material()
        t.save('[文字 [内 [层]]](' + url + ')\n![独立 [文字]](' + url + ')\n')
        formal = self.c.publish(t)
        output = formal.read_text(encoding='utf-8')
        targets = re.findall(r'\]\(([^)]+)\)', output)
        self.assertEqual(len(targets), 2)
        for target in targets:
            self.assertTrue((formal.parent / unquote(target)).is_file())

    def test_nested_activity_in_fenced_and_inline_literals_remains_exact(self):
        t, url = self.c.material()
        nested = '[![预览](' + url + ')](' + url + ')'
        block = '```md\r\n' + nested + '\r\n```\r\n'
        inline = '`' + nested + '`\r\n'
        stage = t.root / 'stage.md'; handover = t.root / 'handover.md'
        stage.write_bytes((block + inline + '[live](' + url + ')\r\n').encode('utf-8'))
        handover.write_bytes(b'# SYNTHETIC handover\r\n')
        t.store.execute('save-candidate', batch=t.batch, stage=str(stage), handover=str(handover))
        formal = self.c.publish(t)
        output = formal.read_bytes().decode('utf-8')
        self.assertIn(block, output); self.assertIn(inline, output)
        live = re.search(r'\[live\]\(([^)]+)\)', output)[1]
        self.assertTrue((formal.parent / unquote(live)).is_file())


if __name__ == '__main__':
    unittest.main(verbosity=2)
