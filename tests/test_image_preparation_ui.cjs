const {readFileSync}=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const test=require('node:test');
const assert=require('node:assert/strict');
const html=readFileSync(path.join(__dirname,'../static/manage.html'),'utf8');
const fields=['cfgImageDownloadConcurrency','cfgImageDownloadGlobalConcurrency','cfgFlowProjectCacheTTL','cfgImageUploadConcurrency','cfgImageUploadGlobalConcurrency','cfgImageUploadCacheTTL'];
function definition(name){return html.split('\n').find(line=>line.trim().startsWith(name+'=')).trim().replace(/,$/,'');}
function harness(config={}){
  const values={cfgImageTimeout:300,cfgVideoTimeout:1500,cfgMaxRetries:3,cfgAsyncTaskQueueCapacity:50,
    cfgImageDownloadConcurrency:4,cfgImageDownloadGlobalConcurrency:12,cfgFlowProjectCacheTTL:60,cfgImageUploadConcurrency:2,cfgImageUploadGlobalConcurrency:12,cfgImageUploadCacheTTL:300};
  const elements=Object.fromEntries(Object.entries(values).map(([key,value])=>[key,{value}]));
  elements.asyncTaskQueueStatus={};
  const requests=[],toasts=[];
  const ctx={console:{log(){},error(){}},$:id=>elements[id],showToast:(...args)=>toasts.push(args),
    setTimeout:fn=>fn(),apiRequest:async(url,options)=>{requests.push({url,options});return{json:async()=>({success:true,config})}}};
  vm.runInNewContext('const '+definition('loadGenerationTimeout')+';const '+definition('saveGenerationTimeout')+
    ';this.load=loadGenerationTimeout;this.save=saveGenerationTimeout;',ctx);
  return{ctx,elements,requests,toasts};
}
test('preparation settings render defaults and all scripts compile',()=>{
  for(const id of fields)assert.match(html,new RegExp('id="'+id+'"[^>]*value="\\d+"'));
  for(const match of html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g))new vm.Script(match[1]);
});
test('disabled caches survive load and all four settings survive save',async()=>{
  const {ctx,elements,requests}=harness({image_download_concurrency:3,image_download_global_concurrency:10,flow_project_cache_ttl_seconds:0,image_upload_concurrency:3,
    image_upload_global_concurrency:16,image_upload_cache_ttl_seconds:0});
  await ctx.load();
  assert.deepEqual(fields.map(id=>elements[id].value),[3,10,0,3,16,0]);
  await ctx.save();
  const body=JSON.parse(requests.find(r=>r.options?.method==='POST').options.body);
  assert.equal(body.image_download_concurrency,3);
  assert.equal(body.image_download_global_concurrency,10);
  assert.equal(body.flow_project_cache_ttl_seconds,0);
  assert.equal(body.image_upload_concurrency,3);
  assert.equal(body.image_upload_global_concurrency,16);
  assert.equal(body.image_upload_cache_ttl_seconds,0);
});
test('out-of-range upload budget never reaches configuration endpoint',async()=>{
  const {ctx,elements,requests,toasts}=harness();
  elements.cfgImageUploadConcurrency.value=9;
  await ctx.save();assert.equal(requests.length,0);assert.equal(toasts.at(-1)[1],'error');
});
