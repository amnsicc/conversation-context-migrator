"""Prepare two content batches. Business material is a declared demonstration fixture."""
import argparse
import json
from pathlib import Path
import sys
import uuid

SCRIPTS = Path(__file__).resolve().parents[1]/'skill/context-scroll/scripts'
sys.path.insert(0, str(SCRIPTS))
from store import Store, encode


def main():
    p = argparse.ArgumentParser(description=__doc__); p.add_argument('--output', type=Path, required=True)
    args = p.parse_args(); root = args.output.resolve(); root.mkdir(parents=True, exist_ok=False)
    project = root/'project'; project.mkdir(); thread = str(uuid.uuid4()); store = Store(str(project), thread)
    source1 = '''# 演示业务原材料 第一批
SYNTHETIC业务场景，用来检验真实检查官的阅读效果。
U1 我们只讨论本地读书笔记工具，不编写代码。第一版支持录入、检索、Markdown导出。
U2 本轮不引入云同步，这是已确定约束。文件保留在本机。
U3 后续可以研究标签推荐，但这只是建议，尚未采纳。
U4 当前未开发、未测试业务程序。下一步先讨论检索范围。
'''
    source2 = '''# 演示业务原材料 第二批
SYNTHETIC业务场景，承接第一批。
U5 我修改第一版范围，Markdown导出移到第二版，第一版先做本地录入和检索。
U6 检索只覆盖标题和用户填写的正文，暂不做PDF全文索引。
U7 云同步仍不引入，标签推荐继续只是建议。仍然只讨论方案，不写代码。
U8 下一步列出第一版验收情景，导出实现排在第二版。
'''
    units = [
        ('01', source1,
         '# 阶段单元 第一批\n\n本稿源于演示原材料U1—U4，SYNTHETIC业务内容。\n\n## T01 范围与决定\n\n第一版讨论本地录入、检索及Markdown导出。用户U2确定本轮不引入云同步，数据留在本机。\n\n## T02 提案与进度\n\nU3提出标签推荐，尚未采纳。尚未开发或测试业务程序。下一步按U4讨论检索范围。\n\n## 来源与前驱\n\n首次整理，无正式前驱。直接原文在source-01.md，当前发布状态以批次记录为准。\n',
         '# 接手单元 第一批\n\nSYNTHETIC演示业务。当前只讨论本地读书笔记方案。\n\n## T01 当前方案\n\n第一版范围为本地录入、检索及Markdown导出。U2确定本轮不引入云同步，数据留在本机。\n\n## T02 进度和待定\n\n尚未开发、尚未业务测试。标签推荐是U3的建议，未采纳。下一步按U4讨论检索范围，不能直接开始写代码。\n\n## 来源\n\n演示原文source-01.md的U1—U4。当前状态以批次记录为准。\n'),
        ('02', source2,
         '# 阶段单元 第二批\n\nSYNTHETIC演示业务，直接原文U5—U8。\n\n## T01 范围纠正\n\nU5把第一批的Markdown导出从第一版移到第二版，第一版仅本地录入和检索。U6将检索限定为标题与用户正文，暂不做PDF全文索引。\n\n## T02 延续与下一步\n\nU7延续本轮不引入云同步、只讨论方案不写代码。标签推荐仍是未采纳建议。U8要求下一步列第一版验收情景。业务程序未开发、未测试。\n\n## 关系与来源\n\n替代第一批T01中的第一版导出范围，补充检索边界，延续其余有效约束。原文source-02.md，历史参考source-01.md。当前发布状态以批次记录为准。\n',
         '# 接手单元 第二批\n\nSYNTHETIC演示业务。目标是先明确本地读书笔记第一版。\n\n## T01 当前有效方案\n\n第一版仅本地录入与检索。检索只覆盖标题与用户正文，暂不做PDF全文索引。本轮不引入云同步，数据留本机。Markdown导出已由U5移至第二版，修正第一批范围。\n\n## T02 工作边界和下一步\n\n用户只授权讨论方案，尚未写代码或业务测试。标签推荐仍是未采纳建议。下一步按U8列第一版验收情景，不启动导出实现。\n\n## 来源与追溯\n\n直接依据source-02.md的U5—U8，旧约束可回查source-01.md的U1—U4与第一批阶段。当前发布状态以批次记录为准。\n')]
    manifest = {'scope': 'SYNTHETIC business material, actual independent content review to follow; no human approval',
                'project': str(project), 'thread_id': thread, 'batches': []}
    # Candidate 2 is prepared in its own disposable chat because candidate 1 has
    # no human approval. The separate program trial exercises actual cross-batch publishing.
    for number, source, stage, handover in units:
        target = root/number; target.mkdir(); (target/('source-'+number+'.md')).write_text(source,encoding='utf-8')
        (target/'stage.md').write_text(stage,encoding='utf-8'); (target/'handover.md').write_text(handover,encoding='utf-8')
        coverage = {'start': 'SYNTHETIC:U1' if number=='01' else 'SYNTHETIC:U5',
                    'end': 'SYNTHETIC:U4' if number=='01' else 'SYNTHETIC:U8', 'previous_compaction': None,
                    'original_visibility': 'Complete demonstration fixture, not an actual recovered raw conversation'}
        (target/'coverage.json').write_bytes(encode(coverage))
        chat = store if number=='01' else Store(str(project), str(uuid.uuid4()))
        batch = chat.execute('begin', coverage_file=str(target/'coverage.json'))['batch_id']
        for source_file in (root/'01/source-01.md', root/'02/source-02.md'):
            if source_file.exists():
                chat.execute('save-material',batch=batch,source=str(source_file),purpose='SYNTHETIC raw demo source')
        chat.execute('save-candidate',batch=batch,stage=str(target/'stage.md'),handover=str(target/'handover.md'))
        chat.execute('prepare-publication',batch=batch)
        state = chat.load()
        manifest['batches'].append({'number':number, 'thread_id':chat.thread, 'batch_id':batch,
            'content_hash':state['candidates']['content_hash'], 'candidate':str(chat.batch_dir(batch)),
            'sources':str(root/number), 'raw_stage':str(target/'stage.md'), 'raw_handover':str(target/'handover.md')})
    (root/'trial.json').write_bytes(encode(manifest))
    print(json.dumps(manifest,ensure_ascii=False))

if __name__ == '__main__':
    main()
