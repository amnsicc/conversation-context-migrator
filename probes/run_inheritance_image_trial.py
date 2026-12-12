"""SYNTHETIC normal-task CLI trial; no external services."""
from pathlib import Path
import json
import subprocess
import sys

scripts = Path.cwd() / 'skill/context-scroll/scripts'
sys.path.insert(0, str(scripts))
sys.path.insert(0, str(Path.cwd() / 'tests'))
from s2_fixture import A, D, material, read, request
from store import Store, encode, digest

root = Path(sys.argv[1]).resolve()
root.mkdir()
source, receiver = root / 'A', root / 'B'
source.mkdir()
receiver.mkdir()
store = Store(str(source), A)


def save(name, value):
    path = root / name
    path.write_bytes(encode(value) if not isinstance(value,str) else value.encode())
    return str(path)


def call(label, action, *flags, expected=0):
    argv = [sys.executable, '-B', str(scripts/'inheritance.py'), '--project', str(receiver), '--thread', D,
            action, *map(str,flags)]
    result = subprocess.run(argv,capture_output=True)
    save(label+'.command.json',dict(argv=argv,cwd=str(Path.cwd()),exit=result.returncode,type='SYNTHETIC'))
    (root/(label+'.out')).write_bytes(result.stdout)
    (root/(label+'.err')).write_bytes(result.stderr)
    assert result.returncode == expected, (label,result.stdout,result.stderr)
    return json.loads(result.stdout)


coverage = dict(unit_model='incremental_v1', start='SYNTHETIC:U1',end='SYNTHETIC:U5',
    previous_successful_anchor=None, previous_unit_id=None, previous_compaction=None, original_visibility='SYNTHETIC')
batch = store.execute('begin',coverage_file=save('coverage.json',coverage))['batch_id']
from base64 import b64decode
img=source/'diagram.png'
img.write_bytes(b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='))
cards = [dict(material(source,'M01','v1','SYNTHETIC image metadata'),
              source_path=str(img), sha256=digest(img.read_bytes()),bytes=img.stat().st_size,
              media_type=None),
         dict(material(source,'M03','v1','SYNTHETIC correctly registered image'),
              source_path=str(img.with_name('known.png')), sha256=digest(img.read_bytes()), bytes=img.stat().st_size,
              media_type='image/png')]
img.with_name('known.png').write_bytes(img.read_bytes())
meta=dict(chat=dict(title='归档方案',summary='A完成归档',keywords=['核对'],tags=['A']),
          stage=dict(summary='核对方案',tags=['核对']),handover=dict(summary='可借鉴的方法',tags=['A']),
          materials=cards,material_ids=['M01','M03'],topic_handling=[],source_refs=['SYNTHETIC:U1'])
store.execute('save-candidate',batch=batch,stage=save('stage.md','SYNTHETIC 归档完成'),
    handover=save('handover.md','先核对列名再去重。\nSYNTHETIC 未选内部附录。\n'),metadata=save('meta.json',meta))
candidate=store.execute('prepare-publication',batch=batch)['candidates']
for role in ('stage','handover'):
    review = dict(thread_id=A,batch_id=batch,content_hash=candidate['content_hash'],role=role,
        reviewer_id='SYNTHETIC-'+role,message_ref='SYNTHETIC:setup',verdict='pass',summary='SYNTHETIC',
        covered_artifacts=[dict(artifact_id=x['artifact_id'],sha256=x['sha256'])
            for x in candidate['publication_plan']['artifacts'] if x['semantic_owner']==role])
    store.execute('record-review',batch=batch,review_file=save(role+'.json',review))
approval = dict(thread_id=A,batch_id=batch,content_hash=candidate['content_hash'],scope='both',
    decision='approve',message_ref='SYNTHETIC:setup',user_text='SYNTHETIC setup only')
store.execute('record-approval',batch=batch,approval_file=save('approval.json',approval))
store.execute('publish',batch=batch)
snapshot = {str(p):digest(p.read_bytes()) for p in source.rglob('*') if p.is_file()}
site = root/'preflight'
q = request(receiver,store.home/'接手单元.md',intent='SYNTHETIC 为B借鉴A的核对步骤')
context = save('context.json',dict(q['context'],intent=q['intent']))
start = call('discover','discover','--request-file',save('request.json',q),'--output',site)
cursor = start['first_cursor']
counter = 0
while cursor:
    page=call(f'page-{counter}','page','--preflight',site,'--cursor',cursor)
    assert '未选内部附录' not in str(page)
    ack=dict(preflight_hash=page['preflight_hash'],page_id=page['page_id'],processed=True,instruction_ref='SYNTHETIC:ack')
    call(f'ack-{counter}','ack-page','--preflight',site,'--receipt-file',save(f'ack-{counter}.json',ack))
    cursor=page['next_cursor']
    counter+=1
key=json.loads((site/'preflight.json').read_bytes())['frozen']['discovery']['entry_ids'][0]
q['profile']['image_rule']={'method':'tile_interval','basis':'window','tile_size':32,
                           'base_lower':10,'base_upper':10,'tile_lower':5,'tile_upper':5}
q['profile']['image_rule_basis']='SYNTHETIC image window rule'
site=root/'images'
start=call('image-discover','discover','--request-file',save('image-request.json',q),'--output',site)
cursor=start['first_cursor']
while cursor:
    page=call('image-page-'+cursor.split(':')[-1],'page','--preflight',site,'--cursor',cursor)
    call('image-ack-'+cursor.split(':')[-1],'ack-page','--preflight',site,'--receipt-file',
         save('image-ack-'+cursor.split(':')[-1]+'.json',dict(preflight_hash=page['preflight_hash'],
         page_id=page['page_id'],processed=True,instruction_ref='SYNTHETIC:ack')))
    cursor=page['next_cursor']
opt=dict(mode='image',range=dict(kind='full'))
ids=['material:M01:v1','material:M03:v1']
tier=dict(unit_reads=[read(key,'lines',start=1,end=1)],material_entries=[
    dict(item_id=item,read_option=opt,decision='read',reason='SYNTHETIC image reference') for item in ids])
proposal=dict(preflight_hash=start['preflight_hash'],tiers=dict.fromkeys(('conservative','recommended','sufficient'),tier))
tiers=call('tiers','tiers','--preflight',site,'--tiers-file',save('tiers.json',proposal))
choice=dict(preflight_hash=start['preflight_hash'],tiers_hash=tiers['tiers_hash'],tier='recommended',
            instruction_ref='SYNTHETIC:images',user_text='SYNTHETIC approve both images')
plan=call('select','select','--preflight',site,'--selection-file',save('choice.json',choice),'--context-file',context)
assert plan['status']=='planned'
for idx,(mid,card) in enumerate(zip(ids,cards)):
    ticket=call(f'tool-{idx}','read','--preflight',site,'--selection',plan['selection_id'],'--item',mid,'--context-file',context)
    assert ticket['status']=='tool_required' and 'text' not in ticket
    event=f'SYNTHETIC-image-{idx}'
    assert not Store(str(receiver),D).event_path(event).exists()
    incomplete=dict(message_ref=choice['instruction_ref'],user_text=choice['user_text'])
    call(f'plan-only-{idx}','record-read','--receipt-file',ticket['receipt_file'],'--event-id',event,
         '--instruction-file',save(f'plan-only-{idx}.json',incomplete),expected=3)
    assert not Store(str(receiver),D).event_path(event).exists()
    payload=root/f'tool-payload-{idx}.png'
    payload.write_bytes(Path(card['source_path']).read_bytes())
    instruction=dict(message_ref=choice['instruction_ref'],user_text=choice['user_text'],complete=True,
        delivered_hash=digest(payload.read_bytes()),end_token=ticket['z_end_token'],
        origin_agent='SYNTHETIC-reader',tool_ref=f'SYNTHETIC:tool-output-{idx}',payload_path=str(payload),actual_range=opt['range'])
    result=call(f'record-image-{idx}','record-read','--receipt-file',ticket['receipt_file'],'--event-id',event,
                '--instruction-file',save(f'confirm-image-{idx}.json',instruction))
    path=Store(str(receiver),D).event_path(event)
    assert result['status']=='recorded' and not result['already_recorded']
    before=path.read_bytes()
    event_body=json.loads(before)
    assert event_body['read_mode']=='direct_image' and event_body['actual_range']==opt['range']
    assert event_body['delivered_hash']==event_body['source_sha256']==card['sha256']
    assert event_body['material_version']==dict(material_id=card['material_id'],version_id='v1')
    assert event_body['tool_ref']==instruction['tool_ref']
    replay=call(f'replay-image-{idx}','record-read','--receipt-file',ticket['receipt_file'],'--event-id',event,
                '--instruction-file',root/f'confirm-image-{idx}.json')
    assert replay['already_recorded'] and path.read_bytes()==before
    print('SYNTHETIC image registration',idx,result.get('status'),result.get('error'))

archive=receiver/'上下文维护'
events=list(archive.glob('*/.继承/events/*.json'))
assert len(events)==2
catalog=json.loads((archive/'.状态/catalog.json').read_bytes())
assert len(catalog['edges'])==1 and len(catalog['edges'][0]['event_refs'])==2
assert snapshot=={str(p):digest(p.read_bytes()) for p in source.rglob('*') if p.is_file()}
print('SYNTHETIC both media types recorded exactly once; plans alone blocked; source unchanged')
