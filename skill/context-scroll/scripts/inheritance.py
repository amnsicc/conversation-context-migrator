"""Budget project directories, resolve a read plan and register actual delivery."""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
from uuid import uuid4

from budget import age_seconds, assess_budget, estimate, observe_context
from catalog import (CatalogTransactionUnavailable, array, catalog_snapshot, chat_key, check, discover_catalogs, integer, match, obj,
                     SHA, is_supported_image, string, strings)
from readers import normalize_range
from store import Store, StoreError, digest, encode, lock_file, now, file_digest


class Conflict(ValueError):
    pass


def _json(path):
    return obj(json.loads(Path(path).read_bytes()), 'JSON input')


def _write(path, value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(encode(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _same_context(context, request):
    profile = request['profile']
    if profile.get('transcript_path'):
        return observe_context(Path(request['host_project']), request['host_thread'], profile)
    result = context.copy()
    ttl = profile.get('observation_max_age_seconds')
    age = age_seconds(context.get('observed_at'))
    if (context.get('thread_id') != request['host_thread'] or context.get('model') != profile.get('target_model')
            or not isinstance(context.get('observed_ref'), str) or not context['observed_ref'].strip()
            or type(ttl) is not int or not ttl
            or age is None or not 0 <= age <= ttl):
        result['freshness'] = 'unknown'
    return result


def _preflight_context(frozen):
    request = frozen['request']
    context = _same_context(request['context'], request)
    baseline = frozen['overview']['budget']['basis']['context']
    if (request['profile'].get('transcript_path') and context.get('freshness') == 'fresh'
            and baseline.get('freshness') == 'fresh'):
        # Retain the conservative occupancy floor while charging the delivery ledger.
        context = dict(context, used_tokens=max(context['used_tokens'], baseline['used_tokens']))
    return context


def _unavailable_sources(discovery):
    return [warning for warning in discovery['warnings']
            if warning['kind'] in ('unavailable_project', 'unavailable_directory', 'unresolved_project')]


def _metadata_estimate(value, request, label, *, text=None):
    payload = encode(value) if text is None else text.encode('utf-8')
    profile = request['profile']
    basis = profile.get('metadata_byte_bound_basis')
    if isinstance(basis, str) and basis.strip():
        return dict(estimate(profile, {'mode': 'metadata', 'range': {'kind': 'full'}}, digest(payload),
                             (0, len(payload)), 'UTF-8 byte upper bound'),
                    item_id=label, assumptions=[basis])
    return dict(estimate(profile, source_sha256=digest(payload), reason='Metadata token upper bound unavailable'),
                item_id=label)


def _wrapper(request, label):
    value = request['profile'].get('wrapper_estimate')
    profile = request['profile']
    if isinstance(value, dict) and type(value.get('lower')) is int and type(value.get('upper')) is int and value.get('basis'):
        return dict(estimate(profile, bounds=(value['lower'], value['upper']), method='configured wrapper interval'),
                    item_id=label, assumptions=[value['basis']])
    return dict(estimate(profile, reason='Wrapper estimate unavailable'), item_id=label)


_FIELDS = ('projects', 'chats', 'unit_entries', 'materials', 'edges', 'warnings')


def _page(preflight_id, project, entries, index, versions, continuation, request):
    result = dict(schema_version='metadata-page-1', status='delivered_metadata', preflight_id=preflight_id,
                  project_id=project, page_id=f'{preflight_id}:{index}', cursor=f'{preflight_id}:{index}',
                  next_cursor=None, source_versions=versions, continuation=continuation, **entries)
    result['counts'] = {key: len(result[key]) for key in _FIELDS}
    result['estimate'] = _metadata_estimate(result, request, result['page_id'])
    return result


def _pages(discovery, request, ident):
    limit = integer(request.get('page_max_bytes', 16000), 'page_max_bytes', 1)
    pages = []
    keys = {c['chat_key']: c['chat_key'].partition(':')[0] for c in discovery['chats']}
    groups = {}
    for key in _FIELDS:
        for entry in discovery[key]:
            pid = entry.get('project_id') or keys.get(entry.get('chat_key')) or keys.get(entry.get('receiver_chat_key'))
            groups.setdefault(pid, []).append((key, entry))
    for pid, rows in groups.items():
        entries = {key: [] for key in _FIELDS}
        continuation = False
        for key, row in rows:
            entries[key].append(row)
            if sum(map(len, entries.values())) > 1 and len(encode(entries)) > limit:
                entries[key].pop()
                pages.append(_page(ident, pid, entries, len(pages), discovery['source_versions'], continuation, request))
                entries = {key: [] for key in _FIELDS}
                entries[key].append(row)
                continuation = True
        if any(entries.values()):
            pages.append(_page(ident, pid, entries, len(pages), discovery['source_versions'], continuation, request))
    for i, page in enumerate(pages):
        page['next_cursor'] = pages[i + 1]['cursor'] if i + 1 < len(pages) else None
        raw = {k: v for k, v in page.items() if k != 'estimate'}
        page['oversize'] = len(encode({k: page[k] for k in _FIELDS})) > limit
        page['estimate'] = _metadata_estimate(dict(raw, oversize=page['oversize']), request, page['page_id'])
    return pages


def _response_cost(response, request, label):
    return _metadata_estimate(dict(response, ok=response.get('ok', True)), request, label)


def _delivery_costs(response, request, label):
    costs = [_response_cost(response, request, label), _wrapper(request, label + ':wrapper')]
    upper = sum(x['upper'] for x in costs) if all(x['upper'] is not None for x in costs) else None
    return upper, costs


def _bounded_notice(response, request, label, room):
    upper, costs = _delivery_costs(response, request, label)
    if room is None or upper is None or upper <= room:
        return response, costs
    budget = response.get('budget', {})
    compact = dict(schema_version=response['schema_version'], status=response['status'],
                   reason=response.get('reason', 'response_budget'), inventory_file='preflight.json')
    if budget.get('status'):
        compact['budget'] = {'status': budget['status']}
    _, costs = _delivery_costs(compact, request, label)
    return compact, costs


def _account_response(response, prior, request, context, label):
    """Measure the entire response, including its own budget and CLI envelope."""
    wrapper = _wrapper(request, label + ':wrapper')
    budget = assess_budget(prior + [wrapper], context, request['reserve_tokens'])
    charged = 0
    while True:
        result = dict(response, budget=budget)
        cost = _response_cost(result, request, label)
        if cost['upper'] is not None:
            charged = max(charged, cost['upper'])
            cost['upper'] = charged
        updated = assess_budget(prior + [cost, wrapper], context, request['reserve_tokens'])
        if updated == budget:
            return result, [cost, wrapper]
        budget = updated


def _page_response(page, checksum, delivered, ids, partial):
    return dict(page, preflight_hash=checksum, body_reads=0, delivered_pages=delivered, partial=partial,
                unreturned_pages=[key for key in ids if key not in delivered])


def _same_unknown_items(approval, budget):
    items = approval.get('unknown_items')
    return isinstance(items, list) and all(isinstance(x, str) for x in items) and sorted(items) == sorted(budget['unknown_items'])


def _overview_status(assessment):
    return {'fit': 'scanned', 'over_budget': 'preflight_budget_exceeded'}.get(
        assessment['status'], 'needs_decision')


def create_preflight(request, output_dir, *, directory=False):
    request = deepcopy(obj(request, 'preflight request'))
    for field in ('host_project', 'host_thread', 'intent', 'entry', 'instruction_ref'):
        string(request.get(field), field)
    host = Store(request['host_project'], request['host_thread'])
    profile = obj(request.get('profile'), 'profile')
    obj(request.get('context'), 'context')
    string(profile.get('target_model'), 'target_model')
    if profile.get('transcript_path'):
        basis = 'Codex local UTF-8 size estimate, without an exact tokenizer'
        profile.setdefault('metadata_byte_bound_basis', basis)
        profile.setdefault('text_byte_bound_basis', basis)
        profile.setdefault('wrapper_estimate', dict(
            lower=0, upper=1024, basis='Codex local tool response allowance per reply, not measured'))
    reserve = integer(request.get('reserve_tokens'), 'reserve_tokens')
    roots = array(request.get('project_roots', []), 'project_roots')
    discovery = discover_catalogs(Path(request['entry']), [Path(string(root, 'root')) for root in roots],
                                  related_only=directory)
    if directory:
        check(discovery['entry_ids'], 'A registered entry unit path is required')
        return _create_directory_preflight(request, discovery, output_dir)
    gaps = _unavailable_sources(discovery)
    ident = uuid4().hex
    pages = _pages(discovery, request, ident)
    context = _same_context(request['context'], request)
    counts = {key: len(discovery[key]) for key in _FIELDS}
    overview = dict(schema_version='preflight-1', preflight_id=ident, host_project=str(host.project),
                    host_thread=host.thread, counts=counts, source_versions=discovery['source_versions'],
                    first_cursor=pages[0]['cursor'] if pages else None, page_count=len(pages),
                    oversized_pages=[p['page_id'] for p in pages if p['oversize']],
                    coverage_limit=discovery['coverage_limit'], body_reads=0, events_recorded=0)
    if gaps:
        overview['unavailable_sources'] = gaps
    ids = [p['page_id'] for p in pages]
    overview.update(status='preflight_budget_exceeded', delivered_pages=[], unreturned_pages=ids,
                    processed_pages=[], content_reads=0, preflight_hash='0' * 64)
    overview_floor = None
    overview_cost = []
    while True:
        projected_costs = overview_cost.copy()
        for index, page in enumerate(pages, 1):
            label = f'{page["page_id"]}:delivery:{index}'
            _, page_costs = _account_response(
                _page_response(page, '0' * 64, ids[:index], ids, bool(gaps)), projected_costs,
                request, context, label)
            projected_costs += page_costs
            ack = dict(schema_version='metadata-ack-1', status='acknowledged', preflight_hash='0' * 64,
                       preflight_id=ident, page_id=page['page_id'], processed=False, body_reads=0)
            label = f'{page["page_id"]}:ack:{index}'
            projected_costs += [_response_cost(ack, request, label), _wrapper(request, label + ':wrapper')]
        overview, measured = _account_response(overview, projected_costs[len(overview_cost):],
                                               request, context, 'overview')
        upper = measured[0]['upper']
        if upper is None or overview_floor is not None and upper <= overview_floor:
            if not overview_cost:
                overview_cost = measured
            break
        overview_floor = upper
        overview_cost = measured
    overview['status'] = _overview_status(overview['budget'])
    if gaps and overview['status'] == 'scanned':
        overview['status'] = 'needs_decision'
    reported = overview.copy()
    room = overview['budget']['available_after_reserve']
    individual_upper = (sum(x['upper'] for x in overview_cost)
                        if all(x['upper'] is not None for x in overview_cost) else None)
    if room is not None and individual_upper is not None and individual_upper > room:
        reported = dict(schema_version='preflight-1', status='preflight_budget_exceeded', preflight_id=ident,
                        host_project=str(host.project), host_thread=host.thread, preflight_hash='0' * 64,
                        reason='overview_budget', unreturned_page_count=len(ids),
                        first_cursor=overview['first_cursor'], inventory_file='preflight.json')
        reported, overview_cost = _bounded_notice(reported, request, 'overview', room)
    del overview['preflight_hash']
    reported.pop('preflight_hash', None)
    frozen = dict(request=request, discovery=discovery, overview=overview, overview_cost=overview_cost, pages=pages)
    checksum = digest(encode(frozen))
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=False)
    _write(root / 'preflight.json', dict(frozen=frozen, preflight_hash=checksum))
    if 'preflight_id' in reported:
        reported['preflight_hash'] = checksum
    return reported


def _directory_bytes(path, version=None):
    path = Path(path)
    check(path.resolve() == path and path.is_file(), f'Unavailable project directory: {path}')
    data = path.read_bytes()
    check(bool(data.strip()), f'Empty project directory: {path}')
    data.decode('utf-8')
    if version and version['baseline_present']:
        baseline = path.parent / '.状态/project-baseline.json'
        check(baseline.resolve() == baseline, 'Untrusted project directory baseline')
        binding = _json(baseline)
        check(binding.get('catalog_sha256') == version['sha256'] and
              binding.get('project_index_sha256') == digest(data),
              f'Project directory does not match registered baseline: {path}')
    return data


def _directory_parts(data, project_id, request):
    limit = integer(request.get('directory_part_bytes', 16000), 'directory_part_bytes', 4)
    start = 0
    parts = []
    while start < len(data):
        end = min(start + limit, len(data))
        if end < len(data):
            newline = data.rfind(b'\\n', start, end)
            if newline != -1:
                end = newline + 1
            else:
                while data[end] & 0xC0 == 0x80:
                    end -= 1
        part_id = f'{project_id}:{len(parts) + 1}'
        costs = [_metadata_estimate(None, request, part_id, text=data[start:end].decode('utf-8')),
                 _wrapper(request, part_id + ':wrapper')]
        costs[0]['read_option'] = dict(mode='directory', range=dict(start_byte=start, end_byte=end))
        parts.append(dict(part_id=part_id, start_byte=start, end_byte=end, costs=costs))
        start = end
    return parts


def _gap_refs(gaps):
    return list(dict.fromkeys(row.get('root') or row['project_id'] for row in gaps))


def _directory_parts_for(frozen, delivered=(), omitted_projects=()):
    return [part for row in frozen['directories'] if row['project_id'] not in omitted_projects
            for part in row['parts'] if part['part_id'] not in delivered]


def _create_directory_preflight(request, discovery, output_dir):
    directories = []
    for version in discovery['source_versions']:
        project_id = version['project_id']
        path = Path(version['root']) / '上下文维护/项目目录.md'
        try:
            _, current = catalog_snapshot(version['root'])
            if current != version:
                raise Conflict('Source changed while measuring directory: ' + version['root'])
            data = _directory_bytes(path, version)
        except (OSError, ValueError) as exc:
            if isinstance(exc, Conflict) or not directories or isinstance(exc, CatalogTransactionUnavailable):
                raise
            discovery['warnings'].append(dict(kind='unavailable_directory', root=version['root'],
                                             project_id=project_id, path=str(path), reason=str(exc)))
            continue
        directories.append(dict(project_id=project_id, path=str(path), sha256=digest(data), bytes=len(data),
                                revision=version['revision'], reason=discovery['discovery_reasons'][project_id],
                                parts=_directory_parts(data, project_id, request)))
    context = _same_context(request['context'], request)
    costs = [cost for row in directories for part in row['parts'] for cost in part['costs']]
    primary_costs = [cost for part in directories[0]['parts'] for cost in part['costs']]
    gaps = _unavailable_sources(discovery)
    overview = dict(schema_version='directory-preflight-1', status='scanned', preflight_id=uuid4().hex,
                    preflight_hash='0' * 64, host_thread=request['host_thread'], entry=request['entry'],
                    entry_ids=discovery['entry_ids'], coverage_limit=discovery['coverage_limit'],
                    directories=[dict(row, parts=[{k: v for k, v in part.items() if k != 'costs'}
                                                  for part in row['parts']]) for row in directories],
                    unavailable_sources=gaps, body_reads=0, events_recorded=0,
                    entry_budget=assess_budget(primary_costs, context, request['reserve_tokens']))
    overview['warnings'] = [{key: row[key] for key in
                              ('kind', 'project_id', 'unit_id', 'source_chat_key', 'receiver_chat_key', 'event_refs')
                              if key in row}
                             for row in discovery['warnings'] if row not in gaps]
    overview_cost = []
    while True:
        entry_budget = assess_budget(primary_costs + overview_cost, context, request['reserve_tokens'])
        overview['entry_budget'] = {key: entry_budget[key] for key in (
            'status', 'added_lower', 'added_upper', 'remaining_after_read')}
        overview['status'] = 'preflight_budget_exceeded'
        overview, measured = _account_response(overview, costs, request, context, 'directory_overview')
        if overview_cost and (measured[0]['upper'] is None or
                              measured[0]['upper'] <= overview_cost[0]['upper']):
            break
        overview_cost = measured
    overview['status'] = ('preflight_budget_exceeded' if overview['budget']['status'] == 'caution'
                          else _overview_status(overview['budget']))
    if gaps and overview['status'] == 'scanned':
        overview['status'] = 'needs_decision'
    room = overview['budget']['available_after_reserve']
    response, overview_cost = _bounded_notice(overview, request, 'directory_overview', room)
    # Keep the complete inventory locally if the diagnostic itself does not fit.
    overview.pop('preflight_hash', None)
    frozen = dict(request=request, discovery=discovery, overview=overview, overview_cost=overview_cost,
                  directories=directories, pages=[])
    checksum = digest(encode(frozen))
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=False)
    _write(root / 'preflight.json', dict(frozen=frozen, preflight_hash=checksum))
    return dict(response, preflight_hash=checksum)


def read_directory_part(preflight_dir, part_id, *, partial=None):
    root = Path(preflight_dir)
    with lock_file(root / '.lock'):
        frozen, checksum = _load(root)
        if 'directories' not in frozen:
            raise Conflict('Create a new directory preflight from the registered entry')
        state = _progress(root, checksum)
        _fresh(frozen, state)
        gaps = _unavailable_sources(frozen['discovery'])
        if any(row.get('transaction_blocked') for row in gaps):
            raise Conflict('Source transaction visibility unresolved; directory delivery is paused')
        omitted = []
        if partial is not None:
            partial = obj(partial, 'partial directory scope')
            string(partial.get('instruction_ref'), 'partial scope reference')
            string(partial.get('user_text'), 'partial scope original text')
            omitted = strings(partial.get('omitted_projects'), 'omitted projects')
            check(partial.get('preflight_hash') == checksum and partial.get('unscanned_roots', []) == _gap_refs(gaps)
                  and set(omitted) <= {row['project_id'] for row in frozen['directories'][1:]},
                  'Partial scope must bind the exact preflight, omitted project IDs and source gaps')
        if gaps and partial is None:
            raise Conflict('Directory coverage has gaps; explicit partial scope required')
        requested = next((part for part in _directory_parts_for(frozen, omitted_projects=omitted)
                          if part['part_id'] == part_id), None)
        check(requested is not None, 'Directory part is outside this preflight or approved directory scope')
        outstanding = _directory_parts_for(frozen, state['delivered'], omitted)
        if requested not in outstanding:
            outstanding.append(requested)  # Re-delivery spends context again.
        request = frozen['request']
        context = _preflight_context(frozen)
        budget = assess_budget(_delivered_costs(frozen, state) + [c for part in outstanding for c in part['costs']],
                               context, request['reserve_tokens'])
        if budget['status'] != 'fit':
            notice = dict(schema_version='directory-preflight-1', status='needs_decision',
                          reason='directory_budget', preflight_hash=checksum, budget=budget)
            return _report(root, frozen, state, notice, 'directory', context=context)
        row = next(row for row in frozen['directories'] if requested in row['parts'])
        data = _directory_bytes(row['path'])
        if digest(data) != row['sha256']:
            raise Conflict('Directory bytes changed: ' + row['path'])
        _fresh(frozen, state)
        if part_id not in state['delivered']:
            state['delivered'].append(part_id)
        state['deliveries'].append(dict(part_id=part_id, costs=requested['costs'], partial=partial))
        _write(root / 'progress.json', state)
        return data[requested['start_byte']:requested['end_byte']]


def _load(root):
    value = _json(Path(root) / 'preflight.json')
    frozen = value['frozen']
    if value['preflight_hash'] != digest(encode(frozen)):
        raise Conflict('Frozen metadata hash changed')
    return frozen, value['preflight_hash']


def _fresh(frozen, progress=None):
    if any('cost_estimates' in material or any('cost_estimates' in row for row in material['registrations'])
           for material in frozen['discovery']['materials']):
        raise Conflict('Frozen candidates include registered costs; create a new preflight')
    current_versions = {}
    try:
        for version in frozen['discovery']['source_versions']:
            _, current = catalog_snapshot(version['root'])
            current_versions[version['project_id']] = current
            registered = (progress or {}).get('receiver_version')
            if current != version and not (current == registered and
                    Path(version['root']).resolve() == Path(frozen['request']['host_project']).resolve()):
                raise Conflict('Source catalog version changed: ' + version['root'])
    except (OSError, ValueError, StoreError, KeyError, TypeError) as exc:
        raise Conflict('Preflight source unavailable or stale: ' + str(exc)) from exc
    for row in frozen.get('directories', []):
        current = current_versions[row['project_id']]
        try:
            actual = digest(_directory_bytes(row['path'], current))
            # A verified receiver baseline can advance when we append our own event.
            changed_by_registration = (current == (progress or {}).get('receiver_version')
                                       and current['revision'] != row['revision'])
            unchanged = actual == row['sha256'] or changed_by_registration
        except (ValueError, OSError) as exc:
            raise Conflict('Directory unavailable: ' + row['path']) from exc
        if not unchanged:
            raise Conflict('Directory bytes changed: ' + row['path'])
    for gap in _unavailable_sources(frozen['discovery']):
        if gap['kind'] == 'unresolved_project':
            continue
        if gap['kind'] == 'unavailable_directory':
            try:
                _directory_bytes(gap['path'], current_versions[gap['project_id']])
            except (ValueError, OSError):
                continue
            raise Conflict('Previously unavailable directory changed; create a new preflight')
        try:
            catalog_snapshot(gap['root'])
        except (OSError, ValueError, StoreError, KeyError, TypeError) as exc:
            if bool(gap.get('transaction_blocked')) == isinstance(exc, CatalogTransactionUnavailable):
                continue
        raise Conflict('Previously unscanned source changed; create a new preflight: ' + gap['root'])


def _progress(root, checksum):
    path = Path(root) / 'progress.json'
    state = (_json(path) if path.exists() else
             dict(preflight_hash=checksum, delivered=[], deliveries=[], report_costs=[], acknowledgements={}))
    if state.get('preflight_hash') != checksum:
        raise Conflict('Progress belongs to another preflight')
    return state


def preflight_status(preflight_dir):
    root = Path(preflight_dir)
    with lock_file(root / '.lock'):
        frozen, checksum = _load(root)
        state = _progress(root, checksum)
        context = _preflight_context(frozen)
        budget = assess_budget(_delivered_costs(frozen, state), context, frozen['request']['reserve_tokens'])
        result = _status(frozen, checksum, state, budget)
        return _report(root, frozen, state, result, 'status', context=context)


def _report(root, frozen, state, result, kind, *, context=None):
    request = frozen['request']
    if context is None:
        context = _preflight_context(frozen)
    label = 'selection_response' if kind == 'select' else kind + ':response'
    prior = assess_budget(_delivered_costs(frozen, state), context, request['reserve_tokens'])
    room = prior['remaining_after_read']
    if room is not None:
        upper, _ = _delivery_costs(result, request, label)
        if upper is not None and upper > room and result['status'] not in ('needs_decision', 'stale'):
            result = dict(result, status='needs_decision', reason='response_budget')
    result, costs = _bounded_notice(result, request, label, room)
    state['report_costs'].extend(costs)
    _write(root / 'progress.json', state)
    return result


def _status(frozen, checksum, state, budget):
    ids = [p['page_id'] for p in frozen['pages']]
    result = dict(frozen['overview'], preflight_hash=checksum, delivered_pages=state['delivered'],
                  processed_pages=[p for p, r in state['acknowledgements'].items() if r['processed']],
                  unreturned_pages=[i for i in ids if i not in state['delivered']], body_reads=0, budget=budget)
    if 'directories' in frozen:
        pending = [part['part_id'] for part in _directory_parts_for(frozen, state['delivered'])]
        for key in ('delivered_pages', 'processed_pages', 'unreturned_pages'):
            del result[key]
        result.update(delivered_parts=state['delivered'], undelivered_parts=pending,
                      status='complete' if not pending else 'scanned')
    reads = state.get('reads', {})
    if reads:
        result['read_progress'] = [dict(receipt_id=key, **row) for key, row in reads.items()]
        result['content_reads'] = sum(row['status'] in ('confirmed', 'recorded') for row in reads.values())
        result['events_recorded'] = sum(row['status'] == 'recorded' for row in reads.values())
        result['body_reads'] = result['content_reads']
        result['current_visibility'] = 'unknown'
        result['pending_receipts'] = [key for key, row in reads.items()
                                      if row['status'] not in ('recorded', 'superseded')]
    try:
        _fresh(frozen, state)
    except Conflict as exc:
        return dict(result, status='stale', reason=str(exc))
    gaps = _unavailable_sources(frozen['discovery'])
    if gaps:
        return dict(result, status='needs_decision', reason='pending_source_transaction' if
                    any(gap.get('transaction_blocked') for gap in gaps) else 'unscanned_sources',
                    unavailable_sources=gaps)
    if budget['status'] != 'fit':
        return dict(result, status='needs_decision', reason='cumulative_metadata_budget')
    if 'directories' not in frozen and len(result['processed_pages']) == len(ids) and frozen['overview']['budget']['status'] == 'fit':
        result['status'] = 'complete'
    return result


def read_metadata_page(preflight_dir, cursor, *, approval=None):
    root = Path(preflight_dir)
    with lock_file(root / '.lock'):
        frozen, checksum = _load(root)
        _fresh(frozen)
        pages, request = frozen['pages'], frozen['request']
        cursor = cursor if cursor is not None else frozen['overview']['first_cursor']
        page = next((p for p in pages if p['cursor'] == cursor), None)
        check(page is not None, 'Cursor belongs to no frozen page')
        state = _progress(root, checksum)
        delivered = state['delivered']
        ids = [p['page_id'] for p in pages]
        # Record each physical return, including repeat requests for the same frozen cursor.
        next_delivered = list(dict.fromkeys(delivered + [page['page_id']]))
        label = f'{page["page_id"]}:delivery:{len(state["deliveries"]) + 1}'
        partial = frozen['overview']['budget']['status'] != 'fit' or bool(_unavailable_sources(frozen['discovery']))
        response = _page_response(page, checksum, next_delivered, ids, partial)
        context = _preflight_context(frozen)
        response, charge = _account_response(response, _delivered_costs(frozen, state), request, context, label)
        budget = response['budget']
        approved = False
        if approval is not None:
            approval = obj(approval, 'unknown page cost approval')
            string(approval.get('instruction_ref'), 'approval reference')
            string(approval.get('user_text'), 'approval original text')
            check(approval.get('preflight_hash') == checksum and approval.get('page_id') == page['page_id']
                  and approval.get('delivery_label') == label and _same_unknown_items(approval, budget),
                  'Approval must bind this exact page delivery and unknown costs')
            approved = True
        if page['oversize'] or budget['status'] != 'fit' and not (budget['status'] == 'unknown' and approved):
            notice = dict(schema_version='metadata-page-1', status='needs_decision', preflight_id=page['preflight_id'],
                          page_id=page['page_id'], next_cursor=page['next_cursor'], budget=budget,
                          reason='oversize_page' if page['oversize'] else 'cumulative_metadata_budget',
                          preflight_hash=checksum, delivery_label=label,
                          delivered_pages=delivered, unreturned_pages=[key for key in ids if key not in delivered])
            notice_label = 'page_notice'
            prior = assess_budget(_delivered_costs(frozen, state), context, request['reserve_tokens'])
            room = prior['remaining_after_read']
            if budget['status'] == 'unknown':
                # A subsequent approval binds the unknowns after this diagnostic has been delivered.
                _, preview = _delivery_costs(notice, request, notice_label)
                extra = [cost['item_id'] for cost in preview if cost['upper'] is None or cost['lower'] is None]
                notice['budget'] = dict(budget, unknown_items=list(dict.fromkeys(
                    [i for i in budget['unknown_items'] if i != 'context_observation'] + extra
                    + (['context_observation'] if 'context_observation' in budget['unknown_items'] else []))))
            notice, charges = _bounded_notice(notice, request, notice_label, room)
            state['report_costs'].extend(charges)
            _write(root / 'progress.json', state)
            return notice
        state['delivered'] = next_delivered
        state['deliveries'].append(dict(page_id=page['page_id'], costs=charge, approval=approval))
        _write(root / 'progress.json', state)
        return response


def acknowledge_page(preflight_dir, receipt):
    root = Path(preflight_dir)
    with lock_file(root / '.lock'):
        frozen, checksum = _load(root)
        _fresh(frozen)
        receipt = obj(receipt, 'acknowledgement')
        state = _progress(root, checksum)
        page_id = string(receipt.get('page_id'), 'page_id')
        string(receipt.get('instruction_ref'), 'acknowledgement reference')
        check(type(receipt.get('processed')) is bool, 'processed must be boolean')
        check(receipt.get('preflight_hash') == checksum and page_id in state['delivered'],
              'Acknowledgement has no matching delivered page')
        state['acknowledgements'][page_id] = receipt
        response = dict(schema_version='metadata-ack-1', status='acknowledged', preflight_hash=checksum,
                        preflight_id=frozen['overview']['preflight_id'], page_id=page_id,
                        processed=receipt['processed'], body_reads=0)
        return _report(root, frozen, state, response, 'ack')



TIERS = ('conservative', 'recommended', 'sufficient')


def _index(frozen, projects=None):
    discovery = frozen['discovery']
    if projects is None or 'directories' not in frozen:
        return {item['item_id']: item for key in ('unit_entries', 'materials') for item in discovery[key]}
    index = {row['item_id']: row for row in discovery['unit_entries'] if row['project_id'] in projects}
    for row in discovery['materials']:
        registrations = [reg for reg in row['registrations'] if reg['project_id'] in projects]
        if registrations:
            preferred = next((reg for reg in registrations if reg['available']), registrations[0])
            index[row['item_id']] = dict(row, registrations=registrations, source_path=preferred['read_path'],
                                         available=preferred['available'], archive_managed=bool(preferred['saved_path']))
    return index


def _item_id(row, index):
    key = string(row.get('item_id'), 'item_id')
    if key not in index and Path(key).is_absolute():
        canonical = Path(key).resolve()
        matches = [item_id for item_id, item in index.items()
                   if canonical in {Path(item['source_path']).resolve(),
                                    *(Path(r['read_path']).resolve() for r in item.get('registrations', []))}]
        if len(matches) == 1:
            return matches[0]
    return key


def _item_option(row, index):
    row = obj(row, 'read item')
    item_id = _item_id(row, index)
    check(item_id in index, f'Unknown item or version: {item_id}')
    option = obj(row.get('read_option'), 'read_option')
    mode = option.get('mode')
    check(mode in ('text', 'image', 'page_images', 'transcript', 'sampled_frames', 'delegate_summary'),
          'Unknown read mode')
    span = normalize_range(option.get('range'))
    check(span['kind'] in {
        'text': ('full', 'lines', 'pages', 'section'), 'image': ('full',), 'page_images': ('pages',),
        'transcript': ('full',), 'sampled_frames': ('frames',), 'delegate_summary': ('full', 'lines', 'pages', 'section'),
    }[mode], 'Range does not match read mode')
    item = index[item_id]
    if 'unit_id' in item:
        check(mode in ('text', 'delegate_summary') and span['kind'] in ('full', 'lines', 'section'),
              'Formal unit needs a text range')
    else:
        suffix = Path(item['source_path']).suffix.lower()
        media_type = item.get('media_type') or ''
        is_pdf = suffix == '.pdf' and media_type in ('', 'application/pdf')
        is_image = is_supported_image(item['source_path'], media_type)
        is_video = media_type.startswith('video/') or suffix in ('.mp4', '.mkv', '.mov', '.webm', '.avi')
        if mode == 'page_images' or span['kind'] == 'pages':
            check(is_pdf, 'Page coordinates require a registered PDF')
        if mode == 'image':
            check(is_image, 'Image mode requires registered PNG or JPEG')
        if mode in ('transcript', 'sampled_frames'):
            check(is_video, 'Subtitle and sampled-frame modes require a registered video')
        if mode == 'text':
            check(not is_image and not is_video and (not is_pdf or span['kind'] in ('pages', 'full')),
                  'Text read mode does not match material or coordinates')
    resolved = dict(mode=mode, range=span)
    mode_field = {'transcript': 'subtitle_stream', 'sampled_frames': 'sample_step_seconds'}.get(mode)
    if mode_field is not None and mode_field in option:
        resolved[mode_field] = option[mode_field]
    return dict(item_id=item_id, read_option=resolved)


def _option_key(read):
    return read['item_id'], encode({k: v for k, v in read['read_option'].items() if k != 'range'})


def _merged(rows):
    grouped = {}
    for row in rows:
        grouped.setdefault(_option_key(row), []).append(row)
    result = []
    for group in grouped.values():
        full = next((row for row in group if row['read_option']['range']['kind'] == 'full'), None)
        if full:
            result.append(full)
            continue
        coordinates = {}
        for row in group:
            span = row['read_option']['range']
            if span['kind'] == 'section':
                if row not in result:
                    result.append(row)
            else:
                coordinates.setdefault(span['kind'], []).append((span['start'], span['end']))
        for kind, ranges in coordinates.items():
            merged = []
            for first, last in sorted(ranges):
                if merged and first <= merged[-1][1] + 1:
                    merged[-1][1] = max(last, merged[-1][1])
                else:
                    merged.append([first, last])
            for first, last in merged:
                option = dict(group[0]['read_option'], range={'kind': kind, 'start': first, 'end': last})
                result.append(dict(item_id=group[0]['item_id'], read_option=option))
    return result


def _covers(candidate, row):
    if _option_key(candidate) != _option_key(row):
        return False
    outer, inner = (r['read_option']['range'] for r in (candidate, row))
    return (outer['kind'] == 'full' or outer == inner or
            outer['kind'] == inner['kind'] and outer['kind'] in ('lines', 'pages', 'frames') and
            outer['start'] <= inner['start'] <= inner['end'] <= outer['end'])


def _versioned_path(item):
    from store import file_digest
    source = Path(item['source_path'])
    expected = item.get('sha256')
    if not expected or not source.is_file() or item.get('archive_managed') and source.resolve() != source:
        raise Conflict('Source version or local file unavailable: ' + item['item_id'])
    if file_digest(source) != expected:
        raise Conflict('Source bytes changed: ' + item['item_id'])
    return source


def _resolve_section(read, index):
    from readers import extract_text
    option = read['read_option']
    if option['range']['kind'] != 'section':
        return read
    item = index[read['item_id']]
    source = _versioned_path(item)
    result = extract_text(source, dict(option, mode='text'))
    if result['status'] != 'ok' or result['source_sha256'] != item['sha256']:
        raise Conflict('Section scope unresolved: ' + item['item_id'])
    return dict(read, read_option=dict(option, range=result['actual_range']))


def _partial_approval(value, checksum, missing, roots, *, field='unprocessed_pages'):
    if value is None:
        return False
    value = obj(value, 'partial acceptance')
    string(value.get('instruction_ref'), 'partial acceptance reference')
    string(value.get('user_text'), 'partial acceptance original text')
    check(value.get('preflight_hash') == checksum and value.get(field) == missing
          and value.get('unscanned_roots', []) == roots,
          'Partial approval must bind current omissions and preflight hash')
    return True


def _processed(frozen, progress, checksum, partial):
    if 'directories' in frozen:
        delivered = set(progress['delivered'])
        done = {row['project_id'] for row in frozen['directories']
                if all(part['part_id'] in delivered for part in row['parts'])}
        missing = [part['part_id'] for row in frozen['directories'] if row['project_id'] not in done
                   for part in row['parts'] if part['part_id'] not in delivered]
        gaps = _unavailable_sources(frozen['discovery'])
        if any(row.get('transaction_blocked') for row in gaps):
            raise Conflict('Source transaction visibility unresolved; dependent selection is paused')
        if frozen['directories'][0]['project_id'] not in done:
            raise Conflict('Deliver the complete entry project directory before proposing tiers')
        if (missing or gaps) and not _partial_approval(partial, checksum, missing, _gap_refs(gaps),
                                                       field='undelivered_parts'):
            raise Conflict('Explicit partial scope required for omitted directories or source gaps')
        return done, missing, bool(missing or gaps)
    done = {page for page, receipt in progress['acknowledgements'].items() if receipt['processed']}
    missing = [p['page_id'] for p in frozen['pages'] if p['page_id'] not in done]
    gaps = _unavailable_sources(frozen['discovery'])
    if any(gap.get('transaction_blocked') for gap in gaps):
        raise Conflict('Source transaction visibility unresolved; dependent selection is paused')
    budget_unresolved = frozen['overview']['budget']['status'] != 'fit'
    incomplete = bool(missing or gaps or budget_unresolved)
    if incomplete and not _partial_approval(partial, checksum, missing, [gap['root'] for gap in gaps]):
        raise Conflict('Candidate processing is incomplete or exceeds the budget; explicit partial scope required')
    return done, missing, incomplete


def _visible(frozen, done):
    if 'directories' in frozen:
        discovery = frozen['discovery']
        return ({row['item_id'] for row in discovery['unit_entries'] if row['project_id'] in done}
                | {row['item_id'] for row in discovery['materials']
                   if any(r['project_id'] in done for r in row['registrations'])})
    return {item['item_id'] for page in frozen['pages'] if page['page_id'] in done
            for field in ('unit_entries', 'materials') for item in page[field]}


def save_tiers(preflight_dir, tiers):
    root = Path(preflight_dir)
    with lock_file(root / '.lock'):
        return _save_tiers(root, obj(tiers, 'tier proposal'))


def _save_tiers(root, proposal):
    frozen, checksum = _load(root)
    _fresh(frozen)
    check(proposal.get('preflight_hash') == checksum, 'Tier proposal belongs to another preflight')
    done, omitted, partial = _processed(frozen, _progress(root, checksum), checksum, proposal.get('partial_acceptance'))
    visible = _visible(frozen, done)
    index = _index(frozen, done)
    entries = set(frozen['discovery']['entry_ids'])
    check(entries, 'A versioned entry unit is required')
    tiers = obj(proposal.get('tiers'), 'tiers')
    check(set(tiers) == set(TIERS), 'Exactly three named tiers are required')
    normalized, previous = {}, []
    request = frozen['request']
    metadata_costs = _delivered_costs(frozen, _progress(root, checksum))
    observation = _preflight_context(frozen)
    for name in TIERS:
        tier = obj(tiers[name], 'tier')
        units = [_item_option(row, index) for row in array(tier.get('unit_reads'), 'unit_reads')]
        unit_ids = {row['item_id'] for row in units}
        check(entries <= unit_ids and all('unit_id' in index[item] for item in unit_ids),
              'Each tier must include the registered entry unit and unit reads')
        attached = {(index[key]['project_id'], mid) for key in unit_ids for mid in index[key]['material_ids']}
        selected_units = {(index[key]['project_id'], index[key]['unit_id']) for key in unit_ids}
        required = {key for key, item in index.items() if 'registrations' in item and
                    any((r['project_id'], r['material_id']) in attached or
                        any((r['project_id'], unit) in selected_units for unit in r['unit_ids'])
                        for r in item['registrations'])}
        cards, reads, skipped, material_entries = set(), list(units), set(), []
        for row in array(tier.get('material_entries'), 'material_entries'):
            row = obj(row, 'material entry')
            item_id = _item_id(row, index)
            check(item_id in index and 'registrations' in index[item_id], 'Unknown material version')
            reason = string(row.get('reason'), 'material read or skip reason')
            cards.add(item_id)
            choice = row.get('decision')
            if choice == 'skip':
                check(item_id not in skipped and row.get('read_option') is None, 'Invalid skipped material')
                skipped.add(item_id)
                entry = dict(item_id=item_id)
            else:
                check(choice == 'read', 'Material decision must be read or skip')
                entry = _item_option(row, index)
                reads.append(entry)
            material_entries.append(dict(entry, decision=choice, reason=reason))
        check((unit_ids | cards) <= visible, 'Tier uses unseen metadata')
        if 'directories' not in frozen:
            check(required <= cards, 'Tier omits attached materials')
        check(not skipped.intersection(row['item_id'] for row in reads), 'Material cannot be both read and skipped')
        explicit = [_resolve_section(row, index) for row in reads]
        reads = _merged(explicit)
        check(all(any(_covers(current, old) for current in reads) for old in previous), 'Tier ranges are not nested')
        previous = reads
        for row in explicit:
            if row not in reads:
                _reading_estimate(row, index[row['item_id']], request)
        costs = _selection_costs(reads, index, request)
        report = assess_budget(metadata_costs + costs, observation, request['reserve_tokens'])
        normalized[name] = dict(unit_reads=units, material_entries=material_entries,
                                resolved_items=reads, costs=costs, budget=report)
        if 'directories' in frozen:
            normalized[name]['unlisted_material_policy'] = 'skip'
            normalized[name]['unlisted_attached_material_count'] = len(required - cards)
            normalized[name]['read_labels'] = {row['item_id']: Path(index[row['item_id']]['source_path']).name
                                               for row in reads}
        if (support := tier.get('support')) is not None:
            normalized[name]['support'] = (strings(support, 'tier support') if isinstance(support, list)
                                           else string(support, 'tier support'))
    result = dict(schema_version='tiers-2', status='ready', preflight_hash=checksum, tiers=normalized,
                  host_thread=frozen['request']['host_thread'], partial=partial, unprocessed_pages=omitted,
                  partial_acceptance=proposal.get('partial_acceptance'))
    if 'directories' in frozen:
        result['undelivered_parts'] = omitted
    if gaps := _unavailable_sources(frozen['discovery']):
        result['unavailable_sources'] = gaps
    result['tiers_hash'] = digest(encode(result))
    _write(root / 'tiers.json', result)
    return _report(root, frozen, _progress(root, checksum), result, 'tiers')


def _subtract(read, remove, index):
    if _option_key(read) != _option_key(remove):
        return [read]
    left, right = (row['read_option']['range'] for row in (read, remove))
    if right['kind'] == 'full':
        return []
    if left['kind'] == 'full':
        from readers import extract_text
        if right['kind'] not in ('lines', 'pages') or read['read_option']['mode'] != 'text':
            raise Conflict('Partial removal needs a bounded readable source range')
        item = index[read['item_id']]
        found = extract_text(_versioned_path(item), read['read_option'])
        if found['status'] != 'ok' or found['source_sha256'] != item['sha256']:
            raise Conflict('Cannot resolve extent for partial removal')
        length = found.get('page_count') if right['kind'] == 'pages' else len(found['text'].splitlines())
        if not length or right['end'] > length or ('page_count' in found) != (right['kind'] == 'pages'):
            raise Conflict('Removal coordinates do not match the full read extent')
        left = {'kind': right['kind'], 'start': 1, 'end': length}
    if left['kind'] != right['kind']:
        raise Conflict('Removal uses incompatible range coordinates')
    if left['end'] < right['start'] or right['end'] < left['start']:
        return [read]
    remaining = [(left['start'], min(left['end'], right['start'] - 1)),
                 (max(left['start'], right['end'] + 1), left['end'])]
    return [dict(read, read_option=dict(read['read_option'], range={'kind': left['kind'], 'start': a, 'end': b}))
            for a, b in remaining if a <= b]


def _reading_estimate(read, item, request):
    from readers import extract_text, inspect_media, inspect_pdf, inspect_subtitle
    from budget import estimate_media, estimate_text
    option, profile, mode = read['read_option'], request['profile'], read['read_option']['mode']
    source = _versioned_path(item)
    sha = item['sha256']
    if mode == 'text':
        found = extract_text(source, option)
        if found['status'] != 'ok' or found['source_sha256'] != sha:
            raise Conflict('Cannot locate exact reading scope: ' + item['item_id'] + ': ' + found.get('reason', 'source changed'))
        # A caller may supply a verified offline counter through budget.estimate_text.
        # The JSON workflow never fetches tokenizer data.
        result = estimate_text(found['text'], None, dict(profile, read_option=option, source_sha256=sha))
        if result['kind'] == 'unknown' and profile.get('text_byte_bound_basis'):
            result = estimate(profile, option, sha, (0, len(found['text'].encode('utf-8'))), 'UTF-8 byte upper bound')
            result['assumptions'] = [profile['text_byte_bound_basis']]
        return result
    if mode == 'page_images':
        pdf = inspect_pdf(source)
        if pdf.get('status') != 'ok' or pdf['source_sha256'] != sha or option['range']['end'] > pdf['page_count']:
            raise Conflict('PDF page image range unavailable: ' + item['item_id'])
        return estimate(profile, option, sha, reason='Page image context cost adapter is unavailable')
    if mode in ('image', 'sampled_frames', 'transcript'):
        media = inspect_media(source)
        if media.get('source_sha256') != sha:
            raise Conflict('Media unavailable or changed: ' + item['item_id'])
        if mode == 'transcript':
            stream = option.get('subtitle_stream')
            if type(stream) is not int or stream not in media.get('subtitle_streams', []):
                raise Conflict('Choose an available subtitle track: ' + item['item_id'])
            subtitle = inspect_subtitle(source, stream)
            if subtitle.get('source_sha256') != sha:
                raise Conflict('Specified subtitle track cannot be read: ' + item['item_id'])
            media.update(subtitle)
        elif mode == 'sampled_frames':
            step = option.get('sample_step_seconds')
            if type(step) not in (int, float) or not 0 < step <= media['duration_seconds'] or (
                    option['range']['end'] - 1) * step >= media['duration_seconds']:
                raise Conflict('Sampled frame coordinates exceed video extent: ' + item['item_id'])
        return estimate_media(media, option, profile)
    if mode == 'delegate_summary' and option['range']['kind'] in ('lines', 'pages'):
        scope = extract_text(source, dict(option, mode='text'))
        if scope.get('status') != 'ok' or scope.get('source_sha256') != sha:
            raise Conflict('Cannot locate exact delegated reading scope: ' + item['item_id'])
    return estimate(profile, option, sha, reason='This read mode needs a separately verified cost adapter')


def _selection_costs(rows, index, request):
    costs = []
    for n, row in enumerate(rows):
        item = index[row['item_id']]
        cost = _reading_estimate(row, item, request)
        read_id = row['item_id']
        version = {'version_id': item['version_id']} if 'version_id' in item else {}
        costs += [dict(cost, item_id=f'{read_id}:{n}', read_item_id=read_id, **version),
                  dict(_wrapper(request, f'wrapper:{n}'), read_item_id=read_id)]
    return costs


def _delivered_costs(frozen, progress):
    return (frozen['overview_cost'] + [cost for entry in progress['deliveries'] for cost in entry['costs']]
            + progress['report_costs'])


def select_scope(preflight_dir, selection, context):
    root = Path(preflight_dir)
    with lock_file(root / '.lock'):
        return _select_scope(root, obj(selection, 'selection'), obj(context, 'context'))


def _select_scope(root, selection, context):
    frozen, checksum = _load(root)
    _fresh(frozen)
    tiers = _json(root / 'tiers.json')
    if tiers.get('schema_version') != 'tiers-2':
        raise Conflict('Stored tiers lack program cost evidence; rebuild tier proposal')
    binding = {k: v for k, v in tiers.items() if k != 'tiers_hash'}
    if (tiers['tiers_hash'] != digest(encode(binding)) or selection.get('preflight_hash') != checksum or
            tiers.get('preflight_hash') != checksum or selection.get('tiers_hash') != tiers['tiers_hash']):
        raise Conflict('Selection or proposal version changed')
    request = frozen['request']
    instruction = string(selection.get('instruction_ref'), 'user selection reference')
    user_text = string(selection.get('user_text'), 'user selection original text')
    if selection.get('intent', request['intent']) != request['intent']:
        raise Conflict('Intent changed; create a new preflight')
    tier = selection.get('tier')
    check(tier in TIERS, 'Select a known tier')
    done, omitted, partial = _processed(frozen, _progress(root, checksum), checksum,
                                         tiers.get('partial_acceptance'))
    if omitted != tiers['unprocessed_pages'] or partial != tiers['partial']:
        raise Conflict('Candidate scope changed; rebuild tier proposal')
    rows = tiers['tiers'][tier]['resolved_items']
    gaps = _unavailable_sources(frozen['discovery'])
    index = _index(frozen, done)
    add = array(selection.get('add', []), 'add')
    remove = array(selection.get('remove', []), 'remove')
    normalized_add = [_resolve_section(_item_option(row, index), index) for row in add]
    check(all(row['item_id'] in _visible(frozen, done) for row in normalized_add), 'Explicit addition needs exposed metadata')
    for cut in remove:
        cut = obj(cut, 'remove item')
        cut = dict(cut, item_id=_item_id(cut, index))
        if cut.get('item_id') not in {row['item_id'] for row in rows}:
            raise Conflict('Removal does not identify a current selection')
        if cut.get('item_id') in frozen['discovery']['entry_ids']:
            raise Conflict('Entry change requires a new preflight with the new entry')
        if cut.get('read_option') is None:
            rows = [row for row in rows if row['item_id'] != cut['item_id']]
        else:
            target = _resolve_section(_item_option(cut, index), index)
            if target['read_option']['range']['kind'] != 'full':
                _reading_estimate(target, index[target['item_id']], request)
            updated = [part for row in rows for part in _subtract(row, target, index)]
            if updated == rows:
                raise Conflict('Removal coordinates do not intersect a selected range')
            rows = updated
    try:
        for read in rows + normalized_add:
            if read['read_option']['range']['kind'] != 'full':
                _reading_estimate(read, index[read['item_id']], request)
        rows = _merged(rows + normalized_add)
        costs = _selection_costs(rows, index, request)
    except Conflict as exc:
        result = dict(schema_version='selection-1', status='needs_decision', reason=str(exc), preflight_hash=checksum,
                      host_thread=request['host_thread'], resolved_items=rows, partial=partial,
                      unprocessed_pages=omitted, content_reads=0)
        if gaps:
            result['unavailable_sources'] = gaps
        return _report(root, frozen, _progress(root, checksum), result, 'select',
                       context=_same_context(context, request))
    _fresh(frozen)
    progress = _progress(root, checksum)
    observation = _same_context(context, request)
    # A fresh observation can already include model processing. Charge every delivered page
    # as a conservative upper bound when overlap with measured use is unknown.
    total_costs = costs + _delivered_costs(frozen, progress)
    result = dict(schema_version='selection-1', status='planned_with_unknown_risk',
                  selection_id=uuid4().hex, preflight_hash=checksum, tiers_hash=tiers['tiers_hash'],
                  host_thread=request['host_thread'], host_project=request['host_project'], intent=request['intent'],
                  tier=tier, add=add, remove=remove, instruction_ref=instruction, user_text=user_text,
                  resolved_items=rows, selected_ids=sorted({row['item_id'] for row in rows}),
                  versions={row['item_id']: index[row['item_id']].get('sha256') for row in rows},
                  costs=costs, partial=partial, unprocessed_pages=omitted, content_reads=0)
    if 'directories' in frozen:
        result['directory_projects'] = sorted(done)
        result['undelivered_parts'] = omitted
    if gaps:
        result['unavailable_sources'] = gaps
    scope = {key: result[key] for key in ('preflight_hash', 'tiers_hash', 'intent', 'versions',
                                        'resolved_items', 'instruction_ref', 'user_text')}
    result['scope_hash'] = digest(encode(scope))
    acceptance = selection.get('risk_acceptance')
    if acceptance is not None:
        result['risk_acceptance'] = obj(acceptance, 'risk acceptance')
    result, _ = _account_response(dict(result, selection_hash='0' * 64), total_costs, request,
                                  observation, 'selection_response')
    budget = result['budget']
    result['status'] = 'planned' if budget['status'] == 'fit' else 'needs_decision'
    if acceptance is not None:
        string(acceptance.get('instruction_ref'), 'risk source')
        string(acceptance.get('user_text'), 'risk original text')
        check(budget['status'] == 'unknown' and _same_unknown_items(acceptance, budget)
              and acceptance.get('preflight_hash') == checksum and acceptance.get('scope_hash') == result['scope_hash'],
              'Risk acceptance must bind the selected scope and actual unknown items')
        result['status'] = 'planned_with_unknown_risk'
    del result['selection_hash']
    result['selection_hash'] = digest(encode(result))
    response = _report(root, frozen, progress, result, 'select', context=observation)
    if response == result:
        _write(root / f'{result["selection_id"]}.selection.json', result)
        progress['active_selection'] = result['selection_hash']
        _write(root / 'progress.json', progress)
    return response


def _selected(root, frozen, checksum, selection_id):
    match(selection_id, r'[0-9a-f]{32}', 'selection id')
    plan = _json(root / f'{selection_id}.selection.json')
    request = frozen['request']
    binding = {k: v for k, v in plan.items() if k != 'selection_hash'}
    if (plan.get('selection_hash') != digest(encode(binding)) or plan.get('selection_id') != selection_id
            or plan.get('preflight_hash') != checksum or plan.get('host_thread') != request['host_thread']
            or plan.get('host_project') != request['host_project'] or plan.get('intent') != request['intent']
            or plan.get('status') not in ('planned', 'planned_with_unknown_risk')):
        raise Conflict('Unapproved or changed selection')
    return plan


def _read_source(frozen, item, context):
    discovery = frozen['discovery']
    if 'chat_key' in item:
        key = item['chat_key']
        identity = dict(source_unit_id=item['unit_id'])
    else:
        owners = set()
        for reg in item['registrations']:
            if reg['read_path'] != item['source_path']:
                continue
            for chat in discovery['chats']:
                units = chat['distill_units'] + ([chat['handover']] if chat['handover'] else [])
                if (chat['chat_key'].partition(':')[0] == reg['project_id'] and
                        (reg['material_id'] in chat['material_ids'] or
                         any(unit['unit_id'] in reg['unit_ids'] for unit in units))):
                    owners.add(chat['chat_key'])
        key = context.get('source_chat_key')
        if key is None and len(owners) == 1:
            key = next(iter(owners))
        if key not in owners:
            raise Conflict('Choose an unambiguous registered material source chat')
        identity = dict(material_version=dict(material_id=item['material_id'], version_id=item['version_id']))
    project = next(v['root'] for v in discovery['source_versions'] if v['project_id'] == key.partition(':')[0])
    return dict(identity, source_chat_key=key, source_project_root=project,
                source_path=item['source_path'], source_sha256=item['sha256'])


def read_selected(preflight_dir, selection_id, item_id, context):
    from readers import extract_text, inspect_subtitle
    root = Path(preflight_dir).resolve()
    context = obj(context, 'read context')
    with lock_file(root / '.lock'):
        frozen, checksum = _load(root)
        state = _progress(root, checksum)
        request = frozen['request']
        plan = _selected(root, frozen, checksum, selection_id)
        if (state.get('active_selection') != plan['selection_hash']
                or context.get('selection_hash', plan['selection_hash']) != plan['selection_hash']
                or context.get('thread_id') != request['host_thread']
                or context.get('model') != request['profile']['target_model']):
            raise Conflict('Selection replaced or current thread/model changed')
        _fresh(frozen, state)
        tiers = _json(root / 'tiers.json')
        if digest(encode({k: v for k, v in tiers.items() if k != 'tiers_hash'})) != plan['tiers_hash']:
            raise Conflict('Tier proposal changed')
        done, omitted, partial = _processed(frozen, state, checksum, tiers.get('partial_acceptance'))
        if (omitted != plan['unprocessed_pages'] or partial != plan['partial']
                or item_id not in _visible(frozen, done) or context.get('intent', plan['intent']) != plan['intent']):
            raise Conflict('Task or candidate scope changed')
        candidates = [r for r in plan['resolved_items'] if r['item_id'] == item_id]
        if 'read_option' in context:
            candidates = [r for r in candidates if r['read_option'] == context['read_option']]
        if len(candidates) != 1:
            raise Conflict('Select one approved item and exact read option')
        row = candidates[0]
        option = row['read_option']
        item = _index(frozen, plan.get('directory_projects'))[item_id]
        if plan['versions'][item_id] != item['sha256']:
            raise Conflict('Selected source version changed')
        host = Store(request['host_project'], request['host_thread'])
        host.require_inheritance_unpaused()
        observation = _same_context(context, request)
        if context.get('compacted') or observation.get('freshness') != 'fresh':
            raise Conflict('Current observation required; reassess after compaction')
        original_id = digest(encode([plan['selection_hash'], row]))
        reads = state.setdefault('reads', {})
        latest = state.setdefault('latest_read', {})
        rid = latest.get(original_id, original_id)
        previous_id = rid
        if rid in reads and not context.get('retry_ref'):
            return _report(root, frozen, state, dict(schema_version='read-1', status=reads[rid]['status'],
                           receipt_file=str(root / (rid + '.receipt.json')), receipt_id=rid,
                           current_visibility='unknown'), 'read', context=observation)
        if rid in reads:
            if reads[rid]['status'] in ('confirmed', 'recorded'):
                raise Conflict('Already confirmed; retry registration or make a new selection')
            rid = digest(encode([original_id, string(context['retry_ref'], 'retry instruction')]))
            if rid in reads:
                raise Conflict('Retry already issued')
        source = _read_source(frozen, item, context)
        cost = _reading_estimate(row, item, request)
        selected_cost = next(c for c in plan['costs'] if c['item_id'] == f"{item_id}:{plan['resolved_items'].index(row)}")
        if (cost['upper'] is None and (selected_cost['upper'] is not None or
                plan['status'] != 'planned_with_unknown_risk')):
            raise Conflict('Read cost changed to unknown; rebuild plan')
        mode = option['mode']
        direct = mode in ('text', 'transcript')
        token = uuid4().hex
        path = root / (rid + '.receipt.json')
        ticket = dict(source, schema_version='read-ticket-1', receipt_id=rid, selection_id=selection_id,
                      selection_hash=plan['selection_hash'], preflight_id=frozen['overview']['preflight_id'],
                      read_option=option, item_id=item_id, end_token=token, issued_at=now())
        response = dict(schema_version='read-1', receipt_file=str(path), receipt_id=rid, item_id=item_id,
                        selection_hash=plan['selection_hash'], read_option=option, z_end_token=token)
        if direct:
            result = (extract_text(item['source_path'], option) if mode == 'text' else
                      inspect_subtitle(item['source_path'], option['subtitle_stream'], include_text=True))
            if (result.get('status') != 'ok' or result['source_sha256'] != item['sha256']
                    or result['actual_range'] != option['range']):
                raise Conflict('Cannot verify actual delivery range and version')
            ticket['delivered_hash'] = digest(result['text'].encode())
            response.update(status='awaiting_confirmation', text=result['text'], delivered_hash=ticket['delivered_hash'])
        else:
            response.update(status='tool_required', source=source, cost=cost)
        _fresh(frozen, state)
        prior = _delivered_costs(frozen, state)
        if not direct:
            prior = prior + [cost, _wrapper(request, rid + ':tool')]
        response, charges = _account_response(response, prior, request, observation, 'read:' + rid)
        budget = response['budget']
        accepted = plan.get('risk_acceptance')
        if budget['status'] != 'fit' and not (budget['status'] == 'unknown' and accepted
                and 'context_observation' not in budget['unknown_items']
                and all(c['upper'] is not None for c in charges)
                and all(c['upper'] is not None for c in _delivered_costs(frozen, state))
                and sum(c['upper'] for c in prior + charges if c['upper'] is not None)
                    <= budget['available_after_reserve']):
            return _report(root, frozen, state, dict(schema_version='read-1', status='needs_decision',
                           reason='read_budget', budget=budget), 'read', context=observation)
        if not direct:
            charges.extend(prior[-2:])
        if previous_id != rid:
            reads[previous_id]['status'] = 'superseded'
        latest[original_id] = rid
        _write(path, ticket)
        reads[rid] = dict(status=response['status'], ticket_hash=digest(encode(ticket)), item_id=item_id,
                          selection_id=selection_id, read_option=option)
        state['report_costs'].extend(charges)
        _write(root / 'progress.json', state)
        return response


def record_read(store, receipt_file, event_id, instruction):
    """Confirm a complete tool return before the existing five-target transaction."""
    path = Path(receipt_file).resolve()
    root = path.parent
    with lock_file(root / '.lock'):
        frozen, checksum = _load(root)
        request = frozen['request']
        if (Path(request['host_project']).resolve() != store.project or request['host_thread'] != store.thread):
            raise Conflict('Wrong receipt host')
        state = _progress(root, checksum)
        ticket = _json(path)
        rid = ticket['receipt_id']
        row = state.get('reads', {}).get(rid)
        if not row or row['ticket_hash'] != digest(encode(ticket)) or path.name != rid + '.receipt.json':
            raise Conflict('Unknown or modified read ticket')
        if row['status'] == 'superseded':
            raise Conflict('An explicit retry superseded this incomplete delivery')
        plan = _selected(root, frozen, checksum, ticket['selection_id'])
        original = dict(message_ref=plan['instruction_ref'], user_text=plan['user_text'])
        if (ticket['selection_hash'] != plan['selection_hash'] or
                any(instruction.get(k) != v for k, v in original.items()) or
                instruction.get('complete') is not True or instruction.get('end_token') != ticket['end_token']):
            raise Conflict('Incomplete tool output or wrong authorization')
        string(instruction.get('tool_ref'), 'actual tool result reference')
        string(instruction.get('origin_agent'), 'origin agent')
        match(event_id, r'[A-Za-z0-9_-]{1,80}', 'event id')
        delivery_ref = root / (rid + '.delivery.json')
        if 'event_id' in row:
            if row['event_id'] != event_id or row['confirmation_hash'] != digest(encode(instruction)):
                raise Conflict('Receipt already bound to another event or confirmation')
            delivery = _json(delivery_ref)
            if digest(encode(delivery)) != row['delivery_hash']:
                raise Conflict('Confirmed delivery changed')
        else:
            option = ticket['read_option']
            mode = option['mode']
            receipt = {k: v for k, v in ticket.items() if k not in ('schema_version','issued_at','end_token')}
            receipt.update(actual_range=option['range'], delivered_at=now(), origin_agent=instruction['origin_agent'],
                           confirmed_complete=True, tool_ref=instruction['tool_ref'])
            delivery = dict(schema_version='delivery-1', receiver_project=str(store.project),
                            receiver_thread=store.thread, instruction_ref=plan['instruction_ref'],
                            approved_range=option['range'], receipt=receipt)
            if mode in ('text', 'transcript'):
                if instruction.get('delivered_hash') != ticket['delivered_hash']:
                    raise Conflict('Incomplete or mismatched text hash')
                receipt['read_mode'] = 'direct_text'
            else:
                payload = Path(string(instruction.get('payload_path'), 'tool payload'))
                if not payload.is_absolute() or not payload.is_file():
                    raise Conflict('Missing actual tool payload')
                if instruction.get('actual_range') != option['range'] or instruction.get('delivered_hash') != file_digest(payload):
                    raise Conflict('Actual tool range or payload mismatch')
                receipt['read_mode'] = 'direct_image' if mode == 'image' else mode
                receipt['delivered_hash'] = instruction['delivered_hash']
                delivery['payload_path'] = str(payload)
                if mode == 'delegate_summary':
                    agent = string(instruction.get('delegate_id'), 'actual delegate')
                    check(agent != instruction['origin_agent'], 'Separate delegate required')
                    receipt['delegation'] = dict(agent_id=agent, source_range=option['range'], summary_path=str(payload),
                                                 limitations=string(instruction.get('limitations'), 'summary limitations'))
            _write(delivery_ref, delivery)
            row.update(event_id=event_id, status='confirmed', delivery_hash=digest(encode(delivery)),
                       confirmation_hash=digest(encode(instruction)))
            _write(root / 'progress.json', state)
        result = store.commit_inheritance(dict(delivery['receipt'], delivery_ref=str(delivery_ref)), event_id, original)
        row['status'] = 'recorded'
        version = next((v for v in frozen['discovery']['source_versions']
                        if Path(v['root']).resolve() == store.project), None)
        if version:
            _, current = catalog_snapshot(store.project)
            previous = state.get('receiver_version', version)
            if current['revision'] == previous['revision'] + 1 and current['project_id'] == previous['project_id']:
                state['receiver_version'] = current
        notice = dict(schema_version='record-read-1', status='recorded', event_id=event_id,
                      receipt_id=rid, already_recorded=result.get('already_recorded', False))
        return _report(root, frozen, state, notice, 'record-read')


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


_CLI_ERRORS = (Conflict, StoreError, OSError, ValueError, TypeError, KeyError, UnicodeError)


def _record_cli_error(root, expected_hash, action, response):
    with lock_file(root / '.lock'):
        frozen, checksum = _load(root)
        if checksum != expected_hash:
            raise Conflict('Preflight changed while recording the error response')
        state = _progress(root, checksum)
        request = frozen['request']
        context = _same_context(request['context'], request)
        prior = assess_budget(_delivered_costs(frozen, state), context, request['reserve_tokens'])
        room = prior['remaining_after_read']
        label = f'cli:{action}:error:{len(state["report_costs"]) // 2 + 1}'
        upper, costs = _delivery_costs(response, request, label)
        if room is not None and upper is not None and upper > room:
            response = dict(response, error='Diagnostic exceeds remaining budget')
            _, costs = _delivery_costs(response, request, label)
        state['report_costs'].extend(costs)
        _write(root / 'progress.json', state)
        return response


def main(argv=None):
    bound_preflight = None
    try:
        parser = Parser()
        parser.add_argument('--project', required=True)
        parser.add_argument('--thread', required=True)
        sub = parser.add_subparsers(dest='action', required=True, parser_class=Parser)
        for action in ('discover', 'discover-directory'):
            discover = sub.add_parser(action)
            discover.add_argument('--request-file', required=True)
            discover.add_argument('--output', required=True)
        record = sub.add_parser('record-read')
        record.add_argument('--receipt-file', required=True)
        record.add_argument('--event-id', required=True)
        record.add_argument('--instruction-file', required=True)
        recover = sub.add_parser('recover-read')
        recover.add_argument('--transaction', required=True)
        recover.add_argument('--mode', required=True, choices=['complete', 'rollback'])
        for action, args in (
            ('page', ('cursor',)), ('ack-page', ('receipt-file',)), ('status', ()),
            ('directory', ('part',)),
            ('tiers', ('tiers-file',)), ('select', ('selection-file', 'context-file')),
            ('read', ('selection', 'item', 'context-file')),
        ):
            command = sub.add_parser(action)
            command.add_argument('--preflight', required=True)
            for key in args:
                command.add_argument('--' + key, required=key != 'cursor')
            if action == 'page':
                command.add_argument('--approval-file')
            if action == 'directory':
                command.add_argument('--partial-file')
        args = parser.parse_args(argv)
        store = Store(args.project, args.thread)
        if args.action == 'recover-read':
            result = store.recover_inheritance(args.transaction, args.mode)
            print(encode(dict(result, ok=True)).decode('utf-8'), end='')
            return 0
        if args.action == 'record-read':
            args.preflight = str(Path(args.receipt_file).resolve().parent)
        discovery_action = args.action in ('discover', 'discover-directory')
        if discovery_action:
            request = _json(args.request_file)
        else:
            frozen, checksum = _load(args.preflight)
            request = frozen['request']
        if Path(request.get('host_project', '')).resolve() != store.project or request.get('host_thread') != store.thread:
            raise Conflict('Preflight belongs to another host project or thread')
        if not discovery_action:
            bound_preflight = (Path(args.preflight), checksum, args.action)
        if discovery_action:
            result = create_preflight(request, args.output, directory=args.action == 'discover-directory')
        elif args.action == 'directory':
            partial = _json(args.partial_file) if args.partial_file else None
            result = read_directory_part(args.preflight, args.part, partial=partial)
            if isinstance(result, bytes):
                sys.stdout.buffer.write(result)
                sys.stdout.buffer.flush()
                return 0
        elif args.action == 'page':
            approval = _json(args.approval_file) if args.approval_file else None
            result = read_metadata_page(args.preflight, args.cursor, approval=approval)
        elif args.action == 'ack-page':
            result = acknowledge_page(args.preflight, _json(args.receipt_file))
        elif args.action == 'status':
            result = preflight_status(args.preflight)
        elif args.action == 'tiers':
            result = save_tiers(args.preflight, _json(args.tiers_file))
        elif args.action == 'read':
            result = read_selected(args.preflight, args.selection, args.item, _json(args.context_file))
        elif args.action == 'record-read':
            result = record_read(store, args.receipt_file, args.event_id, _json(args.instruction_file))
        else:
            result = select_scope(args.preflight, _json(args.selection_file), _json(args.context_file))
        print(encode(dict(result, ok=True)).decode('utf-8'), end='')
        return 0
    except _CLI_ERRORS as exc:
        code = exc.code if isinstance(exc, StoreError) else 3 if isinstance(exc, Conflict) else 4 if isinstance(exc, OSError) else 2
        response = dict(schema_version='inheritance-error-1', status='error', ok=False, error=str(exc))
        if bound_preflight is not None:
            try:
                response = _record_cli_error(*bound_preflight, response)
            except _CLI_ERRORS:
                response['accounting'] = 'unavailable'
        print(encode(response).decode('utf-8'), end='')
        return code


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', newline='\n')
    sys.exit(main())
