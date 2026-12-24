"""SYNTHETIC upgrade fixture, including ordinary inheritance after conversion."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
from archive_upgrade import _field, apply_upgrade, prepare_upgrade, recover_upgrade
from catalog import discover_catalogs
from store import Store
from s2_fixture import read, request
import inheritance as api


class ArchiveUpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name) / 'p'
        self.project.mkdir()
        self.early = self.project / '对话上下文迁移'
        self.early.mkdir()
        (self.early / '上下文单元索引.md').write_text(
            '# 上下文单元索引\n- 上下文单元协议版本：`3.0`\n'
            '| ctx-meta | old | 01 | SYNTHETIC | 索引概括 | 环境审计, 索引标签 | Maven, 索引关键词 | old |\n',
            encoding='utf-8')
        self.unit = self.early / '上下文单元-SYNTHETIC.md'
        self.body = '## 核心摘要\r\nSYNTHETIC original text\r\n'.encode()
        header = '# SYNTHETIC\r\n- 单元标识：`ctx-meta`\r\n- 主题标签：`环境审计, Java`\r\n- 上下文检索维度：`Maven, JAVA_HOME`\r\n'
        self.unit.write_bytes(header.encode() + self.body)
        self.plan = prepare_upgrade(self.project)
        self.approval = dict(plan_hash=self.plan['plan_hash'], message_ref='SYNTHETIC:approve',
                             user_text='SYNTHETIC upgrade confirmed')

    def test_six_column_unit_catalog_keeps_index_summary_and_tags(self):
        index = self.early / '上下文单元索引.md'
        header = '| 单元标识 | 对话标识 | 片段 | 绝对路径 | 摘要 | 标签 |\n'
        divider = '| --- | --- | --- | --- | --- | --- |\n'
        row = '| ctx-meta | old | 01 | SYNTHETIC | 六列索引原摘要 | 环境审计, 六列索引独有标签 |\n'
        text = ('- 上下文单元协议版本：3.0\n\n## 单元目录\n' + header + divider + row
                + '\n## 直接链接\n' + header + divider
                + row.replace('六列索引原摘要', '其它章节的同 ID'))
        index.write_bytes(text.encode())
        old_body = self.unit.read_bytes()
        plan = prepare_upgrade(self.project)
        unit, = plan['imports']
        self.assertEqual(unit['summary'], '六列索引原摘要')
        self.assertEqual(unit['tags'], ['环境审计', 'Java', '六列索引独有标签'])
        self.assertEqual(unit['keywords'], ['Maven', 'JAVA_HOME'])
        apply_upgrade(self.project, plan, dict(self.approval, plan_hash=plan['plan_hash']))
        archive = self.project / '上下文维护'
        self.assertIn('六列索引原摘要', (archive / '项目目录.md').read_text(encoding='utf-8'))
        original = archive / '.升级/原件/对话上下文迁移'
        self.assertEqual((original / index.name).read_bytes(), text.encode())
        self.assertEqual((original / self.unit.name).read_bytes(), old_body)

    def test_empty_legacy_fields_do_not_consume_their_next_line(self):
        document = ('- 本次蒸馏结束锚点：\r\n'
                    '- 主题标签： \t\r\n'
                    '- 上下文检索维度：\r\n'
                    '## 核心摘要\r\nSYNTHETIC body')
        for label in ('本次蒸馏结束锚点', '主题标签', '上下文检索维度', '未登记'):
            with self.subTest(label=label):
                self.assertIsNone(_field(document, label))
        self.assertIsNone(_field('- 主题标签: ` `\n# 正文', '主题标签'))
        self.assertEqual(_field('- 主题标签: `保留值`\r\n# 正文', '主题标签'), '保留值')

    def test_old_source_is_readable_and_registered_using_normal_entry(self):
        result = apply_upgrade(self.project, self.plan, self.approval)
        self.assertEqual(result['status'], 'committed')
        self.assertFalse(self.early.exists())
        self.assertTrue(apply_upgrade(self.project, self.plan, self.approval)['already_committed'])
        discovery = discover_catalogs(self.project, [])
        item = discovery['unit_entries'][0]
        self.assertEqual(item['summary'], '索引概括')
        self.assertEqual(item['tags'], ['环境审计', 'Java', '索引标签'])
        self.assertEqual(item['keywords'], ['Maven', 'JAVA_HOME', '索引关键词'])
        directory = (self.project / '上下文维护/项目目录.md').read_text(encoding='utf-8')
        self.assertIn('标签 环境审计 / Java / 索引标签', directory)
        self.assertIn('关键词 Maven / JAVA_HOME / 索引关键词', directory)
        source = Path(item['source_path'])
        self.assertTrue(source.read_bytes().endswith(self.body))
        receiver = self.project.parent / 'r'
        receiver.mkdir()
        store = Store(str(receiver), '00000000-0000-4000-8000-000000000104')
        run = receiver / 'preflight'
        ask = request(receiver, source)
        ask['host_thread'] = ask['context']['thread_id'] = store.thread
        overview = api.create_preflight(ask, run)
        cursor = overview['first_cursor']
        unit_pages = []
        while cursor:
            page = api.read_metadata_page(run, cursor)
            self.assertEqual(page['body_reads'], 0)
            unit_pages.extend(page['unit_entries'])
            api.acknowledge_page(run, dict(preflight_hash=page['preflight_hash'], page_id=page['page_id'],
                                          processed=True, instruction_ref='SYNTHETIC:ack'))
            cursor = page['next_cursor']
        returned, = unit_pages
        for field in ('summary', 'tags', 'keywords'):
            self.assertEqual(returned[field], item[field])
        _, checksum = api._load(run)
        tier = dict(unit_reads=[read(item['item_id'], 'full')], material_entries=[])
        tiers = api.save_tiers(run, dict(preflight_hash=checksum, tiers=dict.fromkeys(api.TIERS, tier)))
        choice = dict(preflight_hash=checksum, tiers_hash=tiers['tiers_hash'], tier='recommended',
                      instruction_ref='SYNTHETIC:select', user_text='SYNTHETIC read')
        selection = api.select_scope(run, choice, ask['context'])
        result = api.read_selected(run, selection['selection_id'], item['item_id'], ask['context'])
        self.assertIn('SYNTHETIC original text', result['text'])
        confirmation = dict(message_ref=choice['instruction_ref'], user_text=choice['user_text'],
                            origin_agent='SYNTHETIC-reader', complete=True, tool_ref='SYNTHETIC:output',
                            delivered_hash=result['delivered_hash'], end_token=result['z_end_token'])
        recorded = api.record_read(store, result['receipt_file'], 'SYNTHETIC-imported', confirmation)
        self.assertEqual(recorded['status'], 'recorded')
        event = json.loads(store.event_path('SYNTHETIC-imported').read_bytes())
        self.assertEqual(event['source_unit_id'], item['unit_id'])
        self.assertEqual(event['source_sha256'], item['sha256'])
        self.assertTrue(api.record_read(store, result['receipt_file'], 'SYNTHETIC-imported',
                                         confirmation)['already_recorded'])

    def test_late_identity_binding_adopts_handover_without_changing_its_bytes(self):
        apply_upgrade(self.project, self.plan, self.approval)
        record = self.plan['imports'][0]
        ident = record['import_id']
        thread = '00000000-0000-4000-8000-000000000105'
        proof = dict(thread_id=thread, identity_ref='SYNTHETIC:identity',
                     message_ref='SYNTHETIC:binding', user_text='SYNTHETIC binding')
        binding = prepare_upgrade(self.project, {ident: proof})
        applied = apply_upgrade(self.project, binding, dict(self.approval, plan_hash=binding['plan_hash']))
        self.assertEqual(applied['status'], 'committed')
        store = Store(str(self.project), thread)
        status = store.execute('status')
        self.assertIsNone(status['imported_predecessor']['cutoff_ref'])
        self.assertFalse(store.interruption_active(store.load()))
        self.assertTrue((store.home / '接手单元.md').read_bytes().endswith(self.body))
        self.assertEqual(discover_catalogs(self.project, [])['chats'][0]['thread_id'], thread)
        directory = (store.home / '对话目录.md').read_text(encoding='utf-8')
        self.assertIn('标签 环境审计 / Java / 索引标签', directory)
        self.assertIn('关键词 Maven / JAVA_HOME / 索引关键词', directory)

    def test_interrupted_write_rolls_back(self):
        real = Store.write

        def crash(store, path, data):
            if path == store.root / '.状态/catalog.json':
                raise OSError('SYNTHETIC interruption')
            return real(store, path, data)

        with patch.object(Store, 'write', crash), self.assertRaises(OSError):
            apply_upgrade(self.project, self.plan, self.approval)
        with self.assertRaisesRegex(ValueError, 'Pending archive upgrade'):
            discover_catalogs(self.project, [])
        self.assertEqual(recover_upgrade(self.project, self.plan['plan_hash'], 'rollback')['status'],
                         'rolled_back')
        self.assertTrue(self.unit.is_file())
        self.assertFalse((self.project / '上下文维护/项目目录.md').exists())
        self.assertEqual(apply_upgrade(self.project, self.plan, self.approval)['status'], 'committed')


from test_catalog_publication import FusionCase


class ImportedDistillationTests(FusionCase):
    def test_legacy_directory_carries_document_metadata_and_material_purpose(self):
        t = self.t
        t.begin()
        material = t.root / 'known-log.md'
        material.write_text('SYNTHETIC material body, which need not be summarized again', encoding='utf-8')
        purpose = '旧系统验收结果与失败原因'
        t.store.execute('save-material', batch=t.batch, source=str(material), purpose=purpose)
        material = t.root / 'unclear.log'
        material.write_text('SYNTHETIC first log line\nsecond line', encoding='utf-8')
        t.store.execute('save-material', batch=t.batch, source=str(material), purpose='参考资料')
        stage, handover = t.root / 'stage.md', t.root / 'handover.md'
        stage.write_text('# 阶段\n\n这是阶段记录的实际背景，用来验证转换时能保留范围信息。', encoding='utf-8')
        handover.write_text(
            '# 接手\n\n| 字段 | 内容 |\n| --- | --- |\n| 关键词 | Maven、环境审计 |\n\n'
            '这是对话正文的概括，并且能让读者在打开正文之前判断实际内容。\n\n'
            '## T01 实现范围核对\n\n详细说明。', encoding='utf-8')
        t.store.execute('save-candidate', batch=t.batch, stage=str(stage), handover=str(handover))
        t.review('stage')
        t.review('handover')
        t.approve()
        t.store.execute('publish', batch=t.batch)
        plan = prepare_upgrade(t.project)
        approval = dict(plan_hash=plan['plan_hash'], message_ref='SYNTHETIC:approve', user_text='SYNTHETIC upgrade')
        apply_upgrade(t.project, plan, approval)
        discovery = discover_catalogs(t.project, [])
        chat = discovery['chats'][0]
        self.assertEqual(chat['keywords'], ['Maven', '环境审计'])
        self.assertEqual(chat['tags'], ['实现范围核对'])
        self.assertIn('这是对话正文的概括', chat['summary'])
        materials = {row['purpose']: row for row in discovery['materials']}
        self.assertIsNone(materials[purpose]['summary'])
        self.assertEqual(materials['参考资料']['summary'], 'SYNTHETIC first log line')
        self.assertTrue(materials['参考资料']['summary_sources'])
        directory = (t.store.root / '项目目录.md').read_text(encoding='utf-8')
        self.assertIn('旧登记用途：' + purpose, directory)
        self.assertIn('材料原件摘录：SYNTHETIC first log line', directory)
        self.assertEqual((t.store.home / '接手单元.md').read_bytes(), handover.read_bytes())

    def test_stage_only_then_append_early_without_replacing_native_history(self):
        t = self.t
        t.ready()
        t.store.execute('publish', batch=t.batch)
        early = t.project / '对话上下文迁移'
        early.mkdir()
        index = early / '上下文单元索引.md'
        index.write_text('- 上下文单元协议版本：`3.0`\n', encoding='utf-8')
        unit = early / '上下文单元-SYNTHETIC.md'
        unit.write_bytes(b'# SYNTHETIC early unit\r\n')
        archived = (index.read_bytes(), unit.read_bytes())
        plan = prepare_upgrade(t.project, keep_early=True)

        def approval(preview):
            return dict(plan_hash=preview['plan_hash'], message_ref='SYNTHETIC:confirm',
                        user_text='SYNTHETIC approve this preview')

        apply_upgrade(t.project, plan, approval(plan))
        self.assertEqual((index.read_bytes(), unit.read_bytes()), archived)
        item = next(row for row in plan['imports'] if row['role'] == 'handover')
        coverage = dict(unit_model='incremental_v1', start='SYNTHETIC:U11', end='SYNTHETIC:U20',
                        previous_successful_anchor=item['cutoff_ref'], previous_unit_id=item['import_id'],
                        previous_compaction=None, original_visibility='SYNTHETIC scope',
                        legacy_archive_instruction=dict(decision='leave_in_place', message_ref='SYNTHETIC:confirm',
                                                        user_text='SYNTHETIC keep separate early archive'))
        self.batch = self.cli('begin', '--coverage-file', t.jsonfile('coverage.json', coverage))['batch_id']
        self.approved()
        self.cli('publish', '--batch', self.batch)
        paths = [t.store.home / '接手单元.md', t.store.home / '蒸馏单元/蒸馏-001.md', t.store.state_path]
        before = [path.read_bytes() for path in paths]
        original_catalog, _ = t.store.catalog_baseline()
        remaining = prepare_upgrade(t.project)
        self.assertEqual(remaining['mode'], 'append')
        self.assertEqual(remaining['sources'], ['unit-3.0'])
        ident, = [row['import_id'] for row in remaining['imports']]
        remaining = prepare_upgrade(t.project, {ident: dict(
            thread_id=t.thread, message_ref='SYNTHETIC:bind', user_text='SYNTHETIC same chat',
            identity_ref='SYNTHETIC identity proof')})
        write = Store.write

        def fail_catalog(store, path, data):
            if path == store.root / '.状态/catalog.json':
                raise OSError('SYNTHETIC interrupted append')
            return write(store, path, data)

        with patch.object(Store, 'write', fail_catalog), self.assertRaises(OSError):
            apply_upgrade(t.project, remaining, approval(remaining))
        with self.assertRaisesRegex(ValueError, 'Pending archive upgrade'):
            discover_catalogs(t.project, [])
        self.assertEqual(recover_upgrade(t.project, remaining['plan_hash'], 'rollback')['status'], 'rolled_back')
        self.assertEqual([path.read_bytes() for path in paths], before)
        self.assertEqual((index.read_bytes(), unit.read_bytes()), archived)
        self.assertEqual(t.store.catalog_baseline()[0], original_catalog)
        self.assertEqual(apply_upgrade(t.project, remaining, approval(remaining))['status'], 'committed')
        self.assertEqual([path.read_bytes() for path in paths], before)
        merged, _ = t.store.catalog_baseline()
        self.assertEqual(merged['project_id'], original_catalog['project_id'])
        self.assertEqual(merged['revision'], original_catalog['revision'] + 1)
        self.assertEqual(merged['chats'], original_catalog['chats'])
        self.assertIn(ident, [row['unit_id'] for row in merged['legacy_units']])
        self.assertTrue(apply_upgrade(t.project, remaining, approval(remaining))['already_committed'])
        self.assertEqual(discover_catalogs(t.project, [])['body_reads'], 0)

    def test_legacy_archive_continues_through_two_native_publications(self):
        self.t.ready()
        self.t.store.execute('publish', batch=self.t.batch)
        handover = self.t.store.home / '接手单元.md'
        original = handover.read_bytes()
        plan = prepare_upgrade(self.t.project)
        approved = dict(plan_hash=plan['plan_hash'], message_ref='SYNTHETIC:approve',
                        user_text='SYNTHETIC upgrade confirmed')
        apply_upgrade(self.t.project, plan, approved)
        self.assertEqual(handover.read_bytes(), original)
        item = next(row for row in plan['imports'] if row['role'] == 'handover')
        imported = item['import_id']
        self.begin('U11', 'U20', item['cutoff_ref'], imported)
        self.approved()
        first = self.cli('publish', '--batch', self.batch)['publication']
        self.assertEqual(first['number'], 1)
        self.assertEqual(first['previous_unit_id'], imported)
        self.begin('U21', 'U30', first['anchor'], first['unit_id'])
        self.approved('SYNTHETIC second')
        self.assertEqual(self.cli('publish', '--batch', self.batch)['publication']['number'], 2)
        self.assertEqual(discover_catalogs(self.t.project, [])['body_reads'], 0)
        version = self.t.store.root / '.升级/版本' / f'{imported}.md'
        self.assertEqual(version.read_bytes(), original)
