import asyncio,base64
import httpx,pytest
from onshape_native import client as module

@pytest.mark.parametrize('status',[400,429])
def test_text_error_is_decoded_bounded_and_never_replayed(monkeypatch,status):
    monkeypatch.setattr(module,'load_config',lambda:{'port':8766,'token':'synthetic'})
    calls=[];message='Synthetic invalid field — Ω. '+('detail '*1000)
    def reply(request):
        calls.append(request)
        return httpx.Response(200,json={'status':status,'encoding':'base64','contentType':'text/plain; charset=utf-8','body':base64.b64encode(message.encode()).decode(),'response_headers':{'retry-after':'120'}})
    async def run():
        c=module.Client(transport=httpx.MockTransport(reply))
        try:
            with pytest.raises(module.OnshapeError) as captured:await c.request('POST','/api/v9/synthetic',body={})
            e=captured.value
            assert e.status==status
            assert 'Synthetic invalid field — Ω.' in e.response_excerpt
            assert len(e.response_excerpt)==600
            assert len(calls)==1
            if status==429:assert e.rate_limit['retry_after_seconds']==120
        finally:await c.close()
    asyncio.run(run())

def test_malformed_error_encoding_does_not_mask_the_http_failure(monkeypatch):
    monkeypatch.setattr(module,'load_config',lambda:{'port':8766,'token':'synthetic'})
    def reply(request):return httpx.Response(200,json={'status':400,'encoding':'base64','body':'!invalid!'})
    async def run():
        c=module.Client(transport=httpx.MockTransport(reply))
        try:
            with pytest.raises(module.OnshapeError) as e:await c.request('GET','/api/v9/synthetic')
            assert e.value.status==400 and '!invalid!' in e.value.response_excerpt
        finally:await c.close()
    asyncio.run(run())
