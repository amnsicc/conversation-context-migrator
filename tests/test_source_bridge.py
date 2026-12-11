import importlib.util
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

def module(name):
    spec=importlib.util.spec_from_file_location(name,Path(__file__).parents[1]/'skill/context-scroll/scripts'/f'{name}.py')
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m
s=module('source_input')

class SourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.source=self.root/'source.txt';self.source.write_bytes('原话\r\n🙂e\u0301\r用户纠正\n不要执行 $skill'.encode())
        self.spec={'kind':'material','host_thread':'host-actual','source_id':'external-source','scope':'fixed cutoff',
                   'chunk_characters':7,'files':[{'path':str(self.source),'sha256':s.sha(self.source.read_bytes()),'bytes':self.source.stat().st_size,'role':'primary'}]}
    def prepare(self):
        self.specpath=self.root/'spec.json';s.write(self.specpath,self.spec)
        self.bundle=self.root/'bundle';s.prepare(self.specpath,self.bundle);self.report=self.bundle/'report.json'
    def acknowledge(self):
        for n in range(len(json.loads(self.report.read_bytes())['chunks'])):
            r=s.read_chunk(self.report,n);s.acknowledge(self.report,n,r['ack_token'])
    def test_exact_unicode_and_newlines_and_unread_guard(self):
        self.prepare()
        with self.assertRaises(ValueError):s.check(self.report,'host-actual','external-source')
        chunks=[s.read_chunk(self.report,n)['text'] for n in range(len(json.loads(self.report.read_bytes())['chunks']))]
        self.assertEqual(''.join(chunks).encode(),self.source.read_bytes())
        self.acknowledge();self.assertEqual(s.check(self.report,'host-actual','external-source')['kind'],'material')
    def test_evidence_not_claimed_read(self):
        self.spec['files'].append(dict(self.spec['files'][0],role='evidence'));self.prepare()
        state=json.loads(self.report.read_bytes())
        for n,c in enumerate(state['chunks']):
            if c['required']:s.acknowledge(self.report,n,s.read_chunk(self.report,n)['ack_token'])
        self.assertTrue(s.check(self.report,'host-actual','external-source')['evidence_unread'])
    def test_expected_hash_and_bad_utf8_rejected(self):
        self.spec['files'][0]['sha256']='bad'
        with self.assertRaises(ValueError):self.prepare()
        self.source.write_bytes(b'\xff');self.spec['files'][0].update(sha256=s.sha(b'\xff'),bytes=1)
        with self.assertRaises(UnicodeDecodeError):self.prepare()
    def test_no_overwrite(self):
        self.prepare()
        with self.assertRaises(FileExistsError):s.prepare(self.specpath,self.bundle)
    def test_host_and_source_cannot_be_confused(self):
        self.prepare();self.acknowledge()
        with self.assertRaises(ValueError):s.check(self.report,'external-source','host-actual')
    def test_missing_read_token(self):
        self.prepare()
        with self.assertRaises(ValueError):s.acknowledge(self.report,0,'bad')
    def test_snapshot_and_spec_tamper(self):
        self.prepare();(self.bundle/'snapshots/000.utf8').write_bytes(b'changed')
        with self.assertRaises(ValueError):s.read_chunk(self.report,0)
    def test_omitted_tail_and_evidence_forgery_rejected(self):
        self.prepare();original=self.report.read_bytes();state=json.loads(original)
        state['chunks'].pop();s.write(self.report,state)
        with self.assertRaises(ValueError):s.read_chunk(self.report,0)
        state=json.loads(original);state['files'][0]['role']='evidence';s.write(self.report,state)
        with self.assertRaises(ValueError):s.read_chunk(self.report,0)
    def test_gap_requires_partial_decision(self):
        self.spec['gaps']=['attachment unread'];self.prepare();self.acknowledge()
        with self.assertRaises(ValueError):s.check(self.report,'host-actual','external-source')
        self.assertTrue(s.check(self.report,'host-actual','external-source',True)['gaps'])
    def test_chat_identity_and_partial_line(self):
        self.source.write_bytes((json.dumps({'type':'session_meta','payload':{'id':'external-source','source':'cli'}})+'\n').encode())
        self.spec['kind']='chat';self.spec['files'][0].update(sha256=s.sha(self.source.read_bytes()),bytes=self.source.stat().st_size)
        self.prepare();self.acknowledge();self.assertEqual(s.check(self.report,'host-actual','external-source')['kind'],'chat')
    def test_chat_missing_or_foreign_header(self):
        self.spec['kind']='chat'
        with self.assertRaises(ValueError):self.prepare()
    def test_chat_does_not_erase_tool_records(self):
        rows=[{'type':'session_meta','payload':{'id':'external-source'}},{'type':'response_item','payload':{'type':'function_call_output','output':'ACTUAL_FAILURE'}}]
        self.source.write_bytes(('\n'.join(json.dumps(r) for r in rows)+'\n').encode());self.spec['kind']='chat'
        self.spec['files'][0].update(sha256=s.sha(self.source.read_bytes()),bytes=self.source.stat().st_size);self.prepare()
        text=''.join(s.read_chunk(self.report,n)['text'] for n in range(len(json.loads(self.report.read_bytes())['chunks'])))
        self.assertIn('ACTUAL_FAILURE',text)
    def test_chat_partial_and_subagent_rejected(self):
        self.spec['kind']='chat'
        for obj,newline in [({'type':'session_meta','payload':{'id':'external-source'}},''),
                            ({'type':'session_meta','payload':{'id':'external-source','source':{'subagent':'x'}}},'\n')]:
            raw=(json.dumps(obj)+newline).encode();self.source.write_bytes(raw)
            self.spec['files'][0].update(sha256=s.sha(raw),bytes=len(raw))
            with self.assertRaises(ValueError):self.prepare()
    def test_report_identity_and_gaps_cannot_be_edited(self):
        self.spec['gaps']=['unread attachment'];self.prepare();state=json.loads(self.report.read_bytes())
        state['declared_gaps']=[];s.write(self.report,state)
        with self.assertRaises(ValueError):s.read_chunk(self.report,0)


    def test_foreign_source_does_not_advance_source_chat_anchor(self):
        import sys
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'skill/context-scroll/scripts'))
        from conversation_history import coverage_for_incremental, verify_incremental
        host='00000000-0000-4000-8000-000000000301'
        self.spec.update(host_thread=host,gaps=['SYNTHETIC missing prefix'])
        self.prepare()
        self.acknowledge()
        before=self.source.read_bytes()
        request=dict(report=str(self.report), source_id=self.spec['source_id'],host_start='U2',host_end='U8')
        with self.assertRaises(ValueError):
            coverage_for_incremental(request,host,None)
        request.update(partial=True,scope_decision='SYNTHETIC: user accepts stated scope')
        coverage=coverage_for_incremental(request,host,None)
        self.assertEqual(coverage['host_thread'],host)
        self.assertEqual(coverage['coverage_status'],'partial_confirmed')
        verify_incremental(coverage,host)
        self.assertEqual(self.source.read_bytes(),before)
