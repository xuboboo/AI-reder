import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../app/static/app.js', import.meta.url), 'utf8');
const start = source.indexOf('async function importYingyongbaoDaily(');
const end = source.indexOf('async function loadEvents(', start);
assert(start >= 0 && end > start);
const handler = source.slice(start, end);

async function scenario({duplicate = false, refreshFailure = false}) {
  const nodes = new Map();
  const toasts = [];
  const loading = [];
  const context = vm.createContext({
    $: id => {
      if (!nodes.has(id)) nodes.set(id, {value: '', textContent: ''});
      return nodes.get(id);
    },
    FormData: class {append() {}},
    setLoading: (_button, value) => loading.push(value),
    api: async () => ({duplicate, snapshot: {checked_at: '2026-10-30T08:30:00Z',
      summary: {rows: 2, packages: 1, events_created: 1}}}),
    formatDate: value => value,
    loadEvents: async () => {if (refreshFailure) throw Error('test refresh failure');},
    toast: (title, message, type) => toasts.push({title, message, type}),
  });
  vm.runInContext(handler, context);
  await context.importYingyongbaoDaily({name: 'daily.xlsx'});
  assert.deepEqual(loading, [true, false]);
  assert.equal(nodes.get('#yingyongbao-file').value, '');
  return {message: nodes.get('#yingyongbao-import-result').textContent, toasts};
}

const committed = await scenario({refreshFailure: true});
assert.match(committed.message, /导入完成/);
assert.doesNotMatch(committed.message, /导入失败/);
assert(committed.toasts.some(t => /已入库/.test(t.title) && /刷新失败/.test(t.title)));

const repeated = await scenario({duplicate: true});
assert.match(repeated.message, /本次新增 0 条版本更新/);
console.log('UI handler: committed upload survives refresh error; duplicate displays zero new events; controls restored.');
