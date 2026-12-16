import io
import time
import zipfile
from pathlib import Path

import pytest
from pydantic import ValidationError

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.st_project import apply_project_edits, index_project, unit_payload
from packages.contracts.st_code import (
    ST_LIMITS,
    STProjectChunkResult,
    STProjectFinding,
    STSourceEdit,
    STSourceFile,
    STStart,
)
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.fakes import FakeClient
from tests.st_fixtures import SOURCE
from tests.test_api import headers


def wait(client, run_id):
    for _ in range(400):
        run = client.get('/api/v1/st-runs/'+run_id).json()
        if run['status'] not in ('queued','running'):
            return run
        time.sleep(.02)
    raise AssertionError(run)


def body(**kwargs):
    return dict(schema_version='1.0', files=[dict(path='src/FB_Ratio.st',code=SOURCE)],
                actions=['review','comment','fix','test'], **kwargs)


def test_larger_single_and_project_limits():
    large = '\n'.join(['(* source documentation *)']*900) + '\n' + SOURCE
    assert STStart(schema_version='1.0',code=large).code == large
    files = [STSourceFile(path=f'{i}/same.st',code=large) for i in range(10)]
    assert len(STStart(schema_version='1.0',files=files).files)==10
    for bad in ['../source.st','/source.st','C:/source.st','a//b.st','a/./b.st','file.exe','a\n.st']:
        with pytest.raises(ValidationError):
            STSourceFile(path=bad,code=SOURCE)
    for request in [dict(files=[files[0],files[0]]), dict(files=files,code=SOURCE),
                    dict(files=[STSourceFile(path=f'{i}.st',code=SOURCE) for i in range(ST_LIMITS["st_files"]+1)]),
                    dict(files=[STSourceFile(path=f'{i}.st',code=large) for i in range(ST_LIMITS["st_chars"]//len(large)+1)])]:
        with pytest.raises(ValidationError):
            STStart(schema_version='1.0',**request)


def test_index_full_coverage_absolute_lines_and_bounded_context():
    large = '\n'.join(f'x := x + {i};' for i in range(1800))
    files=[STSourceFile(path='a.st',code=large),STSourceFile(path='lib.st',code=SOURCE),
           STSourceFile(path='main.st',code='PROGRAM Main\nVAR r: FB_Ratio; END_VAR\nr();\nEND_PROGRAM')]
    symbols,deps,units=index_project(files)
    assert {'source':'main.st','target':'lib.st','symbol':'FB_Ratio'} in deps
    for file in files:
        covered=[]
        for unit in [u for u in units if u.path==file.path]:
            payload=unit_payload(file,unit,files,symbols,deps)
            covered.extend(line['line'] for line in payload['source_lines'])
            assert len(payload['source_lines'])<=160
            assert sum(len(line['text']) for line in payload['source_lines'])<=6000
        assert covered==list(range(1,len(file.code.splitlines())+1))
    payload=unit_payload(files[2],units[-1],files,symbols,deps)
    assert any(s.get('name')=='FB_Ratio' and 'implementation' in s for s in payload['related_symbols'])


def test_project_full_flow_exports_scope_and_reopen(tmp_path):
    settings=Settings(state_dir=tmp_path)
    with TestClient(create_app(settings,client_factory=FakeClient)) as client:
        response=client.post('/api/v1/st-runs',json=body(),headers=headers(client))
        assert response.status_code==202,response.text
        run=wait(client,response.json()['run_id'])
        assert run['status']=='completed',run
        assert run['workflow_version']=='st-project-v2'
        assert run['project']['completed_units']==run['project']['total_units']==1
        assert run['project']['files'][0]['reviewed_lines']==16
        assert run['project']['tests'] and run['project']['unit_tests'][0]['status']=='draft'
        artifacts={f['name']:client.get(f['download_url']) for f in run['artifacts']}
        with zipfile.ZipFile(io.BytesIO(artifacts['project-results.zip'].content)) as archive:
            assert archive.read('original/src/FB_Ratio.st').decode()==SOURCE
            assert '项目分块注释' in archive.read('annotated/src/FB_Ratio.st').decode()
            assert 'tests/UT0001.st' in archive.namelist()
        assert artifacts['project-result.json'].json()['project']['plc_tests']=='not_run'
        client.app.state.platform.create_user('project-other','Other','project-other-password')
        token,_,_=client.app.state.platform.login('project-other','project-other-password')
        client.cookies.set('office_session',token)
        assert client.get('/api/v1/st-runs/'+run['run_id']).status_code==404
        assert client.get(run['artifacts'][0]['download_url']).status_code==404
    with TestClient(create_app(settings,client_factory=FakeClient,worker_enabled=False)) as client:
        saved=client.get('/api/v1/st-runs/'+run['run_id']).json()
        assert saved['project']==run['project']


def test_import_archive_preserves_paths_encoding_and_rejects_traversal(tmp_path):
    with TestClient(create_app(Settings(state_dir=tmp_path),client_factory=FakeClient,worker_enabled=False)) as client:
        data=io.BytesIO()
        with zipfile.ZipFile(data,'w') as archive:
            archive.writestr('甲/same.st',SOURCE.encode('gb18030'))
            archive.writestr('乙/same.st',SOURCE.encode('utf-16'))
            archive.writestr('image.bin',b'\x00\xff')
        result=client.post('/api/v1/st-project/import',files=[('files',('project.zip',data.getvalue()))],headers=headers(client))
        assert result.status_code==200,result.text
        assert [f['path'] for f in result.json()['files']]==['甲/same.st','乙/same.st']
        assert all(f['code']==SOURCE for f in result.json()['files'])
        assert result.json()['warnings']
        assert client.post('/api/v1/st-project/import',files=[('files',('x.st',SOURCE))]).status_code==403
        data=io.BytesIO()
        with zipfile.ZipFile(data,'w') as archive:
            archive.writestr('../outside.st',SOURCE)
        bad=client.post('/api/v1/st-project/import',files=[('files',('bad.zip',data.getvalue()))],headers=headers(client))
        assert bad.status_code==422
        duplicates=client.post('/api/v1/st-project/import',files=[('files',('a.st',SOURCE)),('files',('A.st',SOURCE))],headers=headers(client))
        assert duplicates.status_code==422
        raw=(Path(__file__).parent/'fixtures/archives/test_read_format_rar5_stored.rar').read_bytes()
        rar=client.post('/api/v1/st-project/import',files=[('files',('source.rar',raw))],headers=headers(client))
        assert rar.status_code==200 and rar.json()['files'][0]['path']=='helloworld.txt'


def test_partial_unknown_not_retried_and_retry_reuses_valid_windows(tmp_path):
    class Failure(FakeClient):
        fail=True
        async def st_generate(self,schema,payload,instruction,request_id):
            if self.fail and schema is STProjectChunkResult and payload['chunk_id']=='U0002':
                self.calls.append(('unknown',payload))
                raise DomainError('ST_RESULT_UNKNOWN','Disconnected',503)
            return await super().st_generate(schema,payload,instruction,request_id)
    fake=Failure()
    request=body()
    request['files'].append(dict(path='other.st',code=SOURCE))
    request['actions']=['review']
    with TestClient(create_app(Settings(state_dir=tmp_path),client_factory=lambda _:fake)) as client:
        run=wait(client,client.post('/api/v1/st-runs',json=request,headers=headers(client)).json()['run_id'])
        assert run['status']=='partial' and run['project']['completed_units']==1,run
        assert len([c for c in fake.calls if c[0]=='unknown'])==1
        assert client.get(run['artifacts'][-1]['download_url']).status_code==200
        fake.fail=False
        fake.calls.clear()
        response=client.post('/api/v1/st-runs',json={**request,'retry_from':run['run_id']},headers=headers(client,'project-retry'))
        assert response.status_code==202,response.text
        retried=wait(client,response.json()['run_id'])
        assert retried['status']=='completed',retried
        assert 'U0001/analysis' in retried['reused_stages']
        assert len([c for c in fake.calls if c[1].get('chunk_id')=='U0001' and c[0]=='st-project'])==0


def test_bad_receipt_corrected_once_and_cancel_preserves_checkpoint(tmp_path):
    class Bad(FakeClient):
        async def st_generate(self,schema,payload,instruction,request_id):
            value=await super().st_generate(schema,payload,instruction,request_id)
            if schema is STProjectChunkResult:
                value.source_sha256='wrong'
            return value
    fake=Bad()
    request=body()
    request['actions']=['comment']
    with TestClient(create_app(Settings(state_dir=tmp_path),client_factory=lambda _:fake)) as client:
        run=wait(client,client.post('/api/v1/st-runs',json=request,headers=headers(client)).json()['run_id'])
        assert run['status']=='partial'
        assert len(fake.calls)==2 and not run['project_checkpoints']
        assert run['project']['files'][0]['reviewed_lines']==0


def test_patches_cannot_change_interface_or_escape_ranges():
    bug=STProjectFinding(id='B00011',path='ratio.st',title='Division',severity='high',confidence='confirmed',
        line_start=13,line_end=13,evidence='Ratio := Numerator / Denominator;',explanation='zero',suggestion='guard',
        disposition='not_fixed',fix_explanation='pending')
    def edit(start,end,text):
        return STSourceEdit(line_start=start,line_end=end,replacement=text,bug_ids=[bug.id],explanation='guard')
    fixed=apply_project_edits(SOURCE,[edit(12,12,'IF Enable AND Denominator <> 0.0 THEN')],[bug])
    assert 'Denominator <> 0.0' in fixed
    with pytest.raises(ValueError):
        apply_project_edits(SOURCE,[edit(1,1,'FUNCTION_BLOCK Renamed')],[bug])
    with pytest.raises(ValueError):
        apply_project_edits(SOURCE,[edit(12,13,'IF Enable THEN'),edit(13,13,'Ratio := 0.0;')],[bug])
    with pytest.raises(ValueError):
        apply_project_edits(SOURCE,[edit(12,12,'IF Enable THEN IF TRUE THEN')],[bug])


def test_repair_cannot_hide_input_or_remove_output_write():
    source='PROGRAM Main\nVAR\nr: FB_Ratio;\ny: REAL;\nEND_VAR\nr(Denominator := 0.0);\ny := r.Ratio;\nEND_PROGRAM\n'
    bug=STProjectFinding(id='B00011',path='main.st',title='zero',severity='high',confidence='confirmed',
        line_start=6,line_end=7,evidence='r(Denominator := 0.0);',explanation='zero',suggestion='fix callee',
        disposition='not_fixed',fix_explanation='pending')
    for replacement in ['r(Denominator := 1.0);\ny := r.Ratio;', 'r(Denominator := 0.0);']:
        edit=STSourceEdit(line_start=6,line_end=7,replacement=replacement,bug_ids=[bug.id],explanation='bad repair')
        with pytest.raises(ValueError):
            apply_project_edits(source,[edit],[bug])


def test_project_cancellation_keeps_results_and_owner_retry(tmp_path):
    class SlowSecond(FakeClient):
        async def st_generate(self,schema,payload,instruction,request_id):
            if schema is STProjectChunkResult and payload['chunk_id']=='U0002':
                import asyncio
                await asyncio.sleep(10)
            return await super().st_generate(schema,payload,instruction,request_id)
    request=body()
    request['files'].append(dict(path='other.st',code=SOURCE))
    request['actions']=['comment']
    with TestClient(create_app(Settings(state_dir=tmp_path),client_factory=SlowSecond)) as client:
        run=client.post('/api/v1/st-runs',json=request,headers=headers(client)).json()
        for _ in range(200):
            run=client.get('/api/v1/st-runs/'+run['run_id']).json()
            if run.get('project',{}).get('completed_units')==1:
                break
            time.sleep(.02)
        assert run['project']['completed_units']==1
        cancelled=client.post('/api/v1/st-runs/'+run['run_id']+'/cancel',json={},headers=headers(client,'cancel')).json()
        assert cancelled['status']=='cancelled'
        assert 'U0001/analysis' in client.app.state.st_code.get(run['run_id']).project_checkpoints
        download=next(a for a in cancelled['artifacts'] if a['name']=='project-results.zip')
        assert client.get(download['download_url']).status_code==200
        saved=client.get('/api/v1/st-runs/'+run['run_id']).json()
        assert saved['status']=='cancelled'


def test_model_unavailable_stops_project_after_three_unknown_calls(tmp_path):
    class Offline(FakeClient):
        async def st_generate(self,schema,payload,instruction,request_id):
            self.calls.append(('unknown',payload))
            raise DomainError('ST_RESULT_UNKNOWN','Disconnected',503)
    fake=Offline()
    request=body()
    request['files']=[dict(path=f'{i}.st',code=SOURCE) for i in range(6)]
    with TestClient(create_app(Settings(state_dir=tmp_path),client_factory=lambda _:fake)) as client:
        run=wait(client,client.post('/api/v1/st-runs',json=request,headers=headers(client)).json()['run_id'])
        assert run['status']=='partial' and len(fake.calls)==3
        assert sum(u['status']=='pending' for u in run['project']['units'])==3
        output=client.get(next(a['download_url'] for a in run['artifacts'] if a['name']=='project-results.zip'))
        with zipfile.ZipFile(io.BytesIO(output.content)) as archive:
            assert all(archive.read(f'proposed/{i}.st').decode()==SOURCE for i in range(6))


def test_budget_keeps_primary_source_and_reports_context_omission():
    from packages.adapters.st_project import bounded_payload
    payload={'source_lines':[{'line':1,'text':'x := 1;'}], 'instructions':'工程要求不能截断',
             'related_symbols':[{'implementation':'x'*2000}]*20}
    bounded=bounded_payload(payload,4000)
    assert bounded['source_lines']==payload['source_lines']
    assert bounded['instructions']==payload['instructions']
    assert bounded['context_notice']
    with pytest.raises(DomainError,match='预算'):
        bounded_payload({'instructions':'x'*10000},1000)


def test_numeric_algorithm_and_fb_scan_cannot_be_silently_removed():
    source='PROGRAM P\nVAR\ny: REAL;\ns: FB_Source;\nEND_VAR\ns(InputValue := 2.0);\ny := 0.0;\ny := y + 1.0;\ny := y + 2.0;\nEND_PROGRAM\n'
    bug=STProjectFinding(id='B00011',path='p.st',title='test',severity='high',confidence='confirmed',
        line_start=6,line_end=9,evidence='test',explanation='test',suggestion='test',disposition='not_fixed',fix_explanation='test')
    for edit in [STSourceEdit(line_start=7,line_end=9,replacement='y := 0.0;',bug_ids=[bug.id],explanation='bad'),
                 STSourceEdit(line_start=6,line_end=6,replacement='IF FALSE THEN\ns(InputValue := 2.0);\nEND_IF;',bug_ids=[bug.id],explanation='bad')]:
        with pytest.raises(ValueError):
            apply_project_edits(source,[edit],[bug])


@pytest.mark.asyncio
async def test_project_native_schema_uses_line_arrays_and_bounds(tmp_path,monkeypatch):
    import json

    import httpx

    from packages.adapters import st_model
    from packages.contracts.st_code import STProjectRepair
    config=tmp_path/'provider.json'
    config.write_text(json.dumps({'provider':{'local':{'options':{'baseURL':'http://model.invalid/v1','apiKey':'test-key'}}}}))
    monkeypatch.setenv('DEMO_PROVIDER_CONFIG',str(config))
    sent=[]
    def handler(request):
        body=json.loads(request.content)
        sent.append(body)
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({
            'chunk_id':'U0001','source_sha256':'a'*64,'edits':[]})}}]})
    original=httpx.AsyncClient
    monkeypatch.setattr(st_model.httpx,'AsyncClient',lambda **kwargs:original(**kwargs,transport=httpx.MockTransport(handler)))
    payload=dict(chunk_id='U0001',source_sha256='a'*64,line_start=1,line_end=16,
                 single_edit_repair=dict(line_start=12,line_end=15,allowed_bug_ids=['B00011']))
    await st_model.generate(Settings(provider='local',model='test'),STProjectRepair,payload,'test','test-request')
    schema=sent[0]['response_format']['json_schema']['schema']
    assert sent[0]['max_tokens']==6144
    assert schema['properties']['source_sha256']['const']=='a'*64
    edit=schema['$defs']['STProjectEdit']['properties']
    assert edit['replacement_lines']['type']=='array'
    assert edit['line_start']['const']==12 and edit['line_end']['const']==15
    assert edit['line_start']['minimum']==1 and edit['line_end']['maximum']==16
    with pytest.raises(DomainError,match='预算'):
        await st_model.generate(Settings(provider='local',model='test'),STProjectRepair,
                                dict(**payload,instructions='x'*26000),'test','too-long')
    assert len(sent)==1


def test_middle_windows_include_pou_scan_reset_with_original_lines():
    code = 'PROGRAM Weighted\nVAR\nValue, Result: LREAL;\nEND_VAR\nResult := 0.0;\n'
    code += '\n'.join(f'Result := Result + Value * {i}.0;' for i in range(720))
    code += '\nEND_PROGRAM\n'
    file = STSourceFile(path='folder/weights.st', code=code)
    symbols, dependencies, units = index_project([file])
    assert len(units) > 3
    for unit in units[1:]:
        payload = unit_payload(file, unit, [file], symbols, dependencies)
        assert {'line': 5, 'text': 'Result := 0.0;'} in payload['pou_entry_lines']
        assert all(code.splitlines()[line['line']-1] == line['text'] for line in payload['pou_entry_lines'])
        assert payload['verified_initializations'][0]['variable'] == 'Result'
        assert payload['verified_initializations'][0]['line'] == 5


def test_initialization_proof_declines_control_flow_calls_and_external_state():
    from packages.adapters.st_project import scan_initializations
    for body in ['IF Enable THEN\nx := 0.0;\nEND_IF;\nx := x + Value;',
                 'x := 0.0;\nf();\nx := x + Value;',
                 'x := x + Value;\nx := 0.0;',
                 'x := 0.0;\nRETURN;\nx := x + Value;']:
        f = STSourceFile(path='x.st', code='PROGRAM X\nVAR\nx, Value: REAL;\nEND_VAR\n'+body+'\nEND_PROGRAM\n')
        symbols, _, _ = index_project([f])
        assert scan_initializations(f, symbols) == []
    f = STSourceFile(path='x.st', code='PROGRAM X\nVAR_EXTERNAL\nx, Value: REAL;\nEND_VAR\nx := 0.0;\nx := x + Value;\nEND_PROGRAM\n')
    symbols, _, _ = index_project([f])
    assert scan_initializations(f, symbols) == []


def test_repair_rejects_invented_epsilon_threshold():
    bug = STProjectFinding(id='B00011',path='p.st',title='zero division',severity='high',confidence='confirmed',
        line_start=13,line_end=13,evidence='Numerator / Denominator',explanation='zero',suggestion='check zero',
        disposition='not_fixed',fix_explanation='pending')
    edit = STSourceEdit(line_start=12,line_end=15,
        replacement='IF Enable THEN\nIF ABS(Denominator) > 1.0E-6 THEN\nRatio := Numerator / Denominator;\nValid := TRUE;\nEND_IF;\nEND_IF;',
        bug_ids=[bug.id], explanation='unsafe threshold')
    with pytest.raises(ValueError, match='阈值'):
        apply_project_edits(SOURCE, [edit], [bug])


def test_fix_in_then_body_preserves_unspecified_disabled_policy():
    bug = STProjectFinding(id='B00011',path='p.st',title='zero division',severity='high',confidence='confirmed',
        line_start=13,line_end=13,evidence='Numerator / Denominator',explanation='zero',suggestion='check zero',
        disposition='not_fixed',fix_explanation='pending')
    body = 'IF Enable THEN\nIF Denominator <> 0.0 THEN\nRatio := Numerator / Denominator;\nValid := TRUE;\nELSE\nValid := FALSE;\nEND_IF;\n'
    good = STSourceEdit(line_start=12,line_end=15,replacement=body+'END_IF;',bug_ids=[bug.id],explanation='check zero')
    assert 'Denominator <> 0.0' in apply_project_edits(SOURCE,[good],[bug])
    for bad in [body+'ELSE\nValid := FALSE;\nEND_IF;',body.replace('IF Enable THEN','IF Enable AND Denominator <> 0.0 THEN')+'END_IF;']:
        with pytest.raises(ValueError, match='分支'):
            apply_project_edits(SOURCE,[good.model_copy(update={'replacement':bad})],[bug])


def test_model_confidence_cannot_invent_disabled_output_policy():
    from packages.adapters.st_project_workflow import classify_finding
    bug = STProjectFinding(id='B00012',path='p.st',title='禁用时输出未复位',severity='medium',confidence='confirmed',
        line_start=12,line_end=15,evidence='IF Enable THEN',explanation='禁用后 Valid 保持上次扫描 TRUE',
        suggestion='增加 ELSE 清零',disposition='not_fixed',fix_explanation='pending',category='correctness',repair_scope='local')
    for instructions in ['', '请检查除零问题', '优化这个项目，增加注释']:
        classified = classify_finding(bug.model_copy(), instructions)
        assert classified.confidence == 'possible' and classified.repair_scope == 'manual'
        assert classified.disposition == 'needs_context'
    classified = classify_finding(bug.model_copy(), '工程约定：Enable=FALSE 时必须 Valid=FALSE，Ratio清零。')
    assert classified.confidence == 'confirmed' and classified.repair_scope == 'local'


def test_model_reset_hallucination_corrected_against_full_source(tmp_path):
    code = 'PROGRAM Weighted\nVAR\nValue, Result: LREAL;\nEND_VAR\nResult := 0.0;\nResult := Result + Value;\nEND_PROGRAM\n'
    class WrongReset(FakeClient):
        analyses = 0
        async def st_generate(self, schema, payload, instruction, request_id):
            value = await super().st_generate(schema, payload, instruction, request_id)
            if schema is STProjectChunkResult:
                self.analyses += 1
                if not payload['correction']:
                    return schema.model_validate(dict(**value.model_dump(exclude={'findings'}), findings=[dict(
                        title='缺少复位', severity='high', confidence='confirmed', line_start=6, line_end=6,
                        explanation='Result跨扫描无限增长', suggestion='入口清零')]))
                assert '第5行' in payload['correction']
            return value
    fake = WrongReset()
    request = dict(schema_version='1.0', files=[dict(path='w.st',code=code)], actions=['review','fix'])
    with TestClient(create_app(Settings(state_dir=tmp_path),client_factory=lambda _:fake)) as client:
        run=wait(client,client.post('/api/v1/st-runs',json=request,headers=headers(client)).json()['run_id'])
        assert run['status']=='completed', run
        assert not run['project']['files'][0]['bugs']
        assert fake.analyses==2


@pytest.mark.asyncio
async def test_native_project_schema_limits_actions_and_unrelated_integration(tmp_path, monkeypatch):
    import json

    import httpx

    from packages.adapters import st_model
    from packages.contracts.st_code import STProjectIntegration
    from tests.st_project_fixtures import generated

    config = tmp_path/'provider.json'
    config.write_text(json.dumps({'provider':{'local':{'options':{'baseURL':'http://model.invalid/v1','apiKey':'test'}}}}))
    monkeypatch.setenv('DEMO_PROVIDER_CONFIG', str(config))
    sent = []
    current = {}
    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':
            generated(current['schema'],current['payload']).model_dump_json()}}]})
    original = httpx.AsyncClient
    monkeypatch.setattr(st_model.httpx,'AsyncClient',lambda **kwargs:original(**kwargs,transport=httpx.MockTransport(handler)))
    payload = dict(path='a.st',chunk_id='U0001',source_sha256='a'*64,line_start=1,line_end=16,
                   allowed_paths=['a.st'],dependencies=[],file_findings=[],actions=['comment'])
    for schema in (STProjectChunkResult, STProjectIntegration):
        current.update(schema=schema,payload=payload)
        await st_model.generate(Settings(provider='local',model='test'),schema,payload,'test','test')
    analysis, integration = [b['response_format']['json_schema']['schema'] for b in sent]
    assert analysis['properties']['findings']['maxItems']==0
    assert analysis['properties']['comments']['maxItems']==12
    assert {'category','repair_scope'} <= set(analysis['$defs']['STProjectLocalFinding']['required'])
    assert integration['properties']['findings']['maxItems']==0
    assert integration['properties']['tests']['maxItems']==0


@pytest.mark.parametrize('failure', ['unsafe', 'unknown', 'invalid_json'])
def test_repair_failure_preserves_review_and_original_source(tmp_path, failure):
    from packages.contracts.st_code import STProjectRepair
    source = 'PROGRAM Main\nVAR\nr: FB_Ratio;\ny: REAL;\nEND_VAR\nr(Denominator := 0.0);\ny := r.Ratio;\nEND_PROGRAM\n'
    class BadRepair(FakeClient):
        repair_calls = 0
        recovered = False
        async def st_generate(self, schema, payload, instruction, request_id):
            if schema is STProjectRepair:
                self.repair_calls += 1
                if self.recovered:
                    return schema(chunk_id=payload['chunk_id'], source_sha256=payload['source_sha256'], edits=[])
                if failure == 'unknown':
                    raise DomainError('ST_RESULT_UNKNOWN', 'connection lost', 503)
                if failure == 'invalid_json':
                    raise DomainError('ST_OUTPUT_INVALID', 'Invalid JSON', 503)
                return schema(chunk_id=payload['chunk_id'], source_sha256=payload['source_sha256'],
                              edits=[dict(line_start=6, line_end=6, replacement_lines=['r(Denominator := 1.0);'],
                                          bug_ids=['B00011'], explanation='hide input')])
            value = await super().st_generate(schema, payload, instruction, request_id)
            if schema is STProjectChunkResult:
                value = schema.model_validate(dict(**value.model_dump(exclude={'findings'}), findings=[dict(
                    title='zero input', severity='high', confidence='confirmed', line_start=6, line_end=6,
                    explanation='zero input', suggestion='check denominator', category='correctness', repair_scope='local')]))
            return value
    fake = BadRepair()
    request = dict(schema_version='1.0', files=[dict(path='main.st', code=source)], actions=['review','fix','comment'])
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=lambda _:fake)) as client:
        run = wait(client, client.post('/api/v1/st-runs', json=request, headers=headers(client)).json()['run_id'])
        assert run['status'] == ('completed' if failure == 'unsafe' else 'partial'), run
        assert run['project']['completed_units'] == 1
        unit = run['project']['units'][0]
        assert unit['status'] == 'completed'
        assert unit['repair_status'] == ('withheld' if failure == 'unsafe' else 'failed')
        file = run['project']['files'][0]
        assert file['reviewed_lines'] == len(source.splitlines())
        assert file['fixed_code'] == source and file['annotated_code']
        assert file['bugs'][0]['disposition'] == 'not_fixed'
        assert fake.repair_calls == (1 if failure == 'unknown' else 2)
        if failure == 'unknown':
            fake.recovered = True
            retried = wait(client, client.post('/api/v1/st-runs', json={**request,'retry_from':run['run_id']},
                                               headers=headers(client,'repair-retry')).json()['run_id'])
            assert retried['status'] == 'completed', retried
            assert 'U0001/analysis' in retried['reused_stages']
            assert retried['project']['files'][0]['reviewed_lines'] == len(source.splitlines())
            assert retried['project']['files'][0]['fixed_code'] == source


@pytest.mark.parametrize('category,scope,end', [('performance','local',13), ('correctness','dependency',13), ('correctness','local',100)])
def test_unbounded_and_nonlocal_findings_do_not_trigger_rewrites(tmp_path, category, scope, end):
    from packages.contracts.st_code import STProjectRepair
    source = 'PROGRAM P\nVAR\nx: REAL;\nEND_VAR\n' + 'x := x + 1.0;\n'*100 + 'END_PROGRAM\n'
    class Advisory(FakeClient):
        async def st_generate(self, schema, payload, instruction, request_id):
            assert schema is not STProjectRepair
            value = await super().st_generate(schema, payload, instruction, request_id)
            if schema is STProjectChunkResult:
                value = schema.model_validate(dict(**value.model_dump(exclude={'findings'}), findings=[dict(
                    title='需要复核', severity='medium', confidence='confirmed', line_start=5, line_end=end,
                    explanation='需要工程条件', suggestion='复核工程条件', category=category, repair_scope=scope)]))
            return value
    request = dict(schema_version='1.0', files=[dict(path='p.st', code=source)], actions=['review','fix'])
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=Advisory)) as client:
        run = wait(client, client.post('/api/v1/st-runs', json=request, headers=headers(client)).json()['run_id'])
        assert run['status'] == 'completed', run
        assert run['project']['files'][0]['fixed_code'] == source
        assert run['project']['files'][0]['bugs'][0]['disposition'] != 'fixed'
