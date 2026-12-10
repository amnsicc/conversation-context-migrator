import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
from budget import estimate_text
from catalog import discover_catalogs, empty_chat
from inheritance import Conflict, acknowledge_page, create_preflight, preflight_status, read_metadata_page
from readers import extract_text
from store import digest, encode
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

    def test_status_uses_live_model_and_cumulative_ledger(self):
        _, _, unit = self.entries[0]
        q = request(self.projects[1], unit)
        rollout = self.root / 'SYNTHETIC-rollout.jsonl'
        q['profile']['transcript_path'] = str(rollout)
        model = q['profile']['target_model']

        def write_rollout(target):
            now = datetime.now(timezone.utc).isoformat()
            rows = [
                dict(type='session_meta', payload=dict(id=D)),
                dict(type='turn_context', payload=dict(turn_id='SYNTHETIC', model=target)),
                dict(type='token_usage_record', payload=dict(turn_id='SYNTHETIC', root_turn_id='SYNTHETIC',
                                                             model=target, usage=dict(total_tokens=12))),
                dict(type='event_msg', timestamp=now, payload=dict(type='token_count',
                     info=dict(last_token_usage=dict(total_tokens=12), model_context_window=999999))),
            ]
            rollout.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

        write_rollout(model)
        report = create_preflight(q, self.output)
        cursor = report['first_cursor']
        while cursor:
            page = read_metadata_page(self.output, cursor)
            acknowledge_page(self.output, dict(preflight_hash=report['preflight_hash'], page_id=page['page_id'],
                                               instruction_ref='SYNTHETIC:ack', processed=True))
            cursor = page['next_cursor']
        for _ in range(3):
            read_metadata_page(self.output, None)
        frozen = json.loads((self.output / 'preflight.json').read_bytes())['frozen']
        progress = json.loads((self.output / 'progress.json').read_bytes())
        booked = frozen['overview_cost'] + progress['report_costs']
        booked += [cost for delivery in progress['deliveries'] for cost in delivery['costs']]
        status = preflight_status(self.output)
        self.assertEqual(status['status'], 'complete')
        with self.subTest(case='cumulative'):
            self.assertGreaterEqual(status['budget']['added_upper'], sum(cost['upper'] for cost in booked))
        write_rollout('SYNTHETIC changed model')
        with self.subTest(case='model changed'):
            changed = preflight_status(self.output)
            self.assertNotEqual(changed['status'], 'complete')
            self.assertEqual(changed['budget']['status'], 'unknown')
            self.assertNotEqual(changed['budget']['basis']['context']['freshness'], 'fresh')

    def test_material_exact_estimates_require_source_and_counter_binding(self):
        data, path, unit = self.entries[0]
        q = request(self.projects[1], unit, page_max_bytes=100_000)
        profile = q['profile']
        profile.update(tokenizer_verified=True, tokenizer_id='SYNTHETIC counter')
        card = material(self.projects[0], 'M01', 'v1', 'one\ntwo\n')
        option = dict(mode='text', range=dict(kind='full'))
        valid = dict(kind='exact_text', lower=2, upper=2, source_sha256=card['sha256'],
                     target_model=profile['target_model'], counter_id=profile['tokenizer_id'],
                     method='SYNTHETIC counter proof', read_option=option,
                     range_evidence=dict(schema_version='text-scope-1', source_sha256=card['sha256'],
                                         read_option=option, actual_range=option['range'],
                                         extractor='utf8', extent=2))
        card['cost_estimates'] = [valid, dict(kind='exact_text', lower=0, upper=0),
                                  dict(valid, source_sha256='0' * 64), dict(valid, target_model='other'),
                                  dict(valid, counter_id='other'), dict(valid, read_option=dict(mode='text')),
                                  dict(kind='unknown', lower=None, upper=None)]
        data['materials'].append(card)
        original = encode(data)
        path.write_bytes(original)
        cursor = create_preflight(q, self.output)['first_cursor']
        cards = []
        while cursor:
            page = read_metadata_page(self.output, cursor)
            cards.extend(page['materials'])
            cursor = page['next_cursor']
        self.assertEqual(len(cards), 1)
        item = cards[0]
        for displayed in (item, item['registrations'][0]):
            estimates = displayed['cost_estimates']
            self.assertEqual(estimates[0], valid)
            self.assertTrue(all(cost['kind'] == 'unknown' and cost['lower'] is None and cost['upper'] is None
                                for cost in estimates[1:]))
        self.assertEqual(path.read_bytes(), original)

    def test_bounded_material_costs_use_evidence_at_both_registration_levels(self):
        first, path, unit = self.entries[0]
        second, other_path, _ = self.entries[1]
        q = request(self.projects[2], unit, project_roots=[str(self.projects[1])], page_max_bytes=100_000)
        profile = q['profile']
        profile.update(tokenizer_verified=True, tokenizer_id='SYNTHETIC counter')
        card = material(self.projects[0], 'M01', 'v1', '甲\n乙\n丙\n丁\n戊\n')
        self.assertEqual(card['bytes'], 20)
        option = dict(mode='text', range=dict(kind='lines', start=1, end=5))
        binding = dict(source_sha256=card['sha256'], version_id=card['version_id'],
                       target_model=profile['target_model'], read_option=option)
        extraction = extract_text(card['source_path'], option)
        exact = estimate_text(extraction['text'], lambda text: len(text.splitlines()),
                              dict(profile, **binding), extraction=extraction)
        exact['version_id'] = card['version_id']
        self.assertEqual((exact['kind'], exact['upper']), ('exact_text', 5))
        evidence = exact['range_evidence']
        estimated = dict(binding, kind='estimated', lower=0, upper=25, method='UTF-8 byte upper bound',
                         assumptions=['SYNTHETIC explicit byte bound for target model'])
        excess = dict(mode='text', range=dict(kind='lines', start=1, end=813))
        full = dict(mode='text', range=dict(kind='full'))
        inflated_extent = dict(exact, read_option=excess, range_evidence=dict(
            evidence, read_option=excess, actual_range=excess['range'], extent=813))
        incompatible_extractor = dict(exact, read_option=full, range_evidence=dict(
            evidence, read_option=full, actual_range=full['range'], extractor='pypdf', extent=1))
        card['cost_estimates'] = [
            exact, estimated, dict(kind='estimated', lower=0, upper=0),
            dict(estimated, assumptions=[]), dict(estimated, method=''),
            dict(estimated, source_sha256='0' * 64), dict(estimated, target_model='other'),
            dict(estimated, read_option=dict(mode='text')),
            dict(exact, read_option=excess), dict(exact, range_evidence=None),
            dict(exact, read_option=excess,
                 range_evidence=dict(evidence, read_option=excess, actual_range=excess['range'])),
        ]
        contradictory_costs = {'inflated_extent': inflated_extent, 'incompatible_extractor': incompatible_extractor}
        card['cost_estimates'].extend(contradictory_costs.values())
        for data, catalog_path in ((first, path), (second, other_path)):
            data['materials'].append(card)
            catalog_path.write_bytes(encode(data))
        old_catalogs = {p: p.read_bytes() for p in (path, other_path)}
        real_open = Path.open

        def metadata_only(file, *args, **kwargs):
            self.assertNotIn(str(file), {card['source_path'], str(unit)}, 'Preflight opened source content')
            return real_open(file, *args, **kwargs)

        with patch.object(Path, 'open', metadata_only):
            cursor = create_preflight(q, self.output)['first_cursor']
            delivered = []
            while cursor:
                page = read_metadata_page(self.output, cursor)
                delivered.extend(page['materials'])
                cursor = page['next_cursor']
        self.assertEqual(len(delivered), 1)
        item = delivered[0]
        self.assertEqual(len(item['registrations']), 2)
        for shown in (item, *item['registrations']):
            self.assertEqual(shown['cost_estimates'][:2], [exact, estimated])
            for index, cost in enumerate(shown['cost_estimates'][2:], 2):
                added_at = len(shown['cost_estimates']) - len(contradictory_costs)
                label = tuple(contradictory_costs)[index - added_at] if index >= added_at else index
                with self.subTest(registration=shown.get('project_id'), case=label):
                    self.assertEqual((cost['kind'], cost['lower'], cost['upper']), ('unknown', None, None))
        self.assertEqual({p: p.read_bytes() for p in old_catalogs}, old_catalogs)

        legacy_costs = {1: card['cost_estimates'], 2: [exact, estimated, *contradictory_costs.values()]}
        for bindings, costs in legacy_costs.items():
            with self.subTest(legacy_bindings=bindings):
                legacy = self.root / f'legacy-preflight-{bindings}'
                create_preflight(q, legacy)
                path = legacy / 'preflight.json'
                stored = json.loads(path.read_bytes())
                frozen = stored['frozen']
                frozen['candidate_cost_bindings'] = bindings
                frozen['discovery']['materials'][0]['cost_estimates'] = costs
                stored['preflight_hash'] = digest(encode(frozen))
                original_bytes = encode(stored)
                path.write_bytes(original_bytes)
                with self.assertRaisesRegex(Conflict, 'create a new preflight'):
                    read_metadata_page(legacy, None)
                self.assertEqual(path.read_bytes(), original_bytes)
