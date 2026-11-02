"""The normal browser upload preserves the translator's filename extension."""
import json
from types import SimpleNamespace
import httpx
import pytest
from onshape_native import server


@pytest.mark.parametrize('label, expected', [(None, 'fixture.step'), ('Readable fixture', 'Readable fixture.step'), ('kept.STEP', 'kept.STEP'), ('kept%2Estep', 'kept%2Estep')])
async def test_import_filename_preserves_source_format(tmp_path, monkeypatch, label, expected):
    source = tmp_path / 'fixture.step'
    source.write_bytes(b'synthetic transport payload')
    calls = []
    class Http:
        async def request(self, method, endpoint, **kwargs):
            body = b''.join([piece async for piece in kwargs['content']])
            calls.append(body)
            assert method == 'POST'
            assert f'\r\n{expected}\r\n'.encode() in body
            assert b'filename="fixture.step"' in body
            assert source.read_bytes() in body
            return httpx.Response(200, json={'requestState': 'DONE'})
    catalog = SimpleNamespace(schema=lambda operation: {'requestBody': {'content': {'multipart/form-data': {}}}},
                              resolve=lambda *args: ('POST', '/api/v9/translations/d/synthetic/w/synthetic'))
    monkeypatch.setattr(server, 'svc', lambda: SimpleNamespace(catalog=catalog, client=SimpleNamespace(http=Http()),
        store=SimpleNamespace(response=lambda value: value)))
    fields = {'translate': 'true'}
    if label is not None:
        fields['encodedFilename'] = label
    original = dict(fields)
    result = json.loads(await server.api_upload('createTranslation', [{'field': 'file', 'path': str(source)}], fields=fields))
    assert result['status'] == 200 and len(calls) == 1
    assert fields == original
