import test from 'node:test';
import assert from 'node:assert/strict';
import {webcrypto} from 'node:crypto';
import {viewerMesh} from '../extension/viewer-mesh.js';
const target={did:'a'.repeat(24),wid:'b'.repeat(24),eid:'c'.repeat(24)};
function setup({loaded=true, missing=false}={}) {
 globalThis.crypto ||= webcrypto;
 globalThis.location={origin:'https://cad.onshape.com',pathname:`/documents/${target.did}/w/${target.wid}/e/${target.eid}`,search:''};
 globalThis.fetch=()=>{throw new Error('No HTTP allowed');};
 const body={getName:()=> 'part',getIsTessellationLoaded:()=>loaded,getType:()=>0,findAllLeafBodies:()=>['body']};
 const component={retrieveBodyMetaData:()=>body};
 const studio={getFullElementId:()=> 'source-revision',getBodyComponent:()=>component,getEntitiesForBody:()=>['face'],
 retrieveEntityMetaData:()=>({getMeshIncrement:()=>missing?null:({primitiveType:4,points:[0,0,0,1,0,0,0,1,0],indices:[0,1,2]})})};
 const manager={getDisplayedElementMicroversionId:()=> 'rev',displayingAssembly:()=>true,getPartStudio:()=>studio,
 getDisplayedElement:()=>({getOccurrences:()=>({'inst':{fullElementId:'source-revision',partIds:['body'],occurrenceData:{transform:{getGlMatrix:()=>[1,0,0,0,0,1,0,0,0,0,1,0,2,3,4,1]}}}})})};
 const controller={getActiveElementTabId:()=>target.eid,getViewer:()=>({getModelViewManagers:()=>({getManager:()=>manager})}),connection:{isClosed:()=>false}};
 const chunks=[];chunks.push=value=>{Array.prototype.push.call(chunks,value);value[2](id=>{assert.equal(id,94403);return {GI:{getOpenDocumentController:()=>controller}};});};
 globalThis.webpackChunkNewton=chunks;
}
const read={action:'read',expected_microversion:'rev',body_id:'body',full_element_id:'source-revision',occurrence_path:'inst'};
test('lists and extracts exact referenced loaded part without network',async()=>{
 setup();const list=await viewerMesh({target,args:{action:'list'}});
 assert.equal(list.parts.length,1);assert.equal(list.exact_cad,false);
 const data=await viewerMesh({target,args:read});
 assert.equal(data.bodies[0].faces[0].positions.length,9);assert.equal(data.occurrence_transform[12],2);
 assert.equal(data.coordinate_frame,'part-local');
});
test('rejects stale, missing and unloaded geometry rather than partial success',async()=>{
 setup();assert.match((await viewerMesh({target,args:{...read,expected_microversion:'old'}})).error,/fresh/);
 assert.match((await viewerMesh({target,args:{...read,body_id:'other'}})).error,/missing/);
 setup({loaded:false});assert.match((await viewerMesh({target,args:read})).error,/not loaded/);
 setup({missing:true});assert.match((await viewerMesh({target,args:read})).error,/missing or unsupported/);
});
