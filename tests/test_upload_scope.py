"""An MCP upload must not bypass a caller's explicit project read boundary."""
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from onshape_native import server
from onshape_native.client import OnshapeError


@pytest.fixture
def scoped_upload(tmp_path, monkeypatch):
    platform = tmp_path / 'platform'
    project = platform / 'examples/robots/selected'
    project.mkdir(parents=True)
    other = platform / 'examples/robots/other'
    other.mkdir()
    outside = tmp_path / 'unrelated'
    outside.mkdir()
    (platform / '.git').mkdir()
    sources = {}
    for name, parent in [('project', project), ('shared', platform), ('other', other),
                         ('outside', outside), ('history', platform / '.git')]:
        sources[name] = parent / 'synthetic.step'
        sources[name].write_bytes(('synthetic canary ' + name).encode())
    sources['symlink'] = project / 'escape.step'
    sources['symlink'].symlink_to(sources['outside'])
    sources['internal_link'] = project / 'internal.step'
    sources['internal_link'].symlink_to(sources['project'])
    sources['traversal'] = project / '../../../examples/robots/other/synthetic.step'
    rules = {'rules': [{'path': str(platform), 'access': 'read'},
                       {'path': str(platform / 'examples/robots'), 'access': 'deny'},
                       {'path': str(platform / '.git'), 'access': 'deny'},
                       {'path': str(project), 'access': 'read'}]}
    monkeypatch.setenv('ONSHAPE_NATIVE_UPLOAD_SCOPE', json.dumps(rules))
    calls = []
    class Http:
        async def request(self, method, endpoint, **kwargs):
            payload = b''.join([part async for part in kwargs['content']])
            calls.append(payload)
            return httpx.Response(200, json={'id': 'synthetic-job'})
    service = SimpleNamespace(
        catalog=SimpleNamespace(schema=lambda op: {'requestBody': {'content': {'multipart/form-data': {}}}},
                                resolve=lambda *args: ('POST', '/api/v9/blobelements/d/synthetic/w/workspace')),
        client=SimpleNamespace(http=Http()), store=SimpleNamespace(response=lambda data: data))
    monkeypatch.setattr(server, 'svc', lambda: service)
    return sources, rules, calls


@pytest.mark.parametrize('source', ['other', 'outside', 'history', 'symlink', 'traversal'])
async def test_scope_blocks_outside_upload_before_file_open_or_http(scoped_upload, monkeypatch, source):
    sources, rules, calls = scoped_upload
    opened = []
    original = Path.open
    def observe(path, *args, **kwargs):
        if path.resolve() == sources[source].resolve():
            opened.append(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', observe)
    with pytest.raises(OnshapeError, match='upload scope'):
        await server.api_upload('uploadFileCreateElement', [{'field': 'file', 'path': str(sources[source])}])
    assert opened == [] and calls == []


@pytest.mark.parametrize('source', ['project', 'shared', 'internal_link'])
async def test_more_specific_project_and_shared_read_roots_remain_usable(scoped_upload, source):
    sources, rules, calls = scoped_upload
    await server.api_upload('uploadFileCreateElement', [{'field': 'file', 'path': str(sources[source])}])
    assert len(calls) == 1 and sources[source].read_bytes() in calls[0]


@pytest.mark.parametrize('raw', ['', '{}', '[]', '{"rules":[]}',
    '{"rules":[{"path":"relative","access":"read"}]}',
    '{"rules":[{"path":"/synthetic","access":"write"}]}'])
async def test_malformed_configured_scope_fails_closed_before_upload(scoped_upload, monkeypatch, raw):
    sources, rules, calls = scoped_upload
    monkeypatch.setenv('ONSHAPE_NATIVE_UPLOAD_SCOPE', raw)
    with pytest.raises(OnshapeError, match='upload scope'):
        await server.api_upload('uploadFileCreateElement', [{'field': 'file', 'path': str(sources['project'])}])
    assert calls == []


async def test_unconfigured_standalone_plugin_keeps_explicit_file_uploads(scoped_upload, monkeypatch):
    sources, rules, calls = scoped_upload
    monkeypatch.delenv('ONSHAPE_NATIVE_UPLOAD_SCOPE')
    await server.api_upload('uploadFileCreateElement', [{'field': 'file', 'path': str(sources['outside'])}])
    assert len(calls) == 1 and sources['outside'].read_bytes() in calls[0]


async def test_equal_specificity_deny_wins_regardless_of_rule_order(scoped_upload, monkeypatch):
    sources, rules, calls = scoped_upload
    rules['rules'].append({'path': str(sources['project'].parent), 'access': 'deny'})
    for entries in (rules['rules'], list(reversed(rules['rules']))):
        monkeypatch.setenv('ONSHAPE_NATIVE_UPLOAD_SCOPE', json.dumps({'rules': entries}))
        with pytest.raises(OnshapeError, match='upload scope'):
            await server.api_upload('uploadFileCreateElement', [{'field': 'file', 'path': str(sources['project'])}])
    assert calls == []


async def test_entire_batch_scope_is_checked_before_opening_the_first_file(scoped_upload, monkeypatch):
    sources, rules, calls = scoped_upload
    opened = []
    original = Path.open
    def observe(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', observe)
    with pytest.raises(OnshapeError, match='upload scope'):
        await server.api_upload('uploadFileCreateElement', [
            {'field': 'file', 'path': str(sources['project'])},
            {'field': 'file', 'path': str(sources['outside'])},
        ])
    assert opened == [] and calls == []
