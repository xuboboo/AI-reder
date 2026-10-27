/* 首帧主题解析：在样式表绘制前把 data-theme 落到 html 上，避免明暗闪跳。
   独立外链文件以通过 CSP（script-src 'self'，不允许内联脚本）。 */
(function () {
  var mode;
  try { mode = localStorage.getItem('radar-theme'); } catch (e) { /* 隐私模式 */ }
  if (mode !== 'dark' && mode !== 'light' && mode !== 'system') mode = 'light';
  var dark = mode === 'dark' ||
    (mode === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  var meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', dark ? '#070b14' : '#f5f5f7');
})();
