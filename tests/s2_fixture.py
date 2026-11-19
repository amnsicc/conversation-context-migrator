"""Disposable SYNTHETIC registered metadata and requests."""
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from catalog import chat_key, empty_chat
from store import encode

A = '00000000-0000-4000-8000-000000000101'
B = '00000000-0000-4000-8000-000000000102'
C = '00000000-0000-4000-8000-000000000103'
D = '00000000-0000-4000-8000-000000000104'


def put(project, pid, thread):
    catalog = project / '上下文维护/.状态/catalog.json'
    catalog.parent.mkdir(parents=True, exist_ok=True)
    chat = empty_chat(pid, thread, 'SYNTHETIC')
    chat.update(summary='SYNTHETIC catalog summary', keywords=['keyword'])
    unit = project / '上下文维护' / thread / '接手单元.md'
    unit.parent.mkdir(parents=True)
    unit.write_bytes('SYNTHETIC正文\n## Summary\none\ntwo\nthree\n## Other\nfour\n'.encode())
    chat['handover'] = dict(unit_id='unit-' + pid, path=f'{thread}/接手单元.md', publication_batch='b-test',
                            sha256=sha256(unit.read_bytes()).hexdigest(), coverage_end='SYNTHETIC:stop',
                            summary='SYNTHETIC unit synopsis', tags=['tag'])
    value = dict(schema_version='inheritance-1', revision=1, project_id=pid, project_root=str(project),
                 chats=[chat], materials=[], edges=[], known_projects=[])
    catalog.write_bytes(encode(value))
    return value, catalog, unit


def material(root, mid, version, text):
    path = root / (mid + version + '.txt')
    path.write_bytes(text.encode())
    return dict(material_id=mid, version_id=version, source_path=str(path), saved_path=None,
                sha256=sha256(path.read_bytes()).hexdigest(), bytes=len(path.read_bytes()),
                media_type='text/plain', summary='SYNTHETIC materials', summary_sources=['synthetic:source'],
                known_scope='selected', topics=['test'], unit_ids=[], purpose='SYNTHETIC example',
                participation=dict(level='deep', facts=['SYNTHETIC repeated in historical chat'],
                                   source_refs=['synthetic:usage']),
                validity=dict(status='current', reason='synthetic', source_refs=['synthetic:record']),
                read_options=[], cost_estimates=[])


def edge(src, dest, number):
    a, b = src['chats'][0]['chat_key'], dest['chats'][0]['chat_key']
    dest['edges'].append(dict(source_chat_key=a, receiver_chat_key=b, event_refs=[f'SYNTHETIC-{number}']))
    dest['known_projects'].append(dict(project_id=src['project_id'], root=src['project_root'],
                                       catalog_path=str(Path(src['project_root']) / '上下文维护/.状态/catalog.json'),
                                       source_ref='SYNTHETIC:reference'))


def request(project, unit, **kwargs):
    context = dict(thread_id=D, model='SYNTHETIC-model', observed_ref='SYNTHETIC:observed',
                   observed_at=datetime.now(timezone.utc).isoformat(), freshness='fresh',
                   window_tokens=999999, used_tokens=12, auto_compact_limit=None)
    profile = dict(target_model='SYNTHETIC-model', observation_max_age_seconds=600,
                   metadata_byte_bound_basis='SYNTHETIC assumed byte upper bound',
                   text_byte_bound_basis='SYNTHETIC assumed byte upper bound',
                   wrapper_estimate=dict(lower=0, upper=1000, basis='SYNTHETIC 1000 token wrapper allowance'))
    return dict(dict(host_project=str(project), host_thread=D, entry=str(unit),
                     intent='SYNTHETIC compare', instruction_ref='SYNTHETIC:request',
                     project_roots=[], context=context, profile=profile, reserve_tokens=50), **kwargs)


def read(key, kind='full', **coords):
    return dict(item_id=key, read_option=dict(mode='text', range=dict(kind=kind, **coords)))

