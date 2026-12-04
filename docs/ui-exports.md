# Downloads through Onshape's UI export backend

The companion exposes an export compatibility interface at
`http://127.0.0.1:8766/native/api/v17`. It accepts official-shaped download paths
and uses the signed-in browser to call **internal UI export endpoints**. It does
not forward these requests to the public export API. Unrecognized routes and
options fail explicitly, without a public API fallback.

**Validation status:** live-tested on 2026-10-30 against Onshape 1.223 with
STL, STEP and glTF downloads, specific-part STL and pinned-microversion STL.
See the live results below. This is not a claim of complete public API parity.
UI exports may also be subject to account limits; using them does not establish
that a particular quota is avoided.

The original `/api/...` interface remains a browser-authenticated public REST
proxy. Clients requiring the UI export backend must use `/native/api/...`.
This separate namespace also prevents unrelated calls such as `bodydetails`
from silently reaching the public API through the new transport.

## Client transport

Keep the existing local bridge bearer authentication. Point a client that appends
`/api/v17/...` paths at `http://127.0.0.1:8766/native`. A client that appends only
`/partstudios/...` paths should use
`http://127.0.0.1:8766/native/api/v17` as its base URL.

The updated companion and extension are both required. Extension 0.4.3 announces
`ui_exports_v1`; an older loaded worker is rejected before submission. Reload the
extension and restart the companion when installing this change. The live test
reloaded the extension, but did not restart the shared running companion. It
exercised the new HTTP handlers in-process through ASGI, dispatching their jobs
through the existing companion and live browser. The companion and extension were subsequently restarted and the new interface
verified on 2026-11-02. Other installations must restart/reload when updating.

Example from the repository's Python environment:

```python
from pathlib import Path
import httpx
from onshape_native.config import load_config

config = load_config()
with httpx.Client(
    base_url=f"http://127.0.0.1:{config['port']}/native",
    headers={"Authorization": "Bearer " + config["token"]},
    timeout=120,
    follow_redirects=True,
) as client:
    response = client.get(
        f"/api/v17/partstudios/d/{did}/w/{wid}/e/{eid}/stl",
        params={"partIds": "PART_A,PART_B", "mode": "binary", "units": "MILLIMETER"},
    )
    response.raise_for_status()
    Path("selected-parts.stl").write_bytes(response.content)
```

Do not log the token or forward it to Onshape or file storage. The companion
handles signed storage redirects without forwarding browser or bridge credentials.

## Route mapping

| Client route, after `/native/api/v17` | Internal UI operation |
| --- | --- |
| `GET /partstudios/d/{did}/{wvm}/{id}/e/{eid}/stl` | `POST /api/documents/d/{did}/{wv}/{id}/e/{eid}/exportinternal` |
| `GET /parts/d/{did}/{wvm}/{id}/e/{eid}/partid/{partid}/stl` | Same, with that exact part ID |
| Corresponding `GET .../gltf` or `.../parasolid` | UI translation, notification polling, then a local download redirect |
| `POST /partstudios/d/{did}/{wv}/{id}/e/{eid}/translations` | `POST /api/documents/d/{did}/{wv}/{id}/translate` |
| `POST /assemblies/d/{did}/{wv}/{id}/e/{eid}/translations` | Same, with the assembly element ID |
| `POST .../export/step`, `.../export/gltf`, `.../export/obj` for Part Studios/assemblies | Map supported body options to that UI translation operation |
| `GET /translations/{tid}` | Local state and `GET /api/notifications?offset=...&limit=...` |
| `GET /documents/d/{did}/externaldata/{fid}` | `GET /api/documents/d/{did}/foreigndata/{fid}` |
| `GET /translations/translationformats` | `GET /api/elements/translatorFormats` |

No `partIds` selects the complete element, as in the UI. Supplying `partIds`
selects only those parts. Encoded part IDs remain encoded in routing and are
decoded once for the UI request body. Configuration values are preserved.
Assembly subsets use `occurrencesToExport` in a translation, or
`advancedParams.assemblyExportParams.occurrencesToExport` in a dedicated export.

For STEP, submit `{"formatName":"STEP","storeInDocument":false}` to the
translation route. The returned local ID has the ordinary translation fields:
`id`, `requestState`, `failureReason`, `resultDocumentId`, `resultExternalDataIds`,
and `resultElementIds`. Poll that ID until `DONE` or `FAILED`, then download every
external data ID using `resultDocumentId`. These state values match the bundled
`BTTranslationRequestState` enum.

Every submission has its own internal notification connection ID, so another
editor's download cannot complete the wrong job. Jobs persist under
`ONSHAPE_NATIVE_RUNTIME/ui-exports`. POSTs are never automatically retried, even
after a disconnect or restart. Polling is throttled to at most once every five
seconds per job and examines up to 1,000 notification records. Notifications are
not deleted by the adapter.

## Explicit compatibility limits

- Direct STL returns the actual file with HTTP 200, rather than exposing the
  upstream redirect. This is equivalent to the normal client result after
  following an official download redirect, but is not identical wire behavior.
- STL supports `partIds`, `mode`, `grouping`, `scale`, `units`, `angleTolerance`,
  `chordTolerance`, `minFacetWidth`, `configuration`, and `linkDocumentId`.
  Custom linear tolerances are converted from meters to the chosen STL units,
  matching the captured UI implementation. `maxFacetWidth` has no captured STL
  UI mapping and returns 501 before submission.
- Pinned `m` STL uses the requested microversion explicitly. It needs one
  unambiguous workspace anchor tab for that document and element. The requested
  microversion is never replaced by the workspace's current revision.
- UI translations support `w` and `v`. Direct microversion glTF/Parasolid has no
  verified mapping and returns 501. STL translations should use the direct STL
  route, because the UI uses a different operation for that format.
- Direct glTF supports part selection, configuration, link document, angle and
  chord tolerances, and maximum facet width. Other public-only options return
  501. Direct translation-backed downloads check once, then return HTTP 202
  with `translationId`, `Location`, and `Retry-After: 5` while active. Poll that
  `/native/api/v17/translations/ID` location rather than resubmitting. Completed
  single files return 307; multiple files return their job and file IDs in 202.
- Dedicated export routes support ordinary naming, grouping, orientation, STEP
  options, advanced part/configuration/occurrence selection, and mesh tolerances.
  Fields without a captured equivalent are rejected. Export-rule evaluation,
  email/cloud delivery, and storing exports as document tabs are not implemented.
- A UI download notification indicates completion. A matching
  `translationEventKey` with the observed English `Export failed` title reports
  failure immediately. Other localized failure titles are not yet recognized.
  Elapsed time alone never marks a submitted export failed. Without a matching
  terminal notification it stays `ACTIVE`; this means completion is unconfirmed,
  not proof that the server is still computing. Submission interruption remains
  an explicitly unknown outcome that must not be automatically replayed.
- REST responses and signed-storage downloads have a 256 MiB byte limit.
  Page-to-worker and worker-to-companion messages use bounded chunks, with a
  512 MiB serialized transfer limit. Larger files need upstream Range support or
  narrower selections. JSON glTF bytes and media types are preserved. Successful
  complete downloads are cached privately on disk by document/file identity;
  range and conditional requests go upstream. No failed response is cached.
- The supported secure STL endpoint is `exportinternal`. A server/build that
  only supports the older UI export operation is not silently retried against
  another endpoint after a possibly successful POST.

## Live results: 2026-10-30

The supplied element `8e5f33a107e8a00d41edcb39` was empty (zero parts).
Tests used the chassis Part Studio `446337df781a438693677d75` in the same
document `5f3b098bac37dba1480f6fb5`, workspace `355610e744a81475b9fb26d8`.
The CAD model was not edited.

| Check | Result |
| --- | --- |
| Binary STL, millimeters | 422,984 bytes; 8,458 triangles; bounds 220 × 190 × 50 mm; byte-for-byte identical to the native UI export |
| STEP translation → poll → download | 80,579 bytes; AP214, one `MANIFOLD_SOLID_BREP`; valid STEP opening/closing records; no independent CAD-kernel import performed |
| Direct glTF → local 307 → download | 1,401,731 bytes; glTF 2.0, one mesh, 100 primitives, 19,658 triangles; all geometry buffers/accessors/materials identical to native UI export; only optional node export-ID metadata differed |
| Part route, `partid/JHD/stl` | Exact same STL bytes; `JHD` came from native glTF part metadata |
| Pinned STL, microversion `2c1899b0ee1cfb85e4c3753c` | Exact same STL bytes |
| Invalid part ID | HTTP 400, `No visible parts to export`; no whole-element fallback |
| Failed glTF job | Original failed request recognized as `FAILED` after recovering its event key from Network; no resubmission during status recovery |
| Background editor, another discarded tab | Successful STL after reloading the fixed extension |

The first live tests exposed and fixed STL scalar serialization/parameter names,
required glTF detail defaults, null unrelated notification keys, translation
failure correlation, and selection of discarded tabs. All adapter requests used
the internal UI endpoint allowlist. The reference exports were made through
Onshape's own Export button while observing DevTools Network.

Private test artifacts and request-path logs are in `.runtime/ui-export-live/`.
Regression suite: 187 Python tests passed, one skipped; 71 JavaScript tests passed.
Assembly exports, version references, multi-part subset selection and other
formats/options still need their own live validation before claiming parity.

## Offline source evidence

The local research bundle
`woolsthorpe.228719a426d7e696de38.js` has SHA-256
`cec2edb2e9909e24951190470eb96a3718f81d71ad0fc2693f4297a0b9d4b0cc`.
It is private runtime research data and is not included in releases.

- `ExportService.makePostExportUrl` and `exportPostUrl` construct
  `/api/documents/d/.../exportinternal` and POST the export settings with a blob
  response. The STL controller supplies the selected parts, configuration,
  microversion, units, encoding and converted tolerances.
- `ExportController.doExport` passes STEP/glTF/Parasolid settings to
  `DocumentWorkspaceResource.translateFormatNew`, whose path is
  `/api/documents/d/{did}/{wv}/{id}/translate`.
- `UserNotificationsResource.getAll` reads `/api/notifications`. The UI parses
  `Download:{connectionId}:...` event keys and a message containing
  `foreignId,documentId`; `ExportService.makeDownloadForeignUrl` constructs
  `/api/documents/d/{did}/foreigndata/{fid}`.
- `DocumentElementResource.getAllTranslatorFormats` uses
  `/api/elements/translatorFormats`.

Offline tests exercise these mappings, persistence, selection, units, binary
transfer, errors, auth, and refusal of public paths. Live validation remains
necessary before claiming full interchangeability for R3's actual export calls.


## Durable local receipts and read-only recovery

A companion advertising `export_receipts_v1` accepts a random 32-character lowercase
hex `X-Onshape-Native-Receipt` header on native POST exports. The caller must save
this ID before sending. It stays on loopback and is never forwarded to Onshape.
Before dispatching the UI operation, the companion atomically saves the job and
binds the receipt to the exact method, compatibility path and JSON body. Reusing
a receipt for another request is a conflict; repeating the same receipt returns
the saved job without another upstream submission.

`GET /native/api/v17/exportreceipts/{receiptId}` reads that binding and translation
locally, with the same bearer/host/origin checks. It returns `request`, its canonical
SHA-256, and `translation`. No listing or public API fallback is provided. A missing
receipt is not proof that a submission was never sent and never authorizes a replay.
Keep the runtime/cache directory across reinstalls and companion restarts.

Lost replies retain `translationId` and `submissionOutcome: unknown` where possible.
Default polling still fails closed for unknown submissions. Explicit
`GET /native/api/v17/translations/{id}?inspectUnknown=true` performs a read-only
inspection of the persisted job's unique connection notification. Only a matching
native download with the original document/file identity can resolve it. An unrelated
notification never supplies a file. No match remains unresolved; recheck later without
creating another export. Definite HTTP rejections retain their actual status and,
for 429, the original observed deadline.

Actual UI 429s are cached by upstream method/path, across compatibility aliases and
restarts. A local hold is HTTP409 with `onshape_native_resource_backoff_active`,
`request_sent:false`, and `upstream_backoff`; it is not a fresh HTTP429 and does not
restart Retry-After. Expired holds permit a later explicit request; unknown resets
are never guessed. Working unrelated operations and complete cached files remain
available. Neither receipt lookup nor local holds add Onshape or `/features` calls.


## Local upload source scope

MCP file uploads read files in the tool server process. A host can set
`ONSHAPE_NATIVE_UPLOAD_SCOPE` to an explicit JSON read policy, for example:

```json
{"rules":[{"path":"/work/platform","access":"read"},{"path":"/work/platform/examples/robots","access":"deny"},{"path":"/work/platform/examples/robots/selected","access":"read"}]}
```

Upload paths and policy roots are resolved before any upload source is opened.
The most-specific matching rule wins; equal-specificity conflicts deny. Files
outside every read root, denied siblings, and symlinks escaping into those paths
are refused before opening a source or sending an upload. A configured malformed
or empty policy fails locally. An unset policy preserves standalone explicit
local-file uploads. R3 Agent-tab sessions supply their project/platform read
boundary without changing the user's account configuration.

This optional upload-path check does not replace an execution sandbox. Existing
bearer, host, origin, transfer-size and no-replay checks remain in effect. The
companion advertises `scoped_uploads_v1`; no extension change is needed.

