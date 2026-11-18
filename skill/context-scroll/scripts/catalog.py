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
    for estimate in array(m.get('cost_estimates'), 'cost_estimates'):
        obj(estimate, 'cost estimate')
        check(estimate.get('kind') in ('exact_text', 'estimated', 'unknown'), 'Invalid estimate kind')
        for bound in ('lower', 'upper'):
            check(bound in estimate, 'Missing estimate bound')
            if estimate[bound] is not None:
                integer(estimate[bound], bound)
        lo, hi = estimate['lower'], estimate['upper']
        check(lo is None or hi is None or lo <= hi, 'Inverted cost bounds')
    return m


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
    check(c.get('schema_version') == SCHEMA, 'Unsupported catalog version')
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
        previous = None
        for n, u in enumerate(array(chat.get('distill_units'), 'distill_units'), 1):
            unit_id = unit(u, thread, n)
            check(u['previous_unit_id'] == previous, 'Wrong catalog predecessor')
            unit_ids.append(unit_id)
            previous = unit_id
    local_keys = unique(keys, 'chat identity')
    unique(unit_ids, 'unit identity')
    directions = []
    events = []
    for edge in array(c.get('edges'), 'edges'):
        obj(edge, 'relationship')
        source = check_key(edge.get('source_chat_key'))
        receiver = check_key(edge.get('receiver_chat_key'))
        check(receiver in local_keys, 'Relationship must belong to the receiving project')
        for k in (source, receiver):
            party = k.partition(':')[0]
            check(k in local_keys or party in projects, 'Unknown relationship endpoint')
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


def render_directories(catalog, key):
    c = validate_catalog(catalog)
    chats = {chat['chat_key']: chat for chat in c['chats']}
    check(key in chats, 'Unknown chat for directory rendering')
    selected = chats[key]
    project = ['# 项目目录', '', f'目录版本 {c["revision"]}']
    chat = ['# 对话目录', '', f'聊天ID {selected["thread_id"]}']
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
                lines.append(f'- [当前接手]({quote(u["path"].removeprefix(prefix))}) {u["summary"] or ""}')
            for u in entry['distill_units']:
                tags = ' / '.join(u['tags'])
                lines.append(f'- [蒸馏{u["number"]:03d}]({quote(u["path"].removeprefix(prefix))}) {u["summary"] or ""} {tags}')
            for m in sorted(c['materials'], key=lambda x: (x['material_id'], x['version_id'])):
                if m['material_id'] in entry['material_ids']:
                    location = m['saved_path'] or m['source_path']
                    lines.append(f'- 材料 {m["material_id"]}/{m["version_id"]} · {m["purpose"]} · '
                                 f'{m["summary"] or "摘要未知"} · {m["participation"]["level"]} · '
                                 f'{m["validity"]["status"]} · {location}')
    attached = {material for entry in chats.values() for material in entry['material_ids']}
    for m in sorted(c['materials'], key=lambda x: (x['material_id'], x['version_id'])):
        if m['material_id'] not in attached:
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
    if selected['pending_since_publication']:
        chat.append('- 发布后新增继承 ' + '、'.join(selected['pending_since_publication']))
    return {selected['directory_path']: ('\n'.join(chat) + '\n').encode('utf-8'),
            '项目目录.md': ('\n'.join(project) + '\n').encode('utf-8')}
