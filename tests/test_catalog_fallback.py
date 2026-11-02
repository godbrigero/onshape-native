"""Schema discovery must remain available when the separate MCP process exits."""
import asyncio
from types import SimpleNamespace

import httpx

from onshape_native import server
from onshape_native.bridge import create_app
from onshape_native.catalog import Catalog
from onshape_native.store import Store

CONFIG = {"host": "127.0.0.1", "port": 8766, "token": "synthetic-" * 6}
AUTH = {"Authorization": "Bearer " + CONFIG["token"]}


def test_local_catalog_uses_bundled_schema_without_onshape(tmp_path, monkeypatch):
    monkeypatch.setenv("ONSHAPE_NATIVE_RUNTIME", str(tmp_path))
    store = Store(tmp_path / "artifacts")
    monkeypatch.setattr(server, "svc", lambda: SimpleNamespace(store=store, catalog=Catalog()))
    app = create_app(CONFIG)

    async def forbidden(_):
        raise AssertionError("Schema discovery must not call Onshape")

    app.state.broker.dispatch = forbidden

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8766") as client:
            args = {"schema": "getDocument", "detail": "full"}
            assert (await client.post("/local/api_catalog", json=args)).status_code == 401
            response = await client.post("/local/api_catalog", headers=AUTH, json=args)
            assert response.status_code == 200
            result = response.json()
            original = store.read(result["artifact"])
            assert original["operation"] == "getDocument"
            assert original["method"] == "GET"
    asyncio.run(exercise())
