"""Real installed core + production hook code, isolated home and loopback fake model.

Small TEST thresholds exercise the same branches without real model tokens/API keys.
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
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--public', action='store_true', help='Test installed public router and two independent scopes')
    args = p.parse_args()
    output = args.output.resolve(); output.mkdir(parents=True, exist_ok=False)
    codex = shutil.which('codex'); assert codex
    work = Path(tempfile.mkdtemp(prefix='scroll-hooks-core-'))
    home = work / 'home'; home.mkdir()
    project = work / 'project'; project.mkdir()
    requests = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            requests.append({'path': self.path, 'body': json.loads(body)})
            item = {'id': 'msg_trial', 'type': 'message', 'role': 'assistant', 'status': 'completed',
                    'content': [{'type': 'output_text', 'text': 'SYNTHETIC_MODEL_REPLY', 'annotations': []}]}
            response = {'id': 'resp_trial', 'object': 'response', 'status': 'completed', 'output': [item],
                        'usage': {'input_tokens': 111, 'output_tokens': 7, 'total_tokens': 118}}
            events = [{'type': 'response.created', 'response': {**response, 'output': [], 'status': 'in_progress'}},
                {'type': 'response.output_item.added', 'output_index': 0, 'item': item},
                {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
                {'type': 'response.completed', 'response': response}]
            wire = ''.join('event: '+e['type']+'\ndata: '+json.dumps(e)+'\n\n' for e in events).encode()
            self.send_response(200); self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(wire))); self.end_headers(); self.wfile.write(wire)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    (home/'config.toml').write_text('model = "probe-model"\nmodel_provider = "probe"\n'
        'model_context_window = 800000\nmodel_auto_compact_token_limit = 720000\n'
        '[model_providers.probe]\nname = "Local fake"\n'
        f'base_url = "http://127.0.0.1:{server.server_address[1]}/v1"\nwire_api = "responses"\nrequires_openai_auth = false\n', encoding='utf-8')
    env = {k:v for k,v in os.environ.items() if not k.startswith(('OPENAI_', 'CODEX_', 'AZURE_'))}
    env.update(CODEX_HOME=str(home), NO_PROXY='127.0.0.1,localhost', PYTHONDONTWRITEBYTECODE='1')
    script = Path(__file__).resolve().parents[1]/'skill/context-scroll/scripts/hooks.py'
    source_hashes = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (script, script.with_name('store.py'), Path(__file__).resolve())}
    config_path = work/'hook-config.json'
    results=[]
    def run(name, args):
        before = len(requests)
        cmd = [codex,'exec','--skip-git-repo-check','--json','--dangerously-bypass-hook-trust',*args]
        r = subprocess.run(cmd,cwd=project,env=env,input=b'',capture_output=True,timeout=45)
        case=output/name;case.mkdir()
        (case/'stdout.jsonl').write_bytes(r.stdout);(case/'stderr.txt').write_bytes(r.stderr)
        dump(case/'invocation.json',{'argv':cmd,'returncode':r.returncode})
        dump(case/'requests.json',requests[before:])
        row={'case':name,'returncode':r.returncode,'model_http_requests':len(requests)-before};results.append(row)
        print(json.dumps(row),flush=True)
        return r.stdout.decode('utf-8',errors='replace')
    try:
        first=run('baseline',['-C',str(project),'--','synthetic baseline'])
        thread=next(json.loads(l)['thread_id'] for l in first.splitlines() if l.startswith('{') and json.loads(l).get('type')=='thread.started')
        config={'schema_version':'0.1','enabled':True,'manual_resend':True,'project':str(project),'threads':[thread],
            'audit':True,'isolated_test':True,'test_limits':{'prepare':80,'organize':110,'health_step':50,'minimum_window':160}}
        dump(config_path,config)
        command=subprocess.list2cmdline([sys.executable,'-B',str(script),'--config',str(config_path)])
        events=['SessionStart','UserPromptSubmit','PreModelRequest','PostModelRequest','Stop','PreCompact','PostCompact']
        dump(home/'hooks.json',{'hooks':{event:[{'hooks':[{'type':'command','command':command,'commandWindows':command,'timeout':5}]}] for event in events}})
        if args.public:
            # Replace only this probe's disposable registration with the installer.
            (home/'hooks.json').unlink()
            installer = script.parents[3]/'installer/install.py'
            install = subprocess.run([sys.executable, '-B', str(installer), 'install', '--home', str(home),
                                      '--output', str(output/'installation')], capture_output=True, timeout=20)
            dump(output/'install-invocation.json', {'returncode': install.returncode,
                 'stdout': install.stdout.decode(), 'stderr': install.stderr.decode()})
            assert install.returncode == 0, install.stderr
            script = home/'skills/context-scroll/scripts/router.py'
            monitor = project/'上下文维护'/thread/'.状态/monitor.json'
            monitor.parent.mkdir(parents=True)
            dump(monitor, {'schema_version': '0.1', 'thread_id': thread, 'project': str(project),
                'enabled': True, 'isolated_test': True, 'test_limits': config['test_limits'],
                'instruction': {'message_ref': 'SYNTHETIC:program', 'user_text': 'SYNTHETIC monitor enable'}})
        run('blocked-text',['resume',thread,'synthetic work must wait'])
        png=work/'synthetic.png';png.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='))
        run('blocked-image',['resume','--image',str(png),thread,'synthetic image must be resent'])
        run('organize-control-and-reminder',['resume',thread,'$context-scroll 整理'])
        run('skip',['resume',thread,'$context-scroll 本周期跳过'])
        run('skipped-work',['resume',thread,'synthetic allowed this cycle'])
        coverage=work/'coverage.json';dump(coverage,{'start':'synthetic:start','end':'synthetic:end','previous_compaction':None,'original_visibility':'synthetic only'})
        begin=subprocess.run([sys.executable,'-B',str(script.with_name('store.py')),'--project',str(project),'--thread',thread,
                              'begin','--coverage-file',str(coverage)],capture_output=True,timeout=10)
        dump(output/'store-begin.json',{'returncode':begin.returncode,'stdout':begin.stdout.decode(),'stderr':begin.stderr.decode()})
        assert begin.returncode==0
        run('auto-compact-interrupt',['-c','model_auto_compact_token_limit=1','resume',thread,'synthetic work after compact'])
        archive=project/'上下文维护'/thread
        shutil.copytree(project/'上下文维护',output/'archive-at-interruption')
        interruption=json.loads((archive/'.状态/interruption.json').read_text(encoding='utf-8'))
        assert interruption['status']=='awaiting_user'
        compact_requests=json.loads((output/'auto-compact-interrupt/requests.json').read_text(encoding='utf-8'))
        assert len(compact_requests)==1 and 'CONTEXT CHECKPOINT COMPACTION' in json.dumps(compact_requests)
        # Explicitly SYNTHETIC instruction only inside this disposable program trial.
        instruction=work/'synthetic-instruction.json'
        dump(instruction,{'decision':'resume_after_compaction','message_ref':'SYNTHETIC:program-trial',
                          'user_text':'SYNTHETIC ONLY: acknowledge interruption and cancel this test batch'})
        batch=json.loads(begin.stdout)['batch_id']
        for operation,extra in [('ack-interruption',['--instruction-file',str(instruction)]),
                                ('cancel',['--reason','SYNTHETIC program trial cancelled after interruption snapshot'])]:
            cmd=[sys.executable,'-B',str(script.with_name('store.py')),'--project',str(project),'--thread',thread,
                 operation,'--batch',batch,*extra]
            r=subprocess.run(cmd,capture_output=True,timeout=10)
            dump(output/(operation+'.json'),{'argv':cmd,'returncode':r.returncode,'stdout':r.stdout.decode(),'stderr':r.stderr.decode(),
                                            'scope':'SYNTHETIC instruction, NOT actual user authorization'})
            assert r.returncode==0,r.stderr
        run('new-cycle-growth',['resume',thread,'synthetic new-cycle work'])
        run('new-cycle-blocked',['resume',thread,'synthetic must wait again'])
        if args.public:
            instruction2 = work/'management.json'
            dump(instruction2, {'message_ref': 'SYNTHETIC:scope-test', 'user_text': 'SYNTHETIC change monitoring scope'})
            def manage(action):
                cmd = [sys.executable, '-B', str(script.with_name('runtime.py')), '--project', str(project),
                       '--thread', thread, action, '--instruction-file', str(instruction2)]
                result = subprocess.run(cmd, capture_output=True, timeout=10)
                dump(output/('management-'+action+'.json'), {'argv': cmd, 'returncode': result.returncode,
                     'stdout': result.stdout.decode(), 'stderr': result.stderr.decode()})
                assert result.returncode == 0, result.stderr
            manage('off')
            run('monitor-off-work', ['resume',thread,'SYNTHETIC normal work with monitoring disabled'])
            manage('arm')
            protected = subprocess.run([sys.executable, '-B', str(script.with_name('store.py')), '--project',str(project),
                '--thread',thread,'begin','--coverage-file',str(coverage),'--protect-compaction'],capture_output=True,timeout=10)
            dump(output/'protected-begin.json', {'returncode': protected.returncode, 'stdout': protected.stdout.decode(),
                                               'stderr': protected.stderr.decode()})
            assert protected.returncode == 0, protected.stdout
            protected_batch = json.loads(protected.stdout)['batch_id']
            run('guard-only-compact', ['-c','model_auto_compact_token_limit=1','resume',thread,'SYNTHETIC must stop with guard only'])
            shutil.copytree(project/'上下文维护',output/'guard-only-interruption')
            protected_interruption = json.loads((archive/'.状态/interruption.json').read_text(encoding='utf-8'))
            assert protected_interruption['status'] == 'awaiting_user'
            for operation, extra in [('ack-interruption',['--instruction-file',str(instruction)]),
                                     ('cancel',['--reason','SYNTHETIC protected trial complete'])]:
                result = subprocess.run([sys.executable,'-B',str(script.with_name('store.py')),'--project',str(project),
                    '--thread',thread,operation,'--batch',protected_batch,*extra],capture_output=True,timeout=10)
                assert result.returncode == 0, result.stdout
                dump(output/('guard-'+operation+'.json'), {'returncode':result.returncode, 'stdout':result.stdout.decode()})
            run('guard-finished-work', ['resume',thread,'SYNTHETIC ordinary work after protected batch ends'])
            run('native-new-scroll', ['-C',str(project),'--','$context-scroll 查看进度'])
            run('native-resume-monitor', ['resume',thread,'$context-monitor 状态'])
            native_scroll = json.dumps(json.loads((output/'native-new-scroll/requests.json').read_text(encoding='utf-8')), ensure_ascii=False)
            native_monitor = json.dumps(json.loads((output/'native-resume-monitor/requests.json').read_text(encoding='utf-8')), ensure_ascii=False)
            native_checks = {'new_chat_scroll_body_loaded': 'runtime.py arm' in native_scroll,
                             'resumed_chat_monitor_body_loaded': '当前用户明确调用' in native_monitor}
            dump(output/'native-skill-checks.json', native_checks)
            assert all(native_checks.values()), native_checks
        # Save synthetic state/rollouts, not real credentials or user configuration.
        shutil.copytree(project/'上下文维护',output/'archive')
        shutil.copytree(home/'sessions',output/'synthetic-sessions')
        dump(output/'config.json',config)
        dump(output/'summary.json',{'scope':'real core + production hook, SYNTHETIC server/counts and TEST 80/110 thresholds; no desktop UI or real model quality',
            'thread_id':thread,'work_directory':str(work),'codex_version':subprocess.check_output([codex,'--version']).decode().strip(),
            'source_hashes':source_hashes,'results':results})
        assert all(hashlib.sha256(Path(p).read_bytes()).hexdigest()==sha for p,sha in source_hashes.items()), 'Sources changed during trial'
        archive=output/'archive'/thread
        reminder=json.loads((archive/'.状态/reminder.json').read_text(encoding='utf-8'))
        assertions={'blocked_text_no_request':results[1]['model_http_requests']==0,
                    'blocked_image_no_request':results[2]['model_http_requests']==0,
                    'skip_control_passes':results[4]['model_http_requests']>=1,
                    'work_during_skip_passes':results[5]['model_http_requests']>=1,
                    'compact_clears_skip':reminder['skip_cycle'] is None,
                    'compact_stops_with_interruption':interruption['status']=='awaiting_user',
                    'only_compaction_request_before_stop':len(compact_requests)==1,
                    'new_cycle_reminds_and_blocks':results[8]['model_http_requests']==0 and reminder['cycle'] >= 1}
        if args.public:
            assertions.update(monitor_off_work=results[9]['model_http_requests']==1,
                guard_only_compact_stops=results[10]['model_http_requests']==1,
                guard_finished_work=results[11]['model_http_requests']==1)
        dump(output/'assertions.json',assertions)
        assert all(assertions.values()),assertions
    finally:
        server.shutdown()


if __name__=='__main__':
    main()
