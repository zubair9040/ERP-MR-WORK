/* Costs and value totals are hidden behind the eye (a [data-eye] button): one press shows / hides all of them on the page. Every page opens hidden. */
(function () {
  const DOTS = '\u2022\u2022\u2022\u2022\u2022\u2022';
  let shown = false;
  function paint() {
    document.querySelectorAll('.sv').forEach(e => { e.textContent = shown || !e.dataset.v ? (e.dataset.v || '') : DOTS; });
    document.querySelectorAll('[data-eye]').forEach(b => { b.classList.toggle('on', shown); b.setAttribute('aria-pressed', shown); });
    document.body.classList.toggle('amt-on', shown);          // typed costs: see input.hide-amt in app.css
  }
  window.svSet = (e, text) => { e.classList.add('sv'); e.dataset.v = text; e.textContent = shown || !text ? text : DOTS; };      // an amount counted on the page
  if (!document.querySelector('[data-eye]')) return;          // the dashboard has its own eyes
  document.addEventListener('click', ev => { if (ev.target.closest('[data-eye]')) { ev.preventDefault(); shown = !shown; paint(); } });
  paint();
})();
