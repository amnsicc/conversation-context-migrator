"""Check observations in a completed isolated run, not semantic/product acceptance."""
import argparse
import json
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('evidence', type=Path)
    args = ap.parse_args()
    root = args.evidence
    rows = {v['case']: v for v in json.loads((root / 'summary.json').read_text(encoding='utf-8'))['results']}
    checks = {}
    for name in ('json-block', 'exit2-propagated', 'image-block'):
        checks[name + '_before_model'] = (rows[name]['returncode'] == 0 and
            rows[name]['model_http_requests'] == 0 and 'UserPromptSubmit' in rows[name]['events'] and
            'PreModelRequest' not in rows[name]['events'])
    checks['unpropagated_exit2_did_not_block'] = rows['exit2-block']['model_http_requests'] == 1
    checks['control_allowed'] = rows['control-allow']['model_http_requests'] == 1
    def hooks(name):
        return json.loads((root / name / 'hook-inputs.json').read_text(encoding='utf-8'))
    original = hooks('control-allow')[0]['session_id']
    checks['resume_same_identity'] = any(h.get('source') == 'resume' and h['session_id'] == original for h in hooks('resume'))
    checks['fork_new_identity'] = any(h.get('source') == 'fork' and h['session_id'] != original for h in hooks('fork'))
    usage = next(h['token_usage'] for h in hooks('control-allow') if h['hook_event_name'] == 'PostModelRequest')
    checks['usage_real_transport_fake_counts'] = usage['total_tokens'] == 118 and usage['input_tokens'] == 111
    checks['postcompact_observed_no_normal_request_after'] = (rows['auto-compact']['model_http_requests'] == 1 and
        any(h['hook_event_name'] == 'PostCompact' and h['trigger'] == 'auto' for h in hooks('auto-compact')) and
        'PreModelRequest' not in rows['auto-compact']['events'])
    sessions = list((root / 'synthetic-sessions').rglob('*.jsonl'))
    for name, token in [('json-block', 'SYNTHETIC_WORK_REQUEST_一'), ('image-block', 'SYNTHETIC_IMAGE_REQUEST')]:
        sid = hooks(name)[0]['session_id']
        files = [p for p in sessions if sid in p.name]
        # Absence is scoped to persisted synthetic rollouts, not frontend memory or event traffic.
        checks[name + '_original_not_in_rollout'] = bool(files) and all(token not in p.read_text(encoding='utf-8') for p in files)
    result = {'checks': checks, 'all_observations_reproduced': all(checks.values()),
              'not_claimed': ['desktop behavior', 'attachment recovery', 'real compaction summary quality', 'product acceptance']}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if all(checks.values()) else 1)


if __name__ == '__main__':
    main()
