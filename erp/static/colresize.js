/* Drag the edge of any column heading with the mouse to make that column narrower or wider. Double-click the edge to reset. Remembered per page. */
(function () {
  function key(table, n) { return 'colw:' + location.pathname + ':' + n; }
  function load(k) { try { return JSON.parse(localStorage.getItem(k) || 'null'); } catch (e) { return null; } }
  function save(k, v) { try { if (v) localStorage.setItem(k, JSON.stringify(v)); else localStorage.removeItem(k); } catch (e) { /* private mode */ } }
  function freeze(table, ths, widths) {
    ths.forEach((th, i) => { th.style.width = th.style.minWidth = th.style.maxWidth = widths[i] + 'px'; });
    table.style.tableLayout = 'fixed';
    table.style.width = widths.reduce((a, b) => a + b, 0) + 'px';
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
        const up = () => { document.removeEventListener('mousemove', mv); document.removeEventListener('mouseup', up); document.body.style.cursor = ''; const o = {}; ths.forEach(t => { o[t.textContent.replace(/\s+/g, ' ').trim()] = Math.round(t.getBoundingClientRect().width); }); save(k, o); };
        document.addEventListener('mousemove', mv); document.addEventListener('mouseup', up);
      });
    });
    const saved = load(k), nm = t => t.textContent.replace(/\s+/g, ' ').trim();
    if (saved && !Array.isArray(saved)) { const w = ths.map(t => saved[nm(t)]); if (w.every(v => v)) freeze(table, ths, w); }
  }
  document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('table').forEach((t, n) => setup(t, n)));
})();
