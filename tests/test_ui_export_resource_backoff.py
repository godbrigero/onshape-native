"""Export compatibility aliases retain pacing for their actual upstream operation."""
from datetime import datetime, timedelta, timezone
import asyncio
import json

import httpx
import pytest

from onshape_native import client as transport, ui_exports
from onshape_native.bridge import create_app
from onshape_native.ui_exports import UIExports, ExportError
from test_ui_exports import AUTH, CONFIG, D, W, E, ROOT, TARGET

NOW = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)


@pytest.fixture
def clock(monkeypatch):
    class Fixed(datetime):
        current = NOW
        @classmethod
        def now(cls, tz=None):
            return cls.current
    monkeypatch.setattr(transport, 'datetime', Fixed)
    monkeypatch.setattr(ui_exports, 'datetime', Fixed, raising=False)
    return Fixed


@pytest.mark.parametrize('retry', ['120', None])
async def test_alias_and_companion_restart_do_not_replay_actual_ui_resource(tmp_path, clock, retry):
    calls = []
    async def limited(job):
        calls.append(job)
        return {'status': 429, 'body': 'Too many requests', 'response_headers': {'Retry-After': retry} if retry else {}}
    first = await UIExports(limited, tmp_path).create(TARGET, {'formatName': 'STEP'})
    assert first['status'] == 429
    records = list(tmp_path.glob('*.json'))
    other = {**TARGET, 'eid': 'e' * 24}
    with pytest.raises(ExportError) as caught:
        await UIExports(limited, tmp_path).create(other, {'formatName': 'GLTF'})
    assert len(calls) == 1 and list(tmp_path.glob('*.json')) == records
    assert caught.value.status == 409 and caught.value.details['request_sent'] is False
    evidence = caught.value.details['upstream_backoff']
    assert evidence['resource'] == f'/api/documents/d/{D}/w/{W}/translate'
    assert evidence['resume_at'] == ('2026-11-02T12:02:00+00:00' if retry else None)
    assert evidence['http_status'] == 429 and evidence['retry_after'] == retry


async def test_http_local_hold_is_not_a_fabricated_new_429(tmp_path, clock):
    calls = []
    async def limited(job):
        calls.append(job)
        return {'status': 429, 'body': 'Too many requests', 'response_headers': {'retry-after': '120'}}
    app = create_app(CONFIG)
    app.state.ui_exports.dispatch, app.state.ui_exports.root = limited, tmp_path
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://127.0.0.1:8766') as http:
        first = await http.post('/native'+ROOT+'/translations', headers=AUTH, json={'formatName': 'STEP'})
        second = await http.post('/native'+ROOT.replace(E, 'e'*24)+'/export/gltf', headers=AUTH, json={})
    assert first.status_code == 429 and first.headers['retry-after'] == '120'
    assert second.status_code == 409 and 'retry-after' not in second.headers
    evidence = second.json()
    assert evidence['code'] == 'onshape_native_resource_backoff_active'
    assert evidence['request_sent'] is False
    assert evidence['upstream_backoff']['resume_at'] == '2026-11-02T12:02:00+00:00'
    assert len(calls) == 1


async def test_expiry_allows_only_a_new_explicit_request(tmp_path, clock):
    calls = []
    async def dispatch(job):
        calls.append(job)
        return {'status': 429, 'body': 'limited', 'response_headers': {'retry-after': '120'}} if len(calls)==1 else {'status': 200, 'body': {}}
    exports = UIExports(dispatch, tmp_path)
    await exports.create(TARGET, {'formatName': 'STEP'})
    clock.current = NOW + timedelta(seconds=121)
    result = await UIExports(dispatch, tmp_path).create(TARGET, {'formatName': 'STEP'})
    assert result['status'] == 200 and len(calls) == 2
    assert result['body']['requestState'] == 'ACTIVE'
    assert not any('/features' in c['path'] for c in calls)


async def test_unknown_reset_never_becomes_a_guessed_wait(tmp_path, clock):
    calls = []
    async def limited(job):
        calls.append(job)
        return {'status': 429, 'body': 'limited'}
    await UIExports(limited, tmp_path).create(TARGET, {'formatName': 'STEP'})
    clock.current = NOW + timedelta(days=100)
    with pytest.raises(ExportError) as caught:
        await UIExports(limited, tmp_path).create(TARGET, {'formatName': 'GLTF'})
    assert caught.value.details['upstream_backoff']['resume_at'] is None and len(calls)==1


async def test_other_internal_operations_are_not_an_inferred_account_outage(tmp_path, clock):
    calls = []
    async def dispatch(job):
        calls.append(job)
        return {'status': 429, 'body': 'limited', 'response_headers': {'retry-after': '120'}} if len(calls)==1 else {'status': 200, 'body': {}}
    exports = UIExports(dispatch, tmp_path)
    await exports.create(TARGET, {'formatName': 'STEP'})
    await exports.internal('GET', '/api/elements/translatorFormats')
    await exports.internal('GET', '/api/notifications')
    await exports.create({**TARGET, 'rid':'f'*24}, {'formatName':'STEP'})
    assert len(calls)==4


async def test_concurrent_aliases_dispatch_once_and_keep_unsent_outcome_known(tmp_path, clock):
    calls=[]
    async def dispatch(job):
        calls.append(job)
        await asyncio.sleep(0)
        return {'status':429, 'body':'limited', 'response_headers':{'retry-after':'120'}}
    exports=UIExports(dispatch,tmp_path)
    results=await asyncio.gather(exports.create(TARGET,{'formatName':'STEP'}),
        exports.create({**TARGET,'eid':'e'*24},{'formatName':'GLTF'}),return_exceptions=True)
    assert len(calls)==1
    assert sum(isinstance(result,ExportError) for result in results)==1
    records=[json.loads(p.read_text()) for p in tmp_path.glob('*.json')]
    assert all('unknown' not in record['failureReason'].lower() for record in records)
