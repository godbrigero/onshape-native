"""Official-shaped export routes backed exclusively by captured UI endpoints.

No calls to public Part Studio, Part, Assembly or Translation REST endpoints.
See docs/ui-exports.md for source evidence and the deliberately explicit gaps.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import tempfile
import base64
import hashlib
from html import unescape
import json
import math
from pathlib import Path
import re
import secrets
import time
from urllib.parse import unquote, urlsplit

ID = r"[a-f0-9]{24}"
TARGET = rf"(?P<kind>partstudios|parts|assemblies)/d/(?P<did>{ID})/(?P<ref>w|v|m)/(?P<rid>{ID})/e/(?P<eid>{ID})"
INTERNAL = (
    ("POST", rf"/api/documents/d/{ID}/[wv]/{ID}/translate"),
    ("POST", rf"/api/documents/d/{ID}/[wv]/{ID}/e/{ID}/exportinternal"),
    ("GET", rf"/api/documents/d/{ID}/foreigndata/[^/]+"),
    ("GET", r"/api/notifications"),
    ("GET", r"/api/elements/translatorFormats"),
)
UNITS = {"METER": 1, "CENTIMETER": .01, "MILLIMETER": .001,
         "INCH": .0254, "FOOT": .3048, "YARD": .9144}


def allowed_internal(method, path):
    decoded = unquote(unquote(path))
    return not any(c in decoded for c in ("..", "\\", "?", "#", "\x00")) and any(
        method == verb and re.fullmatch(pattern, path) for verb, pattern in INTERNAL)


class ExportError(Exception):
    def __init__(self, message, status=400, details=None):
        super().__init__(message)
        self.status = status
        self.details = details or {}


def boolean(value):
    if type(value) is bool:
        return value
    if value in ("true", "false"):
        return value == "true"
    raise ExportError("Expected true or false.")


def number(value):
    if isinstance(value, bool):
        raise ExportError("Expected a positive finite number.")
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ExportError("Expected a positive finite number.") from None
    if not math.isfinite(value) or value <= 0:
        raise ExportError("Expected a positive finite number.")
    return value


class UIExports:
    def __init__(self, dispatch, root: Path):
        self.dispatch = dispatch
        self.root = root
        self.locks = {}

    def save(self, record):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.root / (record["id"] + ".json")
        pending = path.with_suffix(".tmp")
        pending.write_text(json.dumps(record))
        pending.chmod(0o600)
        pending.replace(path)

    def load(self, tid):
        if not re.fullmatch(ID, tid):
            raise ExportError("Unknown local translation ID.", 404)
        path = self.root / (tid + ".json")
        if not path.exists():
            raise ExportError("Unknown local translation ID; no public API fallback.", 404)
        return json.loads(path.read_text())

    @staticmethod
    def request_digest(request):
        return hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    def receipt_path(self, receipt_id):
        if not isinstance(receipt_id, str) or not re.fullmatch(r"[a-f0-9]{32}", receipt_id):
            raise ExportError("Invalid local export receipt ID.")
        folder = self.root / "receipts"
        path = folder / (receipt_id + ".json")
        if folder.is_symlink() or folder.resolve().parent != self.root.resolve() or path.is_symlink():
            raise ExportError("Export receipts must remain in their cache.", 502)
        return path

    def receipt(self, receipt_id):
        path = self.receipt_path(receipt_id)
        if not path.exists():
            raise ExportError("No saved export receipt; absence does not prove that a submission was not sent. Do not replay it.", 404)
        try:
            value = json.loads(path.read_text())
            if (not isinstance(value, dict) or value.get("receiptId") != receipt_id
                    or not re.fullmatch(ID, value.get("job_id", ""))
                    or self.request_digest(value.get("request")) != value.get("request_sha256")
                    or (self.root / (value["job_id"] + ".json")).is_symlink()):
                raise ValueError("Invalid receipt binding")
            record = self.load(value["job_id"])
            if (record.get("id") != value["job_id"] or record.get("clientReceiptId") != receipt_id
                    or record.get("clientRequestSHA") != value["request_sha256"]):
                raise ValueError("Job differs from its receipt")
        except (ValueError, TypeError, OSError):
            raise ExportError("Invalid saved export receipt; retain it for inspection.", 502) from None
        return {"receiptId": receipt_id, "request": value["request"],
                "request_sha256": value["request_sha256"], "translation": self.info(record)}

    def save_receipt(self, receipt_id, request, record):
        path = self.receipt_path(receipt_id)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        value = {"receiptId": receipt_id, "request": request, "request_sha256": self.request_digest(request),
                 "job_id": record["id"]}
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(value, stream, allow_nan=False)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise
        temporary.chmod(0o600)
        temporary.replace(path)

    def backoff_path(self, method, path):
        folder = self.root / "upstream-backoffs"
        if folder.is_symlink() or folder.resolve().parent != self.root.resolve():
            raise ExportError("Export pacing evidence must remain in its cache; no request sent.", 502)
        key = hashlib.sha256(json.dumps([method, path]).encode()).hexdigest()
        file = folder / (key + ".json")
        if file.is_symlink():
            raise ExportError("Export pacing evidence must not be a symlink; no request sent.", 502)
        return file

    def check_backoff(self, method, path):
        file = self.backoff_path(method, path)
        if not file.exists():
            return
        try:
            value = json.loads(file.read_text())
            if (not isinstance(value, dict) or value.get("schema") != "onshape/ui-resource-backoff@1"
                    or value.get("method") != method or value.get("resource") != path or value.get("http_status") != 429):
                raise ValueError("Resource differs from observed operation")
            raw = value.get("resume_at")
            if raw is not None:
                resume = datetime.fromisoformat(raw)
                if resume.tzinfo is None:
                    raise ValueError("Missing reset timezone")
                if datetime.now(timezone.utc) >= resume:
                    return
        except (ValueError, TypeError, OSError):
            raise ExportError("Invalid export pacing evidence; no request sent.", 502) from None
        raise ExportError("Onshape UI operation remains held by its observed response; no upstream request sent.", 409,
            {"code": "onshape_native_resource_backoff_active", "request_sent": False, "upstream_backoff": value})

    def remember_backoff(self, method, path, result):
        from .client import rate_metadata
        evidence = {"schema": "onshape/ui-resource-backoff@1", "http_status": 429,
                    **rate_metadata(result.get("response_headers") or {}, method=method, resource=path)}
        file = self.backoff_path(method, path)
        file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=file.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(evidence, stream, allow_nan=False)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise
        temporary.chmod(0o600)
        temporary.replace(file)
        return evidence

    async def internal(self, method, path, *, body=None, query=None, binary=False, headers=None):
        if not allowed_internal(method, path):
            raise ExportError("Refused a non-UI export endpoint.", 502)
        # Compatibility paths can differ while the actual UI operation is the
        # same. Serialize/preflight that operation, never a guessed account scope.
        async with self.locks.setdefault("upstream:" + method + ":" + path, asyncio.Lock()):
            self.check_backoff(method, path)
            result = await self.dispatch({"kind": "rest", "method": method, "path": path,
                                         "query": query or {}, "body": body,
                                         "ui_export_only": True, "binary_response": binary,
                                         "request_headers": headers or {}})
            if not isinstance(result, dict) or result.get("error"):
                raise ExportError("UI export transport failed; outcome may be unknown. Do not replay the creation request.", 502)
            if result.get("status") == 429:
                try:
                    evidence = self.remember_backoff(method, path, result)
                    result = {**result, "upstream_backoff": evidence}
                except (OSError, ExportError):
                    # Do not turn the actual upstream rejection into another
                    # HTTP status if local evidence storage failed.
                    logging.getLogger(__name__).exception("Unable to retain UI export pacing evidence")
            return result

    async def download(self, did, file_id, headers=None):
        # Cache only complete successful files; conditional/range requests retain
        # upstream semantics. The cache identity includes document and file ID.
        path = f"/api/documents/d/{did}/foreigndata/{file_id}"
        if headers:
            return await self.internal("GET", path, binary=True, headers=headers)
        key = hashlib.sha256(path.encode()).hexdigest()
        async with self.locks.setdefault("file:" + key, asyncio.Lock()):
            cache = self.root / (key + ".download.json")
            if cache.exists():
                return json.loads(cache.read_text())
            result = await self.internal("GET", path, binary=True)
            if result.get("status") == 200 and result.get("encoding") == "base64":
                base64.b64decode(result.get("body", ""), validate=True)
                self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
                pending = cache.with_suffix(".tmp")
                pending.write_text(json.dumps(result))
                pending.chmod(0o600)
                pending.replace(cache)
            return result

    @staticmethod
    def info(record):
        result = {key: record[key] for key in (
            "id", "requestState", "failureReason", "documentId", "requestElementId",
            "resultDocumentId", "resultExternalDataIds", "resultElementIds", "correlationId")}
        if record.get("submissionOutcome"):
            result["submissionOutcome"] = record["submissionOutcome"]
        elif not record["submitted"] and record["requestState"] == "ACTIVE":
            result["submissionOutcome"] = "unknown"
        if record.get("rejection"):
            result["rejection"] = record["rejection"]
        return result

    def new_job(self, target, body):
        return {"id": secrets.token_hex(12), "requestState": "ACTIVE", "failureReason": "",
                "documentId": target["did"], "requestElementId": target["eid"],
                "resultDocumentId": target["did"], "resultExternalDataIds": [], "resultElementIds": [],
                "correlationId": body.get("correlationId", ""), "connectionId": secrets.token_hex(16),
                "created": time.time(), "lastPoll": 0, "submitted": False}

    @staticmethod
    def translation_body(target, supplied):
        if not isinstance(supplied, dict) or not isinstance(supplied.get("formatName"), str):
            raise ExportError("formatName is required.")
        if supplied["formatName"].upper() == "STL":
            raise ExportError("Use the direct STL route; the UI uses a different export operation for STL.", 501)
        # Only fields present in the captured ExportController/mesh appendix.
        supported = {"formatName", "elementId", "elementIds", "partIds", "configuration", "correlationId",
                     "flattenAssemblies", "grouping", "destinationName", "stepVersionString",
                     "stepParasolidPreprocessingOption", "versionString", "includeExportIds",
                     "exportCompositeConstituentsWithOriginalBodyIds", "ignoreExportRulesForContents",
                     "linkDocumentId", "linkDocumentWorkspaceId", "useIgesCompatibilityMode",
                     "useGltfCompression", "useGlbCompression", "occurrencesToExport", "unit",
                     "partsExportFilter", "excludeHiddenEntities", "rhinoVersion",
                     "annotationsFontHeightInMillimeters", "includeDerivedTolerances", "yAxisIsUp",
                     "getyAxisIsUp", "resolution", "distanceTolerance", "angularTolerance",
                     "maximumChordLength", "storeInDocument", "triggerAutoDownload", "connectionId"}
        unknown = set(supplied) - supported
        if unknown:
            raise ExportError("No verified UI mapping for: " + ", ".join(sorted(unknown)), 501)
        if supplied.get("storeInDocument") not in (None, False):
            raise ExportError("This download interface does not create document tabs.", 501)
        if supplied.get("elementId", target["eid"]) != target["eid"] or supplied.get("elementIds", [target["eid"]]) != [target["eid"]]:
            raise ExportError("Body element selection must match the path.")
        body = dict(supplied)
        if "partIds" in body:
            parts = body["partIds"]
            if isinstance(parts, list):
                if not parts or any(not isinstance(p, str) or not p or "," in p for p in parts):
                    raise ExportError("partIds must be nonempty part IDs without commas.")
                body["partIds"] = ",".join(parts)
            elif not isinstance(parts, str) or not parts:
                raise ExportError("partIds must be a comma-separated string or a list of part IDs.")
        body.pop("elementIds", None)
        body.pop("connectionId", None)
        if body["formatName"].upper() in {"GLTF", "GLB", "OBJ"}:
            # UI resolution constants (meters/radians), confirmed against a
            # live fine glTF export. The server requires all three values.
            resolution = body.get("resolution", "fine")
            preset = resolution.lower() if isinstance(resolution, str) else ""
            distance, angle = {"coarse": (.00024, .2181661564992912),
                               "medium": (.00012, .1090830782496456)}.get(preset, (.00006, .04363323129985824))
            body.setdefault("resolution", "fine")
            body.setdefault("distanceTolerance", distance)
            body.setdefault("angularTolerance", angle)
            body.setdefault("maximumChordLength", 10)
        if "resolution" in body:
            if not isinstance(body["resolution"], str) or body["resolution"].lower() not in {"coarse", "medium", "fine", "custom"}:
                raise ExportError("Unsupported mesh resolution.")
            body["resolution"] = body["resolution"].lower()
        for key in ("distanceTolerance", "angularTolerance", "maximumChordLength"):
            if key in body:
                body[key] = number(body[key])
        if "getyAxisIsUp" in body:
            if "yAxisIsUp" in body:
                raise ExportError("Specify only one Y-axis option.")
            body["yAxisIsUp"] = body.pop("getyAxisIsUp")
        body.update(elementId=target["eid"], storeInDocument=False, triggerAutoDownload=True)
        return body

    async def create(self, target, supplied, *, receipt_id=None, receipt_request=None):
        if receipt_id is not None:
            path = self.receipt_path(receipt_id)
            if not isinstance(receipt_request, dict):
                raise ExportError("A local receipt must bind the exact export request.")
            async with self.locks.setdefault("receipt:" + receipt_id, asyncio.Lock()):
                if path.exists():
                    prior = self.receipt(receipt_id)
                    if prior["request_sha256"] != self.request_digest(receipt_request):
                        raise ExportError("Local export receipt belongs to another request; no submission sent.", 409,
                                          {"code": "onshape_native_receipt_conflict", "request_sent": False})
                    return {"status": 200, "body": prior["translation"]}
                return await self._create(target, supplied, receipt_id, receipt_request)
        return await self._create(target, supplied)

    async def _create(self, target, supplied, receipt_id=None, receipt_request=None):
        if target["ref"] == "m":
            raise ExportError("UI translations have no verified microversion mapping; the reference will not be changed to a workspace.", 501)
        body = self.translation_body(target, supplied)
        upstream = f"/api/documents/d/{target['did']}/{target['ref']}/{target['rid']}/translate"
        self.check_backoff("POST", upstream)
        record = self.new_job(target, body)
        if receipt_id is not None:
            record.update(clientReceiptId=receipt_id, clientRequestSHA=self.request_digest(receipt_request))
        body["connectionId"] = record["connectionId"]
        # Persist before submission. A restart must never replay a POST.
        self.save(record)
        if receipt_id is not None:
            self.save_receipt(receipt_id, receipt_request, record)
        try:
            result = await self.internal("POST", f"/api/documents/d/{target['did']}/{target['ref']}/{target['rid']}/translate", body=body)
        except ExportError as error:
            reason = ("Submission not sent: observed UI resource backoff." if error.details.get("request_sent") is False
                      else "Submission outcome unknown; do not automatically resubmit.")
            record.update(requestState="FAILED", failureReason=reason)
            if error.details.get("request_sent") is False:
                if error.details.get("code") == "onshape_native_resource_backoff_active":
                    record["rejection"] = error.details["upstream_backoff"]
            else:
                record["submissionOutcome"] = "unknown"
                error.details.update(translationId=record["id"], translation=self.info(record))
            self.save(record)
            raise
        except Exception as error:
            record.update(requestState="FAILED", failureReason="Submission outcome unknown; do not automatically resubmit.",
                          submissionOutcome="unknown")
            self.save(record)
            # Keep the existing exception type and no-replay behavior, while
            # allowing callers to inspect this exact persistent receipt.
            error.details = {**getattr(error, "details", {}), "translationId": record["id"], "translation": self.info(record)}
            raise
        if not 200 <= result.get("status", 0) < 300:
            record.update(requestState="FAILED", failureReason=f"UI translation returned HTTP {result.get('status')}.")
            if result.get("status") in {400, 401, 403, 404, 405, 422, 429}:
                record["rejection"] = result.get("upstream_backoff") or {"http_status": result["status"]}
            else:
                record["submissionOutcome"] = "unknown"
            self.save(record)
            return result
        record["submitted"] = True
        data = result.get("body")
        if isinstance(data, dict) and isinstance(data.get("translationEventKey"), str):
            record["translationEventKey"] = data["translationEventKey"]
        self.save(record)
        return {"status": 200, "body": self.info(record)}

    async def poll(self, tid, *, inspect_unknown=False):
        async with self.locks.setdefault(tid, asyncio.Lock()):
            record = self.load(tid)
            if inspect_unknown and not record["submitted"] and (record.get("submissionOutcome") == "unknown"
                    or record["requestState"] == "ACTIVE"):
                record.update(requestState="ACTIVE", submissionOutcome="unknown")
            if record["requestState"] != "ACTIVE":
                return {"status": 200, "body": self.info(record)}
            if not record["submitted"] and not inspect_unknown:
                record.update(requestState="FAILED", submissionOutcome="unknown",
                              failureReason="Bridge stopped during submission; outcome unknown. Do not automatically resubmit.")
            elif time.time() - record["lastPoll"] >= 5:
                # Match our unique connection ID, never a filename or the user's
                # shared editor connection. Do not delete unrelated notifications.
                for offset in range(0, 1000, 100):
                    result = await self.internal("GET", "/api/notifications", query={"offset": offset, "limit": 100})
                    if result.get("status") != 200:
                        return result
                    data = result.get("body", {}).get("notifications", {})
                    items = data.get("items") if isinstance(data, dict) else None
                    if not isinstance(items, list):
                        raise ExportError("UI notification schema changed; cannot identify the export safely.", 502)
                    for item in items:
                        event_key = item.get("eventKey") if isinstance(item, dict) else None
                        if (event_key and event_key == record.get("translationEventKey")
                                and item.get("messageTitle") == "Export failed"):
                            record["requestState"] = "FAILED"
                            record["failureReason"] = re.sub(r"<[^>]*>", " ", unescape(item.get("message") or "Export failed")).strip()
                            continue
                        if not isinstance(event_key, str) or event_key.split(":")[:2] != ["Download", record["connectionId"]]:
                            continue
                        message = item.get("message")
                        if not isinstance(message, str):
                            raise ExportError("Matched export notification has no download identity.", 502)
                        pieces = re.sub(r"\s+", "", message).split(",")
                        if len(pieces) != 2 or pieces[1] != record["documentId"] or not re.fullmatch(r"[A-Za-z0-9_-]+", pieces[0]):
                            raise ExportError("Matched export notification has invalid document/file identity.", 502)
                        if pieces[0] not in record["resultExternalDataIds"]:
                            record["resultExternalDataIds"].append(pieces[0])
                    if len(items) < 100:
                        break
                if record["resultExternalDataIds"] and record["requestState"] != "FAILED":
                    record["requestState"] = "DONE"
                    if record.get("submissionOutcome") == "unknown":
                        record.update(submissionOutcome="confirmed", submitted=True, failureReason="")
                record["lastPoll"] = time.time()
            self.save(record)
            return {"status": 200, "body": self.info(record)}

    async def stl(self, target, query):
        supported = {"partIds", "mode", "grouping", "scale", "units", "angleTolerance", "chordTolerance",
                     "minFacetWidth", "configuration", "linkDocumentId"}
        if set(query) - supported:
            raise ExportError("No verified UI STL mapping for: " + ", ".join(sorted(set(query) - supported)), 501)
        if any(isinstance(value, list) for value in query.values()):
            raise ExportError("STL query parameters must be scalar; partIds is comma-separated.")
        units = str(query.get("units", "INCH")).upper()
        if units not in UNITS or query.get("mode", "text") not in {"text", "binary"}:
            raise ExportError("Invalid STL units or mode.")
        body = {k: v for k, v in query.items() if k in {"partIds", "configuration", "linkDocumentId"}}
        body.update(format="STL", mode=query.get("mode", "text"), units=units.lower(),
                    scale=number(query.get("scale", 1)), grouping=boolean(query.get("grouping", True)),
                    storeInDocument=False, triggerAutoDownload=True, destinationName="export",
                    configuration=query.get("configuration", ""), resolution="medium",
                    useYAxisAsUp=False, excludeHiddenEntities=False)
        body.setdefault("linkDocumentId", target["did"])
        if target["ref"] == "w":
            body["linkDocumentWorkspaceId"] = target["rid"]
        # Captured from the live STL Export dialog. These names differ from
        # the UI's in-memory preference names angularDeviation/chordalTolerance.
        body.update(angleTolerance=0.1090830782496456,
                    chordTolerance=0.00012 / UNITS[units], minFacetWidth=0.000254 / UNITS[units])
        for key, mapped in (("angleTolerance", "angleTolerance"), ("chordTolerance", "chordTolerance"), ("minFacetWidth", "minFacetWidth")):
            if key in query:
                body[mapped] = number(query[key]) / (1 if key == "angleTolerance" else UNITS[units])
                body["resolution"] = "custom"
        ref, rid = target["ref"], target["rid"]
        if ref == "m":
            tabs = await self.dispatch({"kind": "tabs"})
            anchors = set()
            for tab in tabs.get("tabs", []):
                url = urlsplit(tab.get("url", ""))
                match = re.fullmatch(rf"/documents/{target['did']}/w/({ID})/e/{target['eid']}", url.path)
                if url.netloc == "cad.onshape.com" and match:
                    anchors.add(match[1])
            if len(anchors) != 1:
                raise ExportError("Pinned STL export requires one unambiguous workspace anchor tab for this document/element.", 409)
            body["microversion"] = rid
            ref, rid = "w", anchors.pop()
            body["linkDocumentWorkspaceId"] = rid
        # ExportService builds this object by decoding a query string: all
        # scalar values must retain the UI's string representation.
        body = {key: str(value).lower() if isinstance(value, bool) else str(value) for key, value in body.items()}
        result = await self.internal("POST", f"/api/documents/d/{target['did']}/{ref}/{rid}/e/{target['eid']}/exportinternal", body=body, binary=True)
        if 200 <= result.get("status", 0) < 300 and (result.get("encoding") != "base64" or not result.get("body")):
            raise ExportError("UI STL export returned no file; no public API fallback was attempted.", 502)
        return result

    async def handle(self, method, path, query, body, headers=None, *, receipt_id=None):
        receipt_request = {"method": method, "path": path, "body": body}
        if receipt_id is not None and method != "POST":
            raise ExportError("Local export receipt headers apply to POST exports only.")
        path = re.sub(r"^/api/(?:v\d+/)?", "", path)
        if method == "GET" and path == "translations/translationformats":
            return await self.internal("GET", "/api/elements/translatorFormats", query=query)
        receipt_match = re.fullmatch(r"exportreceipts/([a-f0-9]{32})", path)
        if method == "GET" and receipt_match:
            if query:
                raise ExportError("Unsupported receipt lookup option.")
            return {"status": 200, "body": self.receipt(receipt_match[1])}
        match = re.fullmatch(rf"translations/({ID})", path)
        if method == "GET" and match:
            if set(query) - {"inspectUnknown"}:
                raise ExportError("Unsupported translation inspection option.")
            return await self.poll(match[1], inspect_unknown=boolean(query.get("inspectUnknown", False)))
        match = re.fullmatch(rf"documents/d/({ID})/externaldata/([^/]+)", path)
        if method == "GET" and match:
            return await self.download(match[1], match[2], headers)
        match = re.fullmatch(TARGET + r"(?:/partid/(?P<part>[^/]+))?/(?P<operation>stl|gltf|parasolid|translations|export/(?:step|gltf|obj))", path)
        if not match:
            raise ExportError("Unsupported UI export route; public API forwarding is disabled here.", 404)
        target = match.groupdict()
        if (target["kind"] == "parts") != bool(target["part"]):
            raise ExportError("Part export requires exactly one part ID in the path.")
        operation = target["operation"]
        if method == "POST" and operation.startswith("export/") and target["kind"] in {"partstudios", "assemblies"}:
            if query or not isinstance(body, dict):
                raise ExportError("Export options belong in a JSON object body.")
            mapping = {"correlationId": "correlationId", "destinationName": "destinationName",
                       "excludeHiddenEntities": "excludeHiddenEntities", "grouping": "grouping",
                       "includeExportIds": "includeExportIds", "isYAxisUp": "yAxisIsUp",
                       "stepParasolidPreprocessingOption": "stepParasolidPreprocessingOption",
                       "stepUnit": "unit", "stepVersionString": "stepVersionString",
                       "storeInDocument": "storeInDocument", "triggerAutoDownload": "triggerAutoDownload"}
            unknown = set(body) - mapping.keys() - {"advancedParams", "meshParams"}
            if unknown:
                raise ExportError("No verified UI mapping for: " + ", ".join(sorted(unknown)), 501)
            supplied = {mapping[k]: v for k, v in body.items() if k in mapping}
            for name, allowed in (("advancedParams", {"configuration", "partIds", "elementIds", "partsExportFilter",
                    "linkDocumentId", "linkDocumentWorkspaceId", "ignoreExportRulesForContents", "assemblyExportParams"}),
                    ("meshParams", {"angularTolerance", "distanceTolerance", "maximumChordLength", "resolution"})):
                nested = body.get(name, {})
                if not isinstance(nested, dict):
                    raise ExportError(name + " must be an object.")
                if set(nested) - allowed:
                    raise ExportError("No verified UI mapping for " + name + ": " + ", ".join(sorted(set(nested) - allowed)), 501)
                supplied.update({k: v for k, v in nested.items() if k != "assemblyExportParams"})
                if "assemblyExportParams" in nested:
                    assembly = nested["assemblyExportParams"]
                    if not isinstance(assembly, dict) or set(assembly) - {"occurrencesToExport"}:
                        raise ExportError("Unsupported assembly export options.", 501)
                    supplied.update(assembly)
            supplied["formatName"] = operation.split("/")[1].upper()
            return await self.create(target, supplied, receipt_id=receipt_id, receipt_request=receipt_request)
        if method == "POST" and operation == "translations" and target["kind"] in {"partstudios", "assemblies"}:
            if query:
                raise ExportError("Translation options belong in the JSON body.")
            return await self.create(target, body, receipt_id=receipt_id, receipt_request=receipt_request)
        if method != "GET" or operation not in {"stl", "gltf", "parasolid"} or target["kind"] == "assemblies":
            raise ExportError("Use the translations route for asynchronous exports; this route has no verified UI mapping.", 501)
        query = dict(query)
        if target["part"]:
            if "partIds" in query or "partId" in query:
                raise ExportError("Conflicting path and query part selections.")
            query["partIds"] = unquote(target["part"])
        if operation == "stl":
            return await self.stl(target, query)
        mapping = {"partIds": "partIds", "partId": "partIds", "configuration": "configuration",
                   "linkDocumentId": "linkDocumentId", "angleTolerance": "angularTolerance",
                   "chordTolerance": "distanceTolerance", "maxFacetWidth": "maximumChordLength"}
        if set(query) - mapping.keys():
            raise ExportError("No verified UI mapping for: " + ", ".join(sorted(set(query) - mapping.keys())), 501)
        if "partId" in query and "partIds" in query:
            raise ExportError("Conflicting part selections.")
        options = {mapping[k]: v for k, v in query.items()}
        if "partIds" in options and isinstance(options["partIds"], list):
            options["partIds"] = ",".join(options["partIds"])
        for key in ("angularTolerance", "distanceTolerance", "maximumChordLength"):
            if key in options:
                options[key] = number(options[key])
                options["resolution"] = "custom"
        options["formatName"] = "GLTF" if operation == "gltf" else "PARASOLID"
        result = await self.create(target, options)
        if result.get("status") != 200:
            return result
        tid = result["body"]["id"]
        result = await self.poll(tid)
        info = result.get("body", {})
        if result.get("status") != 200:
            # Keep the persistent identity available even when polling is limited.
            return {**result, "body": {"translationId": tid, "pollError": info},
                    "response_headers": {**result.get("response_headers", {}),
                        "location": f"/native/api/v17/translations/{tid}"}}
        if info.get("requestState") == "DONE" and len(info["resultExternalDataIds"]) == 1:
            return {"status": 307, "body": None, "response_headers": {
                "location": f"/native/api/v17/documents/d/{info['resultDocumentId']}/externaldata/{info['resultExternalDataIds'][0]}"}}
        if info.get("requestState") == "FAILED":
            return {"status": 502, "body": info}
        return {"status": 202, "body": {**info, "translationId": tid}, "response_headers": {
            "location": f"/native/api/v17/translations/{tid}", "retry-after": "5"}}
