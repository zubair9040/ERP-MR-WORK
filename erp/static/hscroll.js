/* A left-right scroll bar that stays at the bottom of the screen for every wide list, so you never have to scroll down the page to find it. */
(function () {
  function setup(wrap) {
    if (wrap.dataset.hsReady) return;
    wrap.dataset.hsReady = '1';
    const bar = document.createElement('div'), inner = document.createElement('div');
    bar.className = 'hscroll'; bar.appendChild(inner); document.body.appendChild(bar);
    let lock = false;
    wrap.addEventListener('scroll', () => { if (!lock) { lock = true; bar.scrollLeft = wrap.scrollLeft; } lock = false; });
    bar.addEventListener('scroll', () => { if (!lock) { lock = true; wrap.scrollLeft = bar.scrollLeft; } lock = false; });
    function place() {
      const r = wrap.getBoundingClientRect(), wide = wrap.scrollWidth > wrap.clientWidth + 2;
      const nativeVisible = r.bottom <= window.innerHeight - 4;          // the list's own bar is already on screen
      const show = wide && !nativeVisible && r.top < window.innerHeight - 40 && r.width > 0;
      bar.style.display = show ? 'block' : 'none';
      if (!show) return;
      bar.style.left = r.left + 'px'; bar.style.width = r.width + 'px'; inner.style.width = wrap.scrollWidth + 'px'; bar.scrollLeft = wrap.scrollLeft;
    }
    ['scroll', 'resize'].forEach(ev => window.addEventListener(ev, place, { passive: true }));
    if (window.ResizeObserver) { const ro = new ResizeObserver(place); ro.observe(wrap); const t = wrap.querySelector('table'); if (t) ro.observe(t); }
    new MutationObserver(place).observe(wrap, { subtree: true, attributes: true, childList: true });
    place(); setTimeout(place, 400);
  }
  document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('.tablewrap, .grid-wrap').forEach(setup));
})();
