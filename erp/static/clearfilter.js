/* Every filter bar gets a "✕ Clear" button (always shown): back to the same list with nothing filtered. */
(function () {
  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('form.filters').forEach(f => {
      if ((f.getAttribute('method') || 'get').toLowerCase() === 'post') return;
      if (f.querySelector('.clearf') || [...f.querySelectorAll('a')].some(a => /clear/i.test(a.textContent))) return;
      const keep = new URLSearchParams();
      f.querySelectorAll('input[type=hidden]').forEach(i => { if (i.name && i.name !== '_csrf' && i.value) keep.append(i.name, i.value); });
      const a = document.createElement('a');
      a.className = 'btn light clearf';
      a.textContent = '✕ Clear';
      a.href = location.pathname + (keep.toString() ? '?' + keep.toString() : '');
      a.title = 'Remove all filters';
      const btn = f.querySelector('button:not([type=button])') || f.lastElementChild;
      if (btn && btn.nextSibling) f.insertBefore(a, btn.nextSibling); else f.appendChild(a);
    });
  });
})();
