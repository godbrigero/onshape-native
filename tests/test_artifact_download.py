"""Cached response retrieval needs no account-directory access or Onshape call."""
import asyncio
import json

import httpx

from onshape_native.bridge import create_app
from onshape_native.store import Store


CONFIG = {"host": "127.0.0.1", "port": 8766, "token": "test-" * 10}
AUTH = {"Authorization": "Bearer " + CONFIG["token"]}


def test_exact_artifact_download_is_authenticated_and_local(tmp_path, monkeypatch):
    monkeypatch.setenv("ONSHAPE_NATIVE_RUNTIME", str(tmp_path))
    store = Store(tmp_path / "artifacts")
    value = {"fixture": [{"index": i, "text": "synthetic" * 150} for i in range(25)]}
    saved = store.put(value)
    app = create_app(CONFIG)

    async def forbidden(_):
        raise AssertionError("Cached artifacts must never dispatch to Onshape")

    app.state.broker.dispatch = forbidden

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8766") as client:
            assert "artifact_download_v1" in (await client.get("/health", headers=AUTH)).json()["capabilities"]
            path = "/artifacts/" + saved["artifact"]
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, headers={**AUTH, "Origin": "https://unrelated.invalid"})).status_code == 403
            assert (await client.get(path, headers={**AUTH, "Host": "unrelated.invalid"})).status_code == 403
            response = await client.get(path, headers=AUTH)
            assert response.status_code == 200
            assert response.content == (tmp_path / "artifacts" / saved["artifact"]).read_bytes()
            assert response.json() == value
            assert response.headers["cache-control"] == "no-store"
            assert (await client.get("/artifacts", headers=AUTH)).status_code == 404
            assert (await client.get("/artifacts/bridge.json", headers=AUTH)).status_code == 400
            assert (await client.get("/artifacts/" + "0" * 64 + ".json", headers=AUTH)).status_code == 404
            target = tmp_path / "artifacts" / saved["artifact"]
            target.write_text(json.dumps({"changed": True}))
            assert (await client.get(path, headers=AUTH)).status_code == 409
            target.unlink()
            outside = tmp_path / "outside.json"
            outside.write_text("{\"unrelated\":true}")
            target.symlink_to(outside)
            assert (await client.get(path, headers=AUTH)).status_code == 400
    asyncio.run(exercise())


async def test_obj_artifact_download_preserves_bytes_and_checksum(tmp_path, monkeypatch):
    monkeypatch.setenv('ONSHAPE_NATIVE_RUNTIME', str(tmp_path))
    raw=b'# units meter\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n'
    saved=Store(tmp_path/'artifacts').put(raw,'obj')
    app=create_app(CONFIG)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://127.0.0.1:8766') as client:
        response=await client.get('/artifacts/'+saved['artifact'],headers=AUTH)
        assert response.content==raw and response.status_code==200
        assert response.headers['content-type']=='model/obj'
        assert 'attachment;' in response.headers['content-disposition']
        (tmp_path/'artifacts'/saved['artifact']).write_bytes(b'corrupted')
        assert (await client.get('/artifacts/'+saved['artifact'],headers=AUTH)).status_code==409
