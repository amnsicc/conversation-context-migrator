"""Validation and deterministic rendering of the registered metadata only."""
import hashlib
import os
from pathlib import Path
import re
from urllib.parse import quote
from uuid import UUID

SCHEMA = 'inheritance-1'
TOKEN = r'[A-Za-z0-9_-]{1,80}'
SHA = r'[0-9a-f]{64}'


def check(condition, message):
    if not condition:
        raise ValueError(message)


def obj(value, name):
    check(isinstance(value, dict), f'{name} must be an object')
    return value


def array(value, name):
    check(isinstance(value, list), f'{name} must be a list')
    return value


def string(value, name, nullable=False):
    check(value is None and nullable or isinstance(value, str) and value.strip(),
          f'{name} must be a nonempty string')
    return value


def match(value, pattern, name):
    check(isinstance(value, str) and re.fullmatch(pattern, value), f'Invalid {name}')
    return value


def integer(value, name, minimum=0):
    check(type(value) is int and value >= minimum, f'Invalid {name}')
    return value


def strings(value, name):
    return [string(item, name) for item in array(value, name)]


def unique(items, name):
    check(len(set(items)) == len(items), f'Duplicate {name}')
    return set(items)


def event_filename(event_id):
    match(event_id, TOKEN, 'event ID')
    stable = hashlib.sha256(event_id.encode('ascii')).hexdigest()
    return f'e-{stable}.json'


def chat_key(project_id, thread):
    match(project_id, TOKEN, 'project_id')
    string(thread, 'thread UUID')
    check(str(UUID(thread)) == thread, 'Use canonical lowercase thread UUID')
    return f'{project_id}:{thread}'


def check_key(value):
    project, _, thread = string(value, 'chat_key').partition(':')
    return chat_key(project, thread)


def empty_chat(project_id, thread, updated):
    return dict(chat_key=chat_key(project_id, thread), thread_id=thread, title=thread, summary=None,
                tags=[], keywords=[], handover=None, distill_units=[], material_ids=[],
                updated_at=updated, directory_path=f'{thread}/对话目录.md', pending_since_publication=[])


def path_key(value):
    return os.path.normcase(os.path.normpath(string(value, 'project path')))


def absolute(value, name):
    check(Path(string(value, name)).is_absolute(), f'{name} must be absolute')
    return value


def is_supported_image(path, media_type):
    return Path(path).suffix.lower() in ('.png', '.jpg', '.jpeg') and (
        not media_type or media_type.startswith('image/'))


def validate_material(value):
    m = obj(value, 'material')
    for name in ('material_id', 'version_id'):
        match(m.get(name), TOKEN, name)
    absolute(m.get('source_path'), 'source_path')
    for name in ('saved_path', 'media_type', 'summary'):
        check(name in m, f'Missing {name}')
        string(m[name], name, nullable=True)
    if m['saved_path'] is not None:
        components = m['saved_path'].split('/')
        check(len(components) == 3 and components[1] == '材料' and
              re.fullmatch(r'm-[0-9a-f]{32}(?:\.[^/\\:]+)?', components[2]),
              'Invalid saved material path')
        chat_key('material', components[0])
    for name, validator in (('sha256', lambda x: match(x, SHA, 'material sha256')),
                            ('bytes', lambda x: integer(x, 'material bytes'))):
        check(name in m, f'Missing {name}')
        if m[name] is not None:
            validator(m[name])
    for name in ('summary_sources', 'topics', 'unit_ids'):
        strings(m.get(name), name)
    check(not m['summary'] or m['summary_sources'], 'Material summary needs sources')
    string(m.get('purpose'), 'purpose')
    check(isinstance(m.get('known_scope'), (dict, str)), 'Invalid known_scope')
    participation = obj(m.get('participation'), 'participation')
    check(participation.get('level') in ('deep', 'focused', 'incidental', 'unknown'), 'Invalid participation level')
    facts = strings(participation.get('facts'), 'participation facts')
    sources = strings(participation.get('source_refs'), 'participation sources')
    check(participation['level'] == 'unknown' or facts and sources,
          'Participation level requires facts and source references')
    validity = obj(m.get('validity'), 'validity')
    check(validity.get('status') in ('current', 'superseded', 'retracted', 'unknown'), 'Invalid material validity')
    string(validity.get('reason'), 'validity reason')
    references = strings(validity.get('source_refs'), 'validity sources')
    check(validity['status'] == 'unknown' or references, 'Material validity requires source references')
    for option in array(m.get('read_options'), 'read_options'):
        obj(option, 'read option')
    return m


def material_metadata(material):
    return {key: value for key, value in material.items() if key != 'cost_estimates'}


def unit(value, thread, number=None):
    u = obj(value, 'unit')
    match(u.get('unit_id'), TOKEN, 'unit_id')
    match(u.get('sha256'), SHA, 'unit sha256')
    string(u.get('coverage_end'), 'coverage_end')
    string(u.get('summary'), 'unit summary', nullable=True)
    strings(u.get('tags'), 'unit tags')
    target = '接手单元.md' if number is None else f'蒸馏单元/蒸馏-{number:03d}.md'
    check(u.get('path') == f'{thread}/{target}', 'Wrong unit path')
    if number is None:
        match(u.get('publication_batch'), TOKEN, 'publication_batch')
    else:
        check(integer(u.get('number'), 'unit number', 1) == number, 'Distillation gap')
        string(u.get('coverage_start'), 'coverage_start')
        check('previous_unit_id' in u, 'Missing previous_unit_id')
    return u['unit_id']


def validate_catalog(value):
    c = obj(value, 'catalog')
    check(c.get('schema_version') in (SCHEMA, 'inheritance-2'), 'Unsupported catalog version')
    integer(c.get('revision'), 'catalog revision')
    pid = match(c.get('project_id'), TOKEN, 'project_id')
    root = absolute(c.get('project_root'), 'project_root')
    projects = {}
    for p in array(c.get('known_projects'), 'known_projects'):
        obj(p, 'project reference')
        other = match(p.get('project_id'), TOKEN, 'project reference identity')
        location = absolute(p.get('root'), 'project reference root')
        check(other != pid and other not in projects, 'Duplicate project identity')
        check(path_key(location) != path_key(root), 'Local root claimed by another project')
        check(p.get('catalog_path') == str(Path(location) / '上下文维护/.状态/catalog.json'),
              'Wrong project catalog path')
        string(p.get('source_ref'), 'project reference source')
        projects[other] = path_key(location)
    unique(list(projects.values()), 'project root')
    materials = [validate_material(m) for m in array(c.get('materials'), 'materials')]
    unique([(m['material_id'], m['version_id']) for m in materials], 'material version')
    material_ids = {m['material_id'] for m in materials}
    sources = {}
    source_ids = {}
    for material in materials:
        source = path_key(material['source_path'])
        material_id = material['material_id']
        check(sources.setdefault(material_id, source) == source, 'Material identity cannot change source path')
        check(source_ids.setdefault(source, material_id) == material_id, 'Source path has another material identity')
    chats = array(c.get('chats'), 'chats')
    keys, unit_ids = [], []
    for chat in chats:
        obj(chat, 'chat')
        thread = chat.get('thread_id')
        key = chat_key(pid, thread)
        check(chat.get('chat_key') == key, 'Chat host/UUID mismatch')
        keys.append(key)
        check(chat.get('directory_path') == f'{thread}/对话目录.md', 'Wrong chat directory path')
        string(chat.get('title'), 'chat title')
        string(chat.get('summary'), 'chat summary', nullable=True)
        string(chat.get('updated_at'), 'updated_at')
        for field in ('tags', 'keywords', 'material_ids', 'pending_since_publication'):
            entries = strings(chat.get(field), field)
            if field == 'material_ids':
                check(unique(entries, 'attached material') <= material_ids, 'Unknown attached material')
            elif field == 'pending_since_publication':
                unique(entries, field)
                for event in entries:
                    match(event, TOKEN, 'event ID')
        check('handover' in chat, 'Missing handover')
        if chat['handover'] is not None:
            unit_ids.append(unit(chat['handover'], thread))
        previous = chat.get('imported_predecessor')
        for n, u in enumerate(array(chat.get('distill_units'), 'distill_units'), 1):
            unit_id = unit(u, thread, n)
            check(u['previous_unit_id'] == previous, 'Wrong catalog predecessor')
            unit_ids.append(unit_id)
            previous = unit_id
    local_keys = unique(keys, 'chat identity')
    unique(unit_ids, 'unit identity')
    legacy = {}
    for row in array(c.get('legacy_units', []), 'legacy units'):
        check(c['schema_version'] == 'inheritance-2', 'Legacy records need the imported catalog version')
        ident = match(row.get('unit_id'), r'legacy-[a-f0-9]{40}', 'Legacy unit identity')
        check(ident not in legacy and row.get('path') == f'.升级/版本/{ident}.md', 'Invalid legacy unit path')
        match(row.get('sha256'), SHA, 'Legacy source hash')
        check(row.get('thread_id') is None or chat_key(pid, row['thread_id']) in local_keys,
              'Unregistered legacy owner')
        legacy[ident] = row
    directions = []
    events = []
    for edge in array(c.get('edges'), 'edges'):
        obj(edge, 'relationship')
        source = edge.get('source_chat_key')
        source_project, _, history_id = source.partition(':') if isinstance(source, str) else ('', '', '')
        historical = bool(re.fullmatch(r'legacy-[a-f0-9]{40}', history_id))
        if historical:
            check((source_project == pid and history_id in legacy) or source_project in projects,
                  'Unknown historical relationship source')
        else:
            source = check_key(source)
        receiver = check_key(edge.get('receiver_chat_key'))
        check(receiver in local_keys, 'Relationship must belong to the receiving project')
        for k in (source, receiver):
            party = k.partition(':')[0]
            check(k in local_keys or party in projects or (historical and k == source), 'Unknown relationship endpoint')
        directions.append((source, receiver))
        refs = array(edge.get('event_refs'), 'event_refs')
        check(refs, 'Relationship needs actual events')
        for ref in refs:
            events.append((receiver, match(ref, TOKEN, 'event ID')))
    unique(directions, 'relationship direction')
    event_keys = unique(events, 'receiver event')
    for chat in chats:
        check(all((chat['chat_key'], ref) in event_keys for ref in chat['pending_since_publication']),
              'Pending inheritance event is not registered')
    return c


def _legacy_material_line(material, prefix=''):
    location = material['saved_path'] or material['source_path']
    name = Path(material['source_path']).name
    if prefix and material['saved_path']:
        location = location.removeprefix(prefix) if location.startswith(prefix) else '../' + location
    details = []
    if material.get('legacy_purpose_ref'):
        details.append('旧登记用途：' + material['purpose'])
    if material['summary']:
        details.append('材料原件摘录：' + material['summary'])
    if not details:
        details.append('说明待核实')
    return '- 材料 [' + name + '](' + quote(location) + ') · ' + ' · '.join(details)


def _legacy_unit_lines(unit, prefix=''):
    title = unit.get('title', '历史单元')
    lines = [f'- [{title}]({quote(prefix + unit["path"])})']
    if unit['summary'] and unit['summary'] != title:
        lines.append('  - ' + unit['summary'])
    for label, field in (('标签', 'tags'), ('关键词', 'keywords')):
        if unit.get(field):
            lines.append('  - ' + label + ' ' + ' / '.join(unit[field]))
    return lines


def render_directories(catalog, key):
    c = validate_catalog(catalog)
    chats = {chat['chat_key']: chat for chat in c['chats']}
    check(key is None or key in chats, 'Unknown chat for directory rendering')
    selected = chats.get(key)
    project = ['# 项目目录', '', f'目录版本 {c["revision"]}']
    chat = ['# 对话目录', '', f'聊天ID {selected["thread_id"]}'] if selected else []
    for entry in sorted(chats.values(), key=lambda item: item['chat_key']):
        details = ['', f'## {entry["title"]}', entry['summary'] or '概括未知',
                   '标签 ' + ' / '.join(entry['tags']), '关键词 ' + ' / '.join(entry['keywords'])]
        project.extend(details + [f'[{entry["chat_key"]}]({quote(entry["directory_path"])})'])
        if entry is selected:
            chat.extend(details)
        for lines, prefix in ((project, ''), (chat, entry['thread_id'] + '/')):
            if lines is chat and entry is not selected:
                continue
            if entry['handover'] is None:
                lines.append('- 尚无正式接手')
            else:
                u = entry['handover']
                tags = ' / '.join(u['tags'])
                lines.append(f'- [当前接手]({quote(u["path"].removeprefix(prefix))}) {u["summary"] or ""} {tags}'.rstrip())
            for u in entry['distill_units']:
                tags = ' / '.join(u['tags'])
                lines.append(f'- [蒸馏{u["number"]:03d}]({quote(u["path"].removeprefix(prefix))}) {u["summary"] or ""} {tags}')
            for m in sorted(c['materials'], key=lambda x: (x['material_id'], x['version_id'])):
                entry_units = entry['distill_units'] + ([entry['handover']] if entry['handover'] else [])
                owners = [u for u in entry_units if u['unit_id'] in m['unit_ids']]
                if m['material_id'] not in entry['material_ids'] and not owners:
                    continue
                if m.get('legacy_material'):
                    lines.append(_legacy_material_line(m, prefix))
                    continue
                location = m['saved_path'] or m['source_path']
                line = (f'- 材料 {m["material_id"]}/{m["version_id"]} · {m["purpose"]} · '
                        f'{m["summary"] or "摘要未知"} · {m["participation"]["level"]} · '
                        f'{m["validity"]["status"]} · {location}')
                if m['topics']:
                    line += ' · 主题 ' + ' / '.join(m['topics'])
                if owners:
                    line += ' · 关联单元 ' + '、'.join(
                        f'[{Path(u["path"]).stem}]({quote(u["path"].removeprefix(prefix))})' for u in owners)
                lines.append(line)
    historical = c.get('legacy_units', [])
    old_ids = {}
    for unit in historical:
        if unit.get('old_id'):
            old_ids.setdefault(unit['old_id'], []).append(unit['path'])
    for unit in historical:
        project.extend(_legacy_unit_lines(unit))
        for entry in unit['legacy_links']:
            target = old_ids.get(entry['target_id'], [])
            label = entry['target_id']
            if len(target) == 1:
                label = f'[{label}]({quote(target[0])})'
            project.append(f'  - 旧档案记载继承自 {label} · {entry["detail"]}')
        if selected and selected['thread_id'] == unit['thread_id']:
            chat.extend(_legacy_unit_lines(unit, '../'))
    attached = {material for entry in chats.values() for material in entry['material_ids']}
    chat_units = {u['unit_id'] for entry in chats.values()
                  for u in entry['distill_units'] + ([entry['handover']] if entry['handover'] else [])}
    for m in sorted(c['materials'], key=lambda x: (x['material_id'], x['version_id'])):
        if m['material_id'] not in attached and chat_units.isdisjoint(m['unit_ids']):
            if m.get('legacy_material'):
                project.append(_legacy_material_line(m))
                continue
            project.append(f'- 未挂载材料 {m["material_id"]}/{m["version_id"]} · {m["summary"] or "摘要未知"} · '
                           f'{m["saved_path"] or m["source_path"]}')
    for edge in sorted(c['edges'], key=lambda e: (e['source_chat_key'], e['receiver_chat_key'])):
        source, receiver = edge['source_chat_key'], edge['receiver_chat_key']
        receiver_thread = receiver.rsplit(':', 1)[1]
        path = f'{receiver_thread}/.继承/events/'
        label = f'- {source} → {receiver} · 事件 '
        refs = edge['event_refs']
        project.append(label + '、'.join(f'[{event}]({quote(path + event_filename(event))})' for event in refs))
        if key in (source, receiver):
            local = '' if key == receiver else '../'
            location = path.removeprefix(receiver_thread + '/') if key == receiver else path
            chat.append(label + '、'.join(f'[{event}]({quote(local + location + event_filename(event))})'
                                          for event in refs))
    if selected and selected['pending_since_publication']:
        chat.append('- 发布后新增继承 ' + '、'.join(selected['pending_since_publication']))
    result = {selected['directory_path']: ('\n'.join(chat) + '\n').encode('utf-8')} if selected else {}
    result['项目目录.md'] = ('\n'.join(project) + '\n').encode('utf-8')
    return result


def _assert_catalog_readable(project):
    """Check transaction control files and target names without opening formal bodies."""
    from archive_upgrade import upgrade_pending
    check(not upgrade_pending(project), 'Pending archive upgrade')
    archive = project / '上下文维护'
    if not archive.is_dir():
        return
    from store import Store
    for folder in archive.iterdir():
        if not folder.is_dir() or folder.name.startswith('.'):
            continue
        distill = folder / '.候选'
        inherit = folder / '.继承/transactions'
        refs = set()
        for tree, kind, layout in ((distill, 'distill', '*/.发布快照'), (inherit, 'inherit', '*')):
            for name in ('journal.json', 'started.json'):
                for path in tree.glob(f'{layout}/{name}'):
                    refs.add((kind, path.parent.parent.name if kind == 'distill' else path.parent.name))
        formal = list((folder / '蒸馏单元').glob('蒸馏-*.md'))
        formal += list((folder / '.继承/events').glob('e-*.json'))
        legacy = folder / '.状态/journal.json'
        if not refs and not formal and not legacy.exists():
            continue
        store = Store(str(project), folder.name)
        if legacy.exists():
            from store import read_json
            journal = read_json(store.safe(legacy))
            store.validate_journal(journal)
            check(journal['status'] != 'pending', f'Pending legacy transaction: {folder.name}')
        owners = set()
        for kind, ref in sorted(refs):
            journal = store.read_fusion_journal(kind, ref)
            check(journal['status'] != 'pending', f'Pending {kind} transaction: {ref}')
            store.check_fusion_receipt(journal, journal['status'])
            if journal['status'] == 'committed':
                owners.add(journal['operations'][0]['target'])
        for path in formal:
            store.safe(path)
            check(path.relative_to(archive).as_posix() in owners, f'Unowned formal file: {path}')


def catalog_snapshot(project):
    from hashlib import sha256
    import json

    project = Path(project).resolve()
    _check_catalog_transactions(project)
    archive = project / '上下文维护'
    path = archive / '.状态/catalog.json'
    check(path.resolve() == path and path.is_file(), f'Unavailable registered catalog: {path}')
    data = path.read_bytes()
    value = validate_catalog(json.loads(data))
    check(path_key(str(Path(value['project_root']).resolve())) == path_key(str(project)),
          'Catalog project root mismatch')
    sha = sha256(data).hexdigest()
    baseline = archive / '.状态/project-baseline.json'
    if baseline.exists():
        check(baseline.resolve() == baseline, 'Untrusted project baseline path')
        record = obj(json.loads(baseline.read_bytes()), 'project baseline')
        check(record.get('catalog_sha256') == sha and record.get('revision') == value['revision'],
              f'Catalog baseline mismatch: {project}')
    _check_catalog_transactions(project)
    check(sha256(path.read_bytes()).hexdigest() == sha, 'Catalog changed during discovery')
    return value, dict(project_id=value['project_id'], root=str(project), catalog_path=str(path),
                       revision=value['revision'], sha256=sha, baseline_present=baseline.exists())


class CatalogTransactionUnavailable(ValueError):
    pass


def _check_catalog_transactions(project):
    from store import StoreError
    try:
        _assert_catalog_readable(project)
    except (OSError, ValueError, StoreError, KeyError, TypeError) as exc:
        raise CatalogTransactionUnavailable(f'Catalog transaction visibility unresolved: {exc}') from exc


def discover_catalogs(entry: Path, project_roots: list[Path], *, related_only=False) -> dict:
    from collections import deque
    from store import StoreError

    entry = Path(entry)
    check(entry.is_absolute(), 'Entry must be absolute')
    entry = entry.resolve()
    archive = next((p for p in entry.parents if p.name == '上下文维护'), None)
    root = archive.parent if archive else entry
    queue = deque([(root, None, True)] + [(Path(p), None, False) for p in project_roots])
    by_root, projects, versions, warnings, assertions = {}, {}, [], [], []
    while queue:
        project, expected, required = queue.popleft()
        check(project.is_absolute(), 'Project roots must be absolute')
        project = project.resolve()
        key = path_key(str(project))
        if expected is not None:
            assertions.append((key, expected))
        if key in by_root:
            continue
        by_root[key] = None
        try:
            value, version = catalog_snapshot(project)
        except (OSError, ValueError, StoreError, KeyError, TypeError) as exc:
            if required:
                raise ValueError(f'Entry catalog unavailable: {exc}') from exc
            warnings.append(dict(kind='unavailable_project', root=str(project), reason=str(exc),
                                 transaction_blocked=isinstance(exc, CatalogTransactionUnavailable)))
            continue
        pid = value['project_id']
        check(pid not in projects, f'Project ID has conflicting roots: {pid}')
        by_root[key] = pid
        projects[pid] = value
        versions.append(version)
        if not version['baseline_present']:
            warnings.append({'kind': 'unverified_project_baseline', 'project_id': pid})
        linked = {e['source_chat_key'].partition(':')[0] for e in value['edges']}
        queue.extend((Path(ref['root']), ref['project_id'], False)
                     for ref in value['known_projects'] if ref['project_id'] in linked)
    for key, expected in assertions:
        check(by_root[key] in (None, expected), f'Registered project identity mismatch: {expected}')

    reasons = {}
    if related_only:
        origin = versions[0]['project_id']
        graph = {}
        for catalog in projects.values():
            for relation in catalog['edges']:
                source = relation['source_chat_key'].partition(':')[0]
                receiver = relation['receiver_chat_key'].partition(':')[0]
                if source != receiver:
                    graph.setdefault(source, []).append((receiver, source, receiver))
                    graph.setdefault(receiver, []).append((source, source, receiver))
        reasons[origin] = {'kind': 'entry'}
        queue = deque([origin])
        while queue:
            pid = queue.popleft()
            for other, source, receiver in sorted(graph.get(pid, [])):
                if other in projects and other not in reasons:
                    reasons[other] = dict(kind='relationship', via=pid, source=source, receiver=receiver)
                    queue.append(other)
        by_id = {version['project_id']: version for version in versions}
        versions = [by_id[pid] for pid in reasons]
        warnings = [row for row in warnings if row.get('project_id') in reasons or row['kind'] == 'unavailable_project']
        for pid in reasons:
            known = {ref['project_id'] for ref in projects[pid]['known_projects']}
            for other, source, receiver in sorted(set(graph.get(pid, []))):
                if other not in projects and other not in known:
                    warning = dict(kind='unresolved_project', project_id=other, source=source, receiver=receiver)
                    if warning not in warnings:
                        warnings.append(warning)

    chats, units, materials, edges = [], [], {}, []
    for version in versions:
        pid, project = version['project_id'], Path(version['root'])
        value = projects[pid]
        chats.extend(value['chats'])
        for chat in value['chats']:
            for unit in ([chat['handover']] if chat['handover'] else []) + chat['distill_units']:
                location = project / '上下文维护' / unit['path']
                available = location.is_file() and location.resolve() == location
                units.append(dict(unit, item_id=pid + ':' + unit['unit_id'], project_id=pid,
                                  chat_key=chat['chat_key'], material_ids=chat['material_ids'],
                                  source_path=str(location), available=available, archive_managed=True))
                if not available:
                    warnings.append({'kind': 'unavailable_unit', 'project_id': pid, 'unit_id': unit['unit_id']})
        active = {chat['handover']['unit_id'] for chat in value['chats'] if chat['handover']}
        for unit in value.get('legacy_units', []):
            if unit['unit_id'] in active:
                continue
            location = project / '上下文维护' / unit['path']
            owner = unit['thread_id']
            key = chat_key(pid, owner) if owner else pid + ':' + unit['unit_id']
            available = location.is_file() and location.resolve() == location
            units.append(dict(unit, item_id=pid + ':' + unit['unit_id'], project_id=pid, chat_key=key,
                              material_ids=[], source_path=str(location), archive_managed=True,
                              available=available))
            if not available:
                warnings.append({'kind': 'unavailable_unit', 'project_id': pid, 'unit_id': unit['unit_id']})
        for material in value['materials']:
            key = (material['material_id'], material['version_id'])
            location = (project / '上下文维护' / material['saved_path']
                        if material['saved_path'] else Path(material['source_path']))
            record = materials.get(key)
            registered = material_metadata(material)
            fields = {k: v for k, v in registered.items() if k != 'saved_path'}
            if record is None:
                materials[key] = dict(fields, item_id='material:' + ':'.join(key), registrations=[],
                                      source_path=str(location), available=location.is_file())
                record = materials[key]
            elif record['sha256'] != material['sha256']:
                raise ValueError(f'Material version identity conflict: {key}')
            available = location.is_file() and (not material['saved_path'] or location.resolve() == location)
            record['registrations'].append(dict(registered, project_id=pid, read_path=str(location), available=available))
            if len(record['registrations']) == 1 or not record['available'] and available:
                record.update(source_path=str(location), available=available, archive_managed=bool(material['saved_path']))
        for edge in value['edges']:
            receiver = edge['receiver_chat_key'].partition(':')[2]
            locations = [str(project / '上下文维护' / receiver / '.继承/events' / event_filename(event))
                         for event in edge['event_refs']]
            missing = [event for event, location in zip(edge['event_refs'], locations)
                       if not Path(location).is_file() or Path(location).resolve() != Path(location)]
            edges.append(dict(edge, event_locations=locations, missing_event_refs=missing))
            if missing:
                warnings.append({'kind': 'missing_event', 'project_id': pid,
                                 'receiver_chat_key': edge['receiver_chat_key'], 'event_refs': missing})
    keys = {c['chat_key'] for c in chats}
    for edge in edges:
        if edge['source_chat_key'] not in keys:
            warnings.append({'kind': 'unresolved_relationship', **edge})
    entry_ids = [unit['item_id'] for unit in units if path_key(unit['source_path']) == path_key(str(entry))]
    if archive:
        check(entry_ids, 'Entry is not a registered formal unit')
    return dict(schema_version='discovery-1', status='scanned', projects=versions, source_versions=versions,
                project_count=len(versions), chats=chats, chat_keys=sorted(keys), unit_entries=units,
                materials=list(materials.values()), edges=edges, warnings=warnings, body_reads=0,
                entry_ids=entry_ids, discovery_reasons=reasons, coverage_limit='Reverse discovery is limited to scanned registered roots')
