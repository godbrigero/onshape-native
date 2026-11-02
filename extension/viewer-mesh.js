// Read-only extraction of already loaded render data. No fetch, RPC or refinement.
// Runtime contract traced from the 2026-11-02 Onshape webgl/woolsthorpe bundles.
export async function viewerMesh(job) {
  try {
    const {target, args = {}} = job;
    if (location.origin !== 'https://cad.onshape.com' || location.pathname !== `/documents/${target.did}/w/${target.wid}/e/${target.eid}` || new URLSearchParams(location.search).has('configuration'))
      throw new Error('Viewer target changed or is configured.');
    let require;
    const chunks = globalThis.webpackChunkNewton;
    if (!Array.isArray(chunks)) throw new Error('Viewer runtime unavailable.');
    const marker = `onshape_native_${crypto.randomUUID()}`;
    chunks.push([[marker], {}, r => { require = r; }]);
    if (chunks.at(-1)?.[0]?.[0] === marker) chunks.pop();
    // Only source-verified controller modules; never execute a module scan.
    let controller;
    for (const id of [94403, 87539, 3392]) {
      try { controller = require(id)?.GI?.getOpenDocumentController?.(); } catch {}
      if (controller) break;
    }
    if (controller?.getActiveElementTabId() !== target.eid) throw new Error('Unsupported frontend or target viewer not ready.');
    const manager = controller.getViewer()?.getModelViewManagers()?.getManager();
    const revision = manager?.getDisplayedElementMicroversionId();
    if (!revision || controller.connection?.isClosed?.() !== false) throw new Error('Viewer disconnected or displayed revision unavailable.');
    const common = {source:'loaded-viewer-tessellation', microversion:revision, units:'meter', exact_cad:false,
      quality:'Current loaded display tessellation; no requested refinement or export translation.', target};
    const records = [];
    if (manager.displayingAssembly()) {
      for (const [path, item] of Object.entries(manager.getDisplayedElement().getOccurrences())) {
        const studio = manager.getPartStudio(item.fullElementId);
        for (const id of item.partIds || []) records.push({path, studio, id, item});
      }
    } else if (manager.displayingPartStudio()) {
      const studio = manager.getDisplayedPartStudio();
      for (const id of studio.getBodyComponent().getBodyIds()) records.push({path:'', studio, id});
    } else throw new Error('Expected a Part Studio or assembly viewer.');
    const describe = record => {
      const body = record.studio?.getBodyComponent().retrieveBodyMetaData(record.id);
      return {occurrence_path:record.path, full_element_id:record.studio?.getFullElementId() || null,
        body_id:record.id, name:body?.getName(), loaded:body?.getIsTessellationLoaded() === true,
        composite:body?.isComposite === true, body_type:body?.getType(),
        tessellation_setting:body?.bestAvailableTessellationSetting};
    };
    if (args.action === 'list') return {...common, parts:records.map(describe)};
    if (args.action !== 'read' || args.expected_microversion !== revision) throw new Error('Read requires the fresh list microversion.');
    const matches = records.filter(r => r.path === args.occurrence_path && r.id === args.body_id && r.studio?.getFullElementId() === args.full_element_id);
    if (matches.length !== 1) throw new Error('Part reference is missing or ambiguous; list again.');
    const record = matches[0], studio = record.studio, component = studio.getBodyComponent();
    const root = component.retrieveBodyMetaData(record.id);
    const leaves = root.findAllLeafBodies(component);
    if (!Array.isArray(leaves) || !leaves.length) throw new Error('No leaf bodies in selected part.');
    const bodies = [];
    let values = 0;
    for (const id of leaves) {
      const body = component.retrieveBodyMetaData(id);
      if (!body?.getIsTessellationLoaded()) throw new Error(`Body ${id} tessellation is not loaded; no partial file created.`);
      // Imported meshes have a different mesh representation. Fail explicitly.
      if (body.meshIncrement) throw new Error('Imported mesh-body buffers are not yet supported; no partial file created.');
      const faces = studio.getEntitiesForBody(id, entity => entity.isFace());
      if (!faces?.length) throw new Error(`Body ${id} has no loaded face geometry.`);
      const data = [];
      for (const face of faces) {
        const entity = studio.retrieveEntityMetaData(face), mesh = entity?.getMeshIncrement();
        if (!mesh || ![3,4].includes(mesh.primitiveType) || !mesh.points?.length || !mesh.indices?.length)
          throw new Error(`Face ${face} has missing or unsupported triangles; no partial file created.`);
        values += mesh.points.length + mesh.indices.length;
        if (values > 16000000) throw new Error('Selected part exceeds the bounded viewer mesh transfer limit.');
        data.push({face_id:face, primitive:mesh.primitiveType === 4 ? 'triangle_strip' : 'triangles',
          positions:Array.from(mesh.points), indices:Array.from(mesh.indices)});
      }
      bodies.push({body_id:id, name:body.getName(), faces:data});
    }
    const transform = record.item ? Array.from(record.item.occurrenceData.transform.getGlMatrix()) : [1,0,0,0,0,1,0,0,0,0,1,0,0,0,0,1];
    if (manager.getDisplayedElementMicroversionId() !== revision) throw new Error('Viewer revision changed during read.');
    const result = {...common, part:describe(record), coordinate_frame:'part-local', occurrence_transform:transform, bodies};
    const text = JSON.stringify(result);
    if (text.length <= 512*1024) return result;
    const id = crypto.randomUUID();
    globalThis[Symbol.for('onshape-native.response')] = {id, text, offset:0, time:Date.now()};
    return {response_transfer:id, length:text.length};
  } catch (error) { return {error:String(error.message || error).slice(0,500)}; }
}
