"""Prepare, but do not open or trust, a project-local desktop UI probe."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

ap = argparse.ArgumentParser()
ap.add_argument('--output', type=Path, required=True)
args = ap.parse_args()
root = args.output.resolve()
root.mkdir(parents=True, exist_ok=False)
(root / '.codex').mkdir()
(root / 'mode.txt').write_text('block', encoding='utf-8')
hook = Path(__file__).with_name('hook_probe.py').resolve()
command = subprocess.list2cmdline([sys.executable, str(hook), str(root)])
config = {'description': 'Isolated synthetic input test; not production context-scroll.',
          'hooks': {event: [{'hooks': [{'type': 'command', 'command': command,
              'commandWindows': command, 'timeout': 5}]}] for event in
              ['SessionStart', 'UserPromptSubmit', 'PreModelRequest', 'PostModelRequest', 'Stop']}}
(root / '.codex' / 'hooks.json').write_text(json.dumps(config, indent=2), encoding='utf-8')
print(root)
