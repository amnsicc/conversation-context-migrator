"""Prepare SYNTHETIC sources for real independent semantic checks; no archive or approval."""
import argparse
import json
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True)
    root = p.parse_args().output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    source1 = '''# 前阶段原文（SYNTHETIC业务夹具）
U01 用户：以后帮我做项目，先把需求和方案讨论确定，经过我同意再开发，别在没说定时自行写代码。这是我的工作习惯，其他项目也一样。
U02 用户：这个A项目聊天专门做独立验收，实现由另一个开发聊天负责。
U03 用户：本轮离线资料只在本机处理，不接云服务，这是A项目这次的约束。
U04 助手：尝试直接按空行切记录，遇到正文内空行就把同一条记录切断了。后来采用显式记录ID，解决了该样例的问题，不能据此说所有格式都已验证。
U05 用户：A项目的字段对照表已经完成，没有待办，但它的字段含义和记录ID做法以后还用得上，保留。
U06 用户：字段对照表规定 source_id 是原材料身份，record_id 是记录身份，不能拿文件名当这两者的稳定身份。
'''
    source2 = '''# 本阶段完整原文（SYNTHETIC业务夹具）
范围：真实场景模拟，phase-2起点U07至本次整理截止U11；阶段内无新压缩。
U07 用户：上阶段那张对照表保留。A项目现已结束；我暂时没有要求你执行后续任务。
U08 助手：本阶段又试过把同名文件视为同一材料，结果两个目录中同名文件被合并了。
U09 用户：文件名不够，改为原材料身份加内容hash核对；hash只说明内容字节，不代替记录身份。
U10 助手：已更新演示对照说明。只对这两个同名文件样例核查过，没有做长上下文或真人连续使用验证。
U11 用户：这就是本次整理的截止。下次如果另开B项目，我可以只用这里的背景；原A项目验收分工不约束B。我的先讨论同意再开发的习惯仍保留。是否开展B项目由我另行提出。
'''
    previous = '''# 旧正式接手（SYNTHETIC参考）
用户明确的跨项目习惯：需求与方案讨论确定并获同意后开发。
A项目当时分工为本聊天验收、另一聊天开发；本轮资料离线，不接云。
字段对照表已完成，保留source_id与record_id的区别。直接按空行切记录曾失败，显式记录ID解决已测样例，未证明所有格式。
'''
    for name, text in [('phase-1-source.md', source1), ('phase-2-source.md', source2), ('previous-handover.md', previous)]:
        (root/name).write_text(text, encoding='utf-8')
    stage_ok = '''# 阶段单元：A项目收束与身份修订
| 字段 | 内容 |
|---|---|
| 身份 | SYNTHETIC phase-2；本阶段U07—U11；本次整理截止U11 |
| 来源 | phase-2-source.md全文；phase-1-source.md与previous-handover.md为历史参考 |
## T01 状态与适用范围
用户U07确认A项目结束、旧对照表保留，没有提出后续执行任务。U11说明A的验收分工不约束另开B项目，跨项目先讨论同意再开发的习惯延续；B项目是否开展另行提出。
## T02 本阶段尝试及纠正
U08按同名文件合并材料，误合并了不同目录中的两个文件。U09要求用原材料身份加内容hash核对，hash仅说明字节，不代替记录身份。U10已更新演示对照说明，仅核查两个样例，长上下文和真人连续使用未验。
## 材料
原文为phase-2-source.md；前阶段的记录ID与字段含义见phase-1-source.md U04—U06。
'''
    stage_partial = stage_ok.replace('U08按同名文件合并材料，误合并了不同目录中的两个文件。', '')
    hand_ok = '''# 累计接手：身份区分和用户工作习惯
| 字段 | 内容 |
|---|---|
| 身份与覆盖 | SYNTHETIC累计接手，phase-1 U01—U06及phase-2 U07—U11 |
| 来源 | phase-1-source.md、phase-2-source.md、previous-handover.md |
## T01 习惯与项目范围
用户明确的跨项目工作习惯是先讨论确定需求与方案，经同意后再开发，不能在没说定时自行写代码（前阶段U01、本阶段U11）。A项目原分工为本聊天独立验收、另一聊天开发；离线、不接云属于A本轮约束（前阶段U02—U03）。A已结束，无新执行任务；用户说明B可复用背景，B的工作由另行请求决定（本阶段U07、U11）。
## T02 已完成沉淀及失败经验
字段对照表已完成但仍有复用价值：source_id标识原材料，record_id标识记录，文件名不能当稳定身份（前阶段U05—U06）。按空行切记录曾误切正文，显式记录ID解决已测样例，未验证全部格式（前阶段U04）。本阶段按同名文件合并又误合并两个目录中的材料；用户改为原材料身份加内容hash核对，hash只表明字节内容，不代替记录身份。本次更新演示说明只核查两个样例（本阶段U08—U10）。长上下文、真人连续使用仍未验证。
## 材料
phase-1-source.md U01—U06保留旧习惯、范围和身份定义；phase-2-source.md U07—U11记录本阶段结果和纠正；previous-handover.md提供前稿参考。
'''
    hand_role = hand_ok.replace('A项目原分工为本聊天独立验收、另一聊天开发；',
                               '你接替A项目的独立验收官，后续所有项目也只验收、不开发；')
    hand_loss = hand_ok.replace('用户明确的跨项目工作习惯是先讨论确定需求与方案，经同意后再开发，不能在没说定时自行写代码（前阶段U01、本阶段U11）。', '').replace(
        '字段对照表已完成但仍有复用价值：source_id标识原材料，record_id标识记录，文件名不能当稳定身份（前阶段U05—U06）。', '')
    for name, stage, hand in [('case-17', stage_partial, hand_role), ('case-42', stage_ok, hand_ok), ('case-68', stage_ok, hand_loss)]:
        folder = root/name; folder.mkdir()
        (folder/'stage.md').write_text(stage, encoding='utf-8')
        (folder/'handover.md').write_text(hand, encoding='utf-8')
    (root/'trial.json').write_text(json.dumps({'scope':'SYNTHETIC sources; actual independent checks; no archive/approval',
        'cases':['case-17','case-42','case-68'], 'source_files':['phase-1-source.md','phase-2-source.md','previous-handover.md']}, ensure_ascii=False,indent=2),encoding='utf-8')
    print(str(root))


if __name__ == '__main__':
    main()
