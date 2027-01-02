(function () {
  const items = JSON.parse(document.getElementById('itemdata').textContent);
  const grid = JSON.parse(document.getElementById('griddata').textContent);
  const inv = JSON.parse(document.getElementById('invdata').textContent);
  const byCode = {};
  let ownItems = null, oldItems = new Set(), custName = '', custDescs = {}, custUnits = {}, custPrices = {}, compPrices = {}, priceLock = false, priceMode = 'catalogue';
  const norm = s => String(s || '').trim().replace(/\s+/g, ' ').toUpperCase();      // stray double / trailing spaces in an item code never stop it matching
  items.forEach(i => { byCode[norm(i.code)] = i; });
  const body = document.querySelector('#grid tbody');
  const num = v => { const n = parseFloat(String(v == null ? '' : v).replace(/,/g, '')); return isNaN(n) ? 0 : n; };
  const fmt = n => n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const COLS = ['qty', 'po_qty', 'unit', 'code', 'description', 'price'];

  function addRow(d, before) {
    d = d || {};
    const tr = document.createElement('tr');
    tr.innerHTML =
      `<td><input name="qty" class="r" value="${esc(d.qty)}" inputmode="decimal"></td>` +
      `<td><input name="unit" value="${esc(d.unit)}"></td>` +
      `<td><input name="code" list="itemcodes" value="${esc(d.code)}" class="code"></td>` +
      `<td><input name="description" value="${esc(d.description)}"></td>` +
      `<td><input name="price" class="r" value="${esc(d.price)}" inputmode="decimal"></td>` +
      `<td class="amt"></td>` +
      `<td class="c-poq"><input name="po_qty" class="r" value="${esc(d.po_qty)}" inputmode="decimal" title="Quantity the customer's PO asks for"></td>` +
      `<td style="white-space:nowrap"><button type="button" class="del cp" title="Copy this line (then Paste line)" tabindex="-1" style="margin-right:2px">⧉</button><button type="button" class="del rm" title="Delete line" tabindex="-1">✕</button>` +
      `<input type="hidden" name="item_id" value="${esc(d.item_id)}"><input type="hidden" name="kind" value="${esc(d.kind || 'item')}"></td>`;
    const code = tr.querySelector('[name=code]');
    code.addEventListener('change', () => applyCode(tr));
    tr.querySelectorAll('input').forEach(i => {
      i.addEventListener('input', () => { recalc(); ensureBlank(); });
      i.addEventListener('keydown', e => {
        if (e.key === 'Enter') {
          e.preventDefault();
          if (i.name === 'code') i.dispatchEvent(new Event('change'));
          let next = tr.nextElementSibling;
          if (!next) next = addRow();
          next.querySelector(`[name=${i.name === 'code' ? 'qty' : i.name}]`).focus();
        } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
          if (i.getAttribute('list') && e.key === 'ArrowDown') return;
          const t = e.key === 'ArrowDown' ? tr.nextElementSibling : tr.previousElementSibling;
          if (t) { e.preventDefault(); t.querySelector(`[name=${i.name}]`).focus(); }
        }
      });
      i.addEventListener('focus', () => i.select && i.select());
    });
    tr.querySelector('.rm').addEventListener('click', () => { tr.remove(); ensureBlank(); recalc(); hintNew(); });
    tr.querySelector('.cp').addEventListener('click', () => copyRow(tr));
    if (before) body.insertBefore(tr, before); else body.appendChild(tr);
    return tr;
  }

  // the item typed in a line's code box: its name, price and unit are put into the line (also when an item is REPLACED), then the totals are worked out again
  // this customer's own price (0 = none set, or the item belongs to other customers); the normal price only for an item no customer has
  const priceOf = it => it.kind !== 'item' ? it.price : (it.id in custPrices ? custPrices[it.id] : (compPrices[it.id] || it.price));
  function findItem(v) {
    let it = byCode[v];
    const mine = x => !ownItems || x.kind !== 'item' || ownItems.has(x.id);
    if (it && !mine(it)) {      // the code is another firm's item: "CORR (TF)" is the same code in this firm
      const twin = items.filter(x => mine(x) && norm(x.code).startsWith(v + ' ('));
      if (twin.length === 1) return twin[0];
    }
    if (it || !v) return it;
    let hits = items.filter(x => norm(x.name) === v || norm(x.desc) === v || norm(custDescs[x.id] || '') === v);                                   // the name was typed instead of the code
    if (hits.some(mine)) hits = hits.filter(mine);
    if (hits.length === 1) return hits[0];
    const pre = items.filter(x => norm(x.code).startsWith(v) && mine(x));      // a code that is only the start of one item
    return pre.length === 1 ? pre[0] : undefined;
  }
  function applyCode(tr) {
    const code = tr.querySelector('[name=code]');
    code.value = norm(code.value);
    const it = findItem(code.value);
    if (it) code.value = norm(it.code);
    tr.querySelector('[name=item_id]').value = it ? it.id : '';
    tr.querySelector('[name=kind]').value = it ? it.kind : 'item';
    code.classList.toggle('bad', !it && !!code.value);
    code.title = (!it && code.value) ? 'No item with this code: the line keeps the text you typed' : '';
    if (it) {
      tr.querySelector('[name=description]').value = custDescs[it.id] || it.desc;       // this customer's own wording first
      const p = priceOf(it);
      tr.querySelector('[name=price]').value = p;
      const um = custUnits[it.id] || it.unit;
      if (um && !tr.querySelector('[name=unit]').value) tr.querySelector('[name=unit]').value = um;
      if (it.kind === 'subtotal') { tr.querySelector('[name=qty]').value = ''; tr.querySelector('[name=price]').value = ''; }
    }
    try { fillPoQty(tr); } catch (e) { /* the PO QTY helper must never stop the totals */ }
    recalc();
    hintNew();
  }
  // a code typed in a line is applied even if the box was never left (e.g. Save / Ctrl+P pressed straight after typing)
  document.getElementById('invform').addEventListener('submit', () => {
    body.querySelectorAll('tr').forEach(tr => {
      const c = norm(tr.querySelector('[name=code]').value), id = tr.querySelector('[name=item_id]').value, cur = id ? items.find(x => String(x.id) === String(id)) : null;
      if (c && (!cur || norm(cur.code) !== c)) applyCode(tr);
    });
  }, true);

  // copy / paste a line
  let clip = null;
  const rowData = tr => ({ qty: tr.querySelector('[name=qty]').value, po_qty: tr.querySelector('[name=po_qty]').value, unit: tr.querySelector('[name=unit]').value,
    code: tr.querySelector('[name=code]').value, description: tr.querySelector('[name=description]').value, price: tr.querySelector('[name=price]').value,
    item_id: tr.querySelector('[name=item_id]').value, kind: tr.querySelector('[name=kind]').value });
  function copyRow(tr) {
    clip = rowData(tr);
    const msg = document.getElementById('impmsg'); if (msg) msg.textContent = 'Line copied. Click "Paste line" (or Ctrl+Shift+V) to add it.';
    try { navigator.clipboard.writeText(Object.values(clip).slice(0, 6).join('\t')); } catch (e) {}
  }
  function pasteRow(after) {
    if (!clip) return;
    let tr = after;
    if (!tr) { const rows = [...body.querySelectorAll('tr')]; tr = rows.reverse().find(r => !rowEmpty(r)); }
    const nr = addRow(clip, tr ? tr.nextElementSibling : null);
    ensureBlank(); recalc(); dirty = true; nr.querySelector('[name=qty]').focus();
  }
  document.getElementById('pastebtn').addEventListener('click', () => pasteRow(null));
  document.addEventListener('keydown', e => {
    const tr = e.target.closest ? e.target.closest('#grid tbody tr') : null;
    if (e.ctrlKey && e.shiftKey && tr && e.key.toLowerCase() === 'c') { e.preventDefault(); copyRow(tr); }
    else if (e.ctrlKey && e.shiftKey && e.key.toLowerCase() === 'v') { e.preventDefault(); pasteRow(tr); }
    else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'p') {  // Ctrl+P: save and print the invoice
      e.preventDefault();
      const f = document.getElementById('invform'), a = document.createElement('input'); a.type = 'hidden'; a.name = 'action'; a.value = 'save_print'; f.appendChild(a);
      f.requestSubmit ? f.requestSubmit() : f.submit();
    }
  });

  function rowEmpty(tr) {
    return ['qty', 'code', 'description', 'price'].every(n => !tr.querySelector(`[name=${n}]`).value.trim());
  }

  function ensureBlank() {
    const rows = body.querySelectorAll('tr');
    let blanks = 0;
    for (let k = rows.length - 1; k >= 0 && rowEmpty(rows[k]); k--) blanks++;
    for (let k = blanks; k < 3; k++) addRow();
  }

  function recalc() {
    const trs = [...body.querySelectorAll('tr')];
    const res = ErpMoney.compute(trs.map(tr => ({
      kind: tr.querySelector('[name=kind]').value, qty: tr.querySelector('[name=qty]').value, price: tr.querySelector('[name=price]').value,
      hasText: !!tr.querySelector('[name=description]').value.trim() })), document.getElementById('taxrate').value);
    trs.forEach((tr, i) => {
      const r = res.rows[i];
      tr.className = r.cls;
      tr.querySelector('.amt').textContent = (r.show && !rowEmpty(tr)) ? fmt(r.amt / 100) : '';
    });
    const paid = Math.round((inv.paid || 0) * 100);
    document.getElementById('taxrow').style.display = res.tax ? '' : 'none';
    document.getElementById('t_ex').innerHTML = '<b>' + fmt((res.grand - res.tax) / 100) + '</b>';
    document.getElementById('t_tax').textContent = fmt(res.tax / 100);
    document.getElementById('t_total').textContent = fmt(res.grand / 100);
    document.getElementById('t_paid').textContent = fmt(paid / 100);
    document.getElementById('t_bal').textContent = fmt((res.grand - paid) / 100);
    checkPrices();
  }

  // price lock: a warning (not a stop) when a price differs from this customer's price list, or the customer has no price for the item
  function checkPrices() {
    const box = document.getElementById('pricewarn'); if (!box) return;
    const bad = [];
    if (priceLock) body.querySelectorAll('tr').forEach(tr => {
      const id = tr.querySelector('[name=item_id]').value, kind = tr.querySelector('[name=kind]').value, p = tr.querySelector('[name=price]').value.trim();
      tr.classList.remove('pdiff');
      if (!id || kind !== 'item' || !p || p.endsWith('%')) return;
      const want = custPrices[id], name = tr.querySelector('[name=code]').value;
      if (want == null || !num(want)) { bad.push(name + ': no price set for this customer'); tr.classList.add('pdiff'); }
      else if (Math.abs(num(want) - num(p)) > 0.00005) { bad.push(name + ': list price ' + want + ', you typed ' + p); tr.classList.add('pdiff'); }
    });
    box.style.display = bad.length ? '' : 'none';
    box.innerHTML = bad.length ? '<b>Price lock:</b> ' + bad.map(esc).join(' · ') : '';
  }

  grid.forEach(r => addRow(r));
  ensureBlank();
  document.getElementById('taxrate').addEventListener('input', recalc);
  recalc();

  // Don't let Enter in header fields submit the form by accident.
  document.querySelectorAll('#invform .qb-fields input, #invform .qb-row2 input, #invform .qb-notes input').forEach(i =>
    i.addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault(); }));

  // Warn before leaving with unsaved changes.
  let dirty = false, submitting = false;
  document.getElementById('invform').addEventListener('input', () => { dirty = true; });
  document.getElementById('invform').addEventListener('submit', () => { submitting = true; });
  window.addEventListener('beforeunload', e => { if (dirty && !submitting && !window.__escLeaving) { e.preventDefault(); e.returnValue = ''; } });

  // "+ New item": an item that is not in this customer's list is added to it without leaving the invoice
  const nib = document.getElementById('nibtn'), nibox = document.getElementById('nibox'), hint = document.getElementById('nihint');
  const E = id => document.getElementById(id);
  let niRow = null, niCodeTyped = false, niDcTyped = false, niSeq = 0, niDone = '';
  const val = (tr, n) => tr.querySelector(`[name=${n}]`).value.trim();
  function missing() {       // the lines whose item is not in the list: typed text without an item, or an old item kept for old bills only
    if (!nib || !E('customer').value) return [];
    return [...body.querySelectorAll('tr')].map(tr => {
      const id = val(tr, 'item_id'), code = val(tr, 'code'), desc = val(tr, 'description');
      if (val(tr, 'kind') !== 'item') return null;
      if (id) return !inv.id && oldItems.has(Number(id)) ? { tr, old: true, text: desc || code } : null;
      if (!code && (!desc || (!val(tr, 'qty') && !val(tr, 'price')))) return null;
      const d = norm(desc), same = code ? null : items.find(x => x.kind === 'item' && (!ownItems || ownItems.has(x.id)) && norm(custDescs[x.id] || x.desc) === d);
      return { tr, text: desc || code, same };
    }).filter(Boolean);
  }
  function hintNew() {
    if (!nib || !hint) return;
    const m = missing();
    hint.innerHTML = '';
    hint.classList.toggle('ok', !m.length && !!niDone);
    if (!m.length && niDone) hint.innerHTML = niDone;
    m.slice(0, 4).forEach(r => {
      const d = document.createElement('div'), b = document.createElement('button');
      d.innerHTML = `<b>${esc(r.text)}</b> ${r.same ? 'is in ' + esc(custName) + "'s list. Its code is " + esc(r.same.code) + '.' : r.old ? 'is an old item. It is not in ' + esc(custName) + "'s list for new invoices." : 'is not in ' + esc(custName) + "'s list."}`;
      b.type = 'button'; b.className = 'btn small'; b.textContent = r.same ? 'Use this code' : r.old ? 'Put it back in the list' : '+ Add it as a new item';
      b.addEventListener('click', () => { if (!r.same) return openNew(r.tr); r.tr.querySelector('[name=code]').value = r.same.code; applyCode(r.tr); dirty = true; });
      d.appendChild(b); hint.appendChild(d);
    });
    if (m.length > 4) { const d = document.createElement('div'); d.textContent = `and ${m.length - 4} more`; hint.appendChild(d); }
    hint.style.display = hint.childNodes.length ? '' : 'none';
  }
  const gstPct = () => num(E('taxrate').value), r4 = n => String(Math.round(n * 10000) / 10000);
  function suggest() {
    const nm = E('ni_name').value.trim(), seq = ++niSeq;
    if (niCodeTyped) return;
    if (!nm) { E('ni_code').value = ''; return; }
    fetch(`/customers/${E('customer').value}/new-item?name=` + encodeURIComponent(nm)).then(r => r.json()).then(j => { if (seq === niSeq && !niCodeTyped) E('ni_code').value = j.code || ''; }).catch(() => {});
  }
  function openNew(tr) {
    if (!E('customer').value) { hint.classList.remove('ok'); hint.textContent = 'Choose the customer first, then add the new item.'; hint.style.display = ''; E('customer').focus(); return; }
    niRow = tr || null;
    const id = tr ? val(tr, 'item_id') : '', was = id ? items.find(x => String(x.id) === id) : null, t = tr ? (val(tr, 'description') || val(tr, 'code')) : '';
    const typed = tr && !was && val(tr, 'code') && val(tr, 'description') ? val(tr, 'code') : '';       // a code AND a description were typed: both are kept
    E('nititle').textContent = (was ? 'Old item, put it back for ' : 'New item for ') + custName;
    E('nisub').textContent = priceMode === 'customer' ? `It is saved only in ${custName}'s list. Other customers will not see it.` : 'It is saved in the item list of this company, with one price for all its customers.';
    E('ni_name').value = E('ni_dc').value = t; E('ni_code').value = was ? norm(was.code) : typed;
    niCodeTyped = !!(was || typed); niDcTyped = false; E('ni_code').readOnly = !!was;
    const un = norm(tr ? val(tr, 'unit') : '') || 'PCS', sel = E('ni_unit');
    if (![...sel.options].some(o => o.value === un)) sel.add(new Option(un, un));
    sel.value = un;
    const gst = gstPct(), p = tr ? val(tr, 'price') : '';
    E('ni_gst').style.display = gst ? '' : 'none'; E('ni_l1').textContent = gst ? 'PRICE WITHOUT GST' : 'PRICE';
    E('ni_ex').value = p && !p.endsWith('%') && num(p) ? p : ''; E('ni_in').value = E('ni_ex').value && gst ? (num(p) * (100 + gst) / 100).toFixed(2) : '';
    E('nierr').style.display = 'none'; E('nisave').disabled = false;
    nibox.showModal(); suggest(); (t ? E('ni_ex') : E('ni_name')).focus();
  }
  function saveNew() {
    const fd = new FormData(), err = t => { E('nierr').textContent = t; E('nierr').style.display = ''; E('nisave').disabled = false; };
    if (!E('ni_name').value.trim()) return err('Write the item name.');
    [['name', 'ni_name'], ['code', 'ni_code'], ['dc_name', 'ni_dc'], ['unit', 'ni_unit'], ['category', 'ni_cat'], ['price', 'ni_ex']].forEach(([k, i]) => fd.append(k, E(i).value.trim()));
    E('nisave').disabled = true;
    fetch(`/customers/${E('customer').value}/new-item`, { method: 'POST', body: fd, headers: { 'X-CSRF': document.querySelector('#invform [name=_csrf]').value } })
      .then(r => r.json().then(j => ({ ok: r.ok, j }))).then(({ ok, j }) => {
        if (!ok) return err(j.error || 'The item could not be saved.');
        const old = items.findIndex(x => x.id === j.id), it = { id: j.id, code: j.code, name: j.name, desc: j.desc, unit: j.unit, kind: 'item', price: j.own ? '0' : j.price, stock: '' };
        if (old < 0) items.push(it);
        byCode[norm(j.code)] = old < 0 ? it : items[old];
        if (ownItems) ownItems.add(j.id);
        oldItems.delete(j.id);
        if (j.own) { custPrices[j.id] = j.price; custDescs[j.id] = j.desc; custUnits[j.id] = j.unit; }
        refreshCodes();
        let tr = niRow && niRow.isConnected ? niRow : [...body.querySelectorAll('tr')].find(rowEmpty) || addRow();
        tr.querySelector('[name=code]').value = j.code; tr.querySelector('[name=unit]').value = '';
        niDone = `<b>${esc(j.code)}</b> is added to ${esc(custName)}'s list. Next time you can pick it like every other item.`;
        applyCode(tr); ensureBlank(); dirty = true; nibox.close();
        tr.querySelector('[name=qty]').focus();
      }).catch(() => err('The item could not be saved. Check the connection and try again.'));
  }
  if (nib) {
    nib.addEventListener('click', () => { const m = missing().filter(r => !r.same); openNew(m.length ? m[0].tr : null); });
    E('nicancel').addEventListener('click', () => nibox.close());
    E('niform').addEventListener('submit', e => { e.preventDefault(); if (!E('nisave').disabled) saveNew(); });
    nibox.addEventListener('keydown', e => { if (e.key === 'Escape') e.stopPropagation(); });        // Esc closes the box only, not the invoice
    let wait = null;
    E('ni_name').addEventListener('input', () => { if (!niDcTyped) E('ni_dc').value = E('ni_name').value; clearTimeout(wait); wait = setTimeout(suggest, 250); });
    E('ni_code').addEventListener('input', () => { niCodeTyped = !!E('ni_code').value.trim(); });
    E('ni_dc').addEventListener('input', () => { niDcTyped = true; });
    E('ni_ex').addEventListener('input', () => { const v = E('ni_ex').value.trim(); E('ni_in').value = v ? (num(v) * (100 + gstPct()) / 100).toFixed(2) : ''; });
    E('ni_in').addEventListener('input', () => { const v = E('ni_in').value.trim(); E('ni_ex').value = v ? r4(num(v) * 100 / (100 + gstPct())) : ''; });
    body.addEventListener('change', () => hintNew());
  }

  // Import lines from Excel / CSV
  const imp = document.getElementById('impfile');
  if (imp) imp.addEventListener('change', () => {
    if (!imp.files.length) return;
    const msg = document.getElementById('impmsg');
    const fd = new FormData();
    fd.append('file', imp.files[0]);
    msg.textContent = 'Reading file…';
    fetch('/invoices/import-lines', { method: 'POST', body: fd,
      headers: { 'X-CSRF': document.querySelector('#invform [name=_csrf]').value } })
      .then(r => r.json().then(j => ({ ok: r.ok, j })))
      .then(({ ok, j }) => {
        imp.value = '';
        if (!ok) { msg.textContent = j.error || 'Could not read the file.'; return; }
        [...body.querySelectorAll('tr')].reverse().some(tr => { if (rowEmpty(tr)) { tr.remove(); return false; } return true; });
        j.rows.forEach(r => addRow(r));
        ensureBlank(); recalc(); dirty = true;
        msg.textContent = `${j.rows.length} lines added.` + (j.unknown.length ? ` Not in item list: ${j.unknown.join(', ')}` : '') + ' Check them, then Save.';
      })
      .catch(() => { msg.textContent = 'Could not read the file.'; });
  });

  // Customer panel
  const cust = document.getElementById('customer');
  function showLastDiscount(d) {
    const box = document.getElementById('s_disc');
    if (!box) return;
    if (!d || !d.percents || !d.percents.length) { box.style.display = 'none'; box.innerHTML = ''; return; }
    const txt = d.percents.map(p => Math.abs(p) + '%').join(' + ');
    box.style.display = '';
    box.innerHTML = 'Last discount: <b>' + txt + '</b> (invoice <a href="/invoices/' + d.number + '">' + d.number + '</a>, ' + d.date + ')' +
      (inv.id ? '' : ' <a href="#" id="adddisc" style="font-weight:600">Add to this invoice</a>');
    const add = document.getElementById('adddisc');
    if (add) add.addEventListener('click', e => {
      e.preventDefault();
      const sub = items.find(i => i.kind === 'subtotal');
      const rows = [...body.querySelectorAll('tr')];
      let last = rows.reverse().find(r => !rowEmpty(r));
      let after = last ? last.nextElementSibling : body.firstElementChild;
      if (sub) { const r = addRow({ code: sub.code, description: sub.desc, kind: 'subtotal', item_id: sub.id }, after); r.querySelector('[name=code]').dispatchEvent(new Event('change')); after = r.nextElementSibling; }
      d.percents.forEach(p => { const r = addRow({ price: p > 0 ? '-' + p + '%' : p + '%', description: 'Discount' }, after); after = r.nextElementSibling; });
      ensureBlank(); recalc(); dirty = true;
    });
  }
  // boxes this company does not use are hidden (set in Companies)
  const HIDEABLE = ['bilti_no', 'via', 'ref_no', 'ctn_count', 'due_date', 'po_no', 'branch_id', 'branch_code', 'branch_type', 'delivery_mode', 'courier', 'tracking_no', 'contact_person', 'contact_phone', 'deliver_to', 'customer_message', 'notes'];
  function applyHidden(list) {
    HIDEABLE.forEach(n => {
      const el = document.querySelector('#invform [name=' + n + ']'), lab = el && el.closest('label');
      if (!lab) return;
      if (list.includes(n)) { lab.style.display = 'none'; lab.dataset.hid = '1'; }
      else if (lab.dataset.hid) { lab.style.display = ''; delete lab.dataset.hid; }
    });
    const cb = document.getElementById('courierbox');
    if (cb) cb.style.display = ['delivery_mode', 'courier', 'tracking_no'].every(n => list.includes(n)) ? 'none' : '';
  }
  if (inv.hide && inv.hide.length) applyHidden(inv.hide);        // the company in the top bar is already known: its unused boxes are hidden before a customer is chosen
  const setText = (id, t) => { document.getElementById(id).textContent = t; };
  function refreshCodes() {   // the item list shows THIS customer's price (else the company's, else the normal price); a 0 price is not shown
    const dl = document.getElementById('itemcodes'); if (!dl) return;
    dl.innerHTML = '';
    items.forEach(it => {
      if (ownItems && it.kind === 'item' && !ownItems.has(it.id)) return;      // a customer with its own item list (Bank Islami ...) sees only its own items
      const p = priceOf(it), o = document.createElement('option');
      o.value = norm(it.code);
      o.textContent = (custDescs[it.id] || it.name) + (p && !/^0*\.?0*$/.test(String(p)) ? ' · price ' + p : '');
      dl.appendChild(o);
    });
  }
  function loadCustomer() {
    if (!cust.value) return;
    fetch('/api/customer/' + cust.value + (inv.id ? '?exclude_invoice=' + inv.id : '')).then(r => r.json()).then(c => {
      ownItems = (c.limit_items && c.own_items) ? new Set(c.own_items) : null; oldItems = new Set(c.old_items || []); custName = c.name || ''; custDescs = c.descs || {}; custUnits = c.units || {}; custPrices = c.prices || {}; compPrices = c.company_prices || {}; priceLock = !!c.price_lock; priceMode = c.price_mode || 'catalogue'; checkPrices(); refreshCodes(); hintNew();
      setText('s_name', c.name);
      showLastDiscount(c.last_discount);
      setText('s_bal', fmt(num(c.balance)));
      setText('s_limit', num(c.credit_limit) ? fmt(num(c.credit_limit)) : 'none');
      setText('s_terms', c.terms_days + ' days');
      setText('s_wa', c.whatsapp || 'no number');
      document.getElementById('billto').value = [c.name, c.address, c.phone].filter(Boolean).join('\n');
      const wp = document.getElementById('waphone'); if (wp) wp.value = c.whatsapp || '';
      const open = document.getElementById('s_open');
      open.innerHTML = c.open_invoices.length ? c.open_invoices.map(i =>
        `<tr><td>${i.date}</td><td><a href="/invoices/${i.id}">#${i.number}</a>${i.inv_po ? ' <small class="muted">PO ' + esc(i.inv_po) + '</small>' : ''}</td><td class="n ${i.overdue ? 'red' : ''}">${fmt(num(i.open))}</td></tr>`).join('')
        : '<tr><td class="muted">None</td></tr>';
      document.getElementById('s_recent').innerHTML = c.recent.map(r =>
        `<tr><td>${r.date}</td><td><a href="${r.url}">${r.type}</a></td><td class="n ${r.type === 'Invoice' ? 'red' : ''}">${fmt(num(r.amount))}</td></tr>`).join('')
        || '<tr><td class="muted">None</td></tr>';
      document.getElementById('s_links').innerHTML =
        `<a href="/customers/${c.id}">Customer account &amp; statement →</a><br><a href="/payments/new?customer_id=${c.id}">Receive payment →</a>`;
      const co = c.company, box = document.getElementById('invco');
      if (co) {
        applyHidden(co.hide || []);
        // non-GST firm: PO no., ship-to, courier, tracking and delivery address belong on the delivery challan, so tuck them away
        const dcf = document.getElementById('dcfields'), dcd = document.getElementById('dcdetails');
        if (dcf && dcd) {
          if (!co.gst) { document.getElementById('dcslot-dc').appendChild(dcf); dcd.style.display = ''; }
          else { document.getElementById('dcslot-inline').appendChild(dcf); dcd.style.display = 'none'; }
        }
        if (box) { box.textContent = co.name + ' · ' + (co.gst ? 'GST' : 'non-GST'); box.style.setProperty('--c', co.color); }
        const tr = document.getElementById('taxrate');
        if (!co.gst) { tr.value = '0'; tr.readOnly = true; tr.title = co.name + ' is not GST registered'; }
        else { tr.readOnly = false; if (!inv.id && (tr.value === '' || tr.value === '0')) tr.value = co.tax || 0; }
        const numF = document.querySelector('#invform [name=number]');
        if (!inv.id && numF && !numF.dataset.touched) numF.value = co.next_invoice;
        recalc();
      }
      const rep = document.getElementById('rep');
      if (rep && !rep.value && c.rep_id) rep.value = c.rep_id;
      const br = document.getElementById('branch');
      if (br) {
        const want = br.value || br.dataset.sel;
        br.innerHTML = '<option value="">— head office / no branch —</option>' + (c.branches || []).map(b =>
          `<option value="${b.id}">${(b.code ? b.code + ' · ' : '') + b.name}</option>`).join('');
        if (want && (c.branches || []).some(b => String(b.id) === String(want))) br.value = want;
        br.closest('label').style.display = (c.branches || []).length ? '' : 'none';
        br.dataset.sel = '';
        br.onchange = () => {  // picking a branch fills "Deliver to" (still editable)
          const b = (c.branches || []).find(x => String(x.id) === br.value), dl = document.getElementById('deliver_to');
          if (dl) dl.value = b ? [b.name, b.address, b.city, b.phone].filter(Boolean).join('\n') : '';
          const bc = document.getElementById('branch_code'); if (bc && b && b.code) bc.value = b.code;
          const bt = document.getElementById('branch_type'); if (bt && b && b.type) bt.value = b.type;
        };
        const dl = document.getElementById('deliver_to');
        if (dl && !dl.value && br.value) br.onchange();
        const bcode = document.getElementById('branch_code');       // typing a branch code finds THIS customer's branch (codes of different banks clash, so only this customer's list is searched)
        if (bcode) bcode.onchange = () => {
          const k = bcode.value.trim().toLowerCase();
          if (!k) return;
          const hit = (c.branches || []).find(x => (x.code || '').trim().toLowerCase() === k);
          if (hit) { br.value = String(hit.id); br.onchange(); bcode.value = hit.code; const cp = document.querySelector('[name=contact_person]'), ph = document.querySelector('[name=contact_phone]');
                     if (cp && !cp.value && hit.contact) cp.value = hit.contact; if (ph && !ph.value && hit.phone) ph.value = hit.phone; }
        };
      }
    }).catch(() => {});
  }
  cust.addEventListener('change', loadCustomer);
  const numField = document.querySelector('#invform [name=number]');
  if (numField) numField.addEventListener('input', () => { numField.dataset.touched = '1'; });
  loadCustomer();
  if (!cust.value) cust.focus();
})();

// the PO QTY column appears as soon as a PO number is typed
(function () {
  const po = document.querySelector('[name=po_no]'), grid = document.getElementById('grid');
  if (!po || !grid) return;
  const sync = () => grid.classList.toggle('showpoq', !!po.value.trim() || [...grid.querySelectorAll('[name=po_qty]')].some(i => i.value.trim()));
  po.addEventListener('input', sync); sync();
})();

// the PO QTY of an item is filled in by itself when this PO (same customer, same PO number) already has it on an earlier DC
let poMap = {};
function fillPoQty(tr) {
  const norm = s => String(s || '').trim().replace(/\s+/g, ' ').toUpperCase();
  const key = norm(tr.querySelector('[name=code]').value || tr.querySelector('[name=description]').value || '');
  const f = tr.querySelector('[name=po_qty]');
  if (key && f && !f.value.trim() && poMap[key]) f.value = poMap[key];
}
(function () {
  const po = document.querySelector('[name=po_no]'), cust = document.getElementById('customer');
  if (!po || !cust) return;
  const load = () => {
    const p = po.value.trim();
    if (!p || !cust.value) { poMap = {}; return; }
    fetch('/api/po-qty?customer_id=' + encodeURIComponent(cust.value) + '&po=' + encodeURIComponent(p)).then(r => r.json()).then(m => {
      poMap = m || {}; document.querySelectorAll('#grid tbody tr').forEach(fillPoQty);
    }).catch(() => {});
  };
  po.addEventListener('change', load); cust.addEventListener('change', load); load();
})();

// duplicate PO: if this customer's PO number is already in the ERP, say so at once and ask for a tick before saving
(function () {
  const po = document.querySelector('[name=po_no]'), cust = document.getElementById('customer'), box = document.getElementById('pobox');
  if (!po || !cust || !box) return;
  const inv = JSON.parse(document.getElementById('invdata').textContent);
  const first = { po: po.value.trim(), cust: cust.value };
  const esc = t => String(t).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const check = () => {
    const p = po.value.trim();
    box.style.display = 'none';
    if (!p || !cust.value || (inv.id && p === first.po && cust.value === first.cust)) return;      // an invoice already saved with this PO is not asked again
    fetch('/api/po-check?customer_id=' + encodeURIComponent(cust.value) + '&po=' + encodeURIComponent(p) + (inv.id ? '&exclude=' + inv.id : '')).then(r => r.json()).then(j => {
      if (!(j.dcs && j.dcs.length) && !j.history) return;
      let t = '<b>PO ' + esc(p) + ' is already in the ERP.</b> ';
      if (j.dcs.length) t += j.dcs.map(d => '<a href="/invoices/' + d.id + '" target="_blank">#' + d.number + '</a> (' + d.date + ')').join(', ') + '. ';
      if (j.history) t += esc(j.history) + ' ';
      if (j.pending && j.pending.length) t += '<br>Still pending: ' + j.pending.map(x => esc(x.item) + ' ' + x.pending).join(', ') + '. ';
      else t += '<br>Check you are not entering the same PO twice. ';
      document.getElementById('potext').innerHTML = t;
      box.style.display = '';
    }).catch(() => {});
  };
  po.addEventListener('change', check); cust.addEventListener('change', check); check();
})();
