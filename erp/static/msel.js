/* Tick-list filters (Rep, City, Items...): they close by themselves when you click elsewhere, open another one or press Esc. */
(function () {
  const shut = keep => document.querySelectorAll('details.msel[open]').forEach(d => { if (d !== keep) d.open = false; });
  document.addEventListener('click', e => shut(e.target.closest ? e.target.closest('details.msel') : null));
  document.addEventListener('keydown', e => { if (e.key === 'Escape') shut(null); });
})();
