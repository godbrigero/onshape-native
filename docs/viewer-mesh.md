# Individual parts from loaded viewer geometry

The `viewer_mesh` tool and `scripts/viewer_mesh.py` read the geometry already
loaded in the signed-in Onshape editor. They do **not** submit a translation,
invoke an export route, request finer tessellation, or replay a WebSocket message.
This supports an alternative to the export service when that service is limited.
It does not remove any server quota or promise unlimited model loading.

## Traced data flow

Research on 2026-11-02 used Comet DevTools Network, plus these exact client bundles:

- https://cad.onshape.com/js/woolsthorpe.cf1f1f37471c60fc2531.js
- https://cad.onshape.com/js/webgl.9ec1a025f6df54e0c493.js
- https://cad.onshape.com/js/serialize.cd1504fc00bed7b8278f.js

The observed editor connection was `wss://cad-usw2.onshape.com/btwssm/DID/WID`
with protocol version `1.2.23`. The client decodes typed display messages and also
reuses IndexedDB display/tessellation cache records. The cache keys include element,
microversion, configuration, body identity and tessellation setting. The decoder
merges `deterministicPartIdToData` and `deterministicIdToEntity` into display state.

The renderer's model-view manager keeps source Part Studios separately from
assembly occurrences. An occurrence references `fullElementId`, `partIds`, and
an `occurrenceData.transform`. A body resolves to face entity IDs. Each loaded
face supplies a mesh increment with `points`, `indices`, and `primitiveType`.
Current enums are TRIANGLES=3 and TRIANGLE_STRIP=4. WebGL bundle module 93787
contains a client-side triangle-strip converter and a body/occurrence extraction
routine; our conversion matches its winding and degenerate-connector handling.
The current controller accessor is module 94403, export `GI`.

Reading this existing state avoids duplicate acquisition. Opening another model
still needs normal authenticated viewer traffic; missing geometry is not supplied
by this tool. No cookies or session headers are copied out of the browser.

## Usage

1. Keep the exact workspace viewer open and connected.
2. Call `viewer_mesh(url=URL, action="list", tab_id=TAB_ID)`.
3. Choose `part_index` from the returned rows. `snapshot` holds the complete list;
   use `artifact_page(snapshot, pointer="/parts", offset=20)` for later rows.
4. Call `viewer_mesh(url=URL, action="download", snapshot=SNAPSHOT, part_index=N)`.

The matching HTTP entrypoint is `POST /local/viewer_mesh` with the same JSON
arguments and the existing local bearer authentication. Existing MCP sessions
need to reload their tool definitions to expose a newly added tool. The CLI
works from this checkout without changing the MCP session:

```sh
.venv/bin/python scripts/viewer_mesh.py 'ONSHAPE_ELEMENT_URL' --tab-id TAB_ID
.venv/bin/python scripts/viewer_mesh.py 'ONSHAPE_ELEMENT_URL' --snapshot SNAPSHOT.json --part-index 0
```

A successful download returns an OBJ artifact/path, triangle/body/vertex counts,
bounds, and a provenance JSON artifact. Provenance includes the original buffers,
body/face identities, selected source revision, assembly occurrence transform,
and mesh artifact identity. The OBJ uses **meters and part-local coordinates**.
Its bodies remain separate objects; coordinates are not rounded or welded.
Apply the column-major `occurrence_transform` separately to place the part in
assembly coordinates. OBJ has no standard enforced unit field; the comment and
provenance state meters explicitly.

## Boundaries

- This is display tessellation, not STEP/Parasolid/B-rep or a parametric model.
- Current loaded display quality can differ by body, zoom and viewer settings.
  It is not automatically a manufacturing-quality or watertight mesh.
- Solid/surface face buffers are supported. Imported mesh-body buffers currently
  fail explicitly; they use a distinct representation.
- Composite selections are expanded into separate leaf bodies. Missing faces or
  unloaded bodies fail the entire selection, without writing a partial OBJ.
- Workspace/configuration and displayed revision are guarded. A stale snapshot
  must be listed again. Unconfigured workspace viewers are the supported scope.
- Selection transfer is bounded to 16 million coordinate/index scalar values;
  the existing chunked response transport handles large serialized results.
- Source-derived unit tests cover identity, winding, invalid buffers, missing
  geometry and no-network extraction. Live validation results are recorded
  separately; test success alone does not certify the live runtime.

## Live validation on 2026-11-02

The current assembly viewer listed 34 part occurrences. The chassis download
contained 1 body, 11,046 face-local vertices and 11,440 triangles, with bounds
approximately 230 × 180 × 5 mm. The Unitree L1 composite download contained
25 separate bodies, 100,724 face-local vertices and 135,989 triangles (9.43 MB
OBJ). Both used the already-loaded viewer state and no export/translation calls.
The larger result also exercised page/worker/companion chunked transport.

An independent OBJ parser verified object counts, triangle indices and bounds.
Exact-coordinate edge-count checks did **not** establish closure of the chassis;
10 of the L1's 25 bodies passed that limited check. No vertices were rounded,
welded or repaired to change that result. These outputs are render meshes and
must not be promoted to validated manufacturing solids.

Download results include `download_path`: authenticated `GET /artifacts/HASH.obj`
serves exactly the saved bytes with checksum validation and attachment headers.
The local file path is also returned. Provenance remains a separate JSON artifact.
