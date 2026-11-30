// 原片精剪排期 tab（Reina 11/23「放一起」）：只读，不写任何单元格。
// 在内置浏览器打开带 ?sheet= 的网址，跑这个文件全文（顶层 await），返回 JSON 字符串，原样存成 /tmp/cut/<tab id>.json，再跑 python3 tools/cut_merge.py --dir /tmp/cut --date T。
// A 组 https://ecn9dk42chzo.feishu.cn/wiki/O1kqwF3CqiguXQkNuTbcOew0nNc?sheet=0QkwzO
// B 组 https://ecn9dk42chzo.feishu.cn/wiki/UKghwNDuNiRtPRk82vwcwylwnAb?sheet=mICbZe
// 输出每行：g、id、row、d 交付日、typ、uc、who、n、done、films（成片 1–3 填了的）。
const __G = { '0QkwzO': 'A', 'mICbZe': 'B' };
const __tabId = new URL(location.href).searchParams.get('sheet');
let __s = null;
for (let i = 0; i < 60; i++) {
  try {
    __s = window.spread && window.spread.getActiveSheet();
    if (__s && (!__s.id || __s.id() === __tabId) && /原片精剪/.test(__s.name()) && __s.getText(0, 0)) break;
  } catch (e) {}
  __s = null;
  await new Promise((r) => setTimeout(r, 500));
}
if (!__s) throw new Error('sheet 没加载，或者不是原片精剪 tab：' + __tabId);
const __h = [];
for (let c = 0; c < Math.min(__s.getColumnCount(), 40); c++) __h.push((__s.getText(0, c) || '').trim());
const __col = (w, opt) => {
  let c = __h.indexOf(w);
  if (c < 0) c = __h.findIndex((x) => x.startsWith(w));
  if (c < 0 && !opt) throw new Error('找不到表头：' + w + '，现在的表头：' + __h.join('|'));
  return c;
};
const C = { id: __col('编号'), d: __col('交付日'), typ: __col('类型'), uc: __col('UC_ID'), who: __col('博主'), n: __col('条数'), done: __col('是否做了'),
  f: [__col('成片 1', 1), __col('成片 2', 1), __col('成片 3', 1)].filter((c) => c >= 0) };
const __now = new Date();
const __date = (t) => {
  const m = /(?:(\d{4})[\/-])?(\d{1,2})[\/月-](\d{1,2})/.exec(t || '');
  if (!m) return '';
  let y = m[1] ? +m[1] : __now.getFullYear();
  if (!m[1] && +m[2] - (__now.getMonth() + 1) > 6) y -= 1; // 跨年：1 月读到 12 月的行
  if (!m[1] && (__now.getMonth() + 1) - +m[2] > 6) y += 1;
  return `${y}-${String(m[2]).padStart(2, '0')}-${String(m[3]).padStart(2, '0')}`;
};
const __rows = [];
for (let r = 1; r < __s.getRowCount(); r++) {
  const id = (__s.getText(r, C.id) || '').trim();
  if (!id) continue;
  const t = (c) => (__s.getText(r, c) || '').trim();
  __rows.push({ g: __G[__tabId] || '', id, row: r + 1, d: __date(t(C.d)), typ: t(C.typ), uc: t(C.uc), who: t(C.who),
    n: parseInt(t(C.n), 10) || 0, done: t(C.done), films: C.f.map(t).filter(Boolean) });
}
JSON.stringify({ tab: __tabId, g: __G[__tabId] || '', name: __s.name(), rows: __rows });
