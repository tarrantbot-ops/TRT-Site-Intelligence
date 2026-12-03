const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(require('node:path').resolve(__dirname, '../../frontend/site_intelligence/app.js'), 'utf8');
const context = vm.createContext({ document: {}, URL, URLSearchParams });
vm.runInContext(source.slice(0, source.lastIndexOf('\nboot().catch')), context);
const result = vm.runInContext(`(() => {
  const pdf = {name:'Roof.pdf',path:'/isolated/project/Roof.pdf',relative_path:'plans/Roof.pdf',page:2};
  const image = {name:'Site.png',path:'/isolated/project/Site.png',relative_path:'plans/Site.png',page:1};
  state.project = {project_id:'survey-contract'};
  state.plans = [pdf, image];
  state.plan = {...pdf};
  const pdfUrl = planPreviewUrl(pdf,2);
  const pdfKey = planCacheKey(state.plan);
  state.plan = {...image};
  const imageUrl = planPreviewUrl(image,1);
  const imageKey = planCacheKey(state.plan);
  state.planDiscovery = {candidates:[{...pdf,authority:'manual_user_selection'},{...image,authority:'manual_user_selection'}]};
  const choices = architecturalPlanChoices().map(choice => choice.file.name);
  state.mapLayers = [
    {map_layer_id:'wrong-page',source_relative_path:pdf.relative_path,source_page:1,source_sha256:'hash',state:'approved',version:4},
    {map_layer_id:'correct',source_relative_path:pdf.relative_path,source_page:2,source_sha256:'hash',state:'approved',version:3},
    {map_layer_id:'wrong-hash',source_relative_path:pdf.relative_path,source_page:2,source_sha256:'different',state:'approved',version:5}
  ];
  return {pdfUrl,imageUrl,pdfKey,imageKey,choices,layer:matchingServerLayer({...pdf,source_sha256:'hash'}).map_layer_id};
})()`, context);
assert.match(result.pdfUrl, /page=2&dpi=300$/);
assert.match(result.imageUrl, /page=1&max_dimension=4096$/);
assert.match(result.pdfKey, /pdf-300dpi/);
assert.match(result.imageKey, /image-pixels/);
assert.deepEqual(Array.from(result.choices), ['Roof.pdf','Site.png']);
assert.equal(result.layer, 'correct');
process.stdout.write('PASS: PDF page preview, native image preview, both plan-picker choices, separate caches, and exact approved-layer path/page/hash matching.\n');
