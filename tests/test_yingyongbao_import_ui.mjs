import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../app/static/app.js', import.meta.url), 'utf8');
const start = source.indexOf('async function importYingyongbaoDaily(');
const end = source.indexOf('async function loadEvents(', start);
assert(start >= 0 && end > start);
const handler = source.slice(start, end);

const loaderEnd = source.indexOf('async function loadVersionCandidates(', end);
const realLoader = source.slice(end, loaderEnd);

async function scenario({duplicate = false, refreshFailure = false, actualLoader = false, discovery = false, uploadFailure = false,
  summary = {rows: 2, packages: 1, events_created: 1}}) {
  const nodes = new Map();
  const toasts = [];
  const loading = [];
  const context = vm.createContext({
    $: id => {
      if (!nodes.has(id)) nodes.set(id, {value: '', textContent: '', innerHTML: '', checked: true});
      return nodes.get(id);
    },
    FormData: class {append() {}},
    setLoading: (_button, value) => loading.push(value),
    api: async path => {
      if (path.startsWith('/events?')) {
        if (refreshFailure) throw Error('real loader HTTP 503');
        return [];
      }
      assert.equal(path, discovery ? '/yingyongbao/discoveries/imports' : '/yingyongbao/imports');
      if (uploadFailure) throw Error('HTTP 400 invalid workbook');
      return {duplicate, snapshot: {checked_at: '2026-10-30T08:30:00Z', summary}};
    },
    formatDate: value => value,
    loadEvents: async () => {if (refreshFailure) throw Error('test refresh failure');},
    toast: (title, message, type) => toasts.push({title, message, type}),
    URLSearchParams,
    state: {events: []}, eventsOffset: 0, eventsLastGoodOffset: 0,
    eventsLastGoodHasNext: true, eventsRequest: 0, eventsUntil: null, eventsSince: null,
    EVENTS_PAGE_SIZE: 50, renderEventsTable: () => {},
    loadDiscoveryStatus: async () => {}, loadVersionCandidates: async () => {},
  });
  vm.runInContext(handler + (actualLoader ? realLoader : ''), context);
  await context[discovery ? 'importYingyongbaoDiscoveries' : 'importYingyongbaoDaily']({name: 'daily.xlsx'});
  assert.deepEqual(loading, [true, false]);
  assert.equal(nodes.get(discovery ? '#yingyongbao-discovery-file' : '#yingyongbao-file').value, '');
  return {message: nodes.get(discovery ? '#yingyongbao-discovery-result' : '#yingyongbao-import-result').textContent, toasts, nodes};
}

const committed = await scenario({refreshFailure: true});
assert.match(committed.message, /导入完成/);
assert.doesNotMatch(committed.message, /导入失败/);
assert(committed.toasts.some(t => /已入库/.test(t.title) && /刷新失败/.test(t.title)));

const repeated = await scenario({duplicate: true});
assert.match(repeated.message, /本次新增 0 条动态/);

const failures = [];
try {
  const actualFailure = await scenario({actualLoader: true, refreshFailure: true});
  assert(actualFailure.toasts.some(t => /已入库/.test(t.title) && /刷新失败/.test(t.title)),
    'real loadEvents failure must reach the committed-upload warning');
  assert(!actualFailure.toasts.some(t => t.type === 'success'), 'refresh failure must not display a success toast');
} catch (error) { failures.push(error.message); }
try {
  const metadata = await scenario({summary: {rows: 1, packages: 1, events_created: 1,
    version_events_created: 0, metadata_events_created: 1}});
  assert.match(metadata.message, /本次新增 1 条动态/);
  assert.match(metadata.message, /0 条版本更新/);
  assert.match(metadata.message, /1 条同版本上游更新/);
  assert.equal(metadata.nodes.get('#events-type').value, '');
  assert.equal(metadata.nodes.get('#events-important-only').checked, false);
} catch (error) { failures.push(error.message); }
const corrected = await scenario({summary: {rows: 52918, packages: 43970, events_created: 0,
  events_reused: 196, mapping_revision: 'yybm:test'}});
assert.match(corrected.message, /本次新增 0 条动态/);
assert.match(corrected.message, /本批沿用 196 条已有动态/);
assert.deepEqual(failures, []);
const discovered = await scenario({discovery: true, summary: {packages: 2, events_created: 1, already_announced: 1}});
assert.match(discovered.message, /新增 1 条新软件动态/);
assert.equal(discovered.nodes.get('#events-type').value, 'store_first_seen');
assert.equal(discovered.nodes.get('#events-source').value, 'yingyongbao');
const discoveryRepeated = await scenario({discovery: true, duplicate: true});
assert.match(discoveryRepeated.message, /新增 0 条新软件动态/);
assert.match(discoveryRepeated.message, /1 个应用此前已发布/);
const discoveryRefreshFailure = await scenario({discovery: true, actualLoader: true, refreshFailure: true});
assert.match(discoveryRefreshFailure.message, /导入完成/);
assert(discoveryRefreshFailure.toasts.some(t => /已入库/.test(t.title) && /刷新失败/.test(t.title)));
assert(!discoveryRefreshFailure.toasts.some(t => t.type === 'success'));
const discoveryRejected = await scenario({discovery: true, uploadFailure: true});
assert.match(discoveryRejected.message, /导入失败/);
assert(!discoveryRejected.toasts.some(t => t.type === 'success'));
const statusNodes = new Map();
const statusContext = vm.createContext({
  $: id => { if (!statusNodes.has(id)) statusNodes.set(id, {textContent:'',innerHTML:''}); return statusNodes.get(id); },
  api: async () => ({new_24h:5,fresh_sources:0,as_of:'now',sources:[{source:'yingyongbao',status:'paused',
    monitor_mode:'version_only',manual_discoveries:true,new_24h:5,last_discovery_import_at:'today',last_discovery_checked_at:'today',
    inventory_count:10,version_baseline_count:9}]}),
  formatDate: value => value, sourceBadge: () => '应用宝', escapeHtml: value => String(value),
});
vm.runInContext(source.slice(source.indexOf('async function loadDiscoveryStatus('), start),statusContext);
await statusContext.loadDiscoveryStatus();
assert.match(statusNodes.get('#discovery-sources').innerHTML,/手动导入/);
assert.match(statusNodes.get('#discovery-sources').innerHTML,/<td>5<\/td>/);
assert.doesNotMatch(statusNodes.get('#discovery-sources').innerHTML,/仅监控版本/);
const noteContext=vm.createContext({});
vm.runInContext(source.slice(source.indexOf('function manualImportNote('),source.indexOf('function renderEventsTable(')),noteContext);
assert.equal(noteContext.manualImportNote({manual_import_id:'new',event_type:'store_first_seen',old_version:null,new_version:null}),'新软件名单导入');
assert.equal(noteContext.manualImportNote({manual_import_id:'daily',event_type:'store_metadata_changed',old_version:'2.0',new_version:'2.0'}),'每日核对表导入 · 版本未变，上游当日更新');
assert.equal(noteContext.manualImportNote({manual_import_id:'daily',event_type:'store_version_changed',old_version:'1.0',new_version:'2.0'}),'每日核对表导入');
assert.equal(noteContext.manualImportNote({event_type:'store_first_seen'}),'');
console.log('UI handler: real loader failure preserves committed upload; metadata is visible and counted separately; duplicate displays zero new events; controls restored.');

// Historical manual discovery with an unknown version must not borrow a later catalog version.
const historyNodes = new Map();
const historyContext = vm.createContext({
  $: id => { if (!historyNodes.has(id)) historyNodes.set(id, {textContent:'',innerHTML:''}); return historyNodes.get(id); },
  $$: () => [],
  state: {events:[{event_type:'store_first_seen',manual_import_id:'announcement',new_version:null,
    created_at:'2026-11-04T00:00:00Z',listing:{name:'Historical app',version_claimed:'9.0',source:'yingyongbao'}}]},
  escapeHtml: value => String(value), formatDate: value => value,
  eventBadge: () => '新软件', softwareIcon: () => '', sourceBadge: () => '应用宝', categoryDisplay: () => '',
});
vm.runInContext(source.slice(source.indexOf('function manualImportNote('),source.indexOf('async function loadCatalog(')),historyContext);
historyContext.renderEventsTable();
assert.match(historyNodes.get('#events-table').innerHTML, /<td>未知<\/td>/,
  'A later catalog version cannot rewrite an unknown manual discovery version');
historyContext.state.events[0].new_version = '2.0';
historyContext.renderEventsTable();
assert.match(historyNodes.get('#events-table').innerHTML, /<td>2\.0<\/td>/);

// The overview must use the same immutable event version as the event table.
const overviewNodes = new Map();
const overviewContext = vm.createContext({
  $: id => { if (!overviewNodes.has(id)) overviewNodes.set(id,{innerHTML:''}); return overviewNodes.get(id); },
  $$: () => [], EVENT_CLASS: {store_first_seen:'new'}, EVENT_NAMES:{store_first_seen:'新软件'},
  SOURCE_NAMES:{yingyongbao:'应用宝'}, escapeHtml:value=>String(value),relativeTime:()=> 'now',
});
vm.runInContext(source.slice(source.indexOf('function eventVersion('),source.indexOf('function renderEventsTable(')) + source.slice(source.indexOf('function renderRecentEvents('),source.indexOf('function renderOverviewSources(')),overviewContext);
for (const initial of [null,'2.0']) {
  overviewContext.renderRecentEvents([{id:'first',event_type:'store_first_seen',manual_import_id:'batch',new_version:initial,
    listing:{name:'Historical',source:'yingyongbao',version_claimed:'9.0'}}]);
  assert.match(overviewNodes.get('#recent-events').innerHTML,initial ? /2\.0/ : /版本未知/);
  assert.doesNotMatch(overviewNodes.get('#recent-events').innerHTML,/9\.0/);
}

const reportSummary={rows:389,packages:389,announcement_packages:5,baseline_packages:384,events_created:5,already_announced:0,mapping_type_overrides:1};
const importedReport=await scenario({discovery:true,summary:reportSummary});
assert.match(importedReport.message,/384.*存量/);
const repeatedReport=await scenario({discovery:true,duplicate:true,summary:reportSummary});
assert.match(repeatedReport.message,/5 个应用此前已发布/);
assert.doesNotMatch(repeatedReport.message,/389 个应用此前已发布/);
assert.match(noteContext.manualImportNote({manual_import_id:'report',event_type:'store_first_seen',source_status:'今日首次发现（库外·今日更新）',source_page_type:'Android软件'}),/今日首次发现（库外·今日更新）/);
await import('./test_radar_ui.mjs');
