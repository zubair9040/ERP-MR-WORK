/* Drag a column heading onto another column heading to move it. The order is remembered for this page in this browser.
   This script runs first, so the other list scripts (sort, hide, resize) always see the final order. */
(function () {
  const wraps = () => [...document.querySelectorAll('.tablewrap')];
  function headRow(table) { return [...table.rows].find(r => r.querySelector('th') && !r.querySelector('td')); }
  const nameOf = th => th.textContent.replace(/\s+/g, ' ').trim();
  function key(i) { return 'colorder:' + location.pathname + ':' + i; }
  function load(k) { try { return JSON.parse(localStorage.getItem(k) || 'null'); } catch (e) { return null; } }
  function save(k, v) { try { if (v) localStorage.setItem(k, JSON.stringify(v)); else localStorage.removeItem(k); } catch (e) { /* private mode */ } }
  function movable(table) {
    if (table.classList.contains('nomove') || table.classList.contains('side-list') || table.id === 'grid' || table.id === 'openinv') return null;
    const head = headRow(table);
    if (!head || head.cells.length < 4 || [...head.cells].some(c => c.colSpan > 1)) return null;
    const n = head.cells.length;
    const body = [...table.rows].filter(r => r !== head && r.cells.length === n);
    return body.length >= 1 ? { head, body } : null;
  }
  function reorder(table, info, order) {            // order = array of header names, left to right
    const cur = [...info.head.cells].map(nameOf);
    const used = new Set(), idx = order.map(nm => { let i = -1; cur.forEach((c, j) => { if (i < 0 && c === nm && !used.has(j)) i = j; }); if (i >= 0) used.add(i); return i; });   // two headings can have the same (empty) name
    if (idx.length !== cur.length || idx.some(i => i < 0)) return false;
    [info.head, ...info.body].forEach(r => {
      const cells = [...r.cells];
      idx.forEach(i => r.appendChild(cells[i]));      // the cells are moved, so the row keeps its other attributes
    });
    return true;
  }
  document.addEventListener('DOMContentLoaded', () => wraps().forEach((wrap, w) => {
    const table = wrap.querySelector('table'); if (!table) return;
    const info = movable(table); if (!info) return;
    const k = key(w);
    const saved = load(k);
    if (saved) reorder(table, info, saved);
    [...info.head.cells].forEach(th => {
      if (th.querySelector('input') || !nameOf(th)) return;       // the tick-box column stays first
      th.draggable = true; th.classList.add('movable');
      th.addEventListener('dragstart', e => { e.dataTransfer.setData('text/plain', nameOf(th)); e.dataTransfer.effectAllowed = 'move'; th.classList.add('dragging'); });
      th.addEventListener('dragend', () => { th.classList.remove('dragging'); [...info.head.cells].forEach(c => c.classList.remove('dropt')); });
      th.addEventListener('dragover', e => { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; th.classList.add('dropt'); });
      th.addEventListener('dragleave', () => th.classList.remove('dropt'));
      th.addEventListener('drop', e => {
        e.preventDefault();
        const from = e.dataTransfer.getData('text/plain'), names = [...info.head.cells].map(nameOf), a = names.indexOf(from), b = [...info.head.cells].indexOf(th);
        if (a < 0 || b < 0 || a === b) return;
        names.splice(b, 0, names.splice(a, 1)[0]);
        save(k, names);
        location.reload();                                        // the page loads again with the new order (filters stay in the address)
      });
    });
  }));
  window.resetColumnOrder = () => { try { Object.keys(localStorage).filter(k => k.startsWith('colorder:' + location.pathname)).forEach(k => localStorage.removeItem(k)); } catch (e) { /* ignore */ } location.reload(); };
})();
