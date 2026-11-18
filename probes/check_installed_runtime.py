"""Read-only native discovery of skills and Hook review state, no model request."""
import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--home', type=Path)
    parser.add_argument('--cwd', type=Path, required=True)
    args = parser.parse_args(); args.output.mkdir(parents=True, exist_ok=False)
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}
    if args.home:
        env['CODEX_HOME'] = str(args.home.resolve())
    cmd = [shutil.which('codex'), 'app-server', '--stdio']
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         cwd=args.cwd, env=env)
    responses = queue.Queue()
    def read():
        for line in p.stdout:
            try:
                responses.put(json.loads(line))
            except ValueError:
                pass
    threading.Thread(target=read, daemon=True).start()
    def request(ident, method, params):
        p.stdin.write((json.dumps({'id': ident, 'method': method, 'params': params})+'\n').encode()); p.stdin.flush()
        deadline = time.monotonic()+30
        while time.monotonic()<deadline:
            row = responses.get(timeout=max(.1, deadline-time.monotonic()))
            if row.get('id') == ident:
                return row
        raise TimeoutError(method)
    result = {'argv': cmd, 'cwd': str(args.cwd), 'scope': 'native metadata only; no model API or thread operation'}
    try:
        result['initialize'] = request(1, 'initialize', {'clientInfo': {'name': 'context-scroll-verifier', 'version': '0.6'},
                                                     'capabilities': {'experimentalApi': True}})
        p.stdin.write(b'{"method":"initialized"}\n'); p.stdin.flush()
        skills = request(2, 'skills/list', {'cwds': [str(args.cwd.resolve())], 'forceReload': True})
        hooks = request(3, 'hooks/list', {'cwds': [str(args.cwd.resolve())]})
        def selected(value):
            if isinstance(value, dict):
                return {k: selected(v) for k,v in value.items()}
            if isinstance(value, list):
                return [selected(v) for v in value if 'context-scroll' in json.dumps(v) or 'context-monitor' in json.dumps(v)]
            return value
        result['skills'] = selected(skills)
        result['hooks'] = selected(hooks)
        (args.output/'native-discovery.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(result,ensure_ascii=False))
    finally:
        p.terminate()
        try:
            _, err = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill(); _, err = p.communicate()
        (args.output/'stderr.txt').write_bytes(err)


if __name__ == '__main__':
    main()
