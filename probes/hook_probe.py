"""Isolated lifecycle probe; never install this as a production hook."""
import json
import pathlib
import sys


def main():
    root = pathlib.Path(sys.argv[1]).resolve()
    data = json.load(sys.stdin)
    # Only synthetic inputs in this directory may be recorded.
    if pathlib.Path(data['cwd']).resolve() != root:
        raise SystemExit('Probe cwd mismatch')
    with (root / 'hook-inputs.jsonl').open('a', encoding='utf-8') as f:
        f.write(json.dumps(data, ensure_ascii=False) + '\n')
    event = data['hook_event_name']
    mode = (root / 'mode.txt').read_text().strip()
    if event == 'UserPromptSubmit' and data.get('prompt') != '/probe-continue':
        if mode == 'exit2':
            print('SCROLL_PROBE_BLOCK_EXIT2', file=sys.stderr)
            return 2
        if mode == 'block':
            print(json.dumps({'decision': 'block', 'reason': 'SCROLL_PROBE_BLOCK_JSON'}))
            return 0
    if event == 'PostCompact':
        print(json.dumps({'continue': False, 'stopReason': 'SCROLL_PROBE_AFTER_COMPACT'}))
    else:
        print('{}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
