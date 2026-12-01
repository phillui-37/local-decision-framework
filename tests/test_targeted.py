import json, os, pathlib, subprocess, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch
from ldf.core import judge, strict_result, validate, Rejected

class Fake(BaseHTTPRequestHandler):
 mode='ok'; calls=0; last_body=None
 def do_GET(self):
  if self.path.endswith('/models'):
   data=json.dumps({'data':[{'id':'configured'}]}).encode(); self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers(); self.wfile.write(data)
  else: self.send_error(404)
 def do_POST(self):
  type(self).calls+=1; body=json.loads(self.rfile.read(int(self.headers['Content-Length']))); type(self).last_body=body
  if self.path.endswith('/chat/completions'):
   if type(self).mode=='failure': self.send_error(503); return
   text=('{"verdict":"supported","evidence_ids":["e1"],"rationale":"The supplied fact matches."}' if type(self).mode=='ok' else '{"verdict":"supported","evidence_ids":["secret"],"rationale":"bad"}')
   payload={'model':'returned-model','choices':[{'finish_reason':'stop','message':{'content':text}}]}
   if type(self).mode=='missing_choice': payload={'model':'returned-model','usage':{'total_tokens':17},'choices':[]}
   if type(self).mode=='large': payload['provider_metadata']='x'*70000
   data=json.dumps(payload).encode()
  else: self.send_error(404); return
  self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers(); self.wfile.write(data)
 def log_message(self,*a): return None

class Targeted(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  cls.server=HTTPServer(('127.0.0.1',0),Fake); cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True); cls.thread.start(); cls.url=f'http://127.0.0.1:{cls.server.server_port}/v1'
 @classmethod
 def tearDownClass(cls): cls.server.shutdown(); cls.thread.join()
 def test_validation_and_locator_labels(self):
  for block in ({'id':'e'}, {'id':'e','text':''}, {'id':'e','text':'  '}):
   with self.assertRaises(Rejected): validate({'claim':'x','evidence':[block]})
  for src in ('repo:src/a.py','sheet:tab!A1','email:message-42','https://example.org/x'):
   validate({'claim':'x','evidence':[{'id':'e','text':'fact','source':src}]})
  for src in ('https://user:example-password@example.org/a','http://u@example.org','ftp://example.org/a'):
   with self.assertRaises(Rejected): validate({'claim':'x','evidence':[{'id':'e','text':'fact','source':src}]})
 def test_strict_result_preserves_valid_ids_on_abstention(self):
  x=strict_result('{"verdict":"insufficient_evidence","evidence_ids":["e1"],"rationale":"unclear"}',{'e1'},'stop'); self.assertEqual(x['evidence_ids'],['e1'])
 def test_empty_evidence_is_offline_but_receipted_and_timeout_bounds(self):
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'LDF_BASE_URL':self.url,'LDF_MODEL':'configured','LDF_TIMEOUT':'0'}):
   Fake.calls=0; r=judge({'claim':'x','evidence':[]}); self.assertEqual(r['error_code'],'invalid_timeout'); self.assertEqual(Fake.calls,0)
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'LDF_BASE_URL':self.url,'LDF_MODEL':'configured','LDF_API_KEY':'TOPSECRET'}):
   Fake.calls=0; r=judge({'claim':'x','evidence':[]}); self.assertEqual(r['verdict'],'insufficient_evidence'); self.assertEqual(Fake.calls,0); self.assertEqual(r['persistence'],'recorded')
   row=json.loads(pathlib.Path(d,'receipts.jsonl').read_text()); self.assertIn('timeout',row); self.assertNotIn('TOPSECRET',json.dumps(row))
 def test_fake_http_success_invalid_and_operational_failure(self):
  packet={'claim':'fact is true','evidence':[{'id':'e1','text':'fact is true'}]}
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'LDF_API_KEY':'DO_NOT_LEAK'}):
   for mode,want in [('ok','judged'),('invalid','invalid_model_output'),('failure','unavailable')]:
    Fake.mode=mode; r=judge(packet,{'url':self.url,'model':'configured','timeout':2}); self.assertEqual(r['status'],want)
    if mode=='ok': self.assertEqual(r['model'],'returned-model')
    self.assertNotIn('DO_NOT_LEAK',json.dumps(r))
   receipts=pathlib.Path(d,'receipts.jsonl').read_text(); self.assertNotIn('DO_NOT_LEAK',receipts)
 def test_default_budgets_and_environment_override_precedence(self):
  packet={'claim':'fact is true','evidence':[{'id':'e1','text':'fact is true'}]}
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d},clear=True):
   Fake.mode='ok'; Fake.calls=0
   result=judge(packet,{'url':self.url,'model':'configured'})
   self.assertEqual(result['status'],'judged')
   self.assertEqual(Fake.last_body['max_tokens'],2400)
   receipt=json.loads(pathlib.Path(d,'receipts.jsonl').read_text())
   self.assertEqual(receipt['timeout'],90)
   self.assertEqual(receipt['max_output_tokens'],2400)
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'JEV_TIMEOUT':'45','JEV_MAX_OUTPUT_TOKENS':'1800'},clear=True):
   judge(packet,{'url':self.url,'model':'configured'})
   receipt=json.loads(pathlib.Path(d,'receipts.jsonl').read_text())
   self.assertEqual(Fake.last_body['max_tokens'],1800)
   self.assertEqual(receipt['timeout'],45)
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'JEV_TIMEOUT':'45','LDF_TIMEOUT':'60','JEV_MAX_OUTPUT_TOKENS':'1800','LDF_MAX_OUTPUT_TOKENS':'2000'},clear=True):
   Fake.mode='ok'; Fake.calls=0
   judge(packet,{'url':self.url,'model':'configured'})
   receipt=json.loads(pathlib.Path(d,'receipts.jsonl').read_text())
   self.assertEqual(Fake.last_body['max_tokens'],2000)
   self.assertEqual(receipt['timeout'],60)
 def test_doctor_probe_default_timeout_and_override(self):
  from ldf import cli
  for env,expected in [({'LDF_BASE_URL':self.url,'LDF_MODEL':'configured'},90),({'LDF_BASE_URL':self.url,'LDF_MODEL':'configured','LDF_TIMEOUT':'75'},75)]:
   with patch.dict(os.environ,env,clear=True), patch('urllib.request.urlopen') as urlopen:
    response=urlopen.return_value.__enter__.return_value
    response.status=200; response.read.return_value=json.dumps({'data':[{'id':'configured'}]}).encode()
    with patch('sys.argv',['ldf','doctor','--probe']): cli.main()
    self.assertEqual(urlopen.call_args.kwargs['timeout'],expected)
 def test_observation_cap_and_short_rationale_are_sent_to_provider(self):
  packet={'claim':'fact is true','evidence':[{'id':'e1','text':'fact is true'}]}
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'JEV_DATA_DIR':d,'JEV_MAX_OUTPUT_TOKENS':'2400'}):
   Fake.mode='ok'; Fake.calls=0
   result=judge(packet,{'url':self.url,'model':'configured','timeout':2})
   self.assertEqual(result['status'],'judged'); self.assertEqual(Fake.calls,1)
   self.assertEqual(Fake.last_body['max_tokens'],2400)
   prompt=Fake.last_body['messages'][0]['content']
   self.assertIn('preferably under 400 characters',prompt)
   self.assertIn('never over 1200 characters',prompt)
   row=json.loads(pathlib.Path(d,'receipts.jsonl').read_text())
   self.assertEqual(row['max_output_tokens'],2400); self.assertEqual(row['prompt_version'],'3')
 def test_rationale_boundary_and_truncated_json_remain_rejected(self):
  def body(n): return json.dumps({'verdict':'supported','evidence_ids':['e1'],'rationale':'x'*n})
  self.assertEqual(len(strict_result(body(1200),{'e1'},'stop')['rationale']),1200)
  with self.assertRaisesRegex(ValueError,'rationale_too_long'): strict_result(body(1201),{'e1'},'stop')
  with self.assertRaisesRegex(ValueError,'truncated_output'): strict_result(body(10),{'e1'},'length')
 def test_json_schema_mode_is_explicit_and_never_retried(self):
  packet={'claim':'fact is true','evidence':[{'id':'e1','text':'fact is true'}]}
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d}):
   Fake.mode='ok'; Fake.calls=0
   r=judge(packet,{'url':self.url,'model':'configured','timeout':2,'output_mode':'json_schema'})
   self.assertEqual(r['status'],'judged'); self.assertEqual(Fake.calls,1)
   fmt=Fake.last_body['response_format']; self.assertEqual(fmt['type'],'json_schema'); self.assertTrue(fmt['json_schema']['strict'])
 def test_mcp_sdk_subprocess_protocol_semantics_and_key_redaction(self):
  from mcp import ClientSession, StdioServerParameters
  from mcp.client.stdio import stdio_client
  import asyncio
  async def run():
   with tempfile.TemporaryDirectory() as d:
    env=dict(os.environ, PYTHONPATH='src',LDF_DATA_DIR=d,LDF_BASE_URL=self.url,LDF_MODEL='configured',LDF_API_KEY='NEVER_LEAK')
    params=StdioServerParameters(command=sys.executable,args=['-m','ldf.mcp_server'],env=env)
    async with stdio_client(params) as (read,write):
     async with ClientSession(read,write) as session:
      await session.initialize()
      packet={'claim':'fact true','evidence':[{'id':'e1','text':'fact true'}]}
      for mode,status in [('ok','judged'),('invalid','invalid_model_output'),('failure','unavailable')]:
       Fake.mode=mode; r=await session.call_tool('ldf_check_claim',packet); payload=json.loads(r.content[0].text); self.assertEqual(payload['status'],status)
       if mode=='ok': self.assertEqual(payload['verdict'],'supported')
       if mode!='ok': self.assertIn(payload['error_code'],('invalid_citations','provider_http_503'))
      empty=await session.call_tool('ldf_check_claim',{'claim':'x','evidence':[]}); self.assertEqual(json.loads(empty.content[0].text)['verdict'],'insufficient_evidence')
    stored=''.join(p.read_text() for p in pathlib.Path(d).glob('**/*') if p.is_file())
    self.assertNotIn('NEVER_LEAK',stored)
  asyncio.run(run())
 def test_cli_stdin_matches_mcp_semantic_without_network(self):
  packet={'claim':'x','evidence':[]}
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'LDF_BASE_URL':self.url,'LDF_MODEL':'configured'}):
   cli=subprocess.run([sys.executable,'-m','ldf.cli','judge'],input=json.dumps(packet),text=True,capture_output=True,env=dict(os.environ,PYTHONPATH='src'),check=True)
   cli_result=json.loads(cli.stdout)
   self.assertEqual(cli_result['verdict'],'insufficient_evidence'); self.assertEqual(cli.stderr,'')
   import asyncio
   from mcp import ClientSession, StdioServerParameters
   from mcp.client.stdio import stdio_client
   async def call():
    params=StdioServerParameters(command=sys.executable,args=['-m','ldf.mcp_server'],env=dict(os.environ,PYTHONPATH='src'))
    async with stdio_client(params) as (rd,wr):
     async with ClientSession(rd,wr) as session:
      await session.initialize(); response=await session.call_tool('ldf_check_claim',packet); return json.loads(response.content[0].text)
   mcp_result=asyncio.run(call())
   self.assertEqual((cli_result['status'],cli_result['verdict'],cli_result['evidence_ids']),(mcp_result['status'],mcp_result['verdict'],mcp_result['evidence_ids']))
 def test_client_label_param_and_env_fallback_on_receipt(self):
  from mcp import ClientSession, StdioServerParameters
  from mcp.client.stdio import stdio_client
  import asyncio
  async def run():
   with tempfile.TemporaryDirectory() as d:
    env=dict(os.environ, PYTHONPATH='src',LDF_DATA_DIR=d,LDF_BASE_URL=self.url,LDF_MODEL='configured',LDF_CLIENT_NAME='alma')
    params=StdioServerParameters(command=sys.executable,args=['-m','ldf.mcp_server'],env=env)
    async with stdio_client(params) as (read,write):
     async with ClientSession(read,write) as session:
      await session.initialize()
      Fake.mode='ok'
      payload=json.loads((await session.call_tool('ldf_check_claim',{'claim':'fact true','evidence':[{'id':'e1','text':'fact true'}],'client':'dsh'})).content[0].text)
      self.assertEqual(payload['status'],'judged')
      rows=[json.loads(x) for x in pathlib.Path(d,'receipts.jsonl').read_text().splitlines() if x]
      self.assertEqual(rows[-1]['client'],'dsh')
      payload=json.loads((await session.call_tool('ldf_check_claim',{'claim':'fact true','evidence':[{'id':'e1','text':'fact true'}]})).content[0].text)
      rows=[json.loads(x) for x in pathlib.Path(d,'receipts.jsonl').read_text().splitlines() if x]
      self.assertEqual(rows[-1]['client'],'alma')
      bad=json.loads((await session.call_tool('ldf_check_claim',{'claim':'x','evidence':[],'client':'has space'})).content[0].text)
      self.assertEqual((bad['status'],bad['error_code']),('rejected','invalid_client'))
  asyncio.run(run())
 def test_mcp_caller_request_id_persisted_to_receipt(self):
  from mcp import ClientSession, StdioServerParameters
  from mcp.client.stdio import stdio_client
  import asyncio
  async def run():
   with tempfile.TemporaryDirectory() as d:
    env=dict(os.environ, PYTHONPATH='src',LDF_DATA_DIR=d,LDF_BASE_URL=self.url,LDF_MODEL='configured')
    params=StdioServerParameters(command=sys.executable,args=['-m','ldf.mcp_server'],env=env)
    async with stdio_client(params) as (read,write):
     async with ClientSession(read,write) as session:
      await session.initialize()
      Fake.mode='ok'
      payload=json.loads((await session.call_tool('ldf_check_claim',{'claim':'fact true','evidence':[{'id':'e1','text':'fact true'}],'caller_request_id':'alma://thread/mw1g49a4abo51ms19c'})).content[0].text)
      self.assertEqual(payload['status'],'judged')
      rows=[json.loads(x) for x in pathlib.Path(d,'receipts.jsonl').read_text().splitlines() if x]
      self.assertEqual(rows[-1]['caller_request_id'],'alma://thread/mw1g49a4abo51ms19c')
      none=json.loads((await session.call_tool('ldf_check_claim',{'claim':'fact true','evidence':[{'id':'e1','text':'fact true'}]})).content[0].text)
      self.assertEqual(none['status'],'judged')
      rows=[json.loads(x) for x in pathlib.Path(d,'receipts.jsonl').read_text().splitlines() if x]
      self.assertIsNone(rows[-1]['caller_request_id'])
  asyncio.run(run())
 def test_feedback_uses_receipt_and_rejects_false_observation(self):
  with tempfile.TemporaryDirectory() as d:
   env=dict(os.environ,PYTHONPATH='src',LDF_DATA_DIR=d)
   pathlib.Path(d).mkdir(parents=True,exist_ok=True)
   pathlib.Path(d,'receipts.jsonl').write_text(json.dumps({'request_id':'r1','verdict':'supported'})+'\n')
   bad=subprocess.run([sys.executable,'-m','ldf.cli','feedback','add','r1','contradicted','--observed-verdict','contradicted'],text=True,capture_output=True,env=env,check=True)
   self.assertEqual(json.loads(bad.stdout)['error_code'],'observed_verdict_mismatch')
   good=subprocess.run([sys.executable,'-m','ldf.cli','feedback','add','r1','contradicted'],text=True,capture_output=True,env=env,check=True)
   self.assertEqual(json.loads(good.stdout)['status'],'recorded')
   rows=[json.loads(x) for x in pathlib.Path(d,'feedback.jsonl').read_text().splitlines()]; row=rows[0]; self.assertEqual(row['observed_verdict'],'supported'); self.assertEqual(row['kind'],'agent-test'); self.assertTrue(row['timestamp']); self.assertEqual(rows[1]['to'],'open')
 def test_receipt_list_show_and_export_commands(self):
  with tempfile.TemporaryDirectory() as d:
   env=dict(os.environ,PYTHONPATH='src',LDF_DATA_DIR=d)
   row={'request_id':'r1','status':'judged','verdict':'supported'}
   pathlib.Path(d,'receipts.jsonl').write_text(json.dumps(row)+'\n')
   listed=json.loads(subprocess.run([sys.executable,'-m','ldf.cli','receipts','list'],text=True,capture_output=True,env=env,check=True).stdout)
   shown=json.loads(subprocess.run([sys.executable,'-m','ldf.cli','receipts','show','r1'],text=True,capture_output=True,env=env,check=True).stdout)
   exported=json.loads(subprocess.run([sys.executable,'-m','ldf.cli','receipts','export'],text=True,capture_output=True,env=env,check=True).stdout)
   self.assertEqual(listed['rows'],[row]); self.assertEqual(shown,row); self.assertEqual(exported,[row])
 def test_cli_capture_current_replay_links_original(self):
  with tempfile.TemporaryDirectory() as d:
   Fake.mode='ok'
   env=dict(os.environ,PYTHONPATH='src',LDF_DATA_DIR=d,LDF_BASE_URL=self.url,LDF_MODEL='configured',LDF_CAPTURE='1')
   packet={'claim':'fact true','evidence':[{'id':'e1','text':'fact true'}]}
   first=subprocess.run([sys.executable,'-m','ldf.cli','judge'],input=json.dumps(packet),text=True,capture_output=True,env=env,check=True)
   original=json.loads(first.stdout)
   replayed=subprocess.run([sys.executable,'-m','ldf.cli','replay',original['request_id'],'--expected','supported','--mode','current'],text=True,capture_output=True,env=env,check=True)
   result=json.loads(replayed.stdout); self.assertEqual(result['status'],'judged'); self.assertTrue(result['match']); self.assertEqual(result['parent_request_id'],original['request_id'])
   rows=[json.loads(x) for x in pathlib.Path(d,'receipts.jsonl').read_text().splitlines()]; self.assertEqual(rows[-1]['parent_request_id'],rows[0]['request_id'])
 def test_issue_transitions_require_linked_replay_proof(self):
  with tempfile.TemporaryDirectory() as d:
   Fake.mode='ok'
   env=dict(os.environ,PYTHONPATH='src',LDF_DATA_DIR=d,LDF_BASE_URL=self.url,LDF_MODEL='configured',LDF_CAPTURE='1')
   packet={'claim':'fact true','evidence':[{'id':'e1','text':'fact true'}]}
   first=json.loads(subprocess.run([sys.executable,'-m','ldf.cli','judge'],input=json.dumps(packet),text=True,capture_output=True,env=env,check=True).stdout)
   issue=json.loads(subprocess.run([sys.executable,'-m','ldf.cli','feedback','add',first['request_id'],'supported'],text=True,capture_output=True,env=env,check=True).stdout)['issue_id']
   def update(status,*args): return json.loads(subprocess.run([sys.executable,'-m','ldf.cli','issue','update',issue,status,*args],text=True,capture_output=True,env=env,check=True).stdout)
   self.assertEqual(update('fixed')['error_code'],'fix_reference_required')
   self.assertEqual(update('confirmed')['status'],'recorded')
   self.assertEqual(update('fixed','--ref','commit:abc')['status'],'recorded')
   self.assertEqual(update('regression_tested')['error_code'],'regression_proof_required')
   replayed=json.loads(subprocess.run([sys.executable,'-m','ldf.cli','replay',first['request_id'],'--expected','supported','--mode','current'],text=True,capture_output=True,env=env,check=True).stdout)
   self.assertEqual(update('regression_tested','--replay-receipt',replayed['request_id'])['status'],'recorded')
 def test_feedback_tracks_failed_receipts_and_requires_matching_observation(self):
  with tempfile.TemporaryDirectory() as d:
   env=dict(os.environ,PYTHONPATH='src',LDF_DATA_DIR=d); pathlib.Path(d,'receipts.jsonl').write_text(json.dumps({'request_id':'bad','status':'invalid_model_output','failure_code':'invalid_citations'})+chr(10))
   result=json.loads(subprocess.run([sys.executable,'-m','ldf.cli','feedback','add','bad','supported'],text=True,capture_output=True,env=env,check=True).stdout)
   issue=json.loads(subprocess.run([sys.executable,'-m','ldf.cli','issue','show',result['issue_id']],text=True,capture_output=True,env=env,check=True).stdout)['issue']
   self.assertIsNone(issue['observed_verdict']); self.assertEqual(issue['observed_status'],'invalid_model_output'); self.assertEqual(issue['error_code'],'invalid_citations')
   subprocess.run([sys.executable,'-m','ldf.cli','issue','update',result['issue_id'],'confirmed'],text=True,capture_output=True,env=env,check=True)
   subprocess.run([sys.executable,'-m','ldf.cli','issue','update',result['issue_id'],'fixed','--ref','test:fix'],text=True,capture_output=True,env=env,check=True)
   blocked=subprocess.run([sys.executable,'-m','ldf.cli','issue','update',result['issue_id'],'regression_tested','--replay-receipt','fake'],text=True,capture_output=True,env=env,check=True)
   self.assertEqual(json.loads(blocked.stdout)['error_code'],'invalid_regression_proof')
 def test_capture_response_only_and_storage_failure(self):
  packet={'claim':'fact true','evidence':[{'id':'e1','text':'fact true'}]}
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d}):
   Fake.mode='ok'; r=judge(packet,{'url':self.url,'model':'configured'},capture_response=True); row=json.loads(pathlib.Path(d,'receipts.jsonl').read_text())
   self.assertTrue(pathlib.Path(row['capture_path']).exists()); self.assertIsNone(json.loads(pathlib.Path(row['capture_path']).read_text())['packet'])
   from ldf.core import replay
   with self.assertRaises(Rejected) as ctx: replay(r['request_id'],'supported','current')
   self.assertEqual(ctx.exception.code,'non_replayable')
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'LDF_CAPTURE':'1','LDF_CAPTURE_DIR':str(pathlib.Path(d,'not-a-directory'))}):
   pathlib.Path(d,'not-a-directory').write_text('block')
   r=judge({'claim':'x','evidence':[]}); self.assertEqual(r['status'],'judged'); self.assertEqual(r['capture_persistence'],'failed'); self.assertEqual(r['capture_error'],'capture_storage_failed')
   receipt=json.loads(pathlib.Path(d,'receipts.jsonl').read_text()); self.assertEqual(receipt['capture_error'],'capture_storage_failed')
 def test_truncated_raw_response_allows_current_but_not_original_replay(self):
  from ldf.core import replay
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'LDF_CAPTURE':'1','LDF_CAPTURE_RESPONSE':'1','LDF_BASE_URL':self.url,'LDF_MODEL':'configured'}):
   Fake.mode='large'; packet={'claim':'fact','evidence':[{'id':'e1','text':'fact'}]}; first=judge(packet,capture=True,capture_response=True); receipt=json.loads(pathlib.Path(d,'receipts.jsonl').read_text()); cap=json.loads(pathlib.Path(receipt['capture_path']).read_text())
   self.assertTrue(cap['captured_response']['truncated']); Fake.mode='ok'
   current=replay(first['request_id'],'supported','current'); self.assertEqual(current['status'],'judged')
   with self.assertRaises(Rejected) as ctx: replay(first['request_id'],mode='original')
   self.assertEqual(ctx.exception.code,'capture_truncated')
 def test_schema_and_source_fingerprints_and_failed_replay_guard(self):
  from ldf.core import _schema_hash,_json_hash,OUTPUT_SCHEMA,_wire_schema
  packet={'claim':'x','evidence':[{'id':'z','text':'y'}]}; wire=_wire_schema(packet)
  self.assertNotEqual(_schema_hash(),_json_hash(wire)); self.assertNotIn('uniqueItems',wire['properties']['evidence_ids']); self.assertEqual(wire['properties']['evidence_ids']['items']['enum'],['z'])
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'LDF_CAPTURE':'1'}):
   Fake.mode='invalid'; r=judge(packet,{'url':self.url,'model':'configured'}); receipt=json.loads(pathlib.Path(d,'receipts.jsonl').read_text())
   self.assertEqual(receipt['source_fingerprint']['hash'],_json_hash(receipt['source_fingerprint']['files'])); self.assertIn('files',receipt['source_fingerprint'])
   cap=json.loads(pathlib.Path(receipt['capture_path']).read_text()); self.assertEqual(_json_hash(cap['output_schema']),receipt['output_schema_hash']); self.assertEqual(_json_hash(cap['wire_schema']),receipt['wire_schema_hash'])
   from ldf.core import replay
   with self.assertRaises(Rejected): replay(r['request_id'],mode='original')
 def test_doctor_probe_and_jsonl_export(self):
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'LDF_BASE_URL':self.url,'LDF_MODEL':'configured','PYTHONPATH':'src'}):
   r=subprocess.run([sys.executable,'-m','ldf.cli','doctor','--probe'],text=True,capture_output=True,env=os.environ.copy(),check=True)
   self.assertEqual(json.loads(r.stdout)['status'],'configured'); self.assertTrue(json.loads(r.stdout)['probed'])
   pathlib.Path(d,'feedback.jsonl').write_text('{"record_type":"issue"}'+chr(10)+'{"record_type":"transition"}'+chr(10))
   out=subprocess.run([sys.executable,'-m','ldf.cli','feedback','export','--format','jsonl'],text=True,capture_output=True,env=os.environ.copy(),check=True)
   self.assertEqual(len(out.stdout.splitlines()),2); [json.loads(line) for line in out.stdout.splitlines()]
 def test_invalid_regression_manifest_does_not_call_provider(self):
  with tempfile.TemporaryDirectory() as d:
   manifest=pathlib.Path(d,'bad.json'); manifest.write_text('{"cases":[{"id":"x","claim":"x","evidence":[],"expected":"wrong","evidence_ids":[]}]}')
   env=dict(os.environ,PYTHONPATH='src',LDF_BASE_URL=self.url,LDF_MODEL='configured',LDF_DATA_DIR=str(pathlib.Path(d,'data'))); Fake.calls=0
   r=subprocess.run([sys.executable,'-m','ldf.cli','regression',str(manifest)],text=True,capture_output=True,env=env,check=True)
   self.assertEqual(json.loads(r.stdout)['error_code'],'invalid_manifest'); self.assertEqual(Fake.calls,0)
 def test_mcp_evidence_tools_and_stale_source(self):
  from mcp import ClientSession, StdioServerParameters
  from mcp.client.stdio import stdio_client
  import asyncio
  async def run():
   with tempfile.TemporaryDirectory() as d:
    output=pathlib.Path(d,'output.txt'); output.write_text('Tests run: 2, Failures: 0, Errors: 0, Skipped: 0\n')
    env=dict(os.environ,PYTHONPATH='src',LDF_DATA_DIR=str(pathlib.Path(d,'data')))
    async with stdio_client(StdioServerParameters(command=sys.executable,args=['-m','ldf.mcp_server'],env=env)) as (rd,wr):
     async with ClientSession(rd,wr) as session:
      await session.initialize(); tools=await session.list_tools(); self.assertEqual(len(tools.tools),4)
      cli=subprocess.run([sys.executable,'-m','ldf.cli','source','register',str(output)],capture_output=True,text=True,env=env,check=True); ref=json.loads(cli.stdout)['ref_id']
      sm=await session.call_tool('ldf_summarize_output',{'source_ref':ref}); self.assertEqual(json.loads(sm.content[0].text)['status'],'pass')
      got=await session.call_tool('ldf_fetch_evidence',{'source_ref':ref,'lines':'1:1'}); self.assertEqual(json.loads(got.content[0].text)['lines'][0]['line'],1)
      output.write_text('changed\n'); stale=await session.call_tool('ldf_summarize_output',{'source_ref':ref}); self.assertEqual(json.loads(stale.content[0].text)['error_code'],'stale_source')
  asyncio.run(run())

if __name__=='__main__': unittest.main()


class Battery(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  cls.server=HTTPServer(('127.0.0.1',0),Fake); cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True); cls.thread.start(); cls.url=f'http://127.0.0.1:{cls.server.server_port}/v1'
 @classmethod
 def tearDownClass(cls): cls.server.shutdown(); cls.thread.join()
 def _battery(self,n=2):
  return {'claims':[{'id':f'c{i}','claim':f'claim number {i}'} for i in range(n)],'evidence':[{'id':'e1','text':'fact is true'}],'flow':'direct'}
 def test_battery_validates_shape(self):
  from ldf.core import validate_battery, Rejected
  with tempfile.TemporaryDirectory():
   ok=self._battery(); self.assertEqual(validate_battery(ok),ok)
   for bad in (
    {'claims':[],'evidence':[]},                                        # empty claims
    {'claims':[{'id':'a','claim':'x'},{'id':'a','claim':'y'}],'evidence':[{'id':'e1','text':'t'}]},  # dup id
    {'claims':[{'id':'a'}],'evidence':[{'id':'e1','text':'t'}]},        # missing claim text
    {'claims':[{'id':'a','claim':'x'} for _ in range(9)],'evidence':[{'id':'e1','text':'t'}]},  # >8
   ):
    with self.assertRaises(Rejected): validate_battery(bad)
   # empty evidence is accepted and abstains per claim, matching single-claim semantics
   accepted=validate_battery({'claims':[{'id':'a','claim':'x'}],'evidence':[]})
   self.assertEqual(accepted['claims'][0]['id'],'a')
 def test_battery_judges_each_claim_and_records_receipt(self):
  from ldf.core import judge_claims
  Fake.mode='ok'; Fake.calls=0
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d}):
   r=judge_claims(self._battery(3),{'url':self.url,'model':'configured','timeout':2})
   self.assertEqual(r['status'],'battery'); self.assertEqual(r['cached'],0)
   self.assertEqual(len(r['results']),3); self.assertEqual(Fake.calls,3)
   for i,x in enumerate(r['results']):
    self.assertEqual(x['claim_id'],f'c{i}'); self.assertEqual(x['verdict'],'supported'); self.assertFalse(x['cached'])
   rows=[json.loads(l) for l in pathlib.Path(d,'receipts.jsonl').read_text().splitlines()]
   batt=[x for x in rows if x.get('kind')=='battery']
   self.assertEqual(len(batt),1); self.assertEqual(batt[0]['claims'],3); self.assertEqual(batt[0]['provider_calls'],3)
 def test_battery_cache_hits_skip_provider(self):
  from ldf.core import judge_claims
  Fake.mode='ok'
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d}):
   first=judge_claims(self._battery(2),{'url':self.url,'model':'configured','timeout':2})
   self.assertEqual(first['cached'],0)
   Fake.calls=0
   second=judge_claims(self._battery(2),{'url':self.url,'model':'configured','timeout':2})
   self.assertEqual(second['cached'],2); self.assertEqual(Fake.calls,0)
   self.assertEqual([x['verdict'] for x in second['results']],['supported']*2)
   for x in second['results']: self.assertTrue(x['cached'])
 def test_cache_ttl_expiry_and_timestamp_safety(self):
  from datetime import datetime, timedelta, timezone
  from ldf.core import judge_claims
  Fake.mode='ok'; packet=self._battery(1); config={'url':self.url,'model':'configured'}
  now=datetime.now(timezone.utc)
  cases=[('fresh',(now-timedelta(seconds=30)).isoformat(),60,True),('expired',(now-timedelta(seconds=90)).isoformat(),60,False),('future',(now+timedelta(days=1)).isoformat(),60,False),('naive',now.replace(tzinfo=None).isoformat(),60,False),('malformed','bad',60,False),('missing',None,60,False),('disabled',now.isoformat(),0,False)]
  for name,stamp,ttl,hit in cases:
   with self.subTest(name=name), tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'LDF_CACHE_TTL_SECONDS':str(ttl)},clear=True):
    first=judge_claims(packet,config); path=pathlib.Path(d,'receipts.jsonl'); rows=[json.loads(line) for line in path.read_text().splitlines()]
    row=next(r for r in rows if r['request_id']==first['results'][0]['request_id'])
    if stamp is None: row.pop('timestamp')
    else: row['timestamp']=stamp
    path.write_text(''.join(json.dumps(r)+'\n' for r in rows)); Fake.calls=0
    result=judge_claims(packet,config)
    self.assertEqual(result['cached'],int(hit)); self.assertEqual(Fake.calls,0 if hit else 1)
 def test_cache_ttl_default_and_legacy_setting(self):
  from datetime import datetime, timedelta, timezone
  from ldf.core import judge_claims
  Fake.mode='ok'; packet=self._battery(1); config={'url':self.url,'model':'configured'}
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d},clear=True):
   first=judge_claims(packet,config); path=pathlib.Path(d,'receipts.jsonl'); rows=[json.loads(line) for line in path.read_text().splitlines()]
   row=next(r for r in rows if r['request_id']==first['results'][0]['request_id']); row['timestamp']=(datetime.now(timezone.utc)-timedelta(hours=25)).isoformat()
   path.write_text(''.join(json.dumps(r)+'\n' for r in rows))
   with patch.dict(os.environ,{'JEV_CACHE_TTL_SECONDS':'172800'}):
    self.assertEqual(judge_claims(packet,config)['cached'],1)
   Fake.calls=0; result=judge_claims(packet,config)
   self.assertEqual(result['cached'],0); self.assertEqual(Fake.calls,1)
 def test_cache_ttl_invalid_config_rejected(self):
  from ldf.core import judge_claims
  for value in ('-1','nope','1.5'):
   with self.subTest(value=value), tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d,'LDF_CACHE_TTL_SECONDS':value},clear=True):
    with self.assertRaises(Rejected) as error: judge_claims(self._battery(1))
    self.assertEqual(error.exception.code,'invalid_cache_ttl')
 def test_battery_receipt_links_complete_cached_results_and_attempts(self):
  from ldf.core import judge_claims
  Fake.mode='ok'; Fake.calls=0
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d},clear=True):
   packet=self._battery(2); first=judge_claims(packet,{'url':self.url,'model':'configured'})
   second=judge_claims(packet,{'url':self.url,'model':'configured'})
   self.assertEqual((first['cache_misses'],first['http_attempts'],second['cached'],second['http_attempts']),(2,2,2,0))
   for a,b in zip(first['results'],second['results']):
    self.assertEqual((b['status'],b['evidence_ids'],b['rationale']),('judged',a['evidence_ids'],a['rationale']))
   rows=[json.loads(line) for line in pathlib.Path(d,'receipts.jsonl').read_text().splitlines()]
   summary=next(x for x in rows if x['request_id']==second['request_id'])
   self.assertEqual([x['request_id'] for x in summary['claim_receipts']],[x['request_id'] for x in first['results']])
   self.assertTrue(all(x['battery_request_id']==first['request_id'] for x in rows if x.get('claim_id')))
 def test_battery_persistence_failure_preserves_completed_results(self):
  from ldf.core import judge_claims
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d},clear=True), patch('ldf.core._append',side_effect=OSError('disk full')):
   result=judge_claims(self._battery(1))
   self.assertEqual(result['persistence'],'failed'); self.assertEqual(result['results'][0]['persistence'],'failed')
   self.assertEqual((result['cache_misses'],result['http_attempts']),(1,0))
 def test_rejected_packet_and_corrupt_receipt_are_visible(self):
  from ldf.core import judge_claims
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d},clear=True):
   with self.assertRaises(Rejected) as error: judge({'claim':'','evidence':[]})
   self.assertEqual(error.exception.persistence,'recorded')
   row=json.loads(pathlib.Path(d,'receipts.jsonl').read_text()); self.assertEqual(row['failure_code'],'invalid_claim')
   pathlib.Path(d,'receipts.jsonl').write_bytes(b'{broken}\n')
   with self.assertRaises(Rejected) as corrupt: judge_claims(self._battery(1))
   self.assertEqual(corrupt.exception.code,'corrupt_storage'); self.assertIn('line 1',str(corrupt.exception))
 def test_usage_survives_malformed_provider_choice(self):
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d},clear=True):
   Fake.mode='missing_choice'
   result=judge({'claim':'x','evidence':[{'id':'e1','text':'x'}]},{'url':self.url,'model':'configured'})
   self.assertEqual(result['status'],'unavailable')
   row=json.loads(pathlib.Path(d,'receipts.jsonl').read_text())
   self.assertEqual(row['token_usage'],{'total_tokens':17}); self.assertTrue(row['http_attempted'])
 def test_receipt_provenance_uses_repository_revision(self):
  with tempfile.TemporaryDirectory() as d:
   # Clearing the environment drops PATH, which Windows needs to locate git.
   env={'LDF_DATA_DIR':d,'PATH':os.environ['PATH'],**({'SystemRoot':os.environ['SystemRoot']} if 'SystemRoot' in os.environ else {})}
   with patch.dict(os.environ,env,clear=True):
    judge({'claim':'x','evidence':[]})
    row=json.loads(pathlib.Path(d,'receipts.jsonl').read_text())
    revision=subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()
    self.assertEqual(row['git_revision'],revision)
    from importlib.metadata import PackageNotFoundError, version
    try: installed=version('local-decision-framework')
    except PackageNotFoundError: installed=None
    self.assertEqual(row['package_version'],installed)
 def test_battery_failure_propagates_per_claim(self):
  from ldf.core import judge_claims
  Fake.mode='failure'
  with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{'LDF_DATA_DIR':d}):
   r=judge_claims(self._battery(2),{'url':self.url,'model':'configured','timeout':2})
   self.assertEqual(r['status'],'battery')
   for x in r['results']:
    self.assertEqual(x['status'],'unavailable'); self.assertNotIn('verdict',x)
