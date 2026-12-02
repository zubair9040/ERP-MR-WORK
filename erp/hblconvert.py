"""Turns the summary-level 'balance brought forward' invoices of HBL (one amount per summary) into the real thing: one invoice per DC with its
items, the PO batches, the summary links and the billing records. Needs the old record (HBL MASTER) and HBL_DC_ITEMS.xlsx."""
import re
from decimal import Decimal

from flask import g

from .companies import next_invoice_number
from .db import commit, next_number, now, q, rnd, x

TOLERANCE = 5000     # paisa: a summary whose bills differ from the old record by more than Rs 50 is left for you to check


def _dec(v):
    return Decimal(repr(float(v or 0)))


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
        out.setdefault(dc, []).append({"code": str(r[ix["SE CODE"]] or "").strip(), "name": str(r[ix["ITEM"]] or "").strip() if "ITEM" in ix else "",
                                       "unit": str(r[ix["UNIT"]] or "PCS") if "UNIT" in ix else "PCS", "qty": qty, "price": price, "tax": float(tax)})
    return out


def _total(lines):
    ex = sum(_dec(l["qty"]) * _dec(l["price"]) for l in lines)
    gst = sum(_dec(l["qty"]) * _dec(l["price"]) * _dec(l["tax"]) for l in lines)
    return rnd(ex * 100), rnd((ex + gst) * 100)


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
            total = tot
            sub = _total(lines)[0] if lines else rnd(_dec(b["excl"]) * 100)
            adj = (total - _total(lines)[1]) if lines else 0
            if lines and 0 < abs(adj) < 100:
                sub = total - (_total(lines)[1] - sub)                    # a few paisas of rounding: kept in the tax
                adj = 0
            iid = x("""INSERT INTO invoices (number, date, due_date, customer_id, rep_id, notes, tax_rate, subtotal, discount, tax, total, created_by, created_at,
                       company_id, branch_id, batch_id, ref_no, po_no, deliver_to, delivered_on, delivered_by, billed_on, billed_by, submitted_on, submitted_by)
                       VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (number, sdate, sdate, cust, rep, f"HBL PO {po} request {b['req'] or ''}", 18.0 if total > sub else 0.0, sub, total - sub, total, user, now(), cid,
                     br["id"] if br else None, pb["id"], str(b["req"] or ""), po,
                     "\n".join(v for v in (br["name"], br["address"], br["phone"]) if v) if br else str(b["bname"] or ""),
                     sdate, "Imported", sdate, "Imported", sdate, "Imported"))
            x("INSERT INTO hbl_dcs (invoice_id, batch_id, po_no, req, cc, loc, person, phone, date, dc_no) VALUES (?,?,?,?,?,?,?,?,?,?)",
              (iid, pb["id"], po, str(b["req"] or ""), code, str(b["bname"] or ""), "", "", sdate, b["dc"]))
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, iid))
            bl = billings.get(pb["id"])
            if bl is None:
                bl = billings[pb["id"]] = x("INSERT INTO hbl_billings (batch_id, po_no, sumno, sinv, isn, date, created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                                            (pb["id"], po, str(row["sno"]), str(int(b["st"])) if b["st"] else "", "", sdate, user, now()))
            if lines:
                for n, l in enumerate(lines, start=1):
                    x("INSERT INTO hbl_lines (invoice_id, sort, code, name, unit, orig_qty, qty, price, tax, cancelled) VALUES (?,?,?,?,?,?,?,?,?,0)",
                      (iid, n, l["code"], l["name"], l["unit"], l["qty"], l["qty"], l["price"], l["tax"]))
                    x("INSERT INTO hbl_billing_lines (billing_id, invoice_id, code, name, unit, qty, price, tax) VALUES (?,?,?,?,?,?,?,?)",
                      (bl, iid, l["code"], l["name"], l["unit"], l["qty"], l["price"], l["tax"]))
                    item = q("SELECT id FROM items WHERE code = ?", (l["code"],), one=True)
                    item_id = item["id"] if item else x("INSERT INTO items (code, name, description, unit, price, kind, grp, hbl_code) VALUES (?,?,?,?,?,'item','HBL',?)",
                                                        (l["code"], l["name"], l["name"], l["unit"], rnd(_dec(l["price"]) * 100), l["code"]))
                    x("""INSERT INTO invoice_lines (invoice_id, item_id, code, description, unit, ctn_qty, qty, rate, percent, amount, kind, sort)
                         VALUES (?,?,?,?,?,'',?,?,NULL,?,'item',?)""",
                      (iid, item_id, l["code"], l["name"], l["unit"], l["qty"], rnd(_dec(l["price"]) * 100), rnd(_dec(l["qty"]) * _dec(l["price"]) * 100), n))
                if adj:
                    x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', ?, NULL, ?, ?, 'item', ?)",
                      (iid, "Adjustment as per the old HBL record", adj, adj, len(lines) + 1))
                    sub += adj
                    x("UPDATE invoices SET subtotal = ?, tax = ? WHERE id = ?", (sub, total - sub, iid))
            else:
                x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', ?, NULL, ?, ?, 'item', 1)",
                  (iid, f"Supplies as per HBL PO {po}", sub, sub))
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
