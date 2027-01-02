/* Click a column heading on any list to sort it A→Z, click again for Z→A (numbers, money and dates sort as numbers / dates). */
(function () {
  const MON = { jan: 0, feb: 1, mar: 2, apr: 3, may: 4, jun: 5, jul: 6, aug: 7, sep: 8, oct: 9, nov: 10, dec: 11 };
  function val(cell) {
    if (!cell) return { t: 's', v: '' };
    const hid = cell.querySelector && cell.querySelector('.sv');      // an amount behind the eye sorts by the amount, not by the dots
    const raw = (cell.dataset.sort != null ? cell.dataset.sort : hid ? hid.dataset.v : cell.textContent).replace(/\s+/g, ' ').trim();
    if (raw === '' || raw === '—' || raw === '-') return { t: 'e', v: 0 };
    let m = /^(\d{1,2})-([A-Za-z]{3})-(\d{4})$/.exec(raw);
    if (m && MON[m[2].toLowerCase()] != null) return { t: 'n', v: new Date(+m[3], MON[m[2].toLowerCase()], +m[1]).getTime() };
    m = /^(\d{4})-(\d{2})-(\d{2})/.exec(raw);
    if (m) return { t: 'n', v: new Date(+m[1], +m[2] - 1, +m[3]).getTime() };
    let txt = raw;
    if (cell.classList && cell.classList.contains('n')) { const lead = /^[-+(]?[\d,]+(\.\d+)?\)?/.exec(raw.replace(/^(PKR|Rs\.?)\s*/i, '')); if (lead) txt = lead[0]; }   // "1,200.00 over limit" sorts as 1200
    const num = txt.replace(/^(PKR|Rs\.?)\s*/i, '').replace(/[,%\s]/g, '');
    if (/^[-+(]?\d+(\.\d+)?\)?$/.test(num)) return { t: 'n', v: (num[0] === '(' ? -1 : 1) * parseFloat(num.replace(/[()+]/g, '')) };
    return { t: 's', v: raw.toLowerCase() };
  }
  function cmp(a, b, dir) {
    if (a.t === 'e' || b.t === 'e') return a.t === b.t ? 0 : (a.t === 'e' ? 1 : -1);      // blanks always last
    let r;
    if (a.t === 'n' && b.t === 'n') r = a.v - b.v;
    else r = String(a.v).localeCompare(String(b.v), undefined, { numeric: true, sensitivity: 'base' });
    return dir * r;
  }
  function setup(table) {
    if (table.dataset.sortReady || table.classList.contains('nosort') || table.id === 'grid' || table.classList.contains('side-list')) return;
    const rows = [...table.rows];
    const head = rows.find(r => r.querySelector('th') && !r.querySelector('td'));
    if (!head) return;
    const body = rows.filter(r => r !== head && r.querySelector('td') && !r.classList.contains('total'));
    if (body.length < 3) return;
    if (body.some(r => r.querySelector('input:not([type=checkbox]):not([type=hidden]), select, textarea'))) return;      // forms are not lists
    table.dataset.sortReady = '1';
    [...head.cells].forEach((th, idx) => {
      if (th.querySelector('input') || !th.textContent.trim() || th.colSpan > 1) return;
      th.classList.add('sortable');
      th.title = 'Click to sort A → Z, click again Z → A';
      th.addEventListener('click', () => {
        const dir = th.classList.contains('asc') ? -1 : 1;
        [...head.cells].forEach(c => c.classList.remove('asc', 'desc'));
        th.classList.add(dir === 1 ? 'asc' : 'desc');
        const parent = body[0].parentNode, tail = rows.filter(r => r.classList.contains('total'));
        const keyed = body.map((r, i) => ({ r, i, k: val(r.cells[idx]) }));
        keyed.sort((x, y) => cmp(x.k, y.k, dir) || x.i - y.i);
        keyed.forEach(o => parent.appendChild(o.r));
        tail.forEach(r => parent.appendChild(r));
      });
    });
  }
  document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('table').forEach(setup));
})();
