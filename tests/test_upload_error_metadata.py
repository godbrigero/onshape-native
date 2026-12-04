"""Multipart errors retain precise pacing and route evidence without replay."""
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from onshape_native import client, server
from onshape_native.client import OnshapeError

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def clock(monkeypatch):
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(client, 'datetime', Fixed)


@pytest.mark.parametrize('header', ['120', 'Mon, 02 Nov 2026 12:02:00 GMT'])
def test_retry_after_reports_observation_and_absolute_resume(clock, header):
    value = client.rate_metadata({'Retry-After': header})
    assert value['observed_at'] == NOW.isoformat()
    assert value['resume_at'] == '2026-11-02T12:02:00+00:00'
    assert value['retry_after_seconds'] == 120 and value['reset_known']


@pytest.mark.parametrize('header', [None, 'not-a-date', '9' * 500])
def test_missing_invalid_or_unrepresentable_reset_is_not_guessed(clock, header):
    value = client.rate_metadata({'Retry-After': header} if header else {})
    assert value['retry_after'] == header
    assert value['resume_at'] is None and value['reset_known'] is False


def upload_service(tmp_path, monkeypatch, response=None, error=None):
    source = tmp_path / 'synthetic-fixture.step'
    source.write_bytes(b'synthetic multipart payload; not geometry qualification')
    calls = []
    class Http:
        async def request(self, method, endpoint, **kwargs):
            calls.append((method, endpoint))
            data = b''.join([part async for part in kwargs['content']])
            assert source.read_bytes() in data
            if error:
                raise error
            return response
    catalog = SimpleNamespace(schema=lambda operation: {'requestBody': {'content': {'multipart/form-data': {}}}},
        resolve=lambda *args: ('POST', '/api/v9/blobelements/d/synthetic/w/workspace'))
    monkeypatch.setattr(server, 'svc', lambda: SimpleNamespace(catalog=catalog,
        client=SimpleNamespace(http=Http()), store=SimpleNamespace(response=lambda value: value)))
    return source, calls


@pytest.mark.parametrize('json_body', [True, False])
async def test_upload_429_preserves_route_and_valid_reset_without_replay(tmp_path, monkeypatch, clock, json_body):
    response = httpx.Response(429, headers={'Retry-After': '120'},
        **({'json': {'message': 'Too many requests'}} if json_body else {'content': b'Too many requests'}))
    source, calls = upload_service(tmp_path, monkeypatch, response=response)
    with pytest.raises(OnshapeError) as caught:
        await server.api_upload('uploadFileCreateElement', [{'field': 'file', 'path': str(source)}])
    error = caught.value
    assert error.status == 429
    assert error.rate_limit['resume_at'] == '2026-11-02T12:02:00+00:00'
    assert error.rate_limit['method'] == 'POST'
    assert error.rate_limit['resource'] == '/api/v9/blobelements/d/synthetic/w/workspace'
    assert 'POST /api/v9/blobelements/' in str(error)
    assert '2026-11-02T12:02:00+00:00' in str(error)
    assert 'Reset is unknown' not in str(error)
    assert len(calls) == 1


@pytest.mark.parametrize('status', [307, 403, 500])
async def test_plain_text_http_error_keeps_status_and_bounded_excerpt(tmp_path, monkeypatch, status):
    source, calls = upload_service(tmp_path, monkeypatch,
        response=httpx.Response(status, content=b'upstream error ' * 1000))
    with pytest.raises(OnshapeError) as caught:
        await server.api_upload('uploadFileCreateElement', [{'field': 'file', 'path': str(source)}])
    assert caught.value.status == status
    assert len(caught.value.response_excerpt) <= 600
    assert 'upstream error' in str(caught.value) and len(calls) == 1


async def test_malformed_success_retains_unknown_outcome_and_never_replays(tmp_path, monkeypatch):
    source, calls = upload_service(tmp_path, monkeypatch, response=httpx.Response(200, content=b'not JSON'))
    with pytest.raises(OnshapeError, match='outcome unknown') as caught:
        await server.api_upload('uploadFileCreateElement', [{'field': 'file', 'path': str(source)}])
    assert caught.value.status == 200 and len(calls) == 1


async def test_transport_timeout_is_unknown_not_a_definite_rejection(tmp_path, monkeypatch):
    source, calls = upload_service(tmp_path, monkeypatch, error=httpx.ReadTimeout('synthetic timeout'))
    with pytest.raises(OnshapeError, match='outcome unknown') as caught:
        await server.api_upload('uploadFileCreateElement', [{'field': 'file', 'path': str(source)}])
    assert caught.value.status is None and len(calls) == 1


async def test_normal_rest_error_also_records_exact_route(clock):
    calls = []
    def response(request):
        calls.append(request)
        return httpx.Response(200, json={'status': 429, 'body': {'message': 'Too many requests'},
            'response_headers': {'Retry-After': '120'}})
    transport = client.Client(transport=httpx.MockTransport(response))
    try:
        with pytest.raises(OnshapeError) as caught:
            await transport.request('GET', '/api/v17/parts/d/synthetic/w/workspace')
        assert caught.value.rate_limit['method'] == 'GET'
        assert caught.value.rate_limit['resource'] == '/api/v17/parts/d/synthetic/w/workspace'
        assert caught.value.rate_limit['resume_at'] == '2026-11-02T12:02:00+00:00'
        assert len(calls) == 1
    finally:
        await transport.close()


@pytest.mark.parametrize('until', [None, '2026-11-02T12:02:00+00:00'])
async def test_operator_hold_blocks_only_matching_operation_before_http(monkeypatch, clock, until):
    import json
    monkeypatch.setenv('ONSHAPE_NATIVE_BACKOFFS', json.dumps([
        {'method': 'GET', 'resource': '/api/v*/partstudios/**/features', 'until': until}]))
    requests = []
    def response(request):
        requests.append(request)
        return httpx.Response(200, json={'status': 200, 'body': {'ok': True}})
    transport = client.Client(transport=httpx.MockTransport(response))
    try:
        with pytest.raises(OnshapeError, match='no request sent') as error:
            await transport.request('GET', '/api/v9/partstudios/d/synthetic/w/workspace/e/studio/features')
        assert error.value.status is None and error.value.rate_limit['request_sent'] is False
        assert transport.calls == 0 and not requests
        await transport.request('POST', '/api/v9/partstudios/d/synthetic/w/workspace/e/studio/features')
        await transport.request('GET', '/api/v9/parts/d/synthetic/w/workspace')
        assert len(requests) == transport.calls == 2
    finally:
        await transport.close()


def test_expired_operator_hold_does_not_block(monkeypatch, clock):
    import json
    monkeypatch.setenv('ONSHAPE_NATIVE_BACKOFFS', json.dumps([
        {'method': 'POST', 'resource': '/api/v*/blobelements/**', 'until': '2026-11-02T11:59:00Z'}]))
    client.Client.check_backoff(None, 'POST', '/api/v9/blobelements/d/synthetic/w/workspace')


@pytest.mark.parametrize('raw', ['{}', '[{}]', '[null]', '[{"method":"GET","resource":"/*","until":"2026-11-03T00:00:00"}]'])
def test_invalid_operator_hold_fails_locally(monkeypatch, clock, raw):
    monkeypatch.setenv('ONSHAPE_NATIVE_BACKOFFS', raw)
    with pytest.raises(OnshapeError, match='no request sent'):
        client.Client.check_backoff(None, 'GET', '/api/v9/parts/d/synthetic/w/workspace')


async def test_upload_checks_operator_scope_before_sending(tmp_path, monkeypatch, clock):
    import json
    source, calls = upload_service(tmp_path, monkeypatch, response=httpx.Response(200, json={'id': 'job'}))
    s = server.svc()
    s.client.check_backoff = lambda method, path: client.Client.check_backoff(None, method, path)
    monkeypatch.setattr(server, 'svc', lambda: s)
    monkeypatch.setenv('ONSHAPE_NATIVE_BACKOFFS', json.dumps([
        {'method': 'POST', 'resource': '/api/v*/blobelements/**', 'until': None}]))
    with pytest.raises(OnshapeError, match='no request sent') as error:
        await server.api_upload('uploadFileCreateElement', [{'field': 'file', 'path': str(source)}])
    assert not calls and error.value.status is None
