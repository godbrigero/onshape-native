"""Unknown export delivery can be inspected by its own receipt without a new write."""
import httpx
import pytest

from onshape_native.bridge import BridgeError, create_app
from onshape_native.ui_exports import UIExports, ExportError
from test_ui_exports import AUTH, CONFIG, D, ROOT, TARGET


class LostReply:
    def __init__(self):
        self.calls=[]
        self.connection=None
        self.match=True
        self.document=D
    async def __call__(self,job):
        self.calls.append(job)
        if job['method']=='POST':
            self.connection=job['body']['connectionId']
            raise BridgeError('Frame with ID 0 was removed')
        assert job['path']=='/api/notifications'
        return {'status':200,'body':{'notifications':{'items':[{
            'eventKey':'Download:'+(self.connection if self.match else 'another-connection'),
            'message':'synthetic-file,'+self.document}]}}}


async def test_lost_reply_preserves_receipt_and_only_explicit_inspection_can_resolve(tmp_path):
    ui=LostReply(); exports=UIExports(ui,tmp_path)
    with pytest.raises(BridgeError) as lost:
        await exports.create(TARGET,{'formatName':'STEP'})
    tid=lost.value.details['translationId']
    assert lost.value.details['translation']['submissionOutcome']=='unknown'
    default=await UIExports(ui,tmp_path).poll(tid)
    assert default['body']['requestState']=='FAILED' and len(ui.calls)==1
    reconciled=await UIExports(ui,tmp_path).poll(tid,inspect_unknown=True)
    assert reconciled['body']['requestState']=='DONE'
    assert reconciled['body']['resultExternalDataIds']==['synthetic-file']
    assert [c['method'] for c in ui.calls]==['POST','GET']


async def test_unrelated_notification_cannot_resolve_unknown_submission(tmp_path):
    ui=LostReply(); ui.match=False; exports=UIExports(ui,tmp_path)
    with pytest.raises(BridgeError) as lost:await exports.create(TARGET,{'formatName':'STEP'})
    tid=lost.value.details['translationId']
    response=await UIExports(ui,tmp_path).poll(tid,inspect_unknown=True)
    assert response['body']['requestState']=='ACTIVE'
    assert response['body']['submissionOutcome']=='unknown'
    assert response['body']['resultExternalDataIds']==[]
    assert len(ui.calls)==2


async def test_matching_connection_with_wrong_document_never_yields_a_file(tmp_path):
    ui=LostReply(); ui.document='f'*24; exports=UIExports(ui,tmp_path)
    with pytest.raises(BridgeError) as lost:await exports.create(TARGET,{'formatName':'STEP'})
    with pytest.raises(ExportError,match='invalid document/file'):
        await UIExports(ui,tmp_path).poll(lost.value.details['translationId'],inspect_unknown=True)
    assert [c['method'] for c in ui.calls]==['POST','GET']


async def test_http_unknown_receipt_is_available_for_read_only_recovery(tmp_path):
    ui=LostReply(); app=create_app(CONFIG)
    app.state.ui_exports.dispatch, app.state.ui_exports.root=ui,tmp_path
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://127.0.0.1:8766') as http:
        first=await http.post('/native'+ROOT+'/translations',headers=AUTH,json={'formatName':'STEP'})
        assert first.status_code==502
        tid=first.json()['translationId']
        assert first.json()['translation']['submissionOutcome']=='unknown'
        second=await http.get('/native/api/v17/translations/'+tid,headers=AUTH,params={'inspectUnknown':'true'})
    assert second.status_code==200 and second.json()['requestState']=='DONE'
    assert [c['method'] for c in ui.calls]==['POST','GET']


async def test_client_receipt_recovers_even_when_caller_received_no_response(tmp_path):
    ui=LostReply(); app=create_app(CONFIG)
    app.state.ui_exports.dispatch, app.state.ui_exports.root=ui,tmp_path
    receipt='1'*32
    headers={**AUTH,'X-Onshape-Native-Receipt':receipt}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://127.0.0.1:8766') as http:
        # Discard the entire first response, as if the provider/worker died.
        await http.post('/native'+ROOT+'/translations',headers=headers,json={'formatName':'STEP'})
        lookup=await http.get('/native/api/v17/exportreceipts/'+receipt,headers=AUTH)
        assert lookup.status_code==200
        assert lookup.json()['request']=={'method':'POST','path':ROOT+'/translations','body':{'formatName':'STEP'}}
        tid=lookup.json()['translation']['id']
        final=await http.get('/native/api/v17/translations/'+tid,headers=AUTH,params={'inspectUnknown':'true'})
    assert final.status_code==200 and final.json()['requestState']=='DONE'
    assert [c['method'] for c in ui.calls]==['POST','GET']
    assert all('X-Onshape-Native-Receipt' not in c.get('request_headers',{}) for c in ui.calls)


async def test_client_receipt_is_bound_to_exact_request_and_survives_restart(tmp_path):
    ui=LostReply(); app=create_app(CONFIG)
    app.state.ui_exports.dispatch, app.state.ui_exports.root=ui,tmp_path
    receipt='2'*32; headers={**AUTH,'X-Onshape-Native-Receipt':receipt}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://127.0.0.1:8766') as http:
        first=await http.post('/native'+ROOT+'/translations',headers=headers,json={'formatName':'STEP'})
    app=create_app(CONFIG);app.state.ui_exports.dispatch,app.state.ui_exports.root=ui,tmp_path
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://127.0.0.1:8766') as http:
        repeated=await http.post('/native'+ROOT+'/translations',headers=headers,json={'formatName':'STEP'})
        conflict=await http.post('/native'+ROOT+'/translations',headers=headers,json={'formatName':'GLTF'})
    assert first.status_code==502 and repeated.status_code==200
    assert repeated.json()['id']==first.json()['translationId']
    assert conflict.status_code==409
    assert len(ui.calls)==1


async def test_receipt_lookup_requires_auth_and_missing_receipt_is_not_a_replay(tmp_path):
    app=create_app(CONFIG);app.state.ui_exports.root=tmp_path
    calls=[]
    async def never(job):calls.append(job);raise AssertionError('No upstream request allowed')
    app.state.ui_exports.dispatch=never
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://127.0.0.1:8766') as http:
        unauthorized=await http.get('/native/api/v17/exportreceipts/'+'3'*32)
        missing=await http.get('/native/api/v17/exportreceipts/'+'3'*32,headers=AUTH)
    assert unauthorized.status_code==401 and missing.status_code==404 and calls==[]


async def test_receipt_is_saved_before_dispatch_and_header_never_reaches_onshape(tmp_path):
    receipt='4'*32; app=create_app(CONFIG)
    exports=app.state.ui_exports;exports.root=tmp_path
    async def dispatch(job):
        bound=exports.receipt(receipt)
        assert bound['translation']['submissionOutcome']=='unknown'
        assert bound['request_sha256']==exports.request_digest(bound['request'])
        assert job.get('request_headers')=={}
        return {'status':200,'body':{}}
    exports.dispatch=dispatch
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://127.0.0.1:8766') as http:
        result=await http.post('/native'+ROOT+'/translations',headers={**AUTH,'X-Onshape-Native-Receipt':receipt},json={'formatName':'STEP'})
    assert result.status_code==200


async def test_recovered_receipt_preserves_definite_rate_rejection_and_deadline(tmp_path):
    receipt='5'*32;app=create_app(CONFIG);exports=app.state.ui_exports;exports.root=tmp_path
    async def limited(job):return {'status':429,'body':'limited','response_headers':{'retry-after':'120'}}
    exports.dispatch=limited
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://127.0.0.1:8766') as http:
        first=await http.post('/native'+ROOT+'/translations',headers={**AUTH,'X-Onshape-Native-Receipt':receipt},json={'formatName':'STEP'})
        restored=await http.get('/native/api/v17/exportreceipts/'+receipt,headers=AUTH)
    assert first.status_code==429
    evidence=restored.json()['translation']['rejection']
    assert evidence['http_status']==429 and evidence['retry_after']=='120' and evidence['resume_at']
    assert evidence['resource']==f'/api/documents/d/{D}/w/{TARGET["rid"]}/translate'


async def test_receipt_directory_cannot_escape_the_private_export_cache(tmp_path):
    root=tmp_path/'cache';root.mkdir();outside=tmp_path/'outside';outside.mkdir()
    (root/'receipts').symlink_to(outside,target_is_directory=True)
    exports=UIExports(LostReply(),root)
    with pytest.raises(ExportError,match='remain in their cache'):
        exports.receipt('6'*32)
    assert list(outside.iterdir())==[]


async def test_concurrent_matching_client_receipts_never_create_a_second_upstream_export(tmp_path):
    import asyncio
    ui=LostReply();app=create_app(CONFIG);app.state.ui_exports.dispatch,app.state.ui_exports.root=ui,tmp_path
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://127.0.0.1:8766') as http:
        async def post():
            return await http.post('/native'+ROOT+'/translations',headers={**AUTH,'X-Onshape-Native-Receipt':'7'*32},json={'formatName':'STEP'})
        results=await asyncio.gather(post(),post())
    assert sorted(r.status_code for r in results)==[200,502]
    assert len(ui.calls)==1
