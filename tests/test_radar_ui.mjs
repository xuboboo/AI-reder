import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const load = path => readFileSync(new URL('../app/' + path, import.meta.url), 'utf8');
const source = load('static/app.js');
const styles = load('static/styles.css');
const html = load('templates/index.html');
const login = load('templates/login.html');

for (const page of [html, login]) {
  const ids = [...page.matchAll(/\sid="([^"]+)"/g)].map(m => m[1]);
  assert.equal(ids.length, new Set(ids).size, 'duplicate control ID');
  for (const label of page.matchAll(/<label for="([^"]+)"/g)) assert(ids.includes(label[1]));
}
for (const selector of ['source-cards', 'runtime-grid']) {
  const rule = styles.split('.' + selector + ' {')[1].split('}')[0];
  assert.match(rule, /minmax\(min\(\d+px, 100%\)/, selector + ' must fit narrow screens');
}
assert.match(styles, /\.dashboard-grid > \*[^{}]*\{\s*min-width: 0/);
assert.match(styles, /\.alert-banner button \{[^}]*white-space: nowrap/);

let disposed = 0, initialized = 0, empty;
const node = {
  replaceChildren() { this.textContent = ''; },
  classList: {toggle(name, value) { assert.equal(name, 'trend-empty'); empty = value; }}
};
const context = vm.createContext({
  window: {addEventListener() {}}, document: {documentElement: {dataset: {theme: 'light'}}},
  getComputedStyle: () => ({getPropertyValue: () => '#333'}),
  $: () => node, trendLegendShown: () => false, trendChart: null,
  echarts: {init() {
    initialized++;
    return {dispose() { disposed++; }, setOption(options) { assert.equal(options.series.length, 2); }};
  }}
});
const render = vm.runInContext('(' + source.slice(source.indexOf('function renderTrend('), source.indexOf('function renderDonut(')) + ')', context);
render([{new: 0, updates: 0}]);
assert(empty && node.textContent);
assert.equal(initialized, 0);
render([{new: 0, updates: 3}]);
assert(!empty && !node.textContent);
render([]);
assert(empty && node.textContent);
assert.equal(disposed, 1);
render([{new: 1, updates: 0}]);
assert.equal(initialized, 2);
assert(!empty && !node.textContent);

let menuOpen = true, focused = false, blurred = false;
const input = {blur() { blurred = true; }};
const results = {hidden: false};
const elements = {'#global-search': input, '#search-results': results, '#mobile-menu': {focus() { focused = true; }}};
const dismiss = vm.runInNewContext('(' + source.slice(source.indexOf('function dismissMobileNavigation('), source.indexOf('function trendLegendShown(')) + ')', {
  document: {body: {classList: {contains: () => menuOpen, remove() { menuOpen = false; }}}, activeElement: input},
  closeMobileMenu() { menuOpen = false; elements['#mobile-menu'].focus(); },
  $: id => elements[id], matchMedia: () => ({matches: true})
});
assert(dismiss() && focused && !menuOpen && !blurred);
assert(dismiss() && blurred && results.hidden);
