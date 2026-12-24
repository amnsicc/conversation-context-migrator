"""Explicit upgrade of pre-fusion archives. Scanning never writes to the project."""

import argparse
import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path

from store import Store, StoreError, digest, encode, lock_file, read_json, require

EARLY = '对话上下文迁移'
ARCHIVE = '上下文维护'
UPGRADE = '.升级'
EARLY_INDEX = '上下文单元索引.md'


def _plain(path):
    info = path.lstat()
    require(not path.is_symlink() and not (
        getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
    ), f'Unsupported link or reparse point: {path}')
    return info


def _inventory(root, directory, source):
    entries, seen = [], set()
    for current, folders, files in os.walk(directory, followlinks=False):
        parent = Path(current)
        folders[:] = sorted(f for f in folders if f not in ('.locks', UPGRADE))
        for name in folders + sorted(files):
            path = parent / name
            info = _plain(path)
            relative = path.relative_to(root).as_posix()
            require(relative.casefold() not in seen, f'Archive path collision: {relative}')
            seen.add(relative.casefold())
            if stat.S_ISDIR(info.st_mode):
                continue
            require(stat.S_ISREG(info.st_mode), f'Unsupported archive entry: {relative}')
            checksum = checksum_file(path)
            entries.append(dict(relative_path=relative, format=source, sha256=checksum, bytes=info.st_size))
    return entries


def checksum_file(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def scan_archive(project, *, keep_early=False):
    project = Path(project).resolve(strict=True)
    sources, inventory, issues = [], [], []
    for name, schema in ((ARCHIVE, 'legacy-0.2'), (EARLY, 'unit-3.0')):
        if name == EARLY and keep_early:
            continue
        location = project / name
        if not location.exists() and not location.is_symlink():
            continue
        require(stat.S_ISDIR(_plain(location).st_mode), f'Archive is not a directory: {location}')
        current_catalog = location / '.状态/catalog.json'
        if name == ARCHIVE and current_catalog.exists():
            issues.append(dict(reason='already_current', path=name))
            continue
        observed = _inventory(project, location, schema)
        if name == ARCHIVE and not observed:
            continue
        marker = location / ('.状态/project-baseline.json' if name == ARCHIVE else EARLY_INDEX)
        if marker.is_file():
            _plain(marker)
        supported = marker.is_file() and (
            read_json(marker).get('schema_version') == '0.1' if name == ARCHIVE
            else bool(re.search(r'上下文单元协议版本[：:]\s*`?3\.0(?:`|\s|$)',
                                marker.read_text(encoding='utf-8-sig'))) if marker.is_file() else False
        )
        if not supported:
            issues.append(dict(reason='unsupported_unit_archive' if name == EARLY else 'unsupported_stage_archive',
                               path=name))
            continue
        sources.append(schema)
        inventory.extend(observed)
    return dict(project=str(project), sources=sources,
                inventory=sorted(inventory, key=lambda item: item['relative_path']), issues=issues)

def _uuid(value):
    require(isinstance(value, str) and str(uuid.UUID(value)) == value, 'Expected a canonical chat UUID')
    return value


def _record(path, root, inventory, **fields):
    relative = path.relative_to(root).as_posix()
    entry = inventory[relative]
    checksum = entry['sha256']
    identity = digest(encode([relative, checksum]))
    return dict(import_id='legacy-' + identity[:40], original_path=relative,
                original_sha256=checksum, original_copy=f'{UPGRADE}/原件/{relative}',
                format=entry['format'], **fields)


def _stage_records(project, files, recorded_project):
    from store import catalog
    archive = project / ARCHIVE
    if not any(row['format'] == 'legacy-0.2' for row in files.values()):
        return [], []
    baseline = read_json(archive / '.状态/project-baseline.json')
    require(files[f'{ARCHIVE}/项目目录.md']['sha256'] == baseline['index_sha256'], 'Legacy project index changed')
    _uuid(baseline['thread_id'])
    require(not upgrade_pending(project), 'Archive upgrade must be recovered first')
    records, chats = [], []
    for path in sorted(archive.glob('*/.状态/state.json')):
        state = read_json(path)
        thread = _uuid(state['thread_id'])
        require(path == archive / thread / '.状态/state.json' and
                catalog.path_key(state['project_root']) == catalog.path_key(str(recorded_project)), 'Legacy chat identity mismatch')
        store = Store(str(project), thread)
        interruption = read_json(store.interruption_path) if store.interruption_path.exists() else {}
        require(state.get('status') in ('published', 'cancelled') and interruption.get('status') != 'awaiting_user'
                and not store.pending_compactions(), f'Legacy chat {thread} still has unfinished work')
        journal_path = store.safe(store.home / '.状态/journal.json')
        journal = read_json(journal_path)
        require(journal['status'] in ('committed', 'rolled_back'), 'Legacy project has a pending transaction')
        store.verify_terminal(journal, state=state)
        publications = state['publications']
        require(publications and state['published_anchor'] == publications[-1]['anchor'], 'Unverified legacy cutoff')
        proof = {}
        for publication in publications:
            proof.update(publication['formal_hashes'])
        require(all(files[f'{ARCHIVE}/{thread}/{relative}']['sha256'] == checksum
                    for relative, checksum in proof.items()), f'Legacy formal file changed: {thread}')
        handover = store.home / '接手单元.md'
        records.append(_record(handover, project, files, thread_id=thread, role='handover',
                               cutoff_ref=state['published_anchor'], legacy_cutoff_text=state['published_anchor'],
                               links=[], **_stage_metadata(handover)))
        for relative in sorted(proof):
            if relative.startswith('阶段单元/'):
                path = store.home / relative
                records.append(_record(path, project, files, thread_id=thread, role='stage',
                                       cutoff_ref=None, legacy_cutoff_text=None, links=[], **_stage_metadata(path)))
        chats.append(dict(thread_id=thread, forked_from=state.get('forked_from')))
    return records, chats


def _title(path):
    with path.open(encoding='utf-8-sig') as stream:
        return stream.readline().strip().lstrip('# ') or path.stem


def _stage_metadata(path):
    # Reuse existing prose and headings without changing the archived document.
    with path.open(encoding='utf-8-sig') as stream:
        text = stream.read(24576)
    lines = text.splitlines()
    table = {}
    for line in lines[:48]:
        if line.startswith('|'):
            cells = [part.strip() for part in line.strip('|').split('|')]
            if len(cells) == 2:
                table[cells[0].strip('* ')] = cells[1]

    def terms(value):
        return list(dict.fromkeys(part.strip() for part in re.split(r'[、,，；;]', value) if part.strip()))

    topics = list(dict.fromkeys(re.findall(r'^##\s+T\d+\s+(.+)$', text, flags=re.MULTILINE)))[:8]
    tags = terms(table.get('主题标签') or table.get('标签', '')) or topics
    keywords = terms(table.get('关键词') or table.get('检索维度', '')) or topics
    summary = next((table[key] for key in ('摘要', '概括', '核心摘要') if table.get(key)), None)
    if summary is None:
        for paragraph in re.split(r'\n\s*\n', text)[1:]:
            line = ' '.join(paragraph.split())
            if (len(line) >= 20 and not line.startswith(('#', '|', '-', '<', '主题导航', '本单元保存原聊天',
                                                        '这是一份当前工作背景'))
                    and not any(row.lstrip().startswith(('#', '|', '-')) for row in paragraph.splitlines())):
                summary = line
                break
    if summary:
        summary = re.sub(r'\[([^\[\]]+)\]\([^\n)]*\)', r'\1', summary)
        summary = summary.replace('**', '')
        if len(summary) > 300:
            summary = summary[:297] + '…'
    title = lines[0].strip().lstrip('# ') if lines else path.stem
    return dict(title=title or path.stem, summary=summary, tags=tags, keywords=keywords)


def _field(text, label):
    match = re.search(r'^- ' + re.escape(label) + r'[：:]([^\r\n]*)', text, re.MULTILINE)
    return (match.group(1).strip().strip('`').strip() or None) if match else None


def _legacy_links(text):
    links = []
    for raw in re.findall(r'^\| 继承自 \| (.+)$', text, flags=re.MULTILINE):
        fields = [column.strip().strip('`') for column in raw.rstrip('| ').split('|', 2)]
        if len(fields) == 3:
            links.append(dict(target_id=fields[0], original_path=fields[1], detail=fields[2]))
    return links


def _merge_legacy_terms(document, index):
    terms = (term.strip() for value in (document, index) if value
             for term in re.split(r'[,，、]', value))
    return list(dict.fromkeys(term for term in terms if term))


def _early_index_metadata(text):
    metadata = {}
    six_column_header = ['单元标识', '对话标识', '片段', '绝对路径', '摘要', '标签']
    in_unit_directory = six_column_table = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith('#'):
            in_unit_directory = line.lstrip('#').strip() == '单元目录'
            six_column_table = False
        if not line.startswith('|'):
            six_column_table = False
        columns = [cell.strip().strip('`') for cell in line.strip('|').split('|')]
        if in_unit_directory and columns == six_column_header:
            six_column_table = True
        if not columns[0].startswith(('单元-', 'ctx-')):
            continue
        if len(columns) == 8:
            metadata[columns[0]] = columns[4:7]
        elif six_column_table and len(columns) == 6:
            metadata[columns[0]] = [columns[4], columns[5], '']
    return metadata


def _early_records(project, files, bindings):
    rows = []
    index = project / EARLY / EARLY_INDEX
    index_metadata = (_early_index_metadata(index.read_text(encoding='utf-8-sig'))
                      if f'{EARLY}/{EARLY_INDEX}' in files else {})
    for relative, row in files.items():
        if row['format'] != 'unit-3.0' or not Path(relative).name.startswith('上下文单元-') or not relative.endswith('.md'):
            continue
        path = project / relative
        content = path.read_bytes()
        text = content.decode('utf-8-sig')
        legacy = _field(text, '单元标识')
        summary, tags, keywords = index_metadata.get(legacy, ('', '', ''))
        boundary = re.search(rb'(?m)^## (?:' + '核心摘要'.encode() + rb')[ \t]*\r?$', content)
        item = _record(path, project, files, thread_id=None, role='history', title=_title(path),
                       old_id=legacy, old_chat=_field(text, '对话标识'),
                       legacy_metadata={label: _field(text, label) for label in (
                           '上下文单元协议版本', '迁移器 skill 版本', '单元绝对路径', '所属项目',
                           '项目根目录', '对话编号', '片段序号', '创建时间', '增量起点') if _field(text, label)},
                       legacy_cutoff_text=_field(text, '本次蒸馏结束锚点'), cutoff_ref=None,
                       tags=_merge_legacy_terms(_field(text, '主题标签'), tags),
                       keywords=_merge_legacy_terms(_field(text, '上下文检索维度'), keywords),
                       body_start=boundary.start() if boundary else None,
                       links=_legacy_links(text))
        item['summary'] = summary or item['title']
        binding = bindings.get(item['import_id'])
        if binding:
            require(all(isinstance(binding.get(k), str) and binding[k].strip()
                        for k in ('message_ref', 'user_text', 'identity_ref')), 'Identity binding needs explicit evidence')
            item.update(thread_id=_uuid(binding['thread_id']), binding=binding)
            if binding.get('cutoff_ref'):
                require(binding.get('cutoff_evidence'), 'Cutoff binding needs exact source evidence')
                item['cutoff_ref'] = binding['cutoff_ref']
        rows.append(item)
    return rows


def prepare_upgrade(project, bindings=None, *, recorded_project=None, keep_early=False):
    report = scan_archive(project, keep_early=keep_early)
    project = Path(report['project'])
    current = any(row['reason'] == 'already_current' for row in report['issues'])
    if keep_early:
        require('legacy-0.2' in report['sources'], 'No legacy stage archive to convert')
    bindings = bindings or {}
    require(isinstance(bindings, dict), 'Bindings must be an object')
    if bindings and not report['sources'] and any(row['reason'] == 'already_current' for row in report['issues']):
        return _prepare_binding(project, bindings)
    files = {row['relative_path']: row for row in report['inventory']}
    recorded_project = Path(recorded_project or project)
    require(recorded_project.is_absolute(), 'Recorded project must be absolute')
    stages, chats = _stage_records(project, files, recorded_project)
    early = _early_records(project, files, bindings)
    require(set(bindings) <= {row['import_id'] for row in early}, 'Unknown legacy identity binding')
    latest = {row['thread_id'] for row in stages if row['role'] == 'handover'}
    if keep_early:
        report['keep_early'] = True
    if current and 'unit-3.0' in report['sources']:
        store = _control(project)
        require(not store.pending(), 'Project has unfinished archive work')
        value, baseline = store.catalog_baseline()
        report.update(mode='append', baseline=baseline)
        # Preserve existing state, including drafts and current handovers.
        latest.update(chat['thread_id'] for chat in value['chats'])
        latest.update(read_json(store.safe(path))['thread_id'] for path in store.root.glob('*/.状态/state.json'))
        existing = {row['unit_id'] for row in value.get('legacy_units', [])}
        require(not existing.intersection(row['import_id'] for row in early),
                'Source includes a previously imported unit; reconcile the duplicate before retirement')
    for item in early:
        if item['thread_id'] and item['thread_id'] not in latest:
            require(sum(peer['thread_id'] == item['thread_id'] for peer in early) == 1,
                    'Multiple early units claim the current handover; resolve their binding first')
            item['role'] = 'handover'
            chats.append(dict(thread_id=item['thread_id'], forked_from=None))
    report.update(schema_version='archive-upgrade-1', imports=stages + early, chats=chats, bindings=bindings,
                  recorded_project=str(recorded_project),
                  retirement=EARLY if 'unit-3.0' in report['sources'] else None)
    report['plan_hash'] = digest(encode(report))
    return report


def _prepare_binding(project, bindings):
    store = _control(project)
    require(not store.pending(), 'Project has unfinished archive work')
    value, baseline = store.catalog_baseline()
    require(value and value['schema_version'] == 'inheritance-2', 'Imported catalog is required')
    rows = []
    seen = set()
    for ident, proof in sorted(bindings.items()):
        require(re.fullmatch(r'legacy-[a-f0-9]{40}', ident), 'Invalid imported identity')
        require(all(isinstance(proof.get(k), str) and proof[k].strip()
                    for k in ('message_ref', 'user_text', 'identity_ref')), 'Identity binding needs explicit evidence')
        thread = _uuid(proof['thread_id'])
        require(thread not in seen, 'Bind only one prospective handover per chat at a time')
        seen.add(thread)
        item = next((entry for entry in value['legacy_units'] if entry['unit_id'] == ident), None)
        require(item is not None and item['thread_id'] in (None, thread), 'Legacy identity cannot be rebound')
        record = read_json(store.safe(store.root / f'{UPGRADE}/记录/{ident}.json'))
        require(item['sha256'] == record['sha256'] == _observe(store, item['path']),
                'Historical unit changed before binding')
        if proof.get('cutoff_ref'):
            require(proof.get('cutoff_evidence') and record['cutoff_ref'] in (None, proof['cutoff_ref']),
                    'Cutoff correction needs exact source evidence and cannot replace a verified cutoff')
        state = Store(str(project), thread).load()
        require(state is None or state.get('status') in ('published', 'cancelled'),
                'Finish current candidate before binding')
        rows.append(dict(import_id=ident, thread_id=thread, cutoff_ref=proof.get('cutoff_ref'),
                         sha256=item['sha256'], record_hash=digest(encode(record))))
    plan = dict(schema_version='archive-upgrade-1', mode='bind', project=str(project),
                baseline=baseline, bindings=bindings, imports=rows, sources=[], inventory=[], issues=[],
                retirement=None)
    plan['plan_hash'] = digest(encode(plan))
    return plan


def _binding_outputs(store, plan):
    from store import catalog
    value, baseline = store.catalog_baseline()
    require(baseline == plan['baseline'], 'Project changed after binding preview')
    outputs, records = {}, []
    pid = value['project_id']
    indexes = read_json(store.project_baseline)['chat_indexes']
    value['revision'] += 1
    for item in plan['imports']:
        ident, thread = item['import_id'], item['thread_id']
        proof = plan['bindings'][ident]
        path = f'{UPGRADE}/记录/{ident}.json'
        record = read_json(store.safe(store.root / path))
        require(digest(encode(record)) == item['record_hash'], 'Historical source record changed')
        unit = next(row for row in value['legacy_units'] if row['unit_id'] == ident)
        unit['thread_id'] = thread
        record.update(thread_id=thread, binding=proof)
        if item['cutoff_ref']:
            unit['coverage_end'] = record['cutoff_ref'] = item['cutoff_ref']
        chat = next((c for c in value['chats'] if c['thread_id'] == thread), None)
        if chat is None:
            chat = catalog.empty_chat(pid, thread, 'imported')
            chat.update(title=record['title'], summary=record.get('summary', record['title']),
                        tags=record['tags'], keywords=record.get('keywords', []))
            value['chats'].append(chat)
        if chat['handover'] is None:
            peer = Store(str(store.project), thread)
            state = peer.load() or dict(schema_version='0.1', revision=0, project_root=str(store.project),
                                        thread_id=thread, forked_from=None, published_anchor=None, publications=[],
                                        phase_number=0, distill_number=0, unit_model='incremental_v1',
                                        status='published')
            active = f'{thread}/接手单元.md'
            require(not state['publications'] and _observe(store, active) is None,
                    'Existing handover cannot be replaced by binding')
            record.update(path=active, role='handover')
            unit['original_role'] = 'handover'
            chat.update(imported_predecessor=ident, handover=dict(
                unit_id=ident, path=active, sha256=unit['sha256'], summary=unit['summary'],
                tags=unit['tags'], coverage_end=unit['coverage_end'], publication_batch=ident))
            state['imported_handover'] = ident
            state['revision'] += 1
            outputs[active] = store.safe(store.root / unit['path']).read_bytes()
            outputs[f'{thread}/.状态/state.json'] = encode(state)
        elif chat['handover']['unit_id'] == ident:
            chat['handover']['coverage_end'] = unit['coverage_end']
        outputs[path] = encode(record)
        records.append(record)
    for chat in value['chats']:
        rendered = catalog.render_directories(value, chat['chat_key'])
        outputs.update(rendered)
        indexes[chat['directory_path']] = digest(rendered[chat['directory_path']])
    outputs['.状态/catalog.json'] = encode(value)
    outputs['.状态/project-baseline.json'] = encode(dict(
        schema_version='inheritance-2', revision=value['revision'],
        catalog_sha256=digest(outputs['.状态/catalog.json']),
        project_index_sha256=digest(outputs['项目目录.md']), chat_indexes=indexes,
        kind='upgrade', transaction_ref=plan['plan_hash']))
    return outputs, records


def _source_bytes(project, entry):
    data = (project / entry['relative_path']).read_bytes()
    require(digest(data) == entry['sha256'], 'Archive input changed after preview')
    return data


def _view(record, source):
    start = record.get('body_start')
    if start is None:
        return source, 0
    fields = [('# ' + record['title']), '', '## 单元元数据', '',
              f"- 导入单元 ID：{record['import_id']}", f"- 原单元 ID：{record['old_id'] or '未知'}",
              f"- 原对话标识：{record['old_chat'] or '未知'}",
              f"- 聊天 UUID：{record['thread_id'] or '待核实'}",
              f"- 旧截止说明：{record['legacy_cutoff_text'] or '未知'}",
              f"- 精确截止：{record['cutoff_ref'] or '未知'}",
              f"- 原稿：{record['original_path']}", f"- 原稿 SHA-256：{record['original_sha256']}",
              f"- 标签：{'、'.join(record['tags'])}", f"- 检索词：{'、'.join(record['keywords'])}",
              ]
    fields.extend(f'- 原记录的{label}：{value}' for label, value in record['legacy_metadata'].items())
    fields.extend(['', '## 旧单元链接', ''])
    fields.extend(f'- 继承自 {link["target_id"]} ({link["original_path"]}) · {link["detail"]}'
                  for link in record['links'])
    header = ('\n'.join(fields) + '\n\n').encode()
    return header + source[start:], len(header)


def _material(project, relative, item, previous, original):
    purpose = previous.get('purpose', '').strip() if previous else ''
    generic = {'', '材料', '参考', '参考资料', '相关资料', '附件', '旧档案留存材料'}
    excerpt = None
    source_refs = []
    if purpose.rstrip('。') in generic and Path(relative).suffix.lower() in ('.md', '.txt', '.log'):
        for number, line in enumerate(original[:4096].decode('utf-8-sig', errors='replace').splitlines(), 1):
            candidate = line.strip().lstrip('# ').strip()
            if not candidate or candidate.startswith(('|', '```')) or '\ufffd' in candidate:
                continue
            excerpt = candidate if len(candidate) <= 160 else candidate[:157] + '…'
            source_refs = [f'{relative}:line:{number}']
            break
    source = Path(previous['original_path']) if previous else project / relative
    key = 'm-' + digest(str(source).encode())[:32]
    return dict(material_id=key, version_id='v-' + item['sha256'], source_path=str(source),
                saved_path=Path(relative).relative_to(ARCHIVE).as_posix(), media_type=None,
                summary=excerpt, sha256=item['sha256'], bytes=item['bytes'],
                summary_sources=source_refs, topics=[], unit_ids=[],
                purpose=purpose or '旧档案留存材料', legacy_material=True,
                legacy_purpose_ref=previous.get('manifest_path') if previous and purpose else None,
                known_scope='unknown', participation=dict(level='unknown', facts=[], source_refs=[]),
                validity=dict(status='unknown', reason='旧材料未重新审定', source_refs=[]), read_options=[])


def _outputs(project, plan):
    from store import catalog
    files = {item['relative_path']: item for item in plan['inventory']}
    archive = project / ARCHIVE
    outputs = {}
    pid = 'p-' + digest(encode([str(project), plan['plan_hash']]))[:32]
    value = dict(schema_version='inheritance-2', revision=1, project_id=pid, project_root=str(project),
                 known_projects=[], chats=[], materials=[], edges=[], legacy_units=[])
    indexes = {}
    if plan.get('mode') == 'append':
        store = _control(project)
        value, baseline = store.catalog_baseline()
        require(baseline == plan['baseline'], 'Project changed after upgrade preview')
        # Current chat directories are already verified by catalog_baseline.
        indexes = read_json(store.project_baseline)['chat_indexes']
        value.update(schema_version='inheritance-2', revision=value['revision'] + 1)
        value.setdefault('legacy_units', [])
        pid = value['project_id']
    states = {}
    for entry in plan['chats']:
        thread = entry['thread_id']
        states[thread] = dict(schema_version='0.1', revision=1, project_root=str(project), thread_id=thread,
                              forked_from=entry['forked_from'], published_anchor=None, publications=[],
                              phase_number=0, distill_number=0, unit_model='incremental_v1', status='published')
        value['chats'].append(catalog.empty_chat(pid, thread, 'imported'))
    chats = {chat['thread_id']: chat for chat in value['chats']}
    manifests, indexed_materials = {}, set()
    for relative in files:
        parts = Path(relative).parts
        if len(parts) == 5 and parts[0] == ARCHIVE and parts[2] == '.候选' and parts[4] == 'materials.json':
            for previous in read_json(project / relative).get('items', []):
                saved = previous.get('saved_path')
                if isinstance(saved, str) and previous.get('original_path') and Path(previous['original_path']).is_absolute():
                    key = (f'{ARCHIVE}/{parts[1]}/{saved}', previous.get('sha256'))
                    earlier = manifests.setdefault(key, dict(previous, manifest_path=relative))
                    if earlier and earlier.get('original_path') != previous['original_path']:
                        manifests[key] = None
    for relative, item in files.items():
        outputs[f'{UPGRADE}/原件/{relative}'] = _source_bytes(project, item)
        parts = Path(relative).parts
        if len(parts) == 4 and parts[0] == ARCHIVE and parts[1] in chats and parts[2] == '材料':
            material = _material(project, relative, item, manifests.get((relative, item['sha256'])),
                                 outputs[f'{UPGRADE}/原件/{relative}'])
            catalog.validate_material(material)
            identity = (material['material_id'], material['version_id'])
            if identity not in indexed_materials:
                value['materials'].append(material)
                indexed_materials.add(identity)
            if material['material_id'] not in chats[parts[1]]['material_ids']:
                chats[parts[1]]['material_ids'].append(material['material_id'])
        if len(parts) == 4 and parts[0] == ARCHIVE and parts[1] in chats and parts[2] == '.状态':
            if parts[3] in ('journal.json', 'runtime-receipt.json', 'protection.json', 'reminder.json',
                            'interruption.json'):
                outputs[Path(relative).relative_to(ARCHIVE).as_posix()] = None
    records = []
    for entry in plan['imports']:
        row = dict(entry)
        ident, thread = row['import_id'], row['thread_id']
        original = outputs[row['original_copy']]
        view, start = _view(row, original)
        body = original[row.get('body_start') or 0:]
        require(view[start:] == body, 'Imported body bytes changed')
        history_path = f'{UPGRADE}/版本/{ident}.md'
        if row['role'] == 'handover':
            active = f'{thread}/接手单元.md'
        elif row['format'] == 'legacy-0.2':
            active = Path(row['original_path']).relative_to(ARCHIVE).as_posix()
        else:
            active = f'历史单元/{ident}.md'
        outputs[history_path] = view
        outputs[active] = view
        row.update(path=active, version_path=history_path, sha256=digest(view),
                   body_sha256=digest(body), body_offset=start)
        record_path = f'{UPGRADE}/记录/{ident}.json'
        outputs[record_path] = encode(row)
        record = dict(unit_id=ident, path=active, sha256=row['sha256'], summary=row.get('summary', row['title']),
                      tags=row['tags'], keywords=row.get('keywords', []),
                      coverage_end=row['cutoff_ref'] or 'unknown')
        if row['role'] == 'handover':
            chat = chats[thread]
            chat.update(title=row['title'], summary=row['summary'], tags=row['tags'],
                        keywords=row.get('keywords', row['tags']),
                        handover=dict(record, publication_batch=ident), imported_predecessor=ident)
            states[thread]['imported_handover'] = ident
        # The separate history item remains readable when the current handover changes.
        value['legacy_units'].append(dict(record, path=history_path, thread_id=thread,
                                         original_role=row['role'], title=row['title'],
                                         old_id=row.get('old_id'), legacy_links=row['links']))
        records.append(row)
    for thread, state in states.items():
        outputs[f'{thread}/.状态/state.json'] = encode(state)
    for thread in states:
        rendered = catalog.render_directories(value, chats[thread]['chat_key'])
        outputs.update(rendered)
        indexes[f'{thread}/对话目录.md'] = digest(rendered[f'{thread}/对话目录.md'])
    if not states:
        outputs.update(catalog.render_directories(value, None))
    cat = encode(value)
    baseline = dict(schema_version=value['schema_version'], revision=value['revision'], catalog_sha256=digest(cat),
                    project_index_sha256=digest(outputs['项目目录.md']), chat_indexes=indexes,
                    kind='upgrade', transaction_ref=plan['plan_hash'])
    outputs['.状态/catalog.json'] = cat
    outputs['.状态/project-baseline.json'] = encode(baseline)
    return outputs, records


def upgrade_journal(project):
    return Path(project) / ARCHIVE / UPGRADE / 'journal.json'


def upgrade_pending(project):
    path = upgrade_journal(project)
    return path.exists() and read_json(path)['status'] == 'pending'


def _control(project):
    # A real chat is not needed for project-level operations; no chat state is created.
    return Store(str(project), '00000000-0000-4000-8000-000000000000')


def _identity(journal):
    return digest(encode({key: val for key, val in journal.items() if key != 'status'}))


def verify_baseline(store, baseline, baseline_hash):
    ref = baseline['transaction_ref']
    require(isinstance(ref, str) and re.fullmatch(r'[a-f0-9]{64}', ref), 'Invalid upgrade reference')
    path = store.safe(upgrade_journal(store.project).parent / ref / 'journal.json')
    journal = read_json(path)
    receipt = read_json(store.safe(path.with_name('receipt.json')))
    require(journal['status'] == 'committed' and journal['transaction_id'] == baseline['transaction_ref']
            and receipt == {'journal_sha256': _identity(journal), 'outcome': 'committed'}
            and any(row['target'] == '.状态/project-baseline.json' and row['after'] == baseline_hash
                    for row in journal['operations']), 'Missing verified archive-upgrade completion', 3)


def _observe(store, relative):
    path = store.safe(store.root / relative)
    return checksum_file(path) if path.is_file() else None


def _run_transaction(store, journal, mode):
    require(journal['schema_version'] == 'archive-upgrade-1'
            and re.fullmatch(r'[a-f0-9]{64}', journal['transaction_id']), 'Invalid upgrade journal identity')
    seen = set()
    for index, row in enumerate(journal['operations']):
        relative = Path(row['target'])
        require(row['index'] == index and not relative.is_absolute() and '..' not in relative.parts
                and relative.parts and relative.parts[0] != '.locks'
                and (relative.parts[0] != UPGRADE or len(relative.parts) >= 3
                     and relative.parts[1] in ('记录', '版本', '原件'))
                and row['target'].casefold() not in seen
                and all(row[k] is None or re.fullmatch(r'[a-f0-9]{64}', row[k]) for k in ('before', 'after')),
                'Invalid upgrade operation')
        seen.add(row['target'].casefold())
    path = store.safe(upgrade_journal(store.project))
    base = path.parent / journal['transaction_id']
    key = 'after' if mode == 'complete' else 'before'
    outcome = 'committed' if mode == 'complete' else 'rolled_back'
    receipt_path = base / 'receipt.json'
    if receipt_path.exists():
        require(read_json(receipt_path) == {'journal_sha256': _identity(journal), 'outcome': outcome},
                'Upgrade receipt prevents changing recovery direction')
    operations = journal['operations']
    for row in operations:
        target = row['target']
        require(_observe(store, target) in (row['before'], row['after']),
                f'Upgrade target was modified: {target}')
        for side in ('before', 'after'):
            if row[side] is not None:
                file = store.safe(base / side / str(row['index']))
                require(checksum_file(file) == row[side], f'Upgrade {side} evidence was modified: {target}')
    early = store.project / EARLY
    retired = store.safe(base / 'retired')
    if journal['retire']:
        require(early.exists() != retired.exists(), 'Legacy archive retirement is inconsistent')
        source = early if early.exists() else retired
        _plain(source)
        require({p.relative_to(source).as_posix(): checksum_file(p) for p in source.rglob('*')
                 if stat.S_ISREG(_plain(p).st_mode)} == journal['retire'], 'Legacy source changed during upgrade')
    for row in operations:
        target = store.safe(store.root / row['target'])
        require(_observe(store, row['target']) in (row['before'], row['after']),
                f'Upgrade target was modified: {row["target"]}')
        if _observe(store, row['target']) == row[key]:
            continue
        if row[key] is None:
            target.unlink()
        else:
            store.write(target, store.safe(base / key / str(row['index'])).read_bytes())
    if journal['retire']:
        if mode == 'complete' and early.exists():
            early.rename(retired)
        if mode == 'rollback' and retired.exists():
            retired.rename(early)
    store.write(receipt_path, encode({'journal_sha256': _identity(journal), 'outcome': outcome}))
    journal['status'] = outcome
    store.write(base / 'journal.json', encode(journal))
    store.write(path, encode(journal))
    return dict(status=outcome, transaction_id=journal['transaction_id'])


def apply_upgrade(project, plan, approval):
    store = _control(project)
    require(approval.get('plan_hash') == plan.get('plan_hash') and
            all(isinstance(approval.get(k), str) and approval[k].strip()
                for k in ('message_ref', 'user_text')), 'Explicit approval of this preview is required')
    with store.locked():
        path = store.safe(upgrade_journal(store.project))
        require(isinstance(plan.get('plan_hash'), str) and re.fullmatch(r'[a-f0-9]{64}', plan['plan_hash']),
                'Invalid upgrade plan hash')
        expected_hash = digest(encode({key: value for key, value in plan.items() if key != 'plan_hash'}))
        require(expected_hash == plan['plan_hash'], 'Upgrade plan content changed')
        completed = store.safe(path.parent / plan['plan_hash'] / 'journal.json')
        if completed.is_file() and not store.upgrade_pending():
            prior = read_json(completed)
            if prior['status'] == 'committed':
                require(read_json(store.safe(completed.with_name('receipt.json'))) ==
                        {'journal_sha256': _identity(prior), 'outcome': 'committed'},
                        'Upgrade completion receipt changed')
                store.catalog_baseline()
                return dict(status='committed', transaction_id=plan['plan_hash'], already_committed=True)
        if path.exists():
            previous = read_json(path)
            require(previous['status'] == 'rolled_back' or previous['status'] == 'committed' and plan.get('mode') in ('bind', 'append'),
                    'Recover existing upgrade before another apply')
        current = prepare_upgrade(store.project, plan.get('bindings'), recorded_project=plan.get('recorded_project'),
                                  keep_early=plan.get('keep_early', False))
        require(current == plan and (current['sources'] or plan.get('mode') == 'bind'),
                'Upgrade preview changed or no supported sources')
        allowed_issues = {'unsupported_unit_archive'}
        if plan.get('mode') == 'append':
            allowed_issues.add('already_current')
        require(all(issue['reason'] in allowed_issues for issue in plan['issues']),
                'Unsupported or already-upgraded active archive')
        outputs, records = (_binding_outputs(store, plan) if plan.get('mode') == 'bind'
                            else _outputs(store.project, plan))
        base = path.parent / plan['plan_hash']
        operations = []
        for index, (relative, data) in enumerate(outputs.items()):
            old = store.safe(store.root / relative)
            before = old.read_bytes() if old.is_file() else None
            if plan.get('mode') == 'append' and relative not in (
                    '项目目录.md', '.状态/catalog.json', '.状态/project-baseline.json'):
                require(before is None or before == data, f'Imported archive entry would overwrite existing data: {relative}')
            for key, payload in (('before', before), ('after', data)):
                if payload is not None:
                    store.write(base / key / str(index), payload)
            operations.append(dict(index=index, target=relative,
                                   before=digest(before) if before is not None else None,
                                   after=digest(data) if data is not None else None))
        if (base / 'receipt.json').is_file():
            prior = read_json(store.safe(base / 'journal.json'))
            require(prior['status'] == 'rolled_back', 'Existing upgrade receipt prevents reusing its snapshots')
            store.safe(base / 'receipt.json').unlink()
        journal = dict(schema_version='archive-upgrade-1', status='pending',
                       transaction_id=plan['plan_hash'], approval=approval, operations=operations,
                       retire={Path(row['relative_path']).relative_to(EARLY).as_posix(): row['sha256']
                               for row in plan['inventory'] if row['format'] == 'unit-3.0'})
        store.write(path, encode(journal))
        return dict(_run_transaction(store, journal, 'complete'), imported=len(records))


def recover_upgrade(project, transaction_id, mode):
    store = _control(project)
    require(mode in ('complete', 'rollback'), 'Invalid recovery direction')
    with store.locked():
        path = store.safe(upgrade_journal(store.project))
        journal = read_json(path)
        require(journal['transaction_id'] == transaction_id, 'Wrong upgrade transaction')
        require(journal['status'] == 'pending', 'Upgrade transaction already finished')
        return _run_transaction(store, journal, mode)


def load_imported_predecessor(store):
    state = store.load()
    ident = state.get('imported_handover') if state else None
    require(isinstance(ident, str) and re.fullmatch(r'legacy-[a-f0-9]{40}', ident),
            'Imported predecessor identity is missing')
    value, _ = store.catalog_baseline()
    unit = next((item for item in value.get('legacy_units', [])
                 if item['unit_id'] == ident and item['thread_id'] == store.thread), None)
    row = read_json(store.safe(store.root / f'{UPGRADE}/记录/{ident}.json'))
    require(unit is not None and row['thread_id'] == store.thread and row['import_id'] == ident
            and row['cutoff_ref'] == (unit['coverage_end'] if unit['coverage_end'] != 'unknown' else None)
            and row['sha256'] == unit['sha256']
            and _observe(store, unit['path']) == unit['sha256'], 'Imported predecessor does not match catalog')
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True, type=Path)
    subs = parser.add_subparsers(dest='operation', required=True)
    preview = subs.add_parser('preview')
    preview.add_argument('--bindings-file', type=Path)
    preview.add_argument('--keep-early', action='store_true',
                         help='Convert the legacy stage archive and keep the separate early archive in place')
    preview.add_argument('--copied-from', type=Path, help='Original host of an isolated archive copy')
    apply = subs.add_parser('apply')
    apply.add_argument('--plan-file', required=True, type=Path)
    apply.add_argument('--approval-file', required=True, type=Path)
    recover = subs.add_parser('recover')
    recover.add_argument('--transaction', required=True)
    recover.add_argument('--mode', required=True, choices=('complete', 'rollback'))
    subs.add_parser('status')
    args = parser.parse_args(argv)
    try:
        if args.operation == 'preview':
            result = prepare_upgrade(args.project, read_json(args.bindings_file) if args.bindings_file else None,
                                     recorded_project=args.copied_from, keep_early=args.keep_early)
        elif args.operation == 'apply':
            result = apply_upgrade(args.project, read_json(args.plan_file), read_json(args.approval_file))
        elif args.operation == 'recover':
            result = recover_upgrade(args.project, args.transaction, args.mode)
        else:
            journal = upgrade_journal(args.project)
            result = {'status': read_json(journal)['status'] if journal.is_file() else 'idle'}
        print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    except (StoreError, ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(getattr(exc, 'code', 3), f'{exc}\n')


if __name__ == '__main__':
    main()
