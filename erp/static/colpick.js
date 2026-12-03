/* A bar above every wide list: one button per column. Click a column to hide it, click again to show it. Remembered per list in this browser. */
(function () {
  const MIN_COLS = 6, DATE = /^\d{1,2}-[A-Za-z]{3}-\d{4}$/;
  function spans(row) { let i = 0; return [...row.cells].map(c => { const s = i; i += c.colSpan || 1; return { c, s, e: i - 1 }; }); }
  function apply(table, hidden) {
    [...table.rows].forEach(r => {
      [...r.cells].forEach(c => { if (c.dataset.cs0) c.colSpan = +c.dataset.cs0; c.style.display = ''; });
      spans(r).forEach(m => {
        let vis = 0; for (let k = m.s; k <= m.e; k++) if (!hidden.has(k)) vis++;
        if (vis === 0) m.c.style.display = 'none';
        else if (vis !== m.e - m.s + 1) m.c.colSpan = vis;
      });
    });
  }
  function setup(wrap) {
    const table = wrap.querySelector('table');
    if (!table || table.dataset.colsReady || table.classList.contains('nocols')) return;
    const rows = [...table.rows];
    const head = rows.find(r => r.querySelector('th') && !r.querySelector('td'));
    if (!head || head.cells.length < MIN_COLS || rows.length < 3) return;
    table.dataset.colsReady = '1';
    rows.forEach(r => [...r.cells].forEach(c => { if (c.colSpan > 1) c.dataset.cs0 = c.colSpan; }));
    rows.forEach(r => [...r.cells].forEach(c => { if (DATE.test(c.textContent.trim())) c.style.whiteSpace = 'nowrap'; }));
    const names = [...head.cells].map(c => c.textContent.replace(/\s+/g, ' ').trim());
    // remembered by column NAME for this page, so it stays the same when a column (like DC) appears or disappears, or the filter changes
    const key = 'colsv2:' + location.pathname + ':' + [...document.querySelectorAll('.tablewrap')].indexOf(wrap);
    let hiddenNames = new Set();
    try { hiddenNames = new Set(JSON.parse(localStorage.getItem(key) || '[]')); } catch (e) {}
    let hidden = new Set();
    names.forEach((n, i) => { if (n && hiddenNames.has(n)) hidden.add(i); });
    const bar = document.createElement('div');
    bar.className = 'colbar';
    bar.innerHTML = '<span class="cb-label">Show columns:</span>';
    const chips = [];
    [...head.cells].forEach((th, i) => {
      if (!names[i] || th.querySelector('input') || th.colSpan > 1) return;
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'cb'; b.textContent = names[i]; b.title = 'Click to show or hide this column';
      b.addEventListener('click', () => { if (hidden.has(i)) { hidden.delete(i); hiddenNames.delete(names[i]); } else { hidden.add(i); hiddenNames.add(names[i]); } paint(); });
      bar.appendChild(b); chips.push([b, i]);
    });
    const reset = document.createElement('button');
    reset.type = 'button'; reset.className = 'cb reset'; reset.textContent = 'Show all';
    reset.addEventListener('click', () => { hidden.clear(); hiddenNames.clear(); paint(); });
    bar.appendChild(reset);
    function paint() {
      chips.forEach(([b, i]) => b.classList.toggle('on', !hidden.has(i)));
      reset.style.display = hidden.size ? '' : 'none';
      apply(table, hidden);
      try { localStorage.setItem(key, JSON.stringify([...hiddenNames])); } catch (e) {}
    }
    wrap.parentNode.insertBefore(bar, wrap);
    paint();
  }
  document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('.tablewrap').forEach(setup));
})();
