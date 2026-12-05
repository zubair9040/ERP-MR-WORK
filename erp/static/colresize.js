/* Drag the edge of any column heading with the mouse to make that column narrower or wider. Double-click the edge to reset. Remembered per page. */
(function () {
  function key(table, n) { return 'colw:' + location.pathname + ':' + n; }
  function load(k) { try { return JSON.parse(localStorage.getItem(k) || 'null'); } catch (e) { return null; } }
  function save(k, v) { try { if (v) localStorage.setItem(k, JSON.stringify(v)); else localStorage.removeItem(k); } catch (e) { /* private mode */ } }
  // heading text without the sort arrows, so the name is the same whenever it is read
  const nm = t => t.textContent.replace(/[\u25B2\u25BC\u2191\u2193\u21C5]/g, '').replace(/\s+/g, ' ').trim();
  // a name per column; headings with the same (or no) text get a number so each keeps its own width
  function names(ths) { const seen = {}; return ths.map(t => { const n = nm(t); seen[n] = (seen[n] || 0) + 1; return seen[n] > 1 ? n + '#' + seen[n] : n; }); }
  function freeze(table, ths, widths) {      // a hidden column (width 0) is left alone, so it is not squashed when it is shown again
    ths.forEach((th, i) => { th.style.width = th.style.minWidth = th.style.maxWidth = widths[i] ? widths[i] + 'px' : ''; });
    table.style.tableLayout = 'fixed';
    table.style.width = widths.reduce((a, b) => a + (b || 0), 0) + 'px';
    table.classList.add('rzd');
  }
  function reset(table, ths) {
    ths.forEach(th => { th.style.width = th.style.minWidth = th.style.maxWidth = ''; });
    table.style.tableLayout = ''; table.style.width = ''; table.classList.remove('rzd');
  }
  function setup(table, n) {
    if (table.dataset.rzReady || table.classList.contains('noresize') || table.classList.contains('side-list')) return;
    const head = [...table.rows].find(r => r.querySelector('th') && !r.querySelector('td'));
    if (!head) return;
    const ths = [...head.cells];
    if (ths.length < 2 || ths.some(t => t.colSpan > 1)) return;
    table.dataset.rzReady = '1';
    const k = key(table, n);
    ths.forEach((th, i) => {
      th.style.position = th.style.position || 'relative';
      const h = document.createElement('span');
      h.className = 'rz'; h.title = 'Drag to make the column smaller or larger (double-click to reset)';
      th.appendChild(h);
      h.addEventListener('click', e => e.stopPropagation());
      h.addEventListener('dblclick', e => { e.stopPropagation(); reset(table, ths); save(k, null); });
      h.addEventListener('mousedown', e => {
        e.preventDefault(); e.stopPropagation();
        if (!table.classList.contains('rzd')) freeze(table, ths, ths.map(t => t.getBoundingClientRect().width));
        const x0 = e.clientX, w0 = ths[i].getBoundingClientRect().width, tot0 = parseFloat(table.style.width);
        document.body.style.cursor = 'col-resize';
        const mv = ev => { const w = Math.max(30, w0 + ev.clientX - x0); ths[i].style.width = ths[i].style.minWidth = ths[i].style.maxWidth = w + 'px'; table.style.width = (tot0 - w0 + w) + 'px'; };
        const up = () => { document.removeEventListener('mousemove', mv); document.removeEventListener('mouseup', up); document.body.style.cursor = ''; const o = Object.assign({}, load(k) || {}), nn = names(ths); ths.forEach((t, j) => { const w = Math.round(t.getBoundingClientRect().width); if (w > 0) o[nn[j]] = w; }); save(k, o); };
        document.addEventListener('mousemove', mv); document.addEventListener('mouseup', up);
      });
    });
    const saved = load(k);
    if (saved && !Array.isArray(saved)) {
      const nn = names(ths);
      if (nn.some(n => saved[n])) freeze(table, ths, ths.map((t, i) => t.getBoundingClientRect().width > 0 ? (saved[nn[i]] || Math.round(t.getBoundingClientRect().width)) : 0));
    }
  }
  document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('table').forEach((t, n) => setup(t, n)));
})();
