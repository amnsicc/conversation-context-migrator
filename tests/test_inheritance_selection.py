import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
from inheritance import Conflict, acknowledge_page, create_preflight, preflight_status, read_metadata_page, save_tiers, select_scope
from s2_fixture import A, B, edge, material, put, read, request
from store import digest, encode


class TestSelection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        value, path, unit = put(self.root / 'source', 'p1', A)
        for ident in ('M01', 'M03'):
            value['materials'].append(material(self.root, ident, 'v1', 'one\ntwo\nthree\nfour\n'))
        value['chats'][0]['material_ids'] = ['M01']
        path.write_bytes(encode(value))
        self.q = request(self.root, unit)
        self.output = self.root / 'preflight'
        self.handle = create_preflight(self.q, self.output)
        cursor = None
        while True:
            page = read_metadata_page(self.output, cursor)
            acknowledge_page(self.output, dict(preflight_hash=self.handle['preflight_hash'],
                                               page_id=page['page_id'],
                                               instruction_ref='SYNTHETIC:ack', processed=True))
            cursor = page['next_cursor']
            if cursor is None:
                break
        self.tiers = {name: dict(unit_reads=[read('p1:unit-p1')],
                                 material_entries=[dict(read('material:M01:v1', 'lines', start=1, end=2),
                                                        decision='read', reason='SYNTHETIC relevant')])
                      for name in ('conservative', 'recommended', 'sufficient')}

    def save(self):
        return save_tiers(self.output, dict(preflight_hash=self.handle['preflight_hash'], tiers=self.tiers))

    def select(self, plan, **delta):
        choice = dict(dict(preflight_hash=self.handle['preflight_hash'], tiers_hash=plan['tiers_hash'],
                           tier='recommended', instruction_ref='SYNTHETIC:U2',
                           user_text='SYNTHETIC 推荐档加 M03 全文'), **delta)
        return select_scope(self.output, choice, self.q['context'])

    def test_recommended_plus_named_material_is_in_final_selection(self):
        tiers = self.save()
        chosen = self.select(tiers, add=[read('material:M03:v1')])
        self.assertEqual(chosen['status'], 'planned')
        self.assertEqual(set(chosen['selected_ids']), {'p1:unit-p1', 'material:M01:v1', 'material:M03:v1'})
        self.assertEqual(chosen['content_reads'], 0)
        self.assertEqual(self.select(tiers, remove=[{'item_id': 'material:M01:v1'}])['selected_ids'], ['p1:unit-p1'])

    def test_final_budget_recalculates_changed_range_from_source(self):
        tiers = self.save()
        for end in (2, 4):
            with self.subTest(end=end):
                additions = [] if end == 2 else [read('material:M01:v1', 'lines', start=2, end=end)]
                plan = self.select(tiers, add=additions)
                cost = next(c for c in plan['costs'] if c['item_id'].startswith('material:M01:v1:'))
                expected = (self.root / 'M01v1.txt').read_bytes().splitlines(keepends=True)[:end]
                self.assertEqual(cost['upper'], sum(map(len, expected)))
                self.assertEqual(cost['read_option']['range'], {'kind': 'lines', 'start': 1, 'end': end})

    def test_tiers_persist_program_costs_and_drop_supplied_cost_fields(self):
        fake = dict(kind='exact_text', target_model='SYNTHETIC wrong', upper=0, lower=0,
                    source_sha256='0' * 64, method='SYNTHETIC injected cost')
        for end, tier in enumerate(self.tiers.values(), 1):
            tier['material_entries'][0]['read_option']['range']['end'] = end
        recommended = self.tiers['recommended']
        recommended['costs'] = [fake]
        recommended['unit_reads'][0]['costs'] = [fake]
        recommended['material_entries'][0]['costs'] = [fake]
        recommended['material_entries'][0]['read_option']['costs'] = [fake]
        recommended['support'] = ['SYNTHETIC reason']
        progress = self.output / 'progress.json'
        before = json.loads(progress.read_bytes())
        frozen = json.loads((self.output / 'preflight.json').read_bytes())['frozen']
        prior = frozen['overview_cost'] + before['report_costs']
        prior += [cost for delivery in before['deliveries'] for cost in delivery['costs']]
        plan = self.save()
        stored = json.loads((self.output / 'tiers.json').read_bytes())
        self.assertEqual(plan, stored)
        self.assertNotIn(fake['method'], str(plan))
        self.assertEqual(plan['tiers']['recommended']['support'], recommended['support'])
        source = (self.root / 'M01v1.txt').read_bytes()
        for end, tier in enumerate(plan['tiers'].values(), 1):
            item = next(c for c in tier['costs'] if c['read_item_id'] == 'material:M01:v1' and c['source_sha256'])
            self.assertEqual(item['upper'], sum(map(len, source.splitlines(keepends=True)[:end])))
            self.assertEqual(item['source_sha256'], digest(source))
            self.assertEqual(item['target_model'], self.q['profile']['target_model'])
            self.assertEqual(item['version_id'], 'v1')
            self.assertEqual(item['method'], 'UTF-8 byte upper bound')
            self.assertEqual(item['read_option'], {'mode': 'text', 'range': {'kind': 'lines', 'start': 1, 'end': end}})
            self.assertEqual(len(tier['costs']), 4)
            self.assertEqual(tier['budget']['added_upper'], sum(c['upper'] for c in prior + tier['costs']))
        after = json.loads(progress.read_bytes())['report_costs']
        self.assertEqual(after[-2]['upper'], len(encode(dict(plan, ok=True))))
        self.assertEqual(after[-1]['upper'], self.q['profile']['wrapper_estimate']['upper'])

    def test_selection_requires_rebuilding_previous_tier_schema(self):
        previous = self.save()
        previous['schema_version'] = 'tiers-1'
        del previous['tiers_hash']
        previous['tiers_hash'] = digest(encode(previous))
        (self.output / 'tiers.json').write_bytes(encode(previous))
        with self.assertRaisesRegex(Conflict, 'rebuild tier proposal'):
            self.select(previous)

    def test_overlap_subtraction_and_bad_entry_removal(self):
        tiers = self.save()
        chosen = self.select(tiers, add=[read('material:M01:v1', 'lines', start=2, end=4)])
        item = next(r for r in chosen['resolved_items'] if r['item_id'] == 'material:M01:v1')
        self.assertEqual(item['read_option']['range'], {'kind': 'lines', 'start': 1, 'end': 4})
        cut = self.select(tiers, remove=[read('material:M01:v1', 'lines', start=2, end=2)])
        item = next(r for r in cut['resolved_items'] if r['item_id'] == 'material:M01:v1')
        self.assertEqual(item['read_option']['range'], {'kind': 'lines', 'start': 1, 'end': 1})
        with self.assertRaisesRegex(Conflict, 'Entry change'):
            self.select(tiers, remove=[{'item_id': 'p1:unit-p1'}])

    def test_tiers_require_attached_cards_and_nested_ranges(self):
        self.tiers['recommended']['material_entries'] = []
        with self.assertRaisesRegex(ValueError, 'omits'):
            self.save()
        self.tiers['recommended']['material_entries'] = [
            dict(read('material:M01:v1', 'lines', start=2, end=3), decision='read', reason='SYNTHETIC different')]
        with self.assertRaisesRegex(ValueError, 'not nested'):
            self.save()

    def test_material_bytes_change_prevents_plan(self):
        tiers = self.save()
        (self.root / 'M01v1.txt').write_text('SYNTHETIC replaced')
        result = self.select(tiers)
        self.assertEqual(result['status'], 'needs_decision')
        self.assertIn('Source bytes changed', result['reason'])


    def test_insufficient_current_budget_or_wrong_thread_cannot_plan(self):
        tiers = self.save()
        for context, expected in (
            (dict(self.q['context'], window_tokens=1), 'over_budget'),
            (dict(self.q['context'], thread_id=A), 'unknown'),
        ):
            chosen = select_scope(self.output, dict(preflight_hash=self.handle['preflight_hash'],
                tiers_hash=tiers['tiers_hash'], tier='recommended', user_text='SYNTHETIC approved',
                instruction_ref='SYNTHETIC:choice'), context)
            self.assertEqual(chosen['status'], 'needs_decision')
            self.assertEqual(chosen['budget']['status'], expected)

    def test_unprocessed_candidate_scope_requires_explicit_binding(self):
        page = read_metadata_page(self.output, None)
        acknowledge_page(self.output, dict(preflight_hash=self.handle['preflight_hash'], page_id=page['page_id'],
                                          instruction_ref='SYNTHETIC:received only', processed=False))
        with self.assertRaisesRegex(Conflict, 'partial scope required'):
            self.save()

    def test_wrong_media_mode_cannot_become_an_unknown_risk_plan(self):
        tiers = self.save()
        invalid = dict(item_id='material:M03:v1', read_option=dict(mode='page_images',
                      range=dict(kind='pages', start=1, end=1)))
        with self.assertRaisesRegex(ValueError, 'registered PDF'):
            self.select(tiers, add=[invalid], risk_acceptance={})

    def test_unit_specific_attachment_cannot_be_omitted(self):
        _, path, unit = put(self.root / 'second', 'p2', A)
        import json
        value = json.loads(path.read_bytes())
        card = material(self.root, 'M09', 'v1', 'SYNTHETIC')
        card['unit_ids'] = ['unit-p2']
        value['materials'] = [card]
        path.write_bytes(encode(value))
        site = self.root / 'second-preflight'
        handle = create_preflight(request(self.root, unit), site)
        cursor = None
        while True:
            page = read_metadata_page(site, cursor)
            acknowledge_page(site, dict(preflight_hash=handle['preflight_hash'], page_id=page['page_id'],
                                        instruction_ref='SYNTHETIC:ack', processed=True))
            cursor = page['next_cursor']
            if cursor is None:
                break
        tiers = {name: dict(unit_reads=[read('p2:unit-p2')], material_entries=[])
                 for name in ('conservative', 'recommended', 'sufficient')}
        with self.assertRaisesRegex(ValueError, 'omits'):
            save_tiers(site, dict(preflight_hash=handle['preflight_hash'], tiers=tiers))
        for tier in tiers.values():
            tier['material_entries'] = [dict(item_id='material:M09:v1', decision='skip', reason='SYNTHETIC skip')]
        self.assertEqual(save_tiers(site, dict(preflight_hash=handle['preflight_hash'], tiers=tiers))['status'], 'ready')

    def test_delegated_out_of_bounds_cannot_become_an_unknown_risk_plan(self):
        tiers = self.save()
        invalid = dict(item_id='material:M03:v1', read_option=dict(mode='delegate_summary',
                      range=dict(kind='lines', start=99, end=100)))
        result = self.select(tiers, add=[invalid], risk_acceptance={})
        self.assertEqual(result['status'], 'needs_decision')
        self.assertIn('delegated reading scope', result['reason'])

    def test_known_delegated_range_accepts_only_bound_unknown_cost(self):
        tiers = self.save()
        option = dict(item_id='material:M03:v1', read_option=dict(mode='delegate_summary',
                      range=dict(kind='lines', start=1, end=2)))
        pending = self.select(tiers, add=[option])
        self.assertEqual(pending['status'], 'needs_decision')
        approval = dict(scope_hash=pending['scope_hash'], preflight_hash=pending['preflight_hash'],
                        unknown_items=pending['budget']['unknown_items'],
                        instruction_ref='SYNTHETIC:risk', user_text='SYNTHETIC accept this estimate risk')
        accepted = self.select(tiers, add=[option], risk_acceptance=approval)
        self.assertEqual(accepted['status'], 'planned_with_unknown_risk')
        changed = dict(option, read_option=dict(option['read_option'], range=dict(kind='lines', start=2, end=3)))
        with self.assertRaisesRegex(ValueError, 'selected scope'):
            self.select(tiers, add=[changed], risk_acceptance=approval)

    def test_bad_explicit_add_cannot_hide_under_existing_full_read(self):
        tiers = self.save()
        result = self.select(tiers, add=[read('p1:unit-p1', 'lines', start=99, end=100)])
        self.assertEqual(result['status'], 'needs_decision')
        self.assertIn('Cannot locate exact reading scope', result['reason'])

    def test_unscanned_registered_root_requires_exact_partial_scope(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                other = self.root / f'other-{pending}'
                dependency, _, unit = put(other, 'p2', B)
                catalog = self.root / 'source/上下文维护/.状态/catalog.json'
                entry = json.loads(catalog.read_bytes())
                entry['edges'].clear()
                entry['known_projects'].clear()
                edge(dependency, entry, 1)
                catalog.write_bytes(encode(entry))
                if pending:
                    marker = unit.parent / '.继承/transactions' / ('i-' + '1' * 32) / 'started.json'
                    marker.parent.mkdir(parents=True)
                    marker.write_bytes(b'{}')
                else:
                    (other / '上下文维护/.状态/catalog.json').unlink()
                site = self.root / f'gap-{pending}'
                overview = create_preflight(self.q, site)
                cursor = overview['first_cursor']
                while cursor:
                    page = read_metadata_page(site, cursor)
                    acknowledge_page(site, dict(preflight_hash=overview['preflight_hash'], page_id=page['page_id'],
                                               instruction_ref='SYNTHETIC:processed', processed=True))
                    cursor = page['next_cursor']
                status = preflight_status(site)
                self.assertNotEqual(status['status'], 'complete')
                self.assertEqual(status['unavailable_sources'][0]['root'], str(other))
                proposal = dict(preflight_hash=overview['preflight_hash'], tiers=self.tiers)
                with self.assertRaises(Conflict):
                    save_tiers(site, proposal)
                approval = dict(preflight_hash=overview['preflight_hash'], unprocessed_pages=[],
                                unscanned_roots=[str(other)], instruction_ref='SYNTHETIC:partial',
                                user_text='SYNTHETIC only scanned sources')
                if pending:
                    with self.assertRaisesRegex(Conflict, 'transaction'):
                        save_tiers(site, dict(proposal, partial_acceptance=approval))
                    marker.unlink()
                    self.assertEqual(preflight_status(site)['status'], 'stale')
                else:
                    with self.assertRaisesRegex(ValueError, 'current omissions'):
                        save_tiers(site, dict(proposal, partial_acceptance=dict(approval, unscanned_roots=[])))
                    tiers = save_tiers(site, dict(proposal, partial_acceptance=approval))
                    chosen = select_scope(site, dict(preflight_hash=overview['preflight_hash'],
                        tiers_hash=tiers['tiers_hash'], tier='recommended', instruction_ref='SYNTHETIC:select',
                        user_text='SYNTHETIC recommended'), self.q['context'])
                    self.assertEqual(chosen['status'], 'planned')
                    self.assertTrue(chosen['partial'])
                    self.assertEqual(chosen['unavailable_sources'], status['unavailable_sources'])

    def test_tiers_refuse_out_of_bounds_even_under_full_read(self):
        for tier in self.tiers.values():
            tier['material_entries'].append(dict(read('material:M01:v1'), decision='read',
                                                 reason='SYNTHETIC full'))
            tier['material_entries'][0]['read_option']['range']['end'] = 777
        with self.assertRaisesRegex(Conflict, 'Cannot locate exact reading scope'):
            self.save()
        self.assertFalse((self.output / 'tiers.json').exists())
