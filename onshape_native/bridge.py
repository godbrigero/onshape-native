"""Authenticated loopback HTTP -> extension WebSocket broker; no write retries."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import hashlib
import re
import secrets
import socket
import base64
from urllib.parse import unquote, urlsplit, parse_qs

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from .config import load_config
from .native_catalog import is_allowed, READS

MAX_BODY = 96 * 1024 * 1024


class BridgeError(Exception):
    pass


def validate_job(job):
    if not isinstance(job, dict):
        raise BridgeError("Expected a JSON object.")
    kind = job.get("kind")
    if not isinstance(kind, str) or kind not in {"rest", "native", "state", "schema", "tabs", "open", "editor_tab", "ui_inspect", "ui_action", "display", "viewer_mesh"}:
        raise BridgeError("Unknown command kind.")
    if kind == "rest":
        path = job.get("path", "")
        if not isinstance(path, str):
            raise BridgeError("API path must be a string.")
        decoded = unquote(unquote(path))
        if not re.match(r"^/api/(?:v\d+/)?[a-zA-Z]", path) or any(c in decoded for c in ("..", "\\", "?", "#", "\x00")):
            raise BridgeError("Expected an Onshape /api/ path, without query or traversal.")
        if job.get("method") not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise BridgeError("Unsupported HTTP method.")
        if re.search(r"/(?:clientinfo|oauth|apikeys)(?:/|$)", decoded, re.I) or (re.search(r"/users/session/?$", decoded) and job["method"] != "GET"):
            raise BridgeError("Authentication endpoints are not exposed.")
        if "headers" in job:
            raise BridgeError("Caller-supplied headers are not accepted.")
        for field in ("content_type", "accept"):
            if field in job and (not isinstance(job[field], str) or any(c in job[field] for c in "\r\n")):
                raise BridgeError("Invalid media type.")
        headers = job.get("request_headers", {})
        if not isinstance(headers, dict) or any(k.lower() not in {"if-none-match", "range"} or not isinstance(v, str) or "\r" in v or "\n" in v for k,v in headers.items()):
            raise BridgeError("Only If-None-Match and Range request headers are accepted.")
        if not isinstance(job.get("query", {}), dict):
            raise BridgeError("Query must be an object.")
        if job.get("upload_phase"):
            if (job["method"] == "GET" or job["upload_phase"] not in {"start", "chunk", "finish", "abort"}
                    or not re.fullmatch(r"[a-f0-9]{32}", str(job.get("upload_id", "")))):
                raise BridgeError("Invalid upload transfer.")
            if job["upload_phase"] == "chunk":
                try:
                    data = base64.b64decode(job.get("body_base64", ""), validate=True)
                except (ValueError, TypeError):
                    raise BridgeError("Invalid upload chunk.") from None
                if len(data) > 1024 * 1024:
                    raise BridgeError("Upload chunk exceeds 1 MiB.")
        if job.get("ui_export_only"):
            from .ui_exports import allowed_internal
            if not allowed_internal(job["method"], path):
                raise BridgeError("UI exports cannot call public API endpoints, including through redirects.")
    if kind == "viewer_mesh":
        args = job.get("args", {})
        if not isinstance(args, dict) or args.get("action") not in {"list", "read"}:
            raise BridgeError("Viewer mesh requires list or read.")
        if args["action"] == "read" and any(not isinstance(args.get(k), str) for k in
                ("expected_microversion", "full_element_id", "occurrence_path", "body_id")):
            raise BridgeError("Viewer mesh read requires exact part reference and revision.")
    if kind in {"native", "state", "schema", "open", "editor_tab", "ui_inspect", "ui_action", "display", "viewer_mesh"}:
        target = job.get("target", {})
        if not isinstance(target, dict) or set(target) != {"did", "wid", "eid"} or any(not isinstance(x, str) or not re.fullmatch(r"[a-f0-9]{24}", x) for x in target.values()):
            raise BridgeError("Native commands require exact did, wid, eid target IDs.")
    if kind in {"open", "editor_tab"}:
        tab_id = job.get("tab_id")
        if (kind == "editor_tab" or tab_id is not None) and (type(tab_id) is not int or tab_id < 0):
            raise BridgeError("Editor controls require an exact nonnegative tab_id.")
        if type(job.get("wait_seconds", 0)) is not int or not 0 <= job.get("wait_seconds", 0) <= 30:
            raise BridgeError("wait_seconds must be an integer from 0 to 30.")
        if not isinstance(job.get("refresh", "never"), str) or job.get("refresh", "never") not in {"never", "if_stale", "always"}:
            raise BridgeError("Unknown refresh policy.")
        if kind == "open":
            if not isinstance(job.get("mode", "default"), str) or job.get("mode", "default") not in {"default", "background", "shadow", "minimal"}:
                raise BridgeError("Unknown editor mode.")
            if type(job.get("reuse", True)) is not bool or (job.get("close_after_work") is not None and type(job["close_after_work"]) is not bool):
                raise BridgeError("reuse and close_after_work must be booleans.")
        elif not isinstance(job.get("action"), str) or job.get("action") not in {"status", "refresh", "finish", "close"}:
            raise BridgeError("Unknown editor tab action.")
    if kind == "display":
        from .display import validate_display_job
        try:
            validate_display_job(job)
        except ValueError as error:
            raise BridgeError(str(error)) from None
        if type(job.get("tab_id")) is not int or job["tab_id"] < 0:
            raise BridgeError("Display commands require an exact tab_id.")
        args = job.get("args", {})
        writes = job["operation"] in {"visibility", "transform"} or (job["operation"] == "feature" and args.get("action") == "edit") or (job["operation"] == "motion" and args.get("action") == "prepare")
        if writes and not re.fullmatch(r"[a-f0-9]{24}", str(job.get("expected_microversion", ""))):
            raise BridgeError("Display writes require expected_microversion from fresh state.")
    if kind == "ui_action":
        if not isinstance(job.get("backend_unavailable_reason"), str) or len(job["backend_unavailable_reason"].strip()) < 10:
            raise BridgeError("Explain why a backend command cannot perform this action.")
        if job.get("action") not in {"click", "double_click", "context_menu", "fill", "select"}:
            raise BridgeError("Unsupported UI action.")
        if not isinstance(job.get("control"), int) or not 0 <= job["control"] < 500 or not job.get("snapshot"):
            raise BridgeError("Use a control and snapshot from ui_inspect.")
        if not re.fullmatch(r"[a-f0-9]{24}", str(job.get("expected_microversion", ""))):
            raise BridgeError("UI writes require expected_microversion.")
    if kind == "native":
        name = job.get("command", "")
        if not is_allowed(name):
            raise BridgeError("Command is absent from the captured client schema; use native_catalog.")
        if not isinstance(job.get("body", {}), dict):
            raise BridgeError("Command body must be an object.")
        if job.get("expected_element_microversion") and not re.fullmatch(r"[a-f0-9]{24}", str(job["expected_element_microversion"])):
            raise BridgeError("Invalid expected_element_microversion.")
        if name not in READS and not re.fullmatch(r"[a-f0-9]{24}", str(job.get("expected_element_microversion") or job.get("expected_microversion", ""))):
            raise BridgeError("Native writes require expected_microversion from native_state (preflight check, not an atomic lock).")
    return job


class Broker:
    def __init__(self, config):
        self.config = config
        self.extension = None
        self.extension_info = None
        self.pending = {}
        self.result_chunks = {}
        self.send_lock = asyncio.Lock()
        self.command_lock = asyncio.Lock()

    async def dispatch(self, job, timeout=50, redirects=0):
        validate_job(job)
        # Serialize all native transactions and browser requests. Timeouts are never replayed.
        async with self.command_lock:
            ws = self.extension
            if ws is None:
                raise BridgeError("Extension disconnected. Connect Onshape Native in Comet.")
            if job.get("kind") == "display" and "display_v1" not in (self.extension_info or {}).get("capabilities", []):
                raise BridgeError("Loaded extension lacks display_v1. Update/reload version 0.4.0; check bridge_status.")
            capabilities = (self.extension_info or {}).get("capabilities", [])
            if job.get("kind") == "viewer_mesh" and "viewer_mesh_v1" not in capabilities:
                raise BridgeError("Reload the updated extension: viewer_mesh_v1 is required.")
            if job.get("upload_phase") and "chunked_upload_v1" not in capabilities:
                raise BridgeError("Reload the updated extension: chunked_upload_v1 is required for file imports.")
            if job.get("ui_export_only") and "ui_exports_v1" not in capabilities:
                raise BridgeError("Reload the updated extension: ui_exports_v1 is required for UI-backed downloads.")
            if (job.get("kind") == "editor_tab" or (job.get("kind") == "open" and any(
                    key in job for key in ("mode", "close_after_work", "reuse", "refresh", "wait_seconds", "tab_id")))) and "editor_tabs_v1" not in capabilities:
                raise BridgeError("Reload the updated Onshape Native extension: editor_tabs_v1 is required for shadow opening and tab lifecycle controls.")
            if job.get("kind") == "display" and job.get("operation") in {"feature", "transform", "measure"} and "native_modeling_v1" not in capabilities:
                raise BridgeError("Reload the updated extension: native_modeling_v1 is required.")
            if job.get("expected_element_microversion") and "element_revision_v1" not in capabilities:
                raise BridgeError("Reload the updated extension: element_revision_v1 is required.")
            command_id = secrets.token_hex(16)
            future = asyncio.get_running_loop().create_future()
            self.pending[command_id] = future
            try:
                async with self.send_lock:
                    await ws.send_json({"type": "command", "id": command_id, "job": job})
                result = await asyncio.wait_for(future, timeout)
            except (asyncio.TimeoutError, WebSocketDisconnect, RuntimeError):
                raise BridgeError("Command outcome unknown. Inspect Onshape before retrying; no automatic replay.") from None
            finally:
                self.pending.pop(command_id, None)
                self.result_chunks.pop(command_id, None)
        if job.get("kind") == "rest" and job.get("method") == "GET" and isinstance(result, dict) and result.get("download_redirect"):
            if redirects >= 5:
                raise BridgeError("Too many download redirects.")
            url = urlsplit(result["download_redirect"])
            if url.scheme != "https" or url.username or url.password or url.port not in (None, 443):
                raise BridgeError("Invalid download redirect.")
            if url.hostname == "cad.onshape.com":
                return await self.dispatch({**job, "path": url.path, "query": parse_qs(url.query)}, timeout, redirects + 1)
            if not url.hostname or not (url.hostname.endswith(".amazonaws.com") or url.hostname.endswith(".onshape.com")):
                raise BridgeError("Unrecognized export host; inspect the download workflow before extending the allowlist.")
            # Signed export URL from Onshape. This client has NO session cookies,
            # bridge token or API keys, and never forwards them to file storage.
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=45) as client:
                try:
                    async with client.stream("GET", result["download_redirect"], headers=job.get("request_headers", {})) as response:
                        if not 200 <= response.status_code < 300:
                            raise BridgeError(f"Export storage returned HTTP {response.status_code}.")
                        raw = bytearray()
                        async for chunk in response.aiter_bytes():
                            raw.extend(chunk)
                            if len(raw) > 256 * 1024 * 1024:
                                raise BridgeError("Export exceeds 256 MiB; use Range requests.")
                        return {"status": response.status_code, "encoding": "base64", "body": base64.b64encode(raw).decode(),
                                "contentType": response.headers.get("content-type", "application/octet-stream"),
                                "response_headers": {k:v for k,v in response.headers.items() if k in {"etag", "content-disposition", "content-range"}}}
                except httpx.HTTPError:
                    raise BridgeError("Export download failed; no credentials were forwarded to file storage.") from None
        return result

    async def websocket(self, ws):
        origin = ws.headers.get("origin", "")
        if not re.fullmatch(r"chrome-extension://[a-p]{32}", origin):
            await ws.close(code=1008)
            return
        await ws.accept()
        try:
            hello = await asyncio.wait_for(ws.receive_json(), 5)
            supplied = hello.get("token", "") if isinstance(hello, dict) else ""
            if not isinstance(supplied, str) or not secrets.compare_digest(supplied.encode(), self.config["token"].encode()) or self.extension:
                await ws.close(code=1008)
                return
            self.extension = ws
            version = hello.get("version")
            capabilities = hello.get("capabilities", [])
            self.extension_info = {"version": version if isinstance(version, str) and len(version) < 50 else "unknown",
                                   "capabilities": [c for c in capabilities if isinstance(c, str) and len(c)<80][:30] if isinstance(capabilities, list) else []}
            await ws.send_json({"type": "ready", "protocol": 1, "capabilities": ["chunked_response_v1"]})
            while True:
                raw = await ws.receive_text()
                if len(raw.encode()) > MAX_BODY:
                    await ws.close(code=1009)
                    break
                message = json.loads(raw)
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "ping":
                    async with self.send_lock:
                        await ws.send_json({"type": "pong"})
                elif message.get("type") == "result_chunk":
                    command_id = message.get("id")
                    future = self.pending.get(command_id)
                    if future and not future.done():
                        entry = self.result_chunks.setdefault(command_id, {"chunks": [], "offset": 0, "bytes": 0})
                        chunk = message.get("chunk")
                        if (not isinstance(chunk, str) or not chunk or len(chunk) > 512 * 1024
                                or message.get("offset") != entry["offset"]):
                            future.set_exception(BridgeError("Invalid response chunk; no request replayed."))
                            continue
                        entry["bytes"] += len(chunk.encode("utf-8", errors="surrogatepass"))
                        if entry["bytes"] > 512 * 1024 * 1024:
                            future.set_exception(BridgeError("Response transfer exceeds 512 MiB; narrow the query."))
                            continue
                        entry["chunks"].append(chunk)
                        # JavaScript string offsets count UTF-16 code units.
                        entry["offset"] += len(chunk.encode("utf-16-le", errors="surrogatepass")) // 2
                        if message.get("done") is True:
                            try:
                                raw_result = "".join(entry["chunks"])
                                raw_result = raw_result.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le")
                                future.set_result(json.loads(raw_result))
                            except (ValueError, UnicodeError):
                                future.set_exception(BridgeError("Invalid completed response; no request replayed."))
                            self.result_chunks.pop(command_id, None)
                elif message.get("type") == "result":
                    future = self.pending.get(message.get("id"))
                    if future and not future.done():
                        future.set_result(message.get("result"))
        except (WebSocketDisconnect, asyncio.TimeoutError, ValueError, RuntimeError):
            pass
        finally:
            if self.extension is ws:
                self.extension = None
                self.extension_info = None
                self.result_chunks.clear()
                for future in self.pending.values():
                    if not future.done():
                        future.set_exception(BridgeError("Extension disconnected during command; outcome unknown. Inspect before retrying."))


def create_app(config=None):
    config = config or load_config()
    broker = Broker(config)
    from .config import runtime_dir
    from .ui_exports import UIExports, ExportError
    exports = UIExports(broker.dispatch, runtime_dir() / "ui-exports")

    async def auth(request):
        expected_host = f"127.0.0.1:{config['port']}"
        if request.headers.get("host") != expected_host or request.headers.get("origin"):
            return JSONResponse({"error": "Origin or host refused."}, 403)
        value = request.headers.get("authorization", "")
        if not secrets.compare_digest(value.encode(), ("Bearer " + config["token"]).encode()):
            return JSONResponse({"error": "Unauthorized."}, 401)

    async def read_body(request):
        chunks = bytearray()
        async for chunk in request.stream():
            chunks.extend(chunk)
            if len(chunks) > MAX_BODY:
                raise BridgeError("Request exceeds 96 MiB.")
        return json.loads(chunks) if chunks else {}

    async def health(request):
        denied = await auth(request)
        if denied is not None:
            return denied
        return JSONResponse({"protocol": 1, "extension_connected": broker.extension is not None,
                             "extension": broker.extension_info, "pending": len(broker.pending),
                             "capabilities": ["ui_exports_v1", "chunked_upload_v1", "chunked_response_v1", "artifact_download_v1", "viewer_mesh_v1", "export_receipts_v1", "scoped_uploads_v1"]})

    async def artifact_download(request):
        denied = await auth(request)
        if denied is not None:
            return denied
        handle = request.path_params["handle"]
        if not re.fullmatch(r"[a-f0-9]{64}\.(?:json|obj)", handle):
            return JSONResponse({"error": "Expected an exact JSON or OBJ artifact ID."}, 400)
        root = (runtime_dir() / "artifacts").resolve()
        path = root / handle
        if path.resolve().parent != root:
            return JSONResponse({"error": "Artifact path refused."}, 400)
        try:
            raw = await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError:
            return JSONResponse({"error": "Artifact missing; inspect the model again."}, 404)
        if hashlib.sha256(raw).hexdigest() != handle.split(".")[0]:
            return JSONResponse({"error": "Artifact checksum mismatch."}, 409)
        # Same cached response as artifact_page, without granting filesystem
        # access or repeating any Onshape operation. There is no listing route.
        headers = {"Cache-Control": "no-store"}
        if path.suffix == ".obj":
            headers["Content-Disposition"] = f'attachment; filename="{handle}"'
        return Response(raw, media_type="model/obj" if path.suffix == ".obj" else "application/json", headers=headers)

    async def command(request):
        denied = await auth(request)
        if denied is not None:
            return denied
        try:
            data = await read_body(request)
            return JSONResponse(await broker.dispatch(data))
        except (BridgeError, ValueError) as error:
            return JSONResponse({"error": str(error)}, 400)

    async def local_tool(request):
        denied = await auth(request)
        if denied is not None:
            return denied
        # These Python conveniences deliberately live outside Onshape's /api/
        # namespace. They use the same companion/extension transport as MCP.
        from . import server
        from .client import OnshapeError
        import inspect
        from pydantic import validate_call
        names = {"api_catalog", "artifact_page", "resolve_target", "search_commands", "browse_commands", "document_tree", "element_tree", "document_history", "document_edit", "sidebar_edit",
                 "display_state", "set_visibility", "mate_animation", "view_control", "capture_viewport", "assembly_transform", "native_measure", "assembly_feature", "feature_studio", "open_document", "editor_tab", "viewer_mesh"}
        name = request.path_params["tool"]
        if name not in names:
            return JSONResponse({"error": "Unknown local tool.", "tools": sorted(names)}, 404)
        try:
            body = await read_body(request)
            if not isinstance(body, dict): raise ValueError("Tool arguments must be a JSON object.")
            function = getattr(server, name)
            inspect.signature(function).bind(**body)
            # HTTP callers receive the same argument constraints as MCP. In
            # particular, the string "false" must never enable deletion.
            result = validate_call(function, config={"strict": True})(**body)
            if inspect.isawaitable(result): result = await result
            if name == "capture_viewport":
                # MCP includes an ImageContent block; HTTP returns its artifact metadata.
                return JSONResponse(json.loads(result[0].text))
            return JSONResponse(json.loads(result))
        except (OnshapeError, BridgeError, ValueError, TypeError) as error:
            return JSONResponse({"error": str(error), "next": "Inspect current state before retrying a mutation."}, 400)

    async def rest(request):
        denied = await auth(request)
        if denied is not None:
            return denied
        try:
            query = {}
            for key, value in request.query_params.multi_items():
                if key in query:
                    query[key] = (query[key] if isinstance(query[key], list) else [query[key]]) + [value]
                else:
                    query[key] = value
            # Node/part IDs may contain encoded slashes. ASGI's decoded `path`
            # would turn those into route separators before forwarding.
            api_path = request.scope.get("raw_path", request.url.path.encode()).decode("ascii")
            job = {"kind": "rest", "method": request.method, "path": api_path, "query": query, "body": None}
            safe_headers = {k:request.headers[k] for k in ("if-none-match", "range") if k in request.headers}
            if safe_headers: job["request_headers"] = safe_headers
            if "accept" in request.headers and request.headers["accept"] != "*/*": job["accept"] = request.headers["accept"]
            content_type = request.headers.get("content-type", "application/json")
            if request.method != "GET":
                if "json" in content_type:
                    job["body"] = await read_body(request)
                    if job["body"] is None:
                        job["body_present"] = True
                elif content_type.startswith("multipart/form-data;"):
                    # Transfer bounded chunks; the browser makes one normal multipart
                    # request from a Blob. No giant JSON/base64 body or write retries.
                    job.update(content_type=content_type, upload_id=secrets.token_hex(16))
                    started = await broker.dispatch({**job, "upload_phase": "start"})
                    if started.get("error"):
                        raise BridgeError(started["error"])
                    job["tab_id"] = started["tab_id"]
                    total = 0
                    try:
                        async for chunk in request.stream():
                            for offset in range(0, len(chunk), 1024 * 1024):
                                piece = chunk[offset:offset + 1024 * 1024]
                                total += len(piece)
                                if total > 1024 * 1024 * 1024:
                                    raise BridgeError("Upload exceeds 1 GiB transfer limit.")
                                received = await broker.dispatch({**job, "upload_phase": "chunk",
                                    "body_base64": base64.b64encode(piece).decode()})
                                if received.get("error"):
                                    raise BridgeError(received["error"])
                        result = await broker.dispatch({**job, "upload_phase": "finish", "upload_size": total}, timeout=300)
                    except BaseException:
                        # Discard local browser buffers, never replay a remote mutation.
                        try:
                            await broker.dispatch({**job, "upload_phase": "abort"})
                        except BridgeError:
                            pass
                        raise
                else:
                    raw = bytearray()
                    async for chunk in request.stream():
                        raw.extend(chunk)
                        if len(raw) > 64 * 1024 * 1024:
                            raise BridgeError("Upload exceeds 64 MiB.")
                    job.update(body_base64=base64.b64encode(raw).decode(), content_type=content_type)
            if request.method == "GET" or not content_type.startswith("multipart/form-data;"):
                result = await broker.dispatch(job)
            if not isinstance(result, dict):
                raise BridgeError("Page returned no structured result; outcome unknown. Inspect before retrying.")
            if result.get("error"):
                return JSONResponse(result, 502)
            status = result.get("status", 200)
            response_headers = {k:v for k,v in result.get("response_headers", {}).items() if k.lower() in {"etag", "content-disposition", "content-range", "retry-after", "x-ratelimit-remaining"}}
            if status in {204,304}:
                return Response(status_code=status, headers=response_headers)
            if result.get("encoding") == "base64":
                return Response(base64.b64decode(result["body"]), status_code=status,
                                media_type=result.get("contentType", "application/octet-stream"), headers=response_headers)
            return JSONResponse(result.get("body"), status, headers=response_headers)
        except (BridgeError, ValueError) as error:
            return JSONResponse({"error": str(error)}, 400)

    async def native_export(request):
        denied = await auth(request)
        if denied is not None:
            return denied
        try:
            query = {}
            for key, value in request.query_params.multi_items():
                if key in query:
                    query[key] = (query[key] if isinstance(query[key], list) else [query[key]]) + [value]
                else:
                    query[key] = value
            raw_path = request.scope.get("raw_path", request.url.path.encode()).decode("ascii")
            path = raw_path.removeprefix("/native")
            body = await read_body(request) if request.method == "POST" else None
            headers = {key: request.headers[key] for key in ("range", "if-none-match") if key in request.headers}
            result = await exports.handle(request.method, path, query, body, headers,
                                          receipt_id=request.headers.get("x-onshape-native-receipt"))
            status = result.get("status", 502)
            headers = {k: v for k, v in result.get("response_headers", {}).items()
                       if k.lower() in {"location", "content-disposition", "content-range", "etag", "retry-after", "x-ratelimit-remaining"}}
            if status in {204, 304, 307}:
                return Response(status_code=status, headers=headers)
            if result.get("encoding") == "base64":
                return Response(base64.b64decode(result["body"], validate=True), status_code=status,
                                media_type=result.get("contentType", "application/octet-stream"), headers=headers)
            return JSONResponse(result.get("body"), status, headers=headers)
        except ExportError as error:
            return JSONResponse({"message": str(error), **error.details}, error.status)
        except (BridgeError, ValueError) as error:
            return JSONResponse({"message": str(error), **getattr(error, "details", {})}, 502)

    app = Starlette(routes=[Route("/health", health), Route("/artifacts/{handle}", artifact_download),
                           Route("/command", command, methods=["POST"]),
                           Route("/local/{tool}", local_tool, methods=["POST"]),
                           WebSocketRoute("/extension", broker.websocket),
                           Route("/native/api/{path:path}", native_export, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
                           Route("/api/{path:path}", rest, methods=["GET", "POST", "PUT", "PATCH", "DELETE"])])
    app.state.broker = broker
    app.state.ui_exports = exports
    return app


@asynccontextmanager
async def running_bridge():
    """Reuse an authenticated bridge or own one for this MCP process lifetime."""
    config = load_config()
    async with httpx.AsyncClient(trust_env=False) as client:
        try:
            response = await client.get(f"http://127.0.0.1:{config['port']}/health",
                                        headers={"Authorization": "Bearer " + config["token"]}, timeout=1)
        except httpx.HTTPError:
            response = None
    if response is not None:
        if response.status_code != 200 or response.json().get("protocol") != 1:
            raise BridgeError("Port is occupied by another service or a bridge with another token.")
        required = {"ui_exports_v1", "chunked_upload_v1", "chunked_response_v1"}
        if not required.issubset(response.json().get("capabilities", [])):
            raise BridgeError("Installed companion is stale. Restart the companion from this checkout before using the new routes or response transport; do not replace pairing credentials.")
        yield
        return
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", config["port"]))
    server = uvicorn.Server(uvicorn.Config(create_app(config), log_level="warning", access_log=False,
                                           ws_max_size=MAX_BODY))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(100):
            if server.started:
                break
            if task.done():
                await task
                raise BridgeError("Bridge failed to start.")
            await asyncio.sleep(.05)
        if not server.started:
            raise BridgeError("Bridge startup timed out.")
        yield
    finally:
        server.should_exit = True
        await task
        sock.close()
