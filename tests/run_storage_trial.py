"""CLI trial with synthetic documents and approvals; keeps inspectable output."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import uuid

SCRIPT = Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts/store.py'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    project = root / 'isolated-project'; project.mkdir()
    inputs = root / 'synthetic-inputs'; inputs.mkdir()
    thread = str(uuid.uuid4())
    steps = []

    def file(name, value):
        path = inputs / name
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
        return str(path)

    def run(op, *params, expected=0):
        cmd = [sys.executable, str(SCRIPT), '--project', str(project), '--thread', thread, op, *params]
        result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', timeout=15)
        value = json.loads(result.stdout)
        steps.append({'argv': cmd, 'returncode': result.returncode, 'output': value, 'stderr': result.stderr})
        (root / 'commands.json').write_text(json.dumps(steps, ensure_ascii=False, indent=2), encoding='utf-8')
        assert result.returncode == expected, value
        return value

    run('status')
    coverage = file('coverage.json', {'start': 'synthetic:message:1', 'end': 'synthetic:message:20',
                    'previous_compaction': None, 'original_visibility': 'Synthetic test only'})
    batch = run('begin', '--coverage-file', coverage)['batch_id']
    material = inputs / 'original.txt'; material.write_text('原始材料内容：测试资料', encoding='utf-8')
    run('save-material', '--batch', batch, '--source', str(material), '--purpose', '验证原文件移动后仍能读取副本')
    material.rename(inputs / 'moved-original.txt')
    stage = inputs / 'stage.md'; stage.write_text('# 测试阶段\n先讨论A，随后决定B。\n', encoding='utf-8')
    handover = inputs / 'handover.md'; handover.write_text('# 测试接手\n当前决定B；A只保留为历史讨论。\n', encoding='utf-8')
    result = run('save-candidate', '--batch', batch, '--stage', str(stage), '--handover', str(handover))
    content_hash = result['candidates']['content_hash']
    run('publish', '--batch', batch, expected=3)
    for role in ['stage', 'handover']:
        review = file(role + '-review.json', {'thread_id': thread, 'batch_id': batch, 'content_hash': content_hash,
            'role': role, 'verdict': 'pass', 'reviewer_id': 'synthetic-' + role,
            'message_ref': 'synthetic:review:' + role, 'summary': '合成检查记录，只测试底座，不代表真实验收。'})
        run('record-review', '--batch', batch, '--review-file', review)
    run('publish', '--batch', batch, expected=3)
    approval = file('approval.json', {'thread_id': thread, 'batch_id': batch, 'content_hash': content_hash,
        'message_ref': 'synthetic:user:approval', 'decision': 'approve', 'scope': 'both',
        'user_text': '合成放行，仅用于隔离测试。'})
    run('record-approval', '--batch', batch, '--approval-file', approval)
    run('publish', '--batch', batch)
    run('publish', '--batch', batch)
    final = run('status')
    assert final['state']['phase_number'] == 1 and final['state']['published_anchor'] == 'synthetic:message:20'
    assert final['candidate_integrity']
    summary = {'scope': 'real CLI and filesystem with SYNTHETIC reviews/approval; no real agents or user content',
               'thread_id': thread, 'batch_id': batch, 'steps': len(steps), 'status': 'storage_trial_passed',
               'isolated_project': str(project)}
    (root / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
