"""Turns the summary-level 'balance brought forward' invoices of HBL (one amount per summary) into the real thing: one invoice per DC with its
items, the PO batches, the summary links and the billing records. Needs the old record (HBL MASTER) and HBL_DC_ITEMS.xlsx."""
import re
from decimal import Decimal

from flask import g

from .companies import next_invoice_number
from .db import commit, next_number, now, q, rnd, today, x

TOLERANCE = 5000     # paisa: a summary whose bills differ from the old record by more than Rs 50 is left for you to check


def _dec(v):
    return Decimal(repr(float(v or 0)))


_COST_IN_NAME = re.compile(r"\s*\b((?:SE|SS)\d{6,})\b\s*$", re.I)


def split_cost(code, name):
    """HBL sheets sometimes have no code column value and the cost code glued to the end of the item name
    ('NOTES BINDING ROLL 30MM   SS00001079'): returns (cost code, clean name)."""
    code, name = str(code or "").strip(), " ".join(str(name or "").split())
    if not code:
        m = _COST_IN_NAME.search(name)
        if m:
            return m.group(1).upper(), name[:m.start()].strip()
    return code, name


def read_items(file_obj):
    """HBL_DC_ITEMS.xlsx -> {dc_no: [line, ...]}"""
    import openpyxl
    wb = openpyxl.load_workbook(file_obj, data_only=True, read_only=True)
    ws = next((w for w in wb.worksheets if w.title.strip().upper() == "DC_LINES"), None)
    if ws is None:
        raise ValueError("This is not the DC items file (it needs the tab DC_LINES).")
    it = ws.iter_rows(values_only=True)
    ix = {str(h or "").strip().upper(): i for i, h in enumerate(next(it))}
    if any(k not in ix for k in ("DC NO", "SE CODE", "QTY", "PRICE")):
        raise ValueError("The DC items file needs the columns DC NO, SE CODE, ITEM, UNIT, QTY, PRICE, TAX.")
    out = {}
    for r in it:
        try:
            dc = int(r[ix["DC NO"]])
            qty, price = float(r[ix["QTY"]]), float(r[ix["PRICE"]])
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        tax = r[ix["TAX"]] if "TAX" in ix and r[ix["TAX"]] not in (None, "") else 0.18
        code_, name_ = split_cost(r[ix["SE CODE"]], r[ix["ITEM"]] if "ITEM" in ix else "")
        out.setdefault(dc, []).append({"code": code_, "name": name_,
                                       "unit": str(r[ix["UNIT"]] or "PCS") if "UNIT" in ix else "PCS", "qty": qty, "price": price, "tax": float(tax)})
    return out


def _total(lines):
    ex = sum(_dec(l["qty"]) * _dec(l["price"]) for l in lines)
    gst = sum(_dec(l["qty"]) * _dec(l["price"]) * _dec(l["tax"]) for l in lines)
    return rnd(ex * 100), rnd((ex + gst) * 100)


def erp_item(cust, cost_code):
    """The item in the item list for an HBL cost code (the SE code): this customer's own price row first, then the item's cost code,
    then (older loads) an item whose code is the SE code itself. None when it is not in the list."""
    cc = str(cost_code or "").strip()
    if not cc:
        return None
    return (q("""SELECT it.id, it.code, COALESCE(NULLIF(TRIM(cp.description), ''), it.name) AS name FROM customer_prices cp JOIN items it ON it.id = cp.item_id
                 WHERE cp.customer_id = ? AND UPPER(TRIM(cp.cost_code)) = UPPER(?) ORDER BY it.id LIMIT 1""", (cust, cc), one=True)
            or q("SELECT id, code, name FROM items WHERE UPPER(TRIM(hbl_code)) = UPPER(?) ORDER BY id LIMIT 1", (cc,), one=True)
            or q("SELECT id, code, name FROM items WHERE code = ? ORDER BY id LIMIT 1", (cc,), one=True))


def open_summary_invoices(cid):
    """{summary no: invoice row} for the imported summary-level invoices that can still be converted."""
    out = {}
    for r in q("""SELECT i.id, i.number, i.customer_id, i.total, i.date, l.description FROM invoices i JOIN invoice_lines l ON l.invoice_id = i.id
                  WHERE i.company_id = ? AND i.void = 0 AND i.notes = 'Imported (balance brought forward)' AND l.description LIKE 'HBL summary %'""", (cid,)):
        m = re.match(r"HBL summary (\d+)", r["description"])
        if m:
            out[int(m.group(1))] = dict(r)
    return out


def plan(cid, items):
    """What converting would do, summary by summary (nothing is written)."""
    res = []
    for sno, inv in sorted(open_summary_invoices(cid).items()):
        row = {"sno": sno, "inv_id": inv["id"], "old": inv["total"], "new": 0, "dcs": 0, "with_items": 0, "plain": 0, "skipped": 0, "bills": [], "problem": ""}
        if q("SELECT 1 FROM payment_allocations WHERE invoice_id = ? LIMIT 1", (inv["id"],)):
            row["problem"] = "a payment is already applied to it"
        bills = q("SELECT * FROM hbl_hist_bills WHERE company_id = ? AND sno = ? AND dc IS NOT NULL ORDER BY dc", (cid, sno))
        if not bills:
            row["problem"] = row["problem"] or "no bills of this summary in the old record"
        for b in bills:
            lines = items.get(b["dc"])
            if q("SELECT 1 FROM hbl_dcs d JOIN po_batches p ON p.id = d.batch_id WHERE p.company_id = ? AND d.dc_no = ?", (cid, b["dc"])):
                row["skipped"] += 1
                continue
            tot = rnd(_dec(b["net"]) * 100)               # the amount billed to the bank is always the old record's
            if lines:
                row["with_items"] += 1
            else:
                row["plain"] += 1
            row["dcs"] += 1
            row["new"] += tot
            row["bills"].append((dict(b), lines, tot))
        hs = q("SELECT paid_amt, paid_date FROM hbl_hist_summaries WHERE company_id = ? AND sno = ?", (cid, sno), one=True)
        row["paid"] = rnd(_dec(hs["paid_amt"]) * 100) if hs and hs["paid_amt"] and hs["paid_date"] and row["dcs"] else 0
        row["paid_date"] = hs["paid_date"] if hs else ""
        row["diff"] = row["new"] - row["paid"] - row["old"] if row["dcs"] else 0
        if not row["problem"] and abs(row["diff"]) > TOLERANCE:
            row["problem"] = "the bills add up to " + ("more" if row["diff"] > 0 else "less") + " than this summary (check the old record)"
        res.append(row)
    return res


def _create_dc(cid, cust, rep, sid, billings, sno, b, lines, total, sdate, user, notes, marks=("delivered", "billed", "submitted"), contact=("", "")):
    """One DC invoice with its items, PO batch, summary link and billing record. Returns (invoice id, total).
    With sid=None the DC is only delivered: no summary, no billing record (the bill is still to be made)."""
    po = b["po"] or ""
    pb = q("SELECT * FROM po_batches WHERE customer_id = ? AND po_no = ? AND void = 0 ORDER BY id DESC", (cust, po), one=True)
    if not pb:
        bid = x("INSERT INTO po_batches (company_id, customer_id, po_no, date, created_by, created_at) VALUES (?,?,?,?,?,?)", (cid, cust, po, sdate, user, now()))
        pb = q("SELECT * FROM po_batches WHERE id = ?", (bid,), one=True)
    number = b["binv"] if b["binv"] and not q("SELECT 1 FROM invoices WHERE company_id = ? AND number = ?", (cid, b["binv"])) else next_invoice_number(cid)
    if b["binv"] and number != b["binv"]:
        notes.append(f"DC {b['dc']}: invoice number {b['binv']} was taken, used {number}.")
    code = str(b["bcode"] or "")
    br = q("SELECT * FROM customer_branches WHERE customer_id = ? AND code IN (?, ?) LIMIT 1", (cust, code, str(int(code)) if code.isdigit() else code), one=True)
    sub = _total(lines)[0] if lines else rnd(_dec(b["excl"]) * 100)
    adj = (total - _total(lines)[1]) if lines else 0
    if lines and 0 < abs(adj) < 100:
        sub = total - (_total(lines)[1] - sub)                    # a few paisas of rounding: kept in the tax
        adj = 0
    mk = lambda k: sdate if k in marks else ""
    iid = x("""INSERT INTO invoices (number, date, due_date, customer_id, rep_id, notes, tax_rate, subtotal, discount, tax, total, created_by, created_at,
               company_id, branch_id, batch_id, ref_no, po_no, deliver_to, delivered_on, delivered_by, billed_on, billed_by, submitted_on, submitted_by,
               contact_person, contact_phone)
               VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (number, sdate, sdate, cust, rep, f"HBL PO {po} request {b['req'] or ''}", 18.0 if total > sub else 0.0, sub, total - sub, total, user, now(), cid,
             br["id"] if br else None, pb["id"], str(b["req"] or ""), po,
             "\n".join(v for v in (br["name"], br["address"], br["phone"]) if v) if br else str(b["bname"] or ""),
             mk("delivered"), "Imported" if "delivered" in marks else "", mk("billed"), "Imported" if "billed" in marks else "",
             mk("submitted"), "Imported" if "submitted" in marks else "", contact[0], contact[1]))
    x("INSERT INTO hbl_dcs (invoice_id, batch_id, po_no, req, cc, loc, person, phone, date, dc_no) VALUES (?,?,?,?,?,?,?,?,?,?)",
      (iid, pb["id"], po, str(b["req"] or ""), code, str(b["bname"] or ""), contact[0], contact[1], sdate, b["dc"]))
    bl = None
    if sid is not None:
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, iid))
        bl = billings.get(pb["id"])
    if sid is not None and bl is None:
        bl = billings[pb["id"]] = x("INSERT INTO hbl_billings (batch_id, po_no, sumno, sinv, isn, date, created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                                    (pb["id"], po, str(sno), str(int(b["st"])) if b.get("st") else "", "", sdate, user, now()))
    if lines:
        for n, l in enumerate(lines, start=1):
            x("INSERT INTO hbl_lines (invoice_id, sort, code, name, unit, orig_qty, qty, price, tax, cancelled) VALUES (?,?,?,?,?,?,?,?,?,0)",
              (iid, n, l["code"], l["name"], l["unit"], l["qty"], l["qty"], l["price"], l["tax"]))
            if bl is not None:
                x("INSERT INTO hbl_billing_lines (billing_id, invoice_id, code, name, unit, qty, price, tax) VALUES (?,?,?,?,?,?,?,?)",
                  (bl, iid, l["code"], l["name"], l["unit"], l["qty"], l["price"], l["tax"]))
            item = erp_item(cust, l["code"])
            item_id = item["id"] if item else x("INSERT INTO items (code, name, description, unit, price, kind, grp, hbl_code) VALUES (?,?,?,?,?,'item','HBL',?)",
                                                (l["code"], l["name"], l["name"], l["unit"], rnd(_dec(l["price"]) * 100), l["code"]))
            # the line carries YOUR item code and name; HBL's SE code stays in the cost code (and on the HBL record lines above)
            x("""INSERT INTO invoice_lines (invoice_id, item_id, code, description, unit, ctn_qty, qty, rate, percent, amount, kind, sort)
                 VALUES (?,?,?,?,?,'',?,?,NULL,?,'item',?)""",
              (iid, item_id, item["code"] if item else l["code"], (item["name"] if item else l["name"]) or l["name"], l["unit"], l["qty"],
               rnd(_dec(l["price"]) * 100), rnd(_dec(l["qty"]) * _dec(l["price"]) * 100), n))
        if adj:
            x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', ?, NULL, ?, ?, 'item', ?)",
              (iid, "Adjustment as per the old HBL record", adj, adj, len(lines) + 1))
            sub += adj
            x("UPDATE invoices SET subtotal = ?, tax = ? WHERE id = ?", (sub, total - sub, iid))
    else:
        x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', ?, NULL, ?, ?, 'item', 1)",
          (iid, f"Supplies as per HBL PO {po}", sub, sub))
    return iid, total


def apply(cid, items, only_ok=True):
    """Creates the DC invoices; removes the summary-level invoice it replaces. Returns (converted summaries, invoices created, notes)."""
    user = g.user["id"]
    done, made, notes = 0, 0, []
    for row in plan(cid, items):
        if row["problem"] or not row["dcs"]:
            notes.append(f"Summary {row['sno']} left as it is: {row['problem'] or 'nothing to create'}.")
            continue
        old = q("SELECT * FROM invoices WHERE id = ?", (row["inv_id"],), one=True)
        cust = old["customer_id"]
        rep = q("SELECT rep_id FROM customers WHERE id = ?", (cust,), one=True)["rep_id"]
        first = row["bills"][0][0]
        sdate = first["sdate"] or old["date"]
        x("DELETE FROM invoice_lines WHERE invoice_id = ?", (old["id"],))
        x("DELETE FROM invoices WHERE id = ?", (old["id"],))
        sid = x("INSERT INTO bill_summaries (company_id, number, date, created_by, created_at) VALUES (?,?,?,?,?)", (cid, row["sno"], sdate, user, now()))
        billings, new_ids = {}, []
        for b, lines, tot in row["bills"]:
            iid, total = _create_dc(cid, cust, rep, sid, billings, row["sno"], b, lines, tot, sdate, user, notes)
            new_ids.append((iid, total))
            made += 1
        if row["paid"]:                       # the part the bank already paid: recorded as a payment, so the balance stays what you are still owed
            pid = x("""INSERT INTO payments (number, date, customer_id, amount, method, reference, notes, apply_mode, created_by, created_at, company_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (next_number("payments", "next_payment_number"), row["paid_date"] or sdate, cust, row["paid"], "Bank", f"HBL summary {row['sno']}",
                     "Received before the ERP (from the old HBL record)", "manual", user, now(), cid))
            left = row["paid"]
            for iid, total in new_ids:
                if left <= 0:
                    break
                a = min(left, total)
                x("INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)", (pid, iid, a))
                left -= a
        done += 1
    commit()
    return done, made, notes


# ---- newer summaries straight from the HBL record file (made after the MASTER file) ---------------------------------
def read_record(file_obj):
    """HBL_RECORD_*.xlsx -> ({summary no: {date, bills: [...]}}, {dc no: [item lines]})."""
    import openpyxl
    wb = openpyxl.load_workbook(file_obj, data_only=True, read_only=True)
    tabs = {w.title.strip().upper(): w for w in wb.worksheets}
    if "BRANCH SUMMARY" not in tabs or "DATA" not in tabs:
        raise ValueError("This is not the HBL record file (it needs the tabs BRANCH SUMMARY and DATA).")

    def num(v):
        try:
            return float(str(v).replace(",", "")) if v not in (None, "") else None
        except ValueError:
            return None

    def day(v):
        return v.date().isoformat() if hasattr(v, "date") else (str(v)[:10] if v else "")
    items = {}
    it = tabs["DATA"].iter_rows(values_only=True)
    ix = {str(h or "").strip().upper(): i for i, h in enumerate(next(it))}
    for r in it:
        dc, qty, price = num(r[ix["DC NO"]]), num(r[ix["QTY"]]), num(r[ix["PRICE"]])
        if dc is None or not qty or qty <= 0 or price is None:
            continue
        code_, name_ = split_cost(r[ix["SE CODE"]], r[ix["ITEM"]])
        items.setdefault(int(dc), []).append({"code": code_, "name": name_, "unit": str(r[ix["UNIT"]] or "PCS"),
                                              "qty": qty, "price": price, "tax": num(r[ix["TAX %"]]) if num(r[ix["TAX %"]]) is not None else 0.18,
                                              "person": str(r[ix["CONTACT PERSON"]] or "").strip() if "CONTACT PERSON" in ix else "",
                                              "phone": str(r[ix["PHONE"]] or "").strip() if "PHONE" in ix else ""})
    sums = {}
    it = tabs["BRANCH SUMMARY"].iter_rows(values_only=True)
    ix = {str(h or "").strip().upper(): i for i, h in enumerate(next(it))}
    for r in it:
        sno = num(r[ix["SUMMARY NO"]])
        dc = num(r[ix["DC NO."]])
        if sno is None or dc is None:
            continue
        st = num(r[ix["SALES TAX INV"]]) if "SALES TAX INV" in ix else None
        sums.setdefault(int(sno), {"date": day(r[ix["DATE"]]), "bills": []})["bills"].append(
            {"dc": int(dc), "binv": int(num(r[ix["INVOICE NO."]]) or 0) or None, "req": str(int(num(r[ix["RQ. NO."]]))) if num(r[ix["RQ. NO."]]) else str(r[ix["RQ. NO."]] or ""),
             "po": str(r[ix["P.O NO."]] or "").strip(), "bcode": str(r[ix["BR. / COST CODE"]] or "").strip(), "bname": str(r[ix["BRANCH NAME / DEPARTMENT"]] or "").strip(),
             "excl": num(r[ix["AMOUNT WITHOUT GST"]]) or 0, "net": num(r[ix["NET AMOUNT"]]) or 0, "st": st or None})
    return sums, items


def plan_new(cid, sums, items, include_older=False):
    """Summaries in the record that are not in the ERP yet and come AFTER the last summary of the old record (not in the old record, not made in the ERP,
    no DC already there). Older summaries that the old record lacks are returned separately in `older`: they may already be paid, so they are only listed."""
    out, older = [], []
    top = q("""SELECT MAX(sno) AS m FROM hbl_hist_summaries WHERE company_id = ?
               AND date >= date((SELECT MAX(date) FROM hbl_hist_summaries WHERE company_id = ?), '-60 day')""", (cid, cid), one=True)["m"] or 0     # the running series (a few odd manual numbers are far higher)
    stubs = open_summary_invoices(cid)      # a summary imported earlier as one line ("HBL summary N"): replaced by its real DC invoices
    for sno in sorted(sums):
        if q("SELECT 1 FROM hbl_hist_summaries WHERE company_id = ? AND sno = ?", (cid, sno)) or q("SELECT 1 FROM bill_summaries WHERE company_id = ? AND number = ?", (cid, sno)):
            continue
        bills = [b for b in sums[sno]["bills"]
                 if not q("SELECT 1 FROM hbl_dcs d JOIN po_batches p ON p.id = d.batch_id WHERE p.company_id = ? AND d.dc_no = ?", (cid, b["dc"]))]
        if not bills:
            continue
        row = {"sno": sno, "date": sums[sno]["date"], "pos": sorted({b["po"] for b in bills}), "dcs": len(bills), "with_items": sum(1 for b in bills if items.get(b["dc"])),
               "net": sum(rnd(_dec(b["net"]) * 100) for b in bills), "bills": bills, "stub": stubs.get(sno), "problem": ""}
        if row["stub"] and q("SELECT 1 FROM payment_allocations WHERE invoice_id = ? LIMIT 1", (row["stub"]["id"],)):
            row["problem"] = f"its one-line imported invoice {row['stub']['number']} already has a payment on it"
        (out if (sno > top or include_older) else older).append(row)
    return (out, older) if not include_older else out


def apply_new(cid, cust, sums, items, older_pick=()):
    """Creates the DC invoices (delivered + bill done, NOT submitted, nothing paid) for every new summary, and for the older ones ticked in
    older_pick. A one-line imported invoice of the same summary is removed first. Returns (summaries, invoices, notes, highest dc, highest invoice no)."""
    user = g.user["id"]
    rep = q("SELECT rep_id FROM customers WHERE id = ?", (cust,), one=True)["rep_id"]
    ns, made, notes, dc_max, inv_max = 0, 0, [], 0, 0
    new, older = plan_new(cid, sums, items)
    pick = {int(n) for n in older_pick}
    for row in new + [r for r in older if r["sno"] in pick]:
        if row["problem"]:
            notes.append(f"Summary {row['sno']} not added: {row['problem']}.")
            continue
        if row["stub"]:
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (row["stub"]["id"],))
            x("DELETE FROM invoices WHERE id = ?", (row["stub"]["id"],))
        sid = x("INSERT INTO bill_summaries (company_id, number, date, created_by, created_at) VALUES (?,?,?,?,?)", (cid, row["sno"], row["date"], user, now()))
        billings = {}
        for b in row["bills"]:
            lines = items.get(b["dc"])
            tot = rnd(_dec(b["net"]) * 100)
            who = (lines[0]["person"], lines[0]["phone"]) if lines else ("", "")
            _create_dc(cid, cust, rep, sid, billings, row["sno"], b, [{k: v for k, v in l.items() if k not in ("person", "phone")} for l in lines] if lines else None,
                       tot, row["date"], user, notes, marks=("delivered", "billed"), contact=who)
            made += 1
            dc_max, inv_max = max(dc_max, b["dc"]), max(inv_max, b["binv"] or 0)
        ns += 1
    commit()
    return ns, made, notes, dc_max, inv_max


# ---- DCs delivered but not billed yet (the rows you highlighted in the BRANCH SUMMARY tab) --------------------------
def _highlighted(cell):
    f = getattr(cell, "fill", None)
    if not f or f.fill_type != "solid":
        return False
    c = f.fgColor
    if c.type == "rgb":
        return str(c.rgb or "")[-6:].upper() not in ("FFFFFF", "000000")
    return True


def read_open(file_obj):
    """The DCs that are delivered but not billed: the rows highlighted in the BRANCH SUMMARY tab (a coloured DC cell); if nothing is highlighted, the rows whose status is
    NOT YET BILLED. Returns (bills, {dc: [item lines]}, {po: [billed dcs, billed amount]}, ignored count, how)."""
    import openpyxl
    sums, items = read_record(file_obj)
    wb = openpyxl.load_workbook(file_obj, data_only=True)
    tabs = {w.title.strip().upper(): w for w in wb.worksheets}
    ws = tabs["BRANCH SUMMARY"]
    rows = list(ws.iter_rows())
    ix = {str(c.value or "").strip().upper(): i for i, c in enumerate(rows[0])}
    for k in ("DC NO.", "P.O NO.", "NET AMOUNT"):
        if k not in ix:
            raise ValueError("The BRANCH SUMMARY tab needs the columns DC NO., P.O NO. and NET AMOUNT.")

    def num(v):
        try:
            return float(str(v).replace(",", "")) if v not in (None, "") else None
        except ValueError:
            return None
    ddate = {}
    dws = tabs["DATA"]
    di = dws.iter_rows(values_only=True)
    dx = {str(h or "").strip().upper(): i for i, h in enumerate(next(di))}
    for r in di:
        if hasattr(r[dx["DATE"]], "date") and num(r[dx["DC NO"]]) is not None:
            ddate[int(num(r[dx["DC NO"]]))] = r[dx["DATE"]].date().isoformat()
    lit, status = [], []
    billed = {}
    for r in rows[1:]:
        dc = num(r[ix["DC NO."]].value)
        if dc is None:
            continue
        v = lambda k: r[ix[k]].value if k in ix else None
        po = str(v("P.O NO.") or "").strip()
        d = v("DATE")
        b = {"dc": int(dc), "binv": int(num(v("INVOICE NO.")) or 0) or None, "req": str(int(num(v("RQ. NO.")))) if num(v("RQ. NO.")) else str(v("RQ. NO.") or ""),
             "po": po, "bcode": str(v("BR. / COST CODE") or "").strip(), "bname": str(v("BRANCH NAME / DEPARTMENT") or "").strip(),
             "excl": num(v("AMOUNT WITHOUT GST")) or 0, "net": num(v("NET AMOUNT")) or 0, "st": None,
             "date": d.date().isoformat() if hasattr(d, "date") else ddate.get(int(dc), "")}
        if _highlighted(r[ix["DC NO."]]) or any(_highlighted(c) for c in r[:3]):
            lit.append(b)
        elif str(v("STATUS") or "").strip().upper() == "NOT YET BILLED":
            status.append(b)
        elif str(v("STATUS") or "").strip().upper() == "BILLED":
            t = billed.setdefault(po, [0, 0.0])
            t[0] += 1
            t[1] += b["net"]
    if lit:
        return lit, items, billed, len(status), "highlighted"
    return status, items, billed, 0, "status"


def _unbill(inv_id):
    """Takes a DC invoice out of its summary and billing record, so it is delivered but not billed again. Returns "" or the reason it was left alone."""
    inv = q("SELECT * FROM invoices WHERE id = ?", (inv_id,), one=True)
    if q("SELECT 1 FROM payment_allocations WHERE invoice_id = ? LIMIT 1", (inv_id,)):
        return "a payment is applied to it"
    if inv["submitted_on"]:
        return "it was already submitted to the customer"
    sums = [r["summary_id"] for r in q("SELECT summary_id FROM bill_summary_invoices WHERE invoice_id = ?", (inv_id,))]
    x("DELETE FROM bill_summary_invoices WHERE invoice_id = ?", (inv_id,))
    for sid in sums:
        if not q("SELECT 1 FROM bill_summary_invoices WHERE summary_id = ? LIMIT 1", (sid,)):
            sm = q("SELECT * FROM bill_summaries WHERE id = ?", (sid,), one=True)
            if sm and sm["gst_id"]:
                x("UPDATE gst_invoices SET void = 1 WHERE id = ? AND hbl_billing_id IS NULL", (sm["gst_id"],))
            x("DELETE FROM bill_summaries WHERE id = ?", (sid,))
    bls = {r["billing_id"] for r in q("SELECT billing_id FROM hbl_billing_lines WHERE invoice_id = ?", (inv_id,))}
    x("DELETE FROM hbl_billing_lines WHERE invoice_id = ?", (inv_id,))
    for bid in bls:
        if not q("SELECT 1 FROM hbl_billing_lines WHERE billing_id = ? LIMIT 1", (bid,)):
            x("DELETE FROM hbl_billings WHERE id = ?", (bid,))
    x("UPDATE invoices SET billed_on = '', billed_by = '' WHERE id = ?", (inv_id,))
    return ""


def plan_open(cid, open_, items, billed):
    """Per PO: DCs to add as open, and DCs already in the ERP as billed that go back to open (nothing is written here)."""
    by = {}
    for b in open_:
        r = by.setdefault(b["po"], {"po": b["po"], "dcs": 0, "with_items": 0, "net": 0, "have": 0, "fix": 0, "bills": [], "fixes": []})
        ex = q("""SELECT d.invoice_id, i.billed_on FROM hbl_dcs d JOIN po_batches p ON p.id = d.batch_id JOIN invoices i ON i.id = d.invoice_id
                  WHERE p.company_id = ? AND d.dc_no = ? AND i.void = 0""", (cid, b["dc"]), one=True)
        if ex:
            if ex["billed_on"]:
                r["fix"] += 1
                r["net"] += rnd(_dec(b["net"]) * 100)
                r["fixes"].append((b, ex["invoice_id"]))
            else:
                r["have"] += 1
            continue
        r["dcs"] += 1
        r["with_items"] += 1 if items.get(b["dc"]) else 0
        r["net"] += rnd(_dec(b["net"]) * 100)
        r["bills"].append(b)
    for po, r in by.items():
        r["billed_dcs"], r["billed_net"] = billed.get(po, [0, 0.0])[0], rnd(_dec(billed.get(po, [0, 0.0])[1]) * 100)
    return sorted(by.values(), key=lambda r: r["po"])


def apply_open(cid, cust, plan, items, fallback=None):
    """New DCs are created as invoices (delivered, NOT billed, no summary, not paid); DCs that the ERP has as billed go back to open.
    Returns (made, fixed, notes, highest dc, highest invoice no)."""
    user = g.user["id"]
    rep = q("SELECT rep_id FROM customers WHERE id = ?", (cust,), one=True)["rep_id"]
    made, fixed, notes, dc_max, inv_max = 0, 0, [], 0, 0
    for row in plan:
        for b, iid in row["fixes"]:
            why = _unbill(iid)
            if why:
                notes.append(f"DC {b['dc']} left as it is: {why}.")
            else:
                fixed += 1
        for b in row["bills"]:
            lines = items.get(b["dc"])
            tot = rnd(_dec(b["net"]) * 100)
            who = (lines[0]["person"], lines[0]["phone"]) if lines else ("", "")
            _create_dc(cid, cust, rep, None, {}, None, b, [{k: v for k, v in l.items() if k not in ("person", "phone")} for l in lines] if lines else None,
                       tot, b["date"] or fallback or today(), user, notes, marks=("delivered",), contact=who)
            made += 1
            dc_max, inv_max = max(dc_max, b["dc"]), max(inv_max, b["binv"] or 0)
    commit()
    return made, fixed, notes, dc_max, inv_max


# ---- the checked 2025-2026 workbook: summaries, bills and items, with who paid and when -----------------------------
def read_year(file_obj):
    """The HBL 2025-2026 workbook (tabs BRANCH SUMMARY and DATA, as in the HBL record, plus SUBMITTED ON / PAID ON / WILL BE per bill).
    Returns (sums, items, meta): sums and items as read_record gives them; meta {summary no: {submitted, paid_on, paid}}."""
    import openpyxl
    sums, items = read_record(file_obj)
    wb = openpyxl.load_workbook(file_obj, data_only=True, read_only=True)
    ws = next((w for w in wb.worksheets if w.title.strip().upper() == "BRANCH SUMMARY"), None)
    it = ws.iter_rows(values_only=True)
    ix = {str(h or "").strip().upper(): i for i, h in enumerate(next(it))}
    for need in ("SUBMITTED ON", "PAID ON", "WILL BE"):
        if need not in ix:
            raise ValueError(f"This is not the checked HBL 2025-2026 file (the BRANCH SUMMARY tab has no {need} column).")

    def day(v):
        return v.date().isoformat() if hasattr(v, "date") else (str(v)[:10] if v else "")
    meta, left = {}, []
    for r in it:
        try:
            sno = int(float(r[ix["SUMMARY NO"]]))
        except (TypeError, ValueError):
            if r[ix["SUMMARY NO"]] not in (None, ""):     # e.g. a lettered summary '23345A': the ERP's summary numbers are plain numbers, so it is listed, not loaded
                left.append(f"Summary {r[ix['SUMMARY NO']]} (DC {r[ix['DC NO.']]}, invoice {r[ix['INVOICE NO.']]}, PO {r[ix['P.O NO.']]}) has a letter in its number and is not loaded")
            continue
        m = meta.setdefault(sno, {"submitted": day(r[ix["SUBMITTED ON"]]), "paid_on": day(r[ix["PAID ON"]]),
                                  "paid": str(r[ix["WILL BE"]] or "").strip().lower() == "paid"})
    meta["_left"] = left
    return sums, items, meta


def plan_year(cid, sums, items, meta):
    """What loading the workbook would do, summary by summary (nothing is written).
    status: new / stub (replaces the one-line import) / exists (summary already made in the ERP: its missing bills are only listed) / problem."""
    stubs = open_summary_invoices(cid)
    rows = []
    for sno in sorted(sums):
        info = meta.get(sno) or {}
        have_sum = q("SELECT id FROM bill_summaries WHERE company_id = ? AND number = ?", (cid, sno), one=True)
        bills, skipped = [], 0
        for b in sums[sno]["bills"]:
            if (q("SELECT 1 FROM hbl_dcs d JOIN po_batches p ON p.id = d.batch_id WHERE p.company_id = ? AND d.dc_no = ?", (cid, b["dc"]), one=True)
                    or (b["binv"] and q("SELECT 1 FROM invoices WHERE company_id = ? AND number = ? AND void = 0 AND notes LIKE 'HBL PO%'", (cid, b["binv"]), one=True))):
                skipped += 1
            else:
                bills.append(b)
        net = sum(rnd(_dec(b["net"]) * 100) for b in bills)
        row = {"sno": sno, "date": sums[sno]["date"], "pos": sorted({b["po"] for b in sums[sno]["bills"]}), "dcs": len(bills), "skipped": skipped,
               "with_items": sum(1 for b in bills if items.get(b["dc"])), "net": net, "bills": bills, "stub": stubs.get(sno),
               "submitted": info.get("submitted") or "", "paid_on": info.get("paid_on") or "", "paid": bool(info.get("paid")), "problem": "", "status": "new"}
        if have_sum:
            row["status"] = "exists"
            row["problem"] = "" if not bills else f"already in the ERP: {len(bills)} of its bills are not there; left alone"
            row["bills"], row["dcs"], row["net"], row["with_items"] = [], 0, 0, 0
            row["missing"] = len(bills)
        elif row["stub"]:
            row["status"] = "stub"
            row["stub"]["paid"] = q("SELECT COALESCE(SUM(a.amount), 0) AS n FROM payment_allocations a JOIN payments p ON p.id = a.payment_id WHERE a.invoice_id = ? AND p.void = 0",
                                    (row["stub"]["id"],), one=True)["n"]
            if row["stub"]["paid"] and skipped:
                row["problem"] = f"its one-line invoice {row['stub']['number']} has a payment on it and {skipped} of its bills are already in the ERP; left alone"
        if not row["bills"] and row["status"] != "exists":
            row["status"] = "skip"
        rows.append(row)
    return rows


def _spread(money, bills):
    """Puts the payments of a one-line summary on its real bills, in bill order. money {payment id: paisas}, bills [[invoice id, open]]; both are used up in place."""
    for b in bills:
        for pid in money:
            amt = min(money[pid], b[1])
            if amt > 0:
                x("INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)", (pid, b[0], amt))
                money[pid] -= amt
                b[1] -= amt


def _settle(moved, notes):
    """What is over on one replaced summary pays what is short on another one of the SAME payment. No payment amount is changed; whatever is still short or over is told."""
    for money, bills, sno in moved:
        for other, short, sno2 in moved:
            same = {pid: money[pid] for pid in money if pid in other and money[pid] > 0} if other is not money else {}
            before = sum(same.values())
            if before:
                _spread(same, short)
                money.update(same)
                used = before - sum(same.values())
                if used:
                    notes.append(f"Summary {sno}: {used / 100:,.2f} of its payment is more than its bills and now pays summary {sno2}, which was short on the same payment.")
    over = {}
    for money, bills, sno in moved:
        short = sum(b[1] for b in bills)
        if short:
            notes.append(f"Summary {sno}: {short / 100:,.2f} of its bills stays unpaid.")
        for pid, left in money.items():
            over[pid] = over.get(pid, 0) + left
    for pid, left in over.items():
        if left:
            p = q("SELECT number, date FROM payments WHERE id = ?", (pid,), one=True)
            notes.append(f"Payment {p['number']} of {p['date']}: {left / 100:,.2f} is more than its bills and stays as credit.")


def apply_year(cid, cust, rows, items, user=None, progress=None):
    """Loads the planned rows: every new bill with its items under its summary, marked delivered / billed / submitted (on the real date); a paid summary
    gets one bank payment on the day HBL paid. A one-line import of the same summary is removed first; a payment on it moves to the real bills. Returns (summaries, invoices, notes, highest dc, highest invoice no)."""
    user = user or g.user["id"]
    rep = q("SELECT rep_id FROM customers WHERE id = ?", (cust,), one=True)["rep_id"]
    ns, made, notes, dc_max, inv_max = 0, 0, [], 0, 0
    todo = [r for r in rows if r["status"] in ("new", "stub") and not r["problem"] and r["bills"]]
    moved = []
    for row in todo:
        money = {}
        if row["stub"]:
            for a in q("SELECT a.payment_id, a.amount FROM payment_allocations a JOIN payments p ON p.id = a.payment_id WHERE a.invoice_id = ? AND p.void = 0 ORDER BY p.date, p.id", (row["stub"]["id"],)):
                money[a["payment_id"]] = money.get(a["payment_id"], 0) + a["amount"]
            x("DELETE FROM payment_allocations WHERE invoice_id = ?", (row["stub"]["id"],))
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (row["stub"]["id"],))
            x("DELETE FROM invoices WHERE id = ?", (row["stub"]["id"],))
        sid = x("INSERT INTO bill_summaries (company_id, number, date, created_by, created_at) VALUES (?,?,?,?,?)", (cid, row["sno"], row["date"], user, now()))
        billings, new_ids = {}, []
        for b in row["bills"]:
            lines = items.get(b["dc"])
            tot = rnd(_dec(b["net"]) * 100)
            who = (lines[0]["person"], lines[0]["phone"]) if lines else ("", "")
            iid, total = _create_dc(cid, cust, rep, sid, billings, row["sno"], b,
                                    [{k: v for k, v in l.items() if k not in ("person", "phone")} for l in lines] if lines else None,
                                    tot, row["date"], user, notes, marks=("delivered", "billed", "submitted"), contact=who)
            if row["submitted"]:
                x("UPDATE invoices SET submitted_on = ? WHERE id = ?", (row["submitted"], iid))
            new_ids.append((iid, total))
            made += 1
            dc_max, inv_max = max(dc_max, b["dc"]), max(inv_max, b["binv"] or 0)
        if money:                         # already paid in the ERP: the same payment, now on the real bills
            bills = [[i, t] for i, t in new_ids]
            _spread(money, bills)
            moved.append((money, bills, row["sno"]))
        elif row["paid"] and new_ids:
            amt = sum(t for _, t in new_ids)
            pid = x("""INSERT INTO payments (number, date, customer_id, amount, method, reference, notes, apply_mode, created_by, created_at, company_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (next_number("payments", "next_payment_number"), row["paid_on"] or row["date"], cust, amt, "Bank", f"HBL summary {row['sno']}",
                     "Paid by HBL (from the 2025-2026 HBL file)", "manual", user, now(), cid))
            for iid, total in new_ids:
                x("INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)", (pid, iid, total))
        ns += 1
        commit()                          # one summary at a time: the others keep working and a stop half way loses nothing already loaded
        if progress:
            progress(ns, len(todo))
    _settle(moved, notes)
    commit()
    return ns, made, notes, dc_max, inv_max
