"""Run installed Codex against a loopback fake model, with an isolated CODEX_HOME.

No real API, credentials, persistent user chat, global hooks or configuration.
Outputs raw synthetic evidence, not a product-quality approval.
"""
import argparse
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--codex', default=shutil.which('codex'))
    args = ap.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    requests = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            # No headers: credentials must never be included in saved evidence.
            requests.append({'path': self.path, 'body': json.loads(body)})
            message = {'id': 'msg_probe', 'type': 'message', 'role': 'assistant',
                       'status': 'completed', 'content': [
                           {'type': 'output_text', 'text': 'SCROLL_PROBE_MODEL_REPLY', 'annotations': []}]}
            response = {'id': 'resp_probe', 'object': 'response', 'status': 'completed',
                        'output': [message], 'usage': {'input_tokens': 111,
                        'output_tokens': 7, 'total_tokens': 118}}
            events = [{'type': 'response.created', 'response': {**response, 'output': [], 'status': 'in_progress'}},
                      {'type': 'response.output_item.added', 'output_index': 0, 'item': message},
                      {'type': 'response.output_item.done', 'output_index': 0, 'item': message},
                      {'type': 'response.completed', 'response': response}]
            wire = ''.join('event: ' + e['type'] + '\ndata: ' + json.dumps(e) + '\n\n' for e in events).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    work = Path(tempfile.mkdtemp(prefix='scroll-core-probe-'))
    home = work / 'home'
    home.mkdir()
    port = server.server_address[1]
    (home / 'config.toml').write_text(
        'model = "probe-model"\nmodel_provider = "probe"\n'
        'model_context_window = 800000\nmodel_auto_compact_token_limit = 720000\n'
        '[model_providers.probe]\nname = "Loopback probe"\n'
        f'base_url = "http://127.0.0.1:{port}/v1"\nwire_api = "responses"\n'
        'requires_openai_auth = false\n', encoding='utf-8')
    hook = Path(__file__).with_name('hook_probe.py').resolve()
    env = {k: v for k, v in os.environ.items() if not (
        k.startswith(('OPENAI_', 'CODEX_', 'AZURE_')) or k in ('RUST_LOG',))}
    env.update(CODEX_HOME=str(home), NO_PROXY='127.0.0.1,localhost')
    results = []
    try:
        for name, mode, prompt, image in [
            ('json-block', 'block', 'SYNTHETIC_WORK_REQUEST_一', False),
            ('exit2-block', 'exit2', 'SYNTHETIC_WORK_REQUEST_二', False),
            ('exit2-propagated', 'exit2', 'SYNTHETIC_WORK_REQUEST_三', False),
            ('image-block', 'block', 'SYNTHETIC_IMAGE_REQUEST', True),
            ('control-allow', 'block', '/probe-continue', False),
        ]:
            case = work / name
            case.mkdir()
            (case / 'mode.txt').write_text(mode)
            command = subprocess.list2cmdline([sys.executable, str(hook), str(case)])
            if name == 'exit2-propagated':
                command += '; exit $LASTEXITCODE'
            events = ['SessionStart', 'UserPromptSubmit', 'PreModelRequest', 'PostModelRequest', 'Stop', 'PreCompact', 'PostCompact']
            config = {'hooks': {e: [{'hooks': [{'type': 'command', 'command': command,
                       'commandWindows': command, 'timeout': 5}]}] for e in events}}
            # User hook source is confined to isolated CODEX_HOME and replaced between cases.
            dump(home / 'hooks.json', config)
            cmd = [args.codex, 'exec', '--skip-git-repo-check', '--json', '--color', 'never',
                   '--dangerously-bypass-hook-trust', '-C', str(case)]
            if image:
                png = case / 'synthetic.png'
                png.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='))
                cmd += ['--image', str(png)]
            cmd += ['--', prompt]
            before = len(requests)
            try:
                proc = subprocess.run(cmd, env=env, cwd=case, input=b'', capture_output=True, timeout=45)
                rc, stdout, stderr = proc.returncode, proc.stdout.decode('utf-8', errors='replace'), proc.stderr.decode('utf-8', errors='replace')
            except subprocess.TimeoutExpired as exc:
                rc, stdout, stderr = 'timeout', (exc.stdout or b'').decode('utf-8', errors='replace'), (exc.stderr or b'').decode('utf-8', errors='replace')
            dst = output / name
            dst.mkdir()
            (dst / 'stdout.jsonl').write_text(stdout, encoding='utf-8')
            (dst / 'stderr.txt').write_text(stderr, encoding='utf-8')
            hook_inputs = case / 'hook-inputs.jsonl'
            data = [json.loads(l) for l in hook_inputs.read_text(encoding='utf-8').splitlines()] if hook_inputs.exists() else []
            dump(dst / 'hook-inputs.json', data)
            dump(dst / 'requests.json', requests[before:])
            dump(dst / 'invocation.json', {'argv': cmd, 'returncode': rc})
            row = {'case': name, 'returncode': rc, 'model_http_requests': len(requests)-before,
                   'events': [d['hook_event_name'] for d in data]}
            results.append(row)
            print(json.dumps(row), flush=True)
        # Use only this isolated synthetic session for resume/fork and forced tiny-limit compaction.
        started = [json.loads(l) for l in stdout.splitlines() if l.startswith('{')]
        parent_id = next(v['thread_id'] for v in started if v.get('type') == 'thread.started')
        for name, action, compact in [('resume', 'resume', False), ('fork', 'fork', False),
                                      ('auto-compact', 'resume', True)]:
            cmd = [args.codex, 'exec', '--skip-git-repo-check', '--json',
                   '--dangerously-bypass-hook-trust']
            if compact:
                cmd += ['-c', 'model_auto_compact_token_limit=1']
            cmd += [action, parent_id, '/probe-continue']
            before = len(requests)
            old_lines = len((case / 'hook-inputs.jsonl').read_text(encoding='utf-8').splitlines())
            try:
                proc = subprocess.run(cmd, env=env, cwd=case, input=b'', capture_output=True, timeout=45)
                rc, out, err = proc.returncode, proc.stdout.decode('utf-8', errors='replace'), proc.stderr.decode('utf-8', errors='replace')
            except subprocess.TimeoutExpired as exc:
                rc, out, err = 'timeout', (exc.stdout or b'').decode('utf-8', errors='replace'), (exc.stderr or b'').decode('utf-8', errors='replace')
            dst = output / name
            dst.mkdir()
            (dst / 'stdout.jsonl').write_text(out, encoding='utf-8')
            (dst / 'stderr.txt').write_text(err, encoding='utf-8')
            data = [json.loads(l) for l in (case / 'hook-inputs.jsonl').read_text(encoding='utf-8').splitlines()[old_lines:]]
            dump(dst / 'hook-inputs.json', data)
            dump(dst / 'requests.json', requests[before:])
            dump(dst / 'invocation.json', {'argv': cmd, 'returncode': rc})
            row = {'case': name, 'returncode': rc, 'parent_id': parent_id,
                   'model_http_requests': len(requests)-before, 'events': [d['hook_event_name'] for d in data]}
            results.append(row)
            print(json.dumps(row), flush=True)
        # Preserve only isolated synthetic rollouts for checking retained messages and attachment references.
        if (home / 'sessions').exists():
            shutil.copytree(home / 'sessions', output / 'synthetic-sessions')
        dump(output / 'summary.json', {'codex_version': subprocess.check_output([args.codex, '--version']).decode().strip(),
             'python': sys.version, 'work_directory': str(work), 'results': results,
             'probe_sha256': hashlib.sha256(hook.read_bytes()).hexdigest(),
             'scope': 'real installed core + fake loopback model; desktop UI NOT tested'})
    finally:
        server.shutdown()


if __name__ == '__main__':
    main()
