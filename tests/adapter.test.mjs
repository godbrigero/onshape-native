import test from 'node:test';
import {frontendProfiles} from './frontend-profiles.mjs';
import assert from 'node:assert/strict';
import {webcrypto} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {displayCommand} from '../extension/display-adapter.js';
import {pageCommand} from '../extension/page-adapter.js';

const target = {did:'a'.repeat(24),wid:'b'.repeat(24),eid:'c'.repeat(24)};
const micro = 'd'.repeat(24);
test('UI export jobs refuse public API paths in both browser transports', async () => {
  const {restGet} = await import('../extension/rest-get.js');
  setup();
  const previous = globalThis.fetch;
  globalThis.fetch = () => { throw new Error('Must not send a public request'); };
  try {
    const path = `/api/v17/partstudios/d/${target.did}/w/${target.wid}/e/${target.eid}/stl`;
    await assert.rejects(restGet({path, method:'GET', ui_export_only:true}), /public API/);
    assert.match((await pageCommand({kind:'rest', path, method:'POST', ui_export_only:true})).error, /public API/);
  } finally { globalThis.fetch = previous; }
});
class Folder {
  constructor(){this.elementId='';this.messageId='';this.folderName='';this.begin=null;this.end=null;this.editDescription='';}
  getMessageName(){return 'partstudiofolders.GBTUiCreateFolder';}
  getClassId(){return 2538;}
}
class Location {
  constructor(){this.nodeId='';this.before=true;this.childFieldIndex=-1;}
  getMessageName(){return 'tree.GBTInsertionLocation';}
}
let sent=[];
function setup(definition, current=false, elementMicro=null){
  globalThis.crypto ||= webcrypto;
  globalThis.location = {origin:'https://cad.onshape.com',pathname:`/documents/${target.did}/w/${target.wid}/e/${target.eid}`};
  sent=[];
  const controller = {getActiveElementTabId:()=>target.eid,
    documentModel:{get:k=>k==='microversionId'?{theId:micro}:{get:k=>k==='microversionId'?elementMicro:null,definition}},
    documentClientCache:{getModelTreeState:()=>({diffableModelTree:{getRoot:()=>({children:[]})}})},
    elementConnection:{callAndPromise:async m=>{sent.push(m);return {errorEnum:0};}}};
  const modules = {27940:{CJP:()=>{},D0n:()=>{},Folder,Location},3392:{GI:{getOpenDocumentController:()=>controller}}};
  if (frontendProfiles.has(current)) {
    const {messages, controller:controllerId, registry} = frontendProfiles.get(current);
    modules[messages]=modules[27940]; modules[controllerId]=modules[3392];
    modules[registry]={E15:{Location}}; delete modules[messages].Location;
    delete modules[27940]; delete modules[3392];
  } else if (current) { modules[96402]=modules[27940]; modules[87539]=modules[3392]; delete modules[27940]; delete modules[3392]; }
  const chunks=[];chunks.push=value=>{Array.prototype.push.call(chunks,value);value[2](id=>modules[id]);};
  globalThis.webpackChunkNewton=chunks;
  return modules;
}
test('exact target and revision checked before mutation',async()=>{
  setup();const job={kind:'native',target,command:'partstudiofolders.GBTUiCreateFolder',body:{folderName:'Test'},expected_microversion:'e'.repeat(24)};
  assert.match((await pageCommand(job)).error,/revision changed/);assert.equal(sent.length,0);
  globalThis.location.pathname='/documents';assert.match((await pageCommand({...job,expected_microversion:micro})).error,/navigated/);assert.equal(sent.length,0);
});
test('typed nested messages reach native connection and caller IDs are replaced',async()=>{
  setup();await pageCommand({kind:'native',target,command:'partstudiofolders.GBTUiCreateFolder',expected_microversion:micro,
    body:{folderName:'Test',messageId:'captured',begin:{$type:'tree.GBTInsertionLocation',nodeId:'current-node'}}});
  assert.equal(sent.length,1);assert.ok(sent[0] instanceof Folder);assert.ok(sent[0].begin instanceof Location);assert.notEqual(sent[0].messageId,'captured');
});
test('schema drift and prototype fields fail before sending',async()=>{
  setup();const base={kind:'native',target,command:'partstudiofolders.GBTUiCreateFolder',expected_microversion:micro};
  assert.match((await pageCommand({...base,body:{inventedField:1}})).error,/Unknown.*field/);
  assert.match((await pageCommand({...base,body:JSON.parse('{"__proto__":{}}')})).error,/Invalid native field/);
  assert.equal(sent.length,0);
});
test('state returns the native tree and microversion without HTTP',async()=>{
  setup();const state=await pageCommand({kind:'state',target});assert.equal(state.microversion,micro);assert.deepEqual(state.tree,{children:[]});assert.equal(sent.length,0);
});

test('assembly sidebar Map entries survive serialization with typed nodes',async()=>{
  const node={displayName:'Folder',childrenCount:0,getMessageName(){return 'assembly.tree.GBTAssemblyTreeFolder'}};
  setup({assembly:{nodeId:'root'},assemblyTree:{isValid:true,pathToNodes:new Map([['Ffolder',node]])}});
  const state=await pageCommand({kind:'state',target});
  assert.equal(state.assemblyTreeValid,true);
  assert.deepEqual(state.assemblyTree.pathToNodes.$map,[['Ffolder',{$type:'assembly.tree.GBTAssemblyTreeFolder',displayName:'Folder',childrenCount:0}]]);
});

test('REST preserves errors and download metadata without forwarding CSRF on GET redirects',async()=>{
  setup();globalThis.document={cookie:'XSRF-TOKEN=test-cookie'};
  let request;
  globalThis.fetch=async(url,options)=>{request=options;return new Response(JSON.stringify({message:'Invalid parameter',status:400}),{status:400,headers:{'content-type':'application/json','etag':'version'}});};
  const result=await pageCommand({kind:'rest',path:'/api/v17/documents',method:'GET',request_headers:{'If-None-Match':'version'}});
  assert.equal(result.status,400);assert.equal(result.body.message,'Invalid parameter');assert.equal(result.response_headers.etag,'version');
  assert.equal(request.redirect,'follow');assert.equal(request.credentials,'same-origin');assert.equal(request.headers['X-XSRF-TOKEN'],undefined);
  assert.equal(request.headers['If-None-Match'],'version');
  await pageCommand({kind:'rest',path:'/api/v17/documents',method:'POST',body:{name:'sample'}});
  assert.equal(request.redirect,'error');assert.equal(request.headers['X-XSRF-TOKEN'],'test-cookie');
});

test('runtime rejection returns a structured diagnostic rather than a discarded promise',async()=>{
  setup();delete globalThis.webpackChunkNewton;
  const result=await pageCommand({kind:'state',target});assert.match(result.error,/runtime unavailable/);assert.match(result.outcome,/Inspect/);
});

test('extension GET observes only its own redirect Location and removes the listener',async()=>{
  const {restGet}=await import('../extension/rest-get.js');
  let listener,removed=false;
  globalThis.chrome={runtime:{id:'a'.repeat(32)},webRequest:{onHeadersReceived:{addListener(fn){listener=fn},removeListener(fn){removed=fn===listener}}}};
  globalThis.fetch=async(url,options)=>{
    assert.equal(options.redirect,'manual');assert.equal(options.credentials,'include');assert.equal(options.headers['X-XSRF-TOKEN'],undefined);
    listener({url:url.href,method:'GET',initiator:'https://cad.onshape.com',statusCode:307,responseHeaders:[{name:'Location',value:'https://wrong.example'}]});
    listener({url:url.href,method:'GET',initiator:`chrome-extension://${chrome.runtime.id}`,statusCode:307,responseHeaders:[{name:'Location',value:'https://sample.s3.amazonaws.com/sample'},{name:'set-cookie',value:'must-not-escape'}]});
    return {type:'opaqueredirect'};
  };
  const result=await restGet({kind:'rest',method:'GET',path:'/api/v17/export'});
  assert.equal(result.download_redirect,'https://sample.s3.amazonaws.com/sample');assert.ok(removed);assert.ok(!JSON.stringify(result).includes('must-not-escape'));
});

test('UI export responses preserve JSON file bytes and HTTP error objects', async()=>{
  const {restGet}=await import('../extension/rest-get.js');
  setup();globalThis.document={cookie:'XSRF-TOKEN=test-cookie'};
  globalThis.chrome={runtime:{id:'a'.repeat(32)}};
  const source='{\n  "asset": {"version": "2.0"}\n}\n';
  for(const run of [restGet,pageCommand]) {
    globalThis.fetch=async()=>new Response(source,{headers:{'content-type':'model/gltf+json'}});
    const result=await run({kind:'rest',method:'GET',path:'/api/documents/d/sample/foreigndata/file',binary_response:true});
    assert.equal(result.encoding,'base64');
    assert.equal(Buffer.from(result.body,'base64').toString(),source);
    assert.equal(result.contentType,'model/gltf+json');
    globalThis.fetch=async()=>new Response('{"message":"Denied"}',{status:403,headers:{'content-type':'application/json'}});
    const denied=await run({kind:'rest',method:'POST',path:'/api/documents/d/sample/exportinternal',binary_response:true});
    assert.equal(denied.status,403);assert.deepEqual(denied.body,{message:'Denied'});
  }
});

test('current captured frontend profile resolves state', async()=>{
  setup(undefined,true);assert.equal((await pageCommand({kind:'state',target})).microversion,micro);
});
test('missing controller export and accessor fail before native RPC',async()=>{
  for (const value of [{}, {GI:{}}]) {
    const modules=setup(undefined,true);modules[87539]=value;
    const result=await pageCommand({kind:'native',target,command:'partstudiofolders.GBTUiCreateFolder',body:{},expected_microversion:micro});
    assert.match(result.error,/87539:controller-accessor-missing/);assert.equal(sent.length,0);
  }
});
test('missing message classes fail before native RPC',async()=>{
  const modules=setup(undefined,true);delete modules[96402].CJP;
  assert.match((await pageCommand({kind:'state',target})).error,/96402:message-classes-missing/);assert.equal(sent.length,0);
});

for (const profile of frontendProfiles.keys()) {
  test(`${profile} profile resolves state and nested serializer-registry types`, async()=>{
    setup(undefined,profile);
    const health=await pageCommand({kind:'editor_health',target});
    assert.equal(health.error,undefined);
    assert.equal(health.microversion,micro);
    assert.equal((await pageCommand({kind:'state',target})).microversion,micro);
    const result=await pageCommand({kind:'native',target,command:'partstudiofolders.GBTUiCreateFolder',
      body:{folderName:'Test',begin:{$type:'tree.GBTInsertionLocation',nodeId:'start'}},expected_microversion:micro});
    assert.equal(result.error,undefined);assert.equal(sent.length,1);
    assert.ok(sent[0].begin instanceof Location);assert.equal(sent[0].begin.nodeId,'start');
  });
}

test('both injected bootstraps remain identical',()=>{
  const bootstrap=file=>readFileSync(new URL(file,import.meta.url),'utf8')
    .split('  // Verified profiles:')[1].split('  // End verified runtime bootstrap.')[0];
  assert.equal(bootstrap('../extension/page-adapter.js'),bootstrap('../extension/display-adapter.js'));
});

test('both adapters identify unavailable module roles without scanning or sending RPCs',async()=>{
  for (const adapter of [pageCommand,displayCommand]) for (const missing of [58519,94403]) {
    const modules=setup(undefined,'1.223'),requested=[];
    const chunks=[];chunks.push=value=>value[2](id=>{
      requested.push(id);if(id===missing || !modules[id])throw new Error('Unavailable');return modules[id];
    });globalThis.webpackChunkNewton=chunks;
    const result=await adapter({kind:'state',target,operation:'inspect'});
    assert.match(result.error,new RegExp(`${missing===58519?'classes':'controller'}:${missing}:module-unavailable`));
    assert.deepEqual(requested,missing===58519?[75709,58519,58519,96402,27940]:[75709,58519,86407,58519,94403,96402,27940]);
    assert.equal(sent.length,0);
  }
});

test('1.223 missing serializer export fails closed in both adapters',async()=>{
  for(const adapter of [pageCommand,displayCommand]) {
    const modules=setup(undefined,'1.223');delete modules[58519].D0n;
    const result=await adapter({kind:'state',target,operation:'inspect'});
    assert.match(result.error,/58519:message-classes-missing/);assert.equal(sent.length,0);
  }
});

test('native element guard accepts document churn but rejects stale or missing element revision',async()=>{
 const em='e'.repeat(24);setup(undefined,false,em);
 const base={kind:'native',target,command:'partstudiofolders.GBTUiCreateFolder',body:{folderName:'Test'},expected_element_microversion:em};
 await pageCommand(base);assert.equal(sent.length,1);
 assert.match((await pageCommand({...base,expected_element_microversion:'f'.repeat(24)})).error,/revision changed/);assert.equal(sent.length,1);
 setup();assert.match((await pageCommand(base)).error,/revision changed/);assert.equal(sent.length,0);
});

test('editor health reports connection and transient work without serializing model tree', async () => {
  const modules = setup(undefined, true);
  const controller = modules[87539].GI.getOpenDocumentController();
  controller.connection = {isClosed: () => false};
  controller.documentClientCache.getModelTreeState = () => {throw new Error('Do not read the tree');};
  let health = await pageCommand({kind: 'editor_health', target});
  assert.equal(health.connected, true); assert.equal(health.microversion, micro);
  assert.equal(health.rpc_pending, false); assert.equal(health.motion_active, false);
  controller.__onshapeNativePendingDisplayRpc = {pending: true};
  controller.__onshapeNativeMotionV1 = {state: 'playing'};
  controller.__onshapeNativeIncompleteFeatureEdit = {stage: 'begin'};
  health = await pageCommand({kind: 'editor_health', target});
  assert.equal(health.rpc_pending, true); assert.equal(health.motion_active, true); assert.equal(health.incomplete_edit, true);
  delete controller.connection;
  assert.equal((await pageCommand({kind: 'editor_health', target})).connected, null);
  assert.equal(sent.length, 0);
});


test('multipart chunks are pinned, bounded and submitted exactly once as a browser Blob', async()=>{
  setup(); globalThis.document={cookie:'XSRF-TOKEN=fixture'};
  const previous=globalThis.fetch; let sent=0;
  const job={kind:'rest',method:'POST',path:'/api/v17/translations/d/fixture/w/fixture',
    content_type:'multipart/form-data; boundary=synthetic',upload_id:'a'.repeat(32)};
  globalThis.fetch=async(url,options)=>{
    sent++; assert.ok(options.body instanceof Blob); assert.equal(await options.body.text(),'abcdef');
    assert.equal(options.credentials,'same-origin'); assert.equal(options.headers['X-XSRF-TOKEN'],'fixture');
    return new Response('{}',{headers:{'content-type':'application/json'}});
  };
  try {
    assert.equal((await pageCommand({...job,upload_phase:'start'})).status,200);
    assert.match((await pageCommand({...job,path:'/api/v17/other',upload_phase:'chunk',body_base64:btoa('bad')})).error,/context changed/);
    for (const text of ['abc','def']) assert.equal((await pageCommand({...job,upload_phase:'chunk',body_base64:btoa(text)})).status,200);
    assert.match((await pageCommand({...job,upload_phase:'finish',upload_size:5})).error,/size mismatch/);
    assert.equal(sent,0);
    assert.equal((await pageCommand({...job,upload_phase:'finish',upload_size:6})).status,200);
    assert.match((await pageCommand({...job,upload_phase:'finish',upload_size:6})).error,/context changed/);
    assert.equal(sent,1);
  } finally {globalThis.fetch=previous;}
});

test('large POST response drains in bounded page chunks without another HTTP request', async()=>{
  setup(); globalThis.document={cookie:''};
  let calls=0;
  const body={value:'x'.repeat(65*1024*1024)};
  globalThis.fetch=async()=>{calls++;return new Response(JSON.stringify(body),{headers:{'content-type':'application/json'}});};
  const result=await pageCommand({kind:'rest',path:'/api/v17/example',method:'POST',body:{},chunk_response:true});
  assert(result.response_transfer);
  let offset=0; const chunks=[];
  while(offset < result.length){
    const part=await pageCommand({kind:'response_chunk',transfer_id:result.response_transfer,offset});
    assert(part.chunk.length <= 512*1024);chunks.push(part.chunk);offset+=part.chunk.length;
    assert.equal(part.done,offset===result.length);
  }
  assert.deepEqual(JSON.parse(chunks.join('')).body,body);assert.equal(calls,1);
  assert.match((await pageCommand({kind:'response_chunk',transfer_id:result.response_transfer,offset:0})).error,/expired/);
});

test('extension GET accepts inspection responses over the old 64 MiB boundary', async()=>{
  const {restGet}=await import('../extension/rest-get.js');
  const body={value:'x'.repeat(65*1024*1024)};
  globalThis.chrome={runtime:{id:'a'.repeat(32)}};
  globalThis.fetch=async()=>new Response(JSON.stringify(body),{headers:{'content-type':'application/json'}});
  assert.deepEqual((await restGet({path:'/api/v17/example'})).body,body);
});
