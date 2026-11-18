"""Two real filesystem publications using explicitly SYNTHETIC program approvals."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'skill/context-scroll/scripts'))
from store import Store, encode, read_json


def main():
    p = argparse.ArgumentParser(description=__doc__); p.add_argument('--output', type=Path, required=True)
    args = p.parse_args(); root = args.output.resolve(); root.mkdir(parents=True, exist_ok=False)
    project = root/'project'; project.mkdir(); thread = str(uuid.uuid4()); store = Store(str(project),thread)
    operations = []
    def call(op, **kwargs):
        value = store.execute(op, **kwargs)
        operations.append({'operation':op, 'arguments':kwargs, 'result':value})
        (root/'operations.json').write_bytes(encode({'scope':'SYNTHETIC program reports/approval', 'steps':operations}))
        return value
    original = root/'original-document.md'; original.write_text('SYNTHETIC source A originally part of first release',encoding='utf-8')
    coverage = root/'coverage.json'; saved_material = None; first_stage = None
    publications = []
    for number in (1,2):
        coverage.write_bytes(encode({'start':f'SYNTHETIC:phase-{number}:start', 'end':f'SYNTHETIC:phase-{number}:end',
            'previous_compaction':None if number==1 else 'SYNTHETIC boundary after first release',
            'original_visibility':'SYNTHETIC explicit program source', 'mode':'first_visible' if number==1 else 'continuous'}))
        batch = call('begin',coverage_file=str(coverage))['batch_id']
        if number==1:
            call('save-material',batch=batch,source=str(original),purpose='SYNTHETIC source durable copy')
            saved_material = store.materials(store.load())['items'][0]['saved_path']
        else:
            # Each batch binds the retained material into its own approved collection.
            call('save-material',batch=batch,source=str(store.home/saved_material),purpose='SYNTHETIC retained source after original moved')
        material = store.materials(store.load())['items'][0]['saved_path']
        stage = root/f'stage-{number}.md'; hand = root/f'hand-{number}.md'
        state_text = '第一版包括Markdown导出。' if number==1 else '本阶段纠正第一批，将Markdown导出移到第二版。'
        stage.write_text(f'# 阶段{number}\n\nSYNTHETIC程序场景。{state_text}\n\n[材料](../../{material})\n',encoding='utf-8')
        hand.write_text('# 当前接手\n\nSYNTHETIC程序场景。'+('第一版包括Markdown导出。' if number==1 else '第一版仅录入和检索，导出在第二版。')+
                        f'仍要求本地保存，不引入云同步。\n\n[材料](../../{material})\n',encoding='utf-8')
        call('save-candidate',batch=batch,stage=str(stage),handover=str(hand)); call('prepare-publication',batch=batch)
        state = store.load(); common = {'thread_id':thread,'batch_id':batch,'content_hash':state['candidates']['content_hash'],
                                       'message_ref':'SYNTHETIC:program-evidence'}
        expected = {role:(store.home/item['path']).read_bytes() for role,item in state['publication_plan']['outputs'].items()}
        for role in ('stage','handover'):
            path = root/f'{number}-{role}-report.json'; path.write_bytes(encode({**common,'role':role,'reviewer_id':'SYNTHETIC:'+role,
                'verdict':'pass','summary':'SYNTHETIC mechanical fixture, not actual content acceptance'}))
            call('record-review',batch=batch,review_file=str(path))
        approval = root/f'{number}-approval.json'; approval.write_bytes(encode({**common,'decision':'approve','scope':'both',
                                      'user_text':'SYNTHETIC ONLY, not human content approval'}))
        call('record-approval',batch=batch,approval_file=str(approval)); call('publish',batch=batch)
        assert call('publish',batch=batch)['already_published'] is True
        assert (store.home/f'阶段单元/阶段-{number:03d}.md').read_bytes()==expected['stage']
        assert (store.home/'接手单元.md').read_bytes()==expected['handover']
        if number==1:
            first_stage = expected['stage']; original.rename(root/'moved-original.md')
        else:
            assert (store.home/'阶段单元/阶段-001.md').read_bytes()==first_stage
            assert '导出在第二版' in (store.home/'接手单元.md').read_text(encoding='utf-8')
            assert not original.exists() and (store.home/material).is_file()
        publications.append({'number':number,'batch':batch,'state':call('status'),
            'published_stage_sha256':hashlib.sha256(expected['stage']).hexdigest()})
    summary = {'scope':'SYNTHETIC program approval and reports; actual two-batch publishing/files/move',
        'thread_id':thread,'project':str(project),'batches':publications,'phase_number':store.load()['phase_number'],
        'old_stage_retained':True,'new_handover_updated':True,'material_available_after_original_move':True,
        'approved_bytes_equal':True,'human_content_release_claimed':False}
    assert summary['phase_number']==2
    (root/'summary.json').write_bytes(encode(summary)); print(json.dumps(summary,ensure_ascii=False))


if __name__ == '__main__':
    main()
