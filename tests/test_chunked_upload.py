import base64
import httpx
import pytest
from onshape_native.bridge import create_app, validate_job, BridgeError


async def test_large_multipart_stream_pins_tab_and_sends_once():
    config = {"host":"127.0.0.1", "port":8766, "token":"synthetic-token"}
    app = create_app(config)
    phases, lengths, finishes = [], [], []
    async def dispatch(job, **kwargs):
        phase = job['upload_phase']; phases.append(phase)
        if phase != 'start': assert job['tab_id'] == 123
        if phase == 'chunk': lengths.append(len(base64.b64decode(job['body_base64'])))
        if phase == 'finish': finishes.append(job['upload_size'])
        return {'status':200, 'body':{'imported':phase == 'finish'}, 'tab_id':123}
    app.state.broker.dispatch = dispatch
    async def content():
        for _ in range(65): yield b'x' * (1024*1024)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://127.0.0.1:8766') as client:
        response = await client.post('/api/v17/translations/d/'+'a'*24+'/w/'+'b'*24,
            headers={'Authorization':'Bearer synthetic-token','Content-Type':'multipart/form-data; boundary=fixture'},content=content())
    assert response.status_code == 200
    assert response.json() == {'imported':True}
    assert phases.count('start') == phases.count('finish') == 1
    assert sum(lengths) == finishes[0] == 65*1024*1024
    assert max(lengths) <= 1024*1024


def test_chunk_job_checks():
    job = {'kind':'rest','method':'POST','path':'/api/v17/translations/d/a/w/b',
           'upload_id':'a'*32,'upload_phase':'chunk','body_base64':base64.b64encode(b'x'*(1024*1024+1)).decode()}
    with pytest.raises(BridgeError,match='1 MiB'):validate_job(job)
    with pytest.raises(BridgeError,match='Invalid upload'):validate_job({**job,'upload_id':'../../file'})
