import base64
import json

import httpx
import pytest

from onshape_native.bridge import BridgeError, Broker, create_app, validate_job
from onshape_native.ui_exports import UIExports, ExportError, allowed_internal

D, W, E, M = (c * 24 for c in "abcd")
TARGET = {"did": D, "rid": W, "ref": "w", "eid": E}
ROOT = f"/api/v17/partstudios/d/{D}/w/{W}/e/{E}"
CONFIG = {"host": "127.0.0.1", "port": 8766, "token": "test-" * 10}
AUTH = {"Authorization": "Bearer " + CONFIG["token"]}


class UI:
    def __init__(self):
        self.calls = []
        self.connections = []
        self.ready = True
        self.files = ["file1"]

    async def __call__(self, job):
        self.calls.append(job)
        if job["kind"] == "tabs":
            return {"tabs": [{"url": f"https://cad.onshape.com/documents/{D}/w/{W}/e/{E}"}]}
        assert job["ui_export_only"] is True
        assert allowed_internal(job["method"], job["path"])
        assert not job["path"].startswith("/api/v")
        if job["path"].endswith("/translate"):
            self.connections.append(job["body"]["connectionId"])
            return {"status": 200, "body": {}}
        if job["path"] == "/api/notifications":
            items = [{"eventKey": None}, {"eventKey": "Download:other-editor", "message": "unrelated," + D}]
            if self.ready:
                items += [{"eventKey": "Download:" + cid, "message": f"{fid}, {D}"}
                          for cid in self.connections for fid in self.files]
            return {"status": 200, "body": {"notifications": {"items": items}}}
        return {"status": 200, "encoding": "base64", "body": base64.b64encode(b"\x00\xffCAD\n").decode(),
                "contentType": "application/octet-stream", "response_headers": {"content-disposition": 'attachment; filename="part.stl"'}}


@pytest.mark.parametrize("kind", ["partstudios", "assemblies"])
async def test_step_translation_poll_and_download_use_only_ui_endpoints(tmp_path, kind):
    ui = UI()
    exports = UIExports(ui, tmp_path)
    path = ROOT.replace("partstudios", kind)
    options = {"formatName": "STEP", "partIds": "one,two", "configuration": "Length=42+mm;Enabled=true",
               "flattenAssemblies": True, "grouping": True, "correlationId": "r3"}
    started = await exports.handle("POST", path + "/translations", {}, options)
    info = started["body"]
    assert info["requestState"] == "ACTIVE" and info["resultExternalDataIds"] == []
    assert ui.calls[0]["path"] == f"/api/documents/d/{D}/w/{W}/translate"
    sent = ui.calls[0]["body"]
    assert sent["partIds"] == "one,two" and sent["configuration"] == options["configuration"]
    assert sent["triggerAutoDownload"] is True and sent["storeInDocument"] is False
    assert sent["elementId"] == E and sent["connectionId"] != "r3"
    # Restarting the companion preserves the job without resubmitting it.
    exports = UIExports(ui, tmp_path)
    done = await exports.handle("GET", "/api/v17/translations/" + info["id"], {}, None)
    assert done["body"]["requestState"] == "DONE"
    assert done["body"]["resultExternalDataIds"] == ["file1"]
    assert done["body"]["resultDocumentId"] == D and done["body"]["correlationId"] == "r3"
    result = await exports.handle("GET", f"/api/v17/documents/d/{D}/externaldata/file1", {}, None)
    assert base64.b64decode(result["body"]) == b"\x00\xffCAD\n"
    assert ui.calls[-1]["path"] == f"/api/documents/d/{D}/foreigndata/file1"
    assert len(ui.connections) == 1


async def test_stl_part_selection_pinned_revision_and_unit_conversion(tmp_path):
    ui = UI()
    exports = UIExports(ui, tmp_path)
    path = f"/api/v17/parts/d/{D}/m/{M}/e/{E}/partid/one%2Ftwo/stl"
    result = await exports.handle("GET", path, {"mode": "binary", "units": "MILLIMETER", "scale": "2",
        "grouping": "false", "angleTolerance": ".1", "chordTolerance": ".001", "minFacetWidth": ".0002"}, None)
    assert result["encoding"] == "base64"
    job = ui.calls[-1]
    assert job["path"] == f"/api/documents/d/{D}/w/{W}/e/{E}/exportinternal"
    assert job["binary_response"]
    assert job["body"] == {"partIds": "one/two", "format": "STL", "mode": "binary", "units": "millimeter",
        "scale": "2.0", "grouping": "false", "storeInDocument": "false", "triggerAutoDownload": "true",
        "angleTolerance": "0.1", "chordTolerance": "1.0", "minFacetWidth": "0.2", "resolution": "custom", "microversion": M,
        "destinationName": "export", "configuration": "", "useYAxisAsUp": "false", "excludeHiddenEntities": "false",
        "linkDocumentId": D, "linkDocumentWorkspaceId": W}


async def test_gltf_direct_download_translates_then_returns_local_redirect(tmp_path):
    ui = UI()
    exports = UIExports(ui, tmp_path)
    result = await exports.handle("GET", ROOT + "/gltf", {"partId": ["one", "two"], "chordTolerance": ".001"}, None)
    assert result["status"] == 307
    assert result["response_headers"]["location"] == f"/native/api/v17/documents/d/{D}/externaldata/file1"
    assert ui.calls[0]["body"]["partIds"] == "one,two"
    assert ui.calls[0]["body"]["formatName"] == "GLTF"
    assert ui.calls[0]["body"]["distanceTolerance"] == .001
    assert ui.calls[0]["body"]["angularTolerance"] == .04363323129985824
    assert ui.calls[0]["body"]["maximumChordLength"] == 10


@pytest.mark.parametrize("resolution,distance,angle", [
    ("fine", .00006, .04363323129985824),
    ("medium", .00012, .1090830782496456),
    ("coarse", .00024, .2181661564992912),
])
def test_mesh_defaults_match_ui_resolution_constants(resolution, distance, angle):
    body = UIExports.translation_body(TARGET, {"formatName": "GLTF", "resolution": resolution})
    assert (body["distanceTolerance"], body["angularTolerance"], body["maximumChordLength"]) == (distance, angle, 10)


async def test_export_failure_correlates_exact_translation_event_and_survives_restart(tmp_path):
    calls = []
    async def failed(job):
        calls.append(job)
        if job["method"] == "POST":
            return {"status": 200, "body": {"translationEventKey": "our-export"}}
        return {"status": 200, "body": {"notifications": {"items": [
            {"eventKey": None, "messageTitle": "Export failed"},
            {"eventKey": "another-export", "messageTitle": "Export failed", "message": "Wrong failure"},
            {"eventKey": "our-export", "messageTitle": "Export failed", "message": "<a>Part</a> failed: Invalid GLTF detail parameters."},
        ]}}}
    exports = UIExports(failed, tmp_path)
    job = await exports.create(TARGET, {"formatName": "GLTF"})
    result = await UIExports(failed, tmp_path).poll(job["body"]["id"])
    assert result["body"]["requestState"] == "FAILED"
    assert result["body"]["failureReason"] == "Part  failed: Invalid GLTF detail parameters."
    assert len(calls) == 2


async def test_poll_throttling_and_multiple_results(tmp_path):
    ui = UI()
    ui.ready = False
    exports = UIExports(ui, tmp_path)
    start = await exports.create(TARGET, {"formatName": "STEP"})
    tid = start["body"]["id"]
    assert (await exports.poll(tid))["body"]["requestState"] == "ACTIVE"
    count = len(ui.calls)
    await exports.poll(tid)
    assert len(ui.calls) == count
    record = exports.load(tid)
    record["lastPoll"] = 0
    exports.save(record)
    ui.ready = True
    ui.files = ["one", "two"]
    assert (await exports.poll(tid))["body"]["resultExternalDataIds"] == ["one", "two"]


async def test_submission_failure_or_crash_never_replays(tmp_path):
    calls = []
    async def failing(job):
        calls.append(job)
        raise BridgeError("Outcome unknown")
    exports = UIExports(failing, tmp_path)
    with pytest.raises(BridgeError):
        await exports.create(TARGET, {"formatName": "STEP"})
    record = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert (await exports.poll(record["id"]))["body"]["requestState"] == "FAILED"
    interrupted = exports.new_job(TARGET, {})
    exports.save(interrupted)
    assert (await exports.poll(interrupted["id"]))["body"]["requestState"] == "FAILED"
    assert len(calls) == 1


@pytest.mark.parametrize("method,path,query,body", [
    ("GET", ROOT + "/bodydetails", {}, None),
    ("GET", ROOT + "/stl", {"maxFacetWidth": ".01"}, None),
    ("GET", ROOT + "/stl", {"units": "invalid"}, None),
    ("GET", ROOT + "/stl", {"angleTolerance": "nan"}, None),
    ("GET", ROOT + "/stl", {"grouping": "yes"}, None),
    ("GET", ROOT.replace("/w/" + W, "/m/" + M) + "/gltf", {}, None),
    ("POST", ROOT + "/translations", {}, {"formatName": "STEP", "elementId": D}),
    ("POST", ROOT + "/translations", {}, {"formatName": "STEP", "storeInDocument": True}),
    ("POST", ROOT + "/translations", {}, {"formatName": "STEP", "emailTo": ["someone@example.com"]}),
    ("GET", "/api/v17/translations/" + D, {}, None),
])
async def test_unsupported_requests_fail_before_any_network(tmp_path, method, path, query, body):
    ui = UI()
    with pytest.raises(ExportError):
        await UIExports(ui, tmp_path).handle(method, path, query, body)
    assert ui.calls == []


@pytest.mark.parametrize("path", [ROOT + "/stl", "/api/v17/translations/123", "/api/documents/d/" + D + "/foreigndata/%252e%252e"])
def test_public_and_unsafe_redirect_paths_are_rejected(path):
    with pytest.raises(BridgeError):
        validate_job({"kind": "rest", "method": "GET", "path": path, "ui_export_only": True})


async def test_old_extension_rejected_before_submission():
    broker = Broker(CONFIG)
    class Extension:
        async def send_json(self, data):
            pytest.fail("Must not contact an old worker")
    broker.extension = Extension()
    with pytest.raises(BridgeError, match="ui_exports_v1"):
        await broker.dispatch({"kind": "rest", "method": "POST", "path": f"/api/documents/d/{D}/w/{W}/translate", "ui_export_only": True})


async def test_ui_download_cannot_redirect_to_public_api():
    broker = Broker(CONFIG)
    sent = []
    class Extension:
        async def send_json(self, data):
            sent.append(data)
            broker.pending[data['id']].set_result({"status": 307, "download_redirect": "https://cad.onshape.com" + ROOT + "/stl"})
    broker.extension = Extension()
    broker.extension_info = {"capabilities": ["ui_exports_v1"]}
    with pytest.raises(BridgeError, match="public API"):
        await broker.dispatch({"kind": "rest", "method": "GET", "path": f"/api/documents/d/{D}/foreigndata/file", "ui_export_only": True})
    assert len(sent) == 1


async def test_upstream_rate_limit_and_http_failures_preserved(tmp_path):
    calls = []
    async def limited(job):
        calls.append(job)
        return {"status": 429, "body": {"message": "Rate limited"}, "response_headers": {"retry-after": "60"}}
    exports = UIExports(limited, tmp_path)
    result = await exports.create(TARGET, {"formatName": "STEP"})
    assert result["status"] == 429 and result["response_headers"]["retry-after"] == "60"
    assert len(calls) == 1


async def test_http_rate_limit_keeps_explanation_and_safe_pacing_headers(tmp_path):
    app = create_app(CONFIG)
    calls = []
    async def limited(job):
        calls.append(job)
        return {"status": 429, "body": {"message": "Synthetic upstream restriction"},
                "response_headers": {"retry-after": "120", "x-ratelimit-remaining": "0",
                                     "set-cookie": "must-not-forward"}}
    app.state.ui_exports.dispatch, app.state.ui_exports.root = limited, tmp_path
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8766") as client:
        response = await client.post("/native" + ROOT + "/translations", headers=AUTH,
                                     json={"formatName": "STEP"})
    assert response.status_code == 429
    assert response.json() == {"message": "Synthetic upstream restriction"}
    assert response.headers["retry-after"] == "120"
    assert response.headers["x-ratelimit-remaining"] == "0"
    assert "set-cookie" not in response.headers
    assert len(calls) == 1


async def test_http_facade_auth_binary_and_no_public_fallback(tmp_path):
    app = create_app(CONFIG)
    ui = UI()
    app.state.ui_exports.dispatch, app.state.ui_exports.root = ui, tmp_path
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8766") as client:
        path = "/native" + ROOT + "/stl?partIds=one%2Ftwo&mode=binary"
        assert (await client.get(path)).status_code == 401
        response = await client.get(path, headers=AUTH)
        assert response.content == b"\x00\xffCAD\n"
        assert response.headers["content-type"] == "application/octet-stream"
        assert ui.calls[-1]["body"]["partIds"] == "one/two"
        before = len(ui.calls)
        response = await client.get("/native/api/v17/documents", headers=AUTH)
        assert response.status_code == 404 and len(ui.calls) == before


@pytest.mark.parametrize("fmt", ["step", "gltf", "obj"])
async def test_dedicated_export_routes_map_to_ui_translation(tmp_path, fmt):
    ui = UI()
    result = await UIExports(ui, tmp_path).handle("POST", ROOT + "/export/" + fmt, {}, {"isYAxisUp": True})
    assert result["body"]["requestState"] == "ACTIVE"
    assert ui.calls[0]["body"]["formatName"] == fmt.upper()
    assert ui.calls[0]["body"]["yAxisIsUp"] is True


async def test_dedicated_part_selection_and_assembly_occurrences(tmp_path):
    ui = UI()
    await UIExports(ui, tmp_path).handle("POST", ROOT + "/export/gltf", {}, {
        "advancedParams": {"partIds": "one,two", "configuration": "Size=small",
                           "assemblyExportParams": {"occurrencesToExport": "instance"}},
        "meshParams": {"resolution": "FINE", "distanceTolerance": .001}})
    body = ui.calls[0]["body"]
    assert body["partIds"] == "one,two" and body["configuration"] == "Size=small"
    assert body["occurrencesToExport"] == "instance" and body["distanceTolerance"] == .001
    assert body["resolution"] == "fine"


async def test_active_direct_export_returns_persistent_job_without_waiting(tmp_path):
    ui = UI(); ui.ready = False
    exports = UIExports(ui, tmp_path)
    result = await exports.handle('GET', ROOT + '/gltf', {}, None)
    assert result['status'] == 202
    tid = result['body']['translationId']
    assert result['response_headers']['location'].endswith('/translations/' + tid)
    record = exports.load(tid)
    record['created'] -= 3600
    record['lastPoll'] = 0
    exports.save(record)
    assert (await UIExports(ui, tmp_path).poll(tid))['body']['requestState'] == 'ACTIVE'
    assert len(ui.connections) == 1


async def test_completed_file_cached_across_restart_but_range_requests_forwarded(tmp_path):
    ui = UI(); path = f'/api/v17/documents/d/{D}/externaldata/file1'
    expected = await UIExports(ui, tmp_path).handle('GET', path, {}, None)
    assert await UIExports(ui, tmp_path).handle('GET', path, {}, None) == expected
    assert len(ui.calls) == 1
    await UIExports(ui, tmp_path).handle('GET', path, {}, None, {'range':'bytes=0-3'})
    assert len(ui.calls) == 2
    assert ui.calls[-1]['request_headers'] == {'range':'bytes=0-3'}


def test_step_part_ids_serialized_and_gltf_body_groups_not_overridden():
    assert UIExports.translation_body(TARGET, {'formatName':'STEP','partIds':['a','b']})['partIds'] == 'a,b'
    assert 'exportCompositeConstituentsWithOriginalBodyIds' not in UIExports.translation_body(TARGET, {'formatName':'GLTF'})
    with pytest.raises(ExportError):
        UIExports.translation_body(TARGET, {'formatName':'STEP','partIds':[{}]})
