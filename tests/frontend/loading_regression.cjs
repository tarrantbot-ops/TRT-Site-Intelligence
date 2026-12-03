const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(require('node:path').resolve(__dirname, '../../frontend/site_intelligence/app.js'), 'utf8');
function harness() {
  const elements = new Map();
  const redirects = [], notices = [];
  function element(selector) {
    if (!elements.has(selector)) elements.set(selector, { hidden:false, innerHTML:'', textContent:'', value:'', disabled:false, attributes:{}, setAttribute(k,v){this.attributes[k]=v;}, querySelector(){return element(selector+' child');}, querySelectorAll(){return [];} });
    return elements.get(selector);
  }
  const context = vm.createContext({
    document:{querySelector:element,querySelectorAll(){return [];},visibilityState:'visible'},
    location:{pathname:'/app/site_intelligence/',search:'',hostname:'localhost',replace:url=>redirects.push(url)},
    navigator:{onLine:true}, URL, URLSearchParams, AbortController,
    setTimeout:(fn,ms)=>setTimeout(fn,ms===20000?45:ms),clearTimeout,setInterval:()=>0,
    sessionStorage:{getItem:()=>null,removeItem(){},setItem(){}},isSecureContext:true,
    fetch:()=>Promise.reject(new Error('Unconfigured fetch')),
    captureNotice:message=>notices.push(message)
  });
  vm.runInContext(source.slice(0,source.lastIndexOf('\nboot().catch')),context);
  vm.runInContext(`applyViewMode=()=>{};wireEvents=()=>{};updateNetworkBadge=()=>{};updateSyncNotice=()=>{};registerServiceWorker=()=>{};showToast=captureNotice;renderProjects=()=>{$('#projectList').innerHTML='PROJECTS';$('#projectCount').textContent=String(state.projects.length);};`,context);
  return {context,elements,element,redirects,notices,run:code=>vm.runInContext(code,context)};
}
(async()=>{
  {
    const h=harness();
    h.run(`globalThis.recordReads=0;globalThis.deviceWrites=0;globalThis.releaseStorage=null;initializePersistentStorage=()=>new Promise(resolve=>releaseStorage=resolve);ensureDeviceInstallationId=async()=>{deviceWrites++;};api=async(path)=>{if(path==='/api/batcher/projects')return [{project_id:'p1',roofing_type:'commercial'}];recordReads++;return {};};`);
    await h.run('boot()');
    assert.equal(h.element('#projectList').innerHTML,'PROJECTS');
    assert.equal(h.run('deviceWrites'),0);
    await h.run("selectProject({project_id:'p1'})");
    assert.equal(h.run('recordReads'),0);
    assert.equal(h.element('#loading').hidden,true);
    assert.match(h.notices.join(' '),/Browser storage is still opening/);
    await h.run('releaseStorage();state.storageInitialization');
    assert.equal(h.run('deviceWrites'),1);
  }
  {
    const h=harness();
    h.run(`globalThis.recordReads=0;initializePersistentStorage=async()=>{throw new Error('Storage blocked');};ensureDeviceInstallationId=async()=>{throw new Error('Must not write');};api=async(path)=>{if(path==='/api/batcher/projects')return [{project_id:'p1',roofing_type:'commercial'}];recordReads++;return {};};`);
    await h.run('boot()');
    await h.run("selectProject({project_id:'p1'})");
    assert.equal(h.element('#projectList').innerHTML,'PROJECTS');
    assert.equal(h.run('recordReads'),0);
    assert.equal(h.element('#loading').hidden,true);
    assert.match(h.notices.join(' '),/Storage blocked/);
  }
  {
    const h=harness();
    h.run(`api=async()=>{const error=new Error('Sign in');error.status=401;throw error;};`);
    await h.run('loadProjects()');
    assert.equal(h.element('#projectList').innerHTML,'');
    assert.equal(h.element('#projectCount').textContent,'Sign-in required');
    assert.equal(h.element('#refreshProjects').disabled,false);
    assert.equal(h.element('#projectList').attributes['aria-busy'],'false');
    assert.equal(h.redirects[0],'/login/?next=%2Fapp%2Fsite_intelligence%2F');
  }
  {
    const h=harness();
    h.run(`api=async()=>({authenticated:false});`);
    await h.run('initializePersistentStorage()');
    assert.equal(h.redirects.length,1);
    assert.equal(h.run('state.vault'),null);
  }
  {
    const h=harness();
    h.context.fetch=(_url,options)=>new Promise((_resolve,reject)=>options.signal.addEventListener('abort',()=>reject(new Error('Aborted'))));
    await h.run('loadProjects()');
    assert.equal(h.element('#projectList').innerHTML,'');
    assert.equal(h.element('#projectCount').textContent,'Unavailable');
    assert.equal(h.element('#refreshProjects').disabled,false);
    assert.equal(h.element('#projectList').attributes['aria-busy'],'false');
    assert.match(h.element('#projectEmpty p').textContent,/20 seconds.*Refresh/);
  }
  process.stdout.write('PASS: delayed storage leaves project list usable; selection waits without evidence reads; storage rejection unlocks overlay; 401 and anonymous identity return to sign-in; stalled GET clears loading and enables Refresh.\n');
})().catch(error=>{console.error(error);process.exitCode=1;});
