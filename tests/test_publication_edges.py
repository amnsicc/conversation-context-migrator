"""Link/code boundary regressions. Publishing records are explicitly SYNTHETIC."""
from pathlib import Path
import re
import unittest
from urllib.parse import unquote
import test_publication as common
import test_store as base


class PublicationEdgeTests(unittest.TestCase):
    def setUp(self):
        self.c = common.PublicationTests('test_exact_prepared_bytes_published_with_working_links')
        self.c.setUp()
        self.addCleanup(self.c.doCleanups)

    def material(self):
        t = self.c.drafts()
        item = t.store.materials(t.store.load())['items'][0]
        return t, '../../' + item['saved_path']

    def publish(self, t):
        self.c.prepare(t)
        self.c.checks_and_approval(t)  # Synthetic reports and user_text, never a human approval.
        plan = t.store.load()['publication_plan']
        prepared = (t.store.home / plan['outputs']['stage']['path']).read_bytes()
        t.store.execute('publish', batch=t.batch)
        formal = t.store.home / plan['outputs']['stage']['target']
        self.assertEqual(formal.read_bytes(), prepared)
        return formal

    def test_nested_label_link_and_image_point_to_saved_material_after_publish(self):
        t, url = self.material()
        text = '# Candidate\n[材料 [附件]](' + url + ')\n![图片 [预览]](' + url + ')\n'
        t.save(text)
        formal = self.publish(t)
        output = formal.read_text(encoding='utf-8')
        self.assertIn('[材料 [附件]]', output); self.assertIn('![图片 [预览]]', output)
        links = re.findall(r'\]\(([^)]+)\)', output)
        self.assertEqual(len(links), 2)
        for link in links:
            self.assertTrue((formal.parent / unquote(link)).is_file())

    def test_quote_reference_definition_targets_survive_formal_location(self):
        t, url = self.material()
        t.save('# Candidate\n> [材料][src]\n>\n> [src]: ' + url + '\n')
        formal = self.publish(t)
        output = formal.read_text(encoding='utf-8')
        link = re.search(r'^> \[src\]: (\S+)', output, re.M)[1]
        self.assertTrue((formal.parent / unquote(link)).is_file())
        self.assertIn('> [材料][src]\n>\n', output)

    def test_nested_quote_reference_definition_preserves_prefix(self):
        t, url = self.material()
        t.save('# Candidate\n> > [材料][src]\n> > [src]: ' + url + '\n')
        formal = self.publish(t)
        link = re.search(r'^> > \[src\]: (\S+)', formal.read_text(encoding='utf-8'), re.M)[1]
        self.assertTrue((formal.parent / unquote(link)).is_file())

    def test_indented_literal_refused_without_any_candidate_or_state_change(self):
        t, url = self.material()
        for indent in ('    ', '\t', '  \t', '>     '):
            with self.subTest(indent=repr(indent)):
                t.save('# Candidate\n\n' + indent + '[literal](' + url + ')\n')
                state = t.store.state_path.read_bytes()
                stage = t.store.batch_dir(t.batch) / 'stage.md'
                before = stage.read_bytes()
                with self.assertRaisesRegex(base.StoreError, 'Indented code/container unsupported'):
                    self.c.prepare(t)
                self.assertEqual(stage.read_bytes(), before)
                self.assertEqual(t.store.state_path.read_bytes(), state)
                self.assertIsNone(t.store.load()['publication_plan'])
                self.assertFalse((t.store.batch_dir(t.batch) / '.待发布').exists())

    def test_fenced_literal_crlf_and_inline_code_are_exact_while_live_link_changes(self):
        t, url = self.material()
        literal = '```md\r\n    [literal](' + url + ')\r\n> [src]: ' + url + '\r\n```\r\n'
        inline = '`[literal](' + url + ')`'
        original = '# Candidate\r\n\r\n' + literal + '\r\n' + inline + '\r\n[live](' + url + ')\r\n'
        stage = t.root / 'stage.md'; handover = t.root / 'handover.md'
        stage.write_bytes(original.encode('utf-8')); handover.write_bytes(b'# Synthetic handover\r\n')
        t.store.execute('save-candidate', batch=t.batch, stage=str(stage), handover=str(handover))
        formal = self.publish(t)
        output = formal.read_bytes().decode('utf-8')
        self.assertIn(literal, output); self.assertIn(inline, output)
        link = re.search(r'\[live\]\(([^)]+)\)', output)[1]
        self.assertNotEqual(link, url)
        self.assertTrue((formal.parent / unquote(link)).is_file())

    def test_unsupported_structures_fail_before_plan_instead_of_silent_skip(self):
        t, url = self.material()
        for text in ['- [src]: ' + url, '[outer [inner](' + url + ')]',
                     '[label\ncontinued](' + url + ')', '> ```text\nexample\n> ```',
                     'an unmatched ` [live](' + url + ')']:
            with self.subTest(text=text):
                t.save('# Candidate\n' + text + '\n')
                before = t.store.state_path.read_bytes()
                with self.assertRaises(base.StoreError):
                    self.c.prepare(t)
                self.assertEqual(t.store.state_path.read_bytes(), before)

    def test_quote_live_link_plain_definition_and_remote_url_still_work(self):
        t, url = self.material()
        t.save('# Candidate\n> [active](' + url + ')\n[m][src]\n[src]: ' + url +
               ' "title"\n[remote](https://example.com/a)\n')
        formal = self.publish(t)
        output = formal.read_text(encoding='utf-8')
        self.assertIn('[remote](https://example.com/a)', output)
        local = re.search(r'^> \[active\]\(([^)]+)\)', output, re.M)[1]
        ref = re.search(r'^\[src\]: (\S+) "title"', output, re.M)[1]
        for link in (local, ref):
            self.assertTrue((formal.parent / unquote(link)).is_file())


if __name__ == '__main__':
    unittest.main(verbosity=2)
