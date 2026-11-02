import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from onshape_native import server
from onshape_native.store import Store

@pytest.mark.parametrize('offset,limit', [(-1,20),(0,0),(0,101)])
async def test_invalid_paging_never_reaches_onshape(tmp_path, monkeypatch, offset, limit):
    remote=AsyncMock(return_value={'synthetic': list(range(3))})
    service=SimpleNamespace(store=Store(tmp_path), catalog=SimpleNamespace(resolve=lambda *a:('GET','/synthetic')),call=remote)
    monkeypatch.setattr(server,'svc',lambda:service)
    with pytest.raises(Exception,match='offset|limit'):
        await server.api_read('synthetic',offset=offset,limit=limit,detail='full')
    remote.assert_not_awaited()
    assert list(tmp_path.iterdir())==[]

async def test_paging_bounds_are_discoverable_in_mcp_schema():
    tools={tool.name:tool for tool in await server.mcp.list_tools()}
    for name in ('api_read','artifact_page'):
        fields=tools[name].inputSchema['properties']
        assert fields['offset']['minimum']==0
        assert fields['limit']['minimum']==1
        assert fields['limit']['maximum']==100

@pytest.mark.parametrize('limit',[1,100])
async def test_valid_read_fetches_once_and_preserves_original(tmp_path,monkeypatch,limit):
    raw={'synthetic':list(range(105))};remote=AsyncMock(return_value=raw)
    store=Store(tmp_path);service=SimpleNamespace(store=store,catalog=SimpleNamespace(resolve=lambda *a:('GET','/synthetic')),call=remote)
    monkeypatch.setattr(server,'svc',lambda:service)
    result=json.loads(await server.api_read('synthetic',pointer='/synthetic',limit=limit,detail='full'))
    remote.assert_awaited_once()
    assert result['data']==raw['synthetic'][:limit]
    assert result['next_offset']==limit
    assert store.read(result['artifact'])==raw
