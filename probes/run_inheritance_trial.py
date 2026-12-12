"""SYNTHETIC integration through the storage and inheritance public commands."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'skill/context-scroll/scripts'
sys.path[:0] = [str(SCRIPTS), str(ROOT / 'tests')]
from inheritance import record_read
from s2_fixture import A, B, C, D, material, read, request
from store import Store, digest, encode


def trial(output):
    output.mkdir(parents=True, exist_ok=False)

    def save(relative, value):
        path = output / relative
        path.write_bytes(value.encode() if isinstance(value, str) else encode(value))
        return str(path)

    def call(label, host, script, action, *flags, expected=0):
        argv = [sys.executable, '-B', str(SCRIPTS / (script + '.py')), '--project',
                str(host.project), '--thread', host.thread, action, *map(str, flags)]
        result = subprocess.run(argv, cwd=ROOT, capture_output=True)
        save(label+'.command.json', dict(argv=argv, cwd=str(ROOT), exit=result.returncode, type='SYNTHETIC'))
        (output/(label+'.out')).write_bytes(result.stdout)
        (output/(label+'.err')).write_bytes(result.stderr)
        assert result.returncode == expected, (label, result.stdout, result.stderr)
        return json.loads(result.stdout)

    def host(name, thread):
        folder = output / name
        folder.mkdir(exist_ok=True)
        return Store(str(folder), thread)

    def publish(label, store, cards=()):
        previous = store.load()
        coverage = dict(unit_model='incremental_v1', start=label+'-start', end=label+'-end',
                        previous_successful_anchor=previous['published_anchor'] if previous else None,
                        previous_unit_id=previous['publications'][-1]['unit_id'] if previous else None,
                        previous_compaction=None, original_visibility='SYNTHETIC')
        begin = call(label+'-begin', store, 'store', 'begin', '--coverage-file', save(label+'-coverage.json', coverage))
        batch = begin['batch_id']
        metadata = dict(chat=dict(title=label,summary='SYNTHETIC '+label,keywords=['核对'],tags=['项目']),
                        stage=dict(summary=label,tags=[]),handover=dict(summary=label,tags=[]),
                        materials=list(cards),material_ids=[c['material_id'] for c in cards],
                        topic_handling=[],source_refs=['SYNTHETIC:input'])
        call(label+'-draft',store,'store','save-candidate','--batch',batch,
             '--stage',save(label+'-stage.md','SYNTHETIC '+label+' 完成核对。\n'),
             '--handover',save(label+'-handover.md','SYNTHETIC '+label+' 先核对列名。\n未选附录。\n'),
             '--metadata',save(label+'-metadata.json',metadata))
        prepared = call(label+'-prepare',store,'store','prepare-publication','--batch',batch)['candidates']
        common = dict(thread_id=store.thread,batch_id=batch,content_hash=prepared['content_hash'],
                      message_ref='SYNTHETIC:fixture')
        for role in ('stage','handover'):
            review = dict(common, role=role, reviewer_id='SYNTHETIC-'+role, verdict='pass', summary='SYNTHETIC',
                          covered_artifacts=[dict(artifact_id=a['artifact_id'],sha256=a['sha256'])
                              for a in prepared['publication_plan']['artifacts'] if a['semantic_owner']==role])
            call(label+'-review-'+role,store,'store','record-review','--batch',batch,
                 '--review-file',save(label+'-review-'+role+'.json',review))
        call(label+'-approval',store,'store','record-approval','--batch',batch,'--approval-file',
             save(label+'-approval.json',dict(common,scope='both',decision='approve',user_text='SYNTHETIC 放行试验')))
        call(label+'-publish',store,'store','publish','--batch',batch)
        for artifact in prepared['publication_plan']['artifacts']:
            if artifact['target']:
                assert digest((store.root/artifact['target']).read_bytes()) == artifact['sha256']

    def hashes(folder):
        return {p.relative_to(folder).as_posix(): digest(p.read_bytes()) for p in folder.rglob('*')
                if p.is_file() and not p.name.endswith('.lock')}

    a, b, c, isolated = host('A',A), host('B',B), host('C',C), host('C',D)
    publish('a1',a)
    first = a.home/'蒸馏单元/蒸馏-001.md'
    original_first = first.read_bytes()
    old_a = (a.home/'接手单元.md').read_bytes()
    cards = [material(b.project,'M01','v1','SYNTHETIC 待排除旧稿'),
             material(b.project,'M03','v1','SYNTHETIC 已核对材料')]
    publish('b1',b,cards)
    publish('c1',c)
    publish('isolated',isolated)

    def choose(label, receiver, sender, *, extend=False, unknown=False):
        site = output / (label+'-site')
        q = request(receiver.project,sender.home/'接手单元.md',project_roots=[str(c.project)],
                    intent='SYNTHETIC 复用归档方法')
        q['host_thread'] = q['context']['thread_id'] = receiver.thread
        if unknown:
            q['profile'].pop('text_byte_bound_basis')
        context = save(label+'-context.json',q['context'])
        overview = call(label+'-discover',receiver,'inheritance','discover','--request-file',
                        save(label+'-request.json',q),'--output',site)
        cursor, n = overview['first_cursor'],0
        chats = set()
        while cursor:
            page = call(f'{label}-page-{n}',receiver,'inheritance','page','--preflight',site,'--cursor',cursor)
            assert '未选附录' not in str(page)
            chats.update(row['thread_id'] for row in page['chats'])
            ack = dict(preflight_hash=overview['preflight_hash'],page_id=page['page_id'],
                       processed=True,instruction_ref='SYNTHETIC:ack')
            call(f'{label}-ack-{n}',receiver,'inheritance','ack-page','--preflight',site,
                 '--receipt-file',save(f'{label}-ack-{n}.json',ack))
            cursor,n = page['next_cursor'],n+1
        assert {C,D,sender.thread} <= chats
        frozen = json.loads((site/'preflight.json').read_bytes())['frozen']
        entry = frozen['discovery']['entry_ids'][0]
        unit = read(entry,'lines',start=1,end=1)
        entries = [dict(read('material:M01:v1'),decision='read',reason='SYNTHETIC preliminary'),
                   dict(item_id='material:M03:v1',decision='skip',reason='SYNTHETIC preliminary')] if extend else []
        tiers=dict.fromkeys(('conservative','recommended','sufficient'),dict(unit_reads=[unit],material_entries=entries))
        proposal = dict(preflight_hash=overview['preflight_hash'],tiers=tiers)
        saved = call(label+'-tiers',receiver,'inheritance','tiers','--preflight',site,
                     '--tiers-file',save(label+'-tiers.json',proposal))
        selection = dict(preflight_hash=overview['preflight_hash'],tiers_hash=saved['tiers_hash'],tier='recommended',
                         instruction_ref='SYNTHETIC:user',user_text='SYNTHETIC 选择推荐档')
        if extend:
            selection.update(add=[read('material:M03:v1')], remove=[dict(item_id='material:M01:v1')],
                             user_text='SYNTHETIC 推荐档去掉 M01，加入 M03 全文')
        plan = call(label+'-select',receiver,'inheritance','select','--preflight',site,
                    '--selection-file',save(label+'-choice.json',selection),'--context-file',context)
        if unknown:
            assert plan['status']=='needs_decision' and plan['budget']['status']=='unknown'
            return
        assert plan['status']=='planned'
        return site,context,selection,plan,entry

    def deliver(label, receiver, selected, item, expected=0):
        site,context,choice,plan,_ = selected
        value = call(label+'-read',receiver,'inheritance','read','--preflight',site,'--selection',plan['selection_id'],
                     '--item',item,'--context-file',context,expected=expected)
        if expected:
            assert 'text' not in value
            return
        assert value['status']=='awaiting_confirmation' and '未选附录' not in value['text']
        assert value['delivered_hash']==digest(value['text'].encode())
        evidence = dict(message_ref=choice['instruction_ref'],user_text=choice['user_text'],complete=True,
                        delivered_hash=value['delivered_hash'],end_token=value['z_end_token'],
                        origin_agent='SYNTHETIC-reader',tool_ref=str(output/(label+'-read.out')))
        return value, evidence

    def record(label, receiver, delivery, event):
        ticket,evidence = delivery
        return call(label,receiver,'inheritance','record-read','--receipt-file',ticket['receipt_file'],
                    '--event-id',event,'--instruction-file',save(label+'-instruction.json',evidence))

    b_bytes = hashes(b.project)
    from_b = choose('a-from-b',a,b,extend=True)
    first_read = deliver('a-read-b',a,from_b,from_b[-1])
    assert record('a-record-b',a,first_read,'SYNTHETIC-a-b')['status']=='recorded'
    extra = deliver('a-read-m03',a,from_b,'material:M03:v1')
    assert '已核对' in extra[0]['text']
    record('a-record-m03',a,extra,'SYNTHETIC-a-m03')
    assert hashes(b.project)==b_bytes and (a.home/'接手单元.md').read_bytes()==old_a
    choose('unknown',c,a,unknown=True)
    obsolete = choose('b-old-a',b,a)
    publish('a2',a)
    assert first.read_bytes()==original_first and (a.home/'蒸馏单元/蒸馏-002.md').exists()
    assert a.load()['published_anchor']=='a2-end'
    deliver('b-obsolete',b,obsolete,obsolete[-1],expected=3)
    fresh = choose('b-from-a2',b,a)
    a_bytes = hashes(a.project)
    ticket,evidence = deliver('b-read-a2',b,fresh,fresh[-1])
    assert 'a2' in ticket['text']
    original_write = b.write

    def interrupt(path, data):
        if path == b.root/'项目目录.md':
            raise OSError('SYNTHETIC interrupted registration')
        return original_write(path,data)

    event='SYNTHETIC-b-a2'
    with patch.object(b,'write',side_effect=interrupt):
        try:
            record_read(b,ticket['receipt_file'],event,evidence)
        except OSError as exc:
            assert str(exc)=='SYNTHETIC interrupted registration'
            save('fault.json',dict(type='SYNTHETIC',error=str(exc)))
        else:
            raise AssertionError('fault not reached')
    journals = list((b.home/'.继承/transactions').glob('*/journal.json'))
    assert len(journals) == 1
    pending = json.loads(journals[0].read_bytes())
    assert pending['status']=='pending'
    save('pending.json',pending)
    call('b-recover',b,'inheritance','recover-read','--transaction',pending['transaction_ref'],'--mode','complete')
    assert record('b-commit-replay',b,(ticket,evidence),event)['already_recorded']
    assert hashes(a.project)==a_bytes
    catalogs = [json.loads((s.root/'.状态/catalog.json').read_bytes()) for s in (a,b)]
    ab,ba = [cat['edges'][0] for cat in catalogs]
    assert (ab['source_chat_key'],ab['receiver_chat_key'])==(ba['receiver_chat_key'],ba['source_chat_key'])
    assert len(ab['event_refs'])==2 and len(ba['event_refs'])==1
    save('summary.json',dict(type='SYNTHETIC',distillations=2,directions=2,
                           events=3,isolated_candidate=True,unknown_budget_blocked=True,
                           outdated_selection_blocked=True,registration_recovered=True))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    trial(parser.parse_args().output.resolve())
