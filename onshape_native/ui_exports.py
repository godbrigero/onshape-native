"""Official-shaped export routes backed exclusively by captured UI endpoints.

No calls to public Part Studio, Part, Assembly or Translation REST endpoints.
See docs/ui-exports.md for source evidence and the deliberately explicit gaps.
"""
from __future__ import annotations

import asyncio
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
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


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

    async def internal(self, method, path, *, body=None, query=None, binary=False, headers=None):
        if not allowed_internal(method, path):
            raise ExportError("Refused a non-UI export endpoint.", 502)
        result = await self.dispatch({"kind": "rest", "method": method, "path": path,
                                     "query": query or {}, "body": body,
                                     "ui_export_only": True, "binary_response": binary,
                                     "request_headers": headers or {}})
        if not isinstance(result, dict) or result.get("error"):
            raise ExportError("UI export transport failed; outcome may be unknown. Do not replay the creation request.", 502)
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
        return {key: record[key] for key in (
            "id", "requestState", "failureReason", "documentId", "requestElementId",
            "resultDocumentId", "resultExternalDataIds", "resultElementIds", "correlationId")}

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

    async def create(self, target, supplied):
        if target["ref"] == "m":
            raise ExportError("UI translations have no verified microversion mapping; the reference will not be changed to a workspace.", 501)
        body = self.translation_body(target, supplied)
        record = self.new_job(target, body)
        body["connectionId"] = record["connectionId"]
        # Persist before submission. A restart must never replay a POST.
        self.save(record)
        try:
            result = await self.internal("POST", f"/api/documents/d/{target['did']}/{target['ref']}/{target['rid']}/translate", body=body)
        except Exception:
            record.update(requestState="FAILED", failureReason="Submission outcome unknown; do not automatically resubmit.")
            self.save(record)
            raise
        if not 200 <= result.get("status", 0) < 300:
            record.update(requestState="FAILED", failureReason=f"UI translation returned HTTP {result.get('status')}.")
            self.save(record)
            return result
        record["submitted"] = True
        data = result.get("body")
        if isinstance(data, dict) and isinstance(data.get("translationEventKey"), str):
            record["translationEventKey"] = data["translationEventKey"]
        self.save(record)
        return {"status": 200, "body": self.info(record)}

    async def poll(self, tid):
        async with self.locks.setdefault(tid, asyncio.Lock()):
            record = self.load(tid)
            if record["requestState"] != "ACTIVE":
                return {"status": 200, "body": self.info(record)}
            if not record["submitted"]:
                record.update(requestState="FAILED", failureReason="Bridge stopped during submission; outcome unknown. Do not automatically resubmit.")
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

    async def handle(self, method, path, query, body, headers=None):
        path = re.sub(r"^/api/(?:v\d+/)?", "", path)
        if method == "GET" and path == "translations/translationformats":
            return await self.internal("GET", "/api/elements/translatorFormats", query=query)
        match = re.fullmatch(rf"translations/({ID})", path)
        if method == "GET" and match:
            return await self.poll(match[1])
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
            return await self.create(target, supplied)
        if method == "POST" and operation == "translations" and target["kind"] in {"partstudios", "assemblies"}:
            if query:
                raise ExportError("Translation options belong in the JSON body.")
            return await self.create(target, body)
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
