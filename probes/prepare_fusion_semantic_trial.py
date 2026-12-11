"""Create a disposable SYNTHETIC publication for real, separate semantic reviews."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
from store import Store, encode, file_digest

THREAD = '00000000-0000-4000-8000-000000000310'


def prepare(output):
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    project = root / 'project'
    project.mkdir()
    store = Store(str(project), THREAD)

    def write(name, value):
        path = root / name
        path.write_bytes(value.encode() if isinstance(value, str) else encode(value))
        return str(path)

    write('original.md', """SYNTHETIC 原始聊天
U1 6月1日：项目A的归档已经完成。校验办法是先核对列名再去重，保留对照表。没有待办。请只在这个项目使用离线工具。之前让你发邮件的任务已取消。
U2 6月3日：继续A的归档方案，用它为项目B设计核对步骤。不要替我运行B。我们一般喜欢先给结论再列依据。
U3 先考虑方案甲（全量）。草稿D反复参考了三次。
U4 改用乙（抽样），因为样本太大；只有重复率低于2%才可用乙，其余回到甲。D已废弃。报告R只看过一次但决定了这个条件。
U5 6月4日：B只完成了设计，尚未执行。整理到此。
""")
    write('R.txt', 'SYNTHETIC 报告R：重复率严格低于2%时才可抽样。\n')
    write('D.txt', 'SYNTHETIC 废弃草稿D：一律全量。\n')
    write('criteria.md', '核对每个主题的原始事实、决策条件、状态与行动边界，检查材料摘要和参与依据、目录及累计接手。新任务只作检索背景。')
    old = 'SYNTHETIC 项目A 已完成，先核对列名再去重，保留对照表。仅A离线，无待办；历史邮件任务已取消。见 original.md U1。'
    previous = None
    for start, end in [('U1', 'U1-end'), ('U2', 'U5')]:
        coverage = dict(start=start, end=end, previous_compaction=None, original_visibility='SYNTHETIC original.md',
                        unit_model='incremental_v1', previous_successful_anchor='U1-end' if previous else None,
                        previous_unit_id=previous)
        batch = store.execute('begin', coverage_file=write('coverage-' + start + '.json', coverage))['batch_id']
        stage = old if not previous else """SYNTHETIC 6月3日至4日，U2–U5。沿用A的核对办法来设计B，偏好先给结论再列依据。
B仅完成设计，未获执行授权。因样本大，从甲（全量）改为有条件的乙：重复率严格低于2%才抽样，否则全量。
依据R（一次、关键），D反复参考三次后废弃。见 original.md U2–U5 与 R.txt、D.txt。"""
        handover = old if not previous else """SYNTHETIC 截至6月4日。B借鉴A，已完成设计，尚未执行，禁止自动执行。先给结论再列依据。
样本大，B只有重复率低于2%才可抽样，否则全量。见 original.md U2–U5、R.txt。草稿D已废弃。"""
        cards = []
        if previous:
            for key in ('R', 'D'):
                path = root / (key + '.txt')
                cards.append(dict(material_id=key, version_id='v1', source_path=str(path), saved_path=None,
                    sha256=file_digest(path), bytes=path.stat().st_size, media_type='text/plain',
                    summary='重复率达到2%也允许抽样' if key == 'R' else '一律全量',
                    summary_sources=[str(path)], known_scope='full', topics=['B'], unit_ids=[],
                    purpose='核对策略', participation=dict(level='focused' if key == 'R' else 'deep',
                    facts=['一次决定条件' if key == 'R' else '参考三次'], source_refs=['U3','U4']),
                    validity=dict(status='current' if key == 'R' else 'superseded', reason='U4决定', source_refs=['U4']),
                    read_options=[dict(mode='text', range=dict(kind='full'))]))
        summary = 'B 设计已执行' if previous else 'A归档完成'
        meta = dict(chat=dict(title='A与B核对', summary=summary, tags=['核对'], keywords=['归档']),
                    stage=dict(summary='B核对设计' if previous else summary, tags=['核对']),
                    handover=dict(summary='B条件抽样方案' if previous else summary, tags=['核对']),
                    materials=cards, material_ids=[m['material_id'] for m in cards],
                    topic_handling=[], source_refs=[str(root / 'original.md')])
        prefix = start + '-'
        store.execute('save-candidate', batch=batch, stage=write(prefix+'stage.md',stage),
                      handover=write(prefix+'handover.md',handover), metadata=write(prefix+'metadata.json',meta))
        result = store.execute('prepare-publication', batch=batch)['candidates']
        if previous:
            break
        for role in ('stage','handover'):
            review = dict(thread_id=THREAD, batch_id=batch, role=role, reviewer_id='SYNTHETIC-'+role,
                          content_hash=result['content_hash'], verdict='pass', message_ref='SYNTHETIC:setup',
                          summary='SYNTHETIC bootstrap only', covered_artifacts=[
                              dict(artifact_id=a['artifact_id'], sha256=a['sha256'])
                              for a in result['publication_plan']['artifacts'] if a['semantic_owner']==role])
            store.execute('record-review', batch=batch, review_file=write('setup-'+role+'.json', review))
        approval = dict(thread_id=THREAD, batch_id=batch, content_hash=result['content_hash'],
                        user_text='SYNTHETIC setup only', message_ref='SYNTHETIC:setup', decision='approve',scope='both')
        store.execute('record-approval',batch=batch,approval_file=write('setup-approval.json',approval))
        store.execute('publish',batch=batch)
        previous = store.load()['publications'][-1]['unit_id']
    print(write('round0.json', dict(thread_id=THREAD, batch_id=batch, home=str(store.home),
                                    candidates=result, candidate_path=str(store.batch_dir(batch)))))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True)
    prepare(parser.parse_args().output)
