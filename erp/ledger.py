"""Customer balances, open invoices (payments applied oldest-first), statements and aging."""
from datetime import date, timedelta

from .db import nice_date, q

BAL_SQL = """
  (CASE WHEN c.opening_date IS NULL OR c.opening_date <= :d THEN c.opening_balance ELSE 0 END)
  + COALESCE((SELECT SUM(total) FROM invoices i WHERE i.customer_id = c.id AND i.void = 0 AND i.date <= :d), 0)
  - COALESCE((SELECT SUM(amount) FROM payments p WHERE p.customer_id = c.id AND p.void = 0 AND p.date <= :d), 0)
  - COALESCE((SELECT SUM(total) FROM credit_notes n WHERE n.customer_id = c.id AND n.void = 0 AND n.date <= :d), 0)
"""


def customers_with_balance(as_of=None, where=" ", args=None, order="c.name COLLATE NOCASE"):
    """All customers matching `where` (SQL using alias c, named params) with a `balance` column."""
    params = {"d": as_of or "9999-12-31"}
    params.update(args or {})
    return q(f"""SELECT c.*, r.code AS rep_code, r.name AS rep_name, {BAL_SQL} AS balance
                 FROM customers c LEFT JOIN reps r ON r.id = c.rep_id
                 WHERE 1 = 1 {where} ORDER BY {order}""", params)


def balance(customer_id, as_of=None):
    row = q(f"SELECT {BAL_SQL} AS b FROM customers c WHERE c.id = :cid",
            {"d": as_of or "9999-12-31", "cid": customer_id}, one=True)
    return row["b"] if row else 0


def apply_payments(customer_id, exclude_payment=None):
    """Works out which bills each payment paid.

    Bill-wise payments (apply_mode 'manual') pay exactly the bills they were allocated to; anything
    left over stays as unapplied credit. Auto payments (FIFO) then pay the oldest open amounts first,
    starting with any opening balance.

    Returns dict: open (invoice_id -> open amount), opening_left, credit,
    applied (payment_id -> list of (invoice_id or None for opening balance, amount)).
    """
    c = q("SELECT opening_balance FROM customers WHERE id = ?", (customer_id,), one=True)
    ob = c["opening_balance"] or 0
    invs = q("SELECT id, total FROM invoices WHERE customer_id = ? AND void = 0 ORDER BY date, number", (customer_id,))
    open_ = {i["id"]: i["total"] for i in invs}
    order = [i["id"] for i in invs]
    opening_left = max(ob, 0)
    pool_credit = max(-ob, 0) + q("SELECT COALESCE(SUM(total), 0) AS s FROM credit_notes WHERE customer_id = ? AND void = 0",
                                  (customer_id,), one=True)["s"]
    credit = 0
    applied = {}
    pays = q("SELECT id, amount, apply_mode FROM payments WHERE customer_id = ? AND void = 0 AND id != ? "
             "ORDER BY date, number", (customer_id, exclude_payment or -1))
    manual_ids = [p["id"] for p in pays if p["apply_mode"] == "manual"]
    allocs = {}
    if manual_ids:
        marks = ",".join("?" * len(manual_ids))
        for a in q(f"SELECT payment_id, invoice_id, amount FROM payment_allocations WHERE payment_id IN ({marks}) ORDER BY id",
                   manual_ids):
            allocs.setdefault(a["payment_id"], []).append(a)
    for p in pays:
        if p["apply_mode"] != "manual":
            continue
        used, lst = 0, []
        for a in allocs.get(p["id"], []):
            room = opening_left if a["invoice_id"] is None else open_.get(a["invoice_id"], 0)
            amt = max(0, min(a["amount"], room, p["amount"] - used))
            if not amt:
                continue
            if a["invoice_id"] is None:
                opening_left -= amt
            else:
                open_[a["invoice_id"]] -= amt
            used += amt
            lst.append((a["invoice_id"], amt))
        applied[p["id"]] = lst
        credit += p["amount"] - used

    def fifo(amount):
        nonlocal opening_left
        lst = []
        if opening_left and amount:
            amt = min(amount, opening_left)
            opening_left -= amt
            amount -= amt
            lst.append((None, amt))
        for iid in order:
            if not amount:
                break
            if open_[iid]:
                amt = min(amount, open_[iid])
                open_[iid] -= amt
                amount -= amt
                lst.append((iid, amt))
        return lst, amount

    if pool_credit:
        _, left = fifo(pool_credit)
        credit += left
    for p in pays:
        if p["apply_mode"] == "manual":
            continue
        lst, left = fifo(p["amount"])
        applied[p["id"]] = lst
        credit += left
    return {"open": open_, "opening_left": opening_left, "credit": credit, "applied": applied}


def open_items(customer_id, exclude_payment=None):
    """Returns (open_by_invoice_id, opening_left, unapplied_credit)."""
    r = apply_payments(customer_id, exclude_payment)
    return r["open"], r["opening_left"], r["credit"]


def summary_map(invoice_ids):
    """{invoice id: 'summary no, summary no'} for the invoices that are in a bill summary (made in the ERP or from the HBL record)."""
    ids = list(invoice_ids)
    out = {}
    for k in range(0, len(ids), 500):
        part = ids[k:k + 500]
        marks = ",".join("?" * len(part))
        found = {}
        for r in q(f"SELECT bsi.invoice_id AS iid, bs.number AS n FROM bill_summary_invoices bsi JOIN bill_summaries bs ON bs.id = bsi.summary_id WHERE bsi.invoice_id IN ({marks})", part):
            found.setdefault(r["iid"], []).append(str(r["n"]))
        for r in q(f"SELECT l.invoice_id AS iid, bl.sumno AS n FROM hbl_billing_lines l JOIN hbl_billings bl ON bl.id = l.billing_id WHERE l.invoice_id IN ({marks})", part):
            if r["n"] not in (None, ""):
                found.setdefault(r["iid"], []).append(str(r["n"]))
        for iid, ns in found.items():
            out[iid] = ", ".join(dict.fromkeys(ns))
    return out


def po_req_map(invoice_ids):
    """{invoice id: (PO no, REQ no)} - the PO from the invoice (or its HBL delivery record), the request number from the
    HBL delivery record (or the invoice's ref no, where the Bank Islami import keeps it)."""
    ids = [i for i in invoice_ids if i]
    out = {}
    for k in range(0, len(ids), 500):
        part = ids[k:k + 500]
        for r in q(f"""SELECT i.id, COALESCE(NULLIF(TRIM(i.po_no), ''), NULLIF(TRIM(hd.po_no), ''), '') AS po,
                              COALESCE(NULLIF(TRIM(hd.req), ''), NULLIF(TRIM(i.ref_no), ''), '') AS req
                       FROM invoices i LEFT JOIN hbl_dcs hd ON hd.invoice_id = i.id WHERE i.id IN ({','.join('?' * len(part))})""", part):
            out[r["id"]] = (str(r["po"]), str(r["req"]))
    return out


def one_or_multiple(values):
    """'' when none, the value when all bills share it, 'Multiple' when the bills of a summary have different ones."""
    vals = list(dict.fromkeys(str(v).strip() for v in values if v not in (None, "") and str(v).strip()))
    return "" if not vals else vals[0] if len(vals) == 1 else "Multiple"


def add_po_req(lines):
    """Puts 'po' and 'req' on every invoice line (a summary line gets 'Multiple' when its bills differ)."""
    ids = [i for l in lines if l.get("type") in ("Invoice", "Summary") for i in (l.get("ids") or [l.get("id")]) if i]
    m = po_req_map(ids)
    for l in lines:
        if l.get("type") in ("Invoice", "Summary"):
            got = [m.get(i, ("", "")) for i in (l.get("ids") or [l.get("id")]) if i]
            l["po"], l["req"] = one_or_multiple(g[0] for g in got), one_or_multiple(g[1] for g in got)
    return lines


def _add_summaries(lines):
    sm = summary_map([l["id"] for l in lines if l["type"] == "Invoice" and l.get("id")])
    for l in lines:
        sn = sm.get(l.get("id")) if l["type"] == "Invoice" else None
        if sn:
            l["summary"] = sn
            l["ref"] = f"{l['ref']} · Summary {sn}"


def summary_dates(invoice_ids):
    """{invoice id: date of its bill summary} - the day the bills were put together and submitted."""
    ids = list(invoice_ids)
    out = {}
    for k in range(0, len(ids), 500):
        part = ids[k:k + 500]
        marks = ",".join("?" * len(part))
        for r in q(f"SELECT bsi.invoice_id AS iid, bs.date AS d FROM bill_summary_invoices bsi JOIN bill_summaries bs ON bs.id = bsi.summary_id WHERE bsi.invoice_id IN ({marks})", part):
            if r["d"]:
                out[r["iid"]] = max(out.get(r["iid"], ""), r["d"])
        for r in q(f"SELECT l.invoice_id AS iid, bl.date AS d FROM hbl_billing_lines l JOIN hbl_billings bl ON bl.id = l.billing_id WHERE l.invoice_id IN ({marks})", part):
            if r["d"] and r["iid"] not in out:
                out[r["iid"]] = r["d"]
    return out


def collapse_summaries(st):
    """The statement with one line per bill summary instead of one per invoice (bills in no summary stay as they are).
    The line is dated with the summary date; its amount is what is (still) owed on its bills."""
    inv = [l for l in st["lines"] if l["type"] == "Invoice" and l.get("summary")]
    if not inv:
        return st
    dates = summary_dates([l["id"] for l in inv])
    out, groups = [], {}
    for l in st["lines"]:
        sn = l.get("summary") if l["type"] == "Invoice" else None
        if not sn:
            out.append(l)
            continue
        g = groups.get(sn)
        if g is None:
            g = groups[sn] = {"date": dates.get(l["id"]) or l["date"], "type": "Summary", "ref": sn, "summary": sn, "sort": 1,
                              "debit": 0, "credit": 0, "total": 0, "bills": 0, "ids": [], "first": l["date"], "last": l["date"]}
            out.append(g)
        g["debit"] += l["debit"]
        g["total"] += l.get("total", l["debit"]) or 0
        g["bills"] += 1
        g["ids"].append(l["id"])
        g["first"], g["last"] = min(g["first"], l["date"]), max(g["last"], l["date"])
    add_po_req(list(groups.values()))
    rank = {"Opening balance": 0, "Unapplied payment": 3}
    if st.get("open_mode"):
        out.sort(key=lambda l: (rank.get(l["type"], 1), l["date"] or ""))
    else:
        out.sort(key=lambda l: (l["date"] or "", l.get("sort", 1), str(l.get("ref", ""))))
    run = st.get("brought_forward") or 0
    for l in out:
        run += l["debit"] - l["credit"]
        l["balance"] = run
    return {**st, "lines": out, "by_summary": True, "po_req": st.get("po_req") or any(l.get("po") or l.get("req") for l in out)}


def paid_by_invoice(customer_id):
    """{invoice id: {"total", "open", "pays": [{date, number, method, reference, amount, id}]}}: which payments paid each bill and when
    (worked out the same way the balance is: bill-wise payments pay their bills, the others the oldest first)."""
    r = apply_payments(customer_id)
    pays = {p["id"]: p for p in q("SELECT id, number, date, method, reference FROM payments WHERE customer_id = ? AND void = 0", (customer_id,))}
    out = {i["id"]: {"total": i["total"], "open": r["open"].get(i["id"], 0), "pays": []}
           for i in q("SELECT id, total FROM invoices WHERE customer_id = ? AND void = 0", (customer_id,))}
    for pid_, lst in r["applied"].items():
        p = pays.get(pid_)
        for iid, amt in lst:
            if p and iid in out and amt:
                out[iid]["pays"].append({"id": p["id"], "date": p["date"], "number": p["number"], "method": p["method"], "reference": p["reference"], "amount": amt})
    return out


def paid_status(invoice_ids, info):
    """Paid / part paid / unpaid for a group of bills (a summary, or one bill), with the payments that paid them (merged per payment, by date)."""
    total = opn = 0
    merged = {}
    for iid in invoice_ids:
        d = info.get(iid)
        if not d:
            continue
        total += d["total"]
        opn += d["open"]
        for p in d["pays"]:
            m = merged.setdefault(p["id"], {**p, "amount": 0, "bills": 0})
            m["amount"] += p["amount"]
            m["bills"] += 1
    pays = sorted(merged.values(), key=lambda p: (p["date"], p["number"]))
    paid = sum(p["amount"] for p in pays)
    last = pays[-1]["date"] if pays else ""
    if total <= 0:
        state, text = "none", ""
    elif opn <= 0:
        state = "paid"
        text = f"✓ {nice_date(last)}" if last else "✓ Cleared"
    elif opn < total:
        state = "part"
        text = f"Part paid · {nice_date(last)}" if last else "Part cleared"
    else:
        state, text = "unpaid", ""
    return {"state": state, "text": text, "total": total, "open": max(opn, 0), "paid": paid, "last": last, "pays": pays}


def add_paid_on(st, customer_id):
    """Puts 'paid_on' (e.g. '✓ 22-Jul-2026' or 'Part paid · 22-Jul-2026') on every bill / summary line of a statement."""
    info = paid_by_invoice(customer_id)
    for l in st["lines"]:
        if l["type"] == "Summary":
            l["paid_on"] = paid_status(l.get("ids") or [], info)["text"]
        elif l["type"] == "Invoice" and l.get("id"):
            l["paid_on"] = paid_status([l["id"]], info)["text"]
    return {**st, "paid_on": True}


def statement(customer_id, start, end):
    day_before = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
    brought_forward = balance(customer_id, day_before)
    c = q("SELECT opening_balance, opening_date FROM customers WHERE id = ?", (customer_id,), one=True)
    lines = []
    if c["opening_date"] and start <= c["opening_date"] <= end and c["opening_balance"]:
        lines.append({"date": c["opening_date"], "type": "Opening balance", "ref": "", "sort": 0,
                      "debit": max(c["opening_balance"], 0), "credit": max(-c["opening_balance"], 0)})
    for i in q("""SELECT i.id, i.number, i.date, i.due_date, i.total, i.po_no, COALESCE(co.gst_registered, 0) AS gst FROM invoices i
                  JOIN customers c ON c.id = i.customer_id LEFT JOIN companies co ON co.id = c.company_id
                  WHERE i.customer_id = ? AND i.void = 0 AND i.date BETWEEN ? AND ?""", (customer_id, start, end)):
        lines.append({"date": i["date"], "type": "Invoice", "ref": str(i["number"]), "sort": 1,
                      "debit": i["total"], "credit": 0, "due": i["due_date"], "id": i["id"]})
    for p in q("""SELECT id, number, date, amount, method, reference FROM payments
                  WHERE customer_id = ? AND void = 0 AND date BETWEEN ? AND ?""", (customer_id, start, end)):
        ref = p["method"] + (f" {p['reference']}" if p["reference"] else "")
        lines.append({"date": p["date"], "type": "Payment", "ref": ref, "sort": 2, "debit": 0,
                      "method": p["method"], "reference": p["reference"],
                      "credit": p["amount"], "id": p["id"]})
    for n in q("""SELECT id, number, date, total, invoice_ref FROM credit_notes
                  WHERE customer_id = ? AND void = 0 AND date BETWEEN ? AND ?""", (customer_id, start, end)):
        lines.append({"date": n["date"], "type": "Credit note", "ref": str(n["number"]) + (f" (inv {n['invoice_ref']})" if n["invoice_ref"] else ""),
                      "sort": 3, "debit": 0, "credit": n["total"], "id": n["id"]})
    _add_summaries(lines)
    add_po_req(lines)
    lines.sort(key=lambda l: (l["date"], l["sort"], l["ref"]))
    run = brought_forward
    for l in lines:
        run += l["debit"] - l["credit"]
        l["balance"] = run
    return {
        "start": start, "end": end, "brought_forward": brought_forward, "lines": lines, "closing": run,
        "invoiced": sum(l["debit"] for l in lines), "paid": sum(l["credit"] for l in lines),
        "po_req": any(l.get("po") or l.get("req") for l in lines),
    }


BUCKETS = ["Current", "1-30", "31-60", "61-90", "90+"]


def _bucket(days_overdue):
    if days_overdue <= 0:
        return "Current"
    if days_overdue <= 30:
        return "1-30"
    if days_overdue <= 60:
        return "31-60"
    if days_overdue <= 90:
        return "61-90"
    return "90+"


AGE_BUCKETS = ["0-30", "31-60", "61-90", "91-180", "180+"]


def _age_bucket(days):
    for hi, k in ((30, "0-30"), (60, "31-60"), (90, "61-90"), (180, "91-180")):
        if days <= hi:
            return k
    return "180+"


def customer_aging(customer_id, as_of=None, basis="due"):
    """Buckets for one customer's open amounts (unapplied credit reduces the newest bucket).
    basis 'due': days overdue (Current, 1-30 …); basis 'invoice': days since the invoice date (0-30, 31-60 …)."""
    if basis == "invoice":
        return _invoice_age(customer_id, as_of)
    as_of_d = date.fromisoformat(as_of) if as_of else date.today()
    open_by_inv, opening_left, credit = open_items(customer_id)
    b = dict.fromkeys(BUCKETS, 0)
    if opening_left:
        od = q("SELECT opening_date FROM customers WHERE id = ?", (customer_id,), one=True)["opening_date"]
        b[_bucket((as_of_d - date.fromisoformat(od)).days if od else 999)] += opening_left
    ids = [k for k, v in open_by_inv.items() if v]
    if ids:
        marks = ",".join("?" * len(ids))
        for inv in q(f"SELECT id, date, due_date FROM invoices WHERE id IN ({marks})", ids):
            due = date.fromisoformat(inv["due_date"] or inv["date"])
            b[_bucket((as_of_d - due).days)] += open_by_inv[inv["id"]]
    if credit:
        b["Current"] -= credit
    return b


def _invoice_age(customer_id, as_of=None):
    as_of_d = date.fromisoformat(as_of) if as_of else date.today()
    open_by_inv, opening_left, credit = open_items(customer_id)
    b = dict.fromkeys(AGE_BUCKETS, 0)
    if opening_left:
        od = q("SELECT opening_date FROM customers WHERE id = ?", (customer_id,), one=True)["opening_date"]
        b[_age_bucket((as_of_d - date.fromisoformat(od)).days if od else 999)] += opening_left
    ids = [k for k, v in open_by_inv.items() if v]
    if ids:
        for inv in q(f"SELECT id, date FROM invoices WHERE id IN ({','.join('?' * len(ids))})", ids):
            b[_age_bucket((as_of_d - date.fromisoformat(inv["date"])).days)] += open_by_inv[inv["id"]]
    if credit:
        b["0-30"] -= credit
    return b


def aging(where=" ", args=None, as_of=None, basis="due"):
    rows = []
    for c in customers_with_balance(None, where + " AND c.active = 1", args):
        if not c["balance"]:
            continue
        b = customer_aging(c["id"], as_of, basis)
        rows.append({"customer": c, "buckets": b, "total": sum(b.values())})
    totals = {k: sum(r["buckets"][k] for r in rows) for k in (AGE_BUCKETS if basis == "invoice" else BUCKETS)}
    return rows, totals, sum(totals.values())


def open_statement(customer_id, as_of=None):
    """'All open transactions' statement: every bill still unpaid, plus any advance."""
    open_by_inv, opening_left, credit = open_items(customer_id)
    lines = []
    c = q("SELECT opening_date FROM customers WHERE id = ?", (customer_id,), one=True)
    if opening_left:
        lines.append({"date": c["opening_date"] or "", "type": "Opening balance", "ref": "", "debit": opening_left,
                      "credit": 0})
    ids = [k for k, v in open_by_inv.items() if v]
    if ids:
        marks = ",".join("?" * len(ids))
        for i in q(f"SELECT id, number, date, due_date, total FROM invoices WHERE id IN ({marks}) ORDER BY date, number", ids):
            lines.append({"date": i["date"], "type": "Invoice", "ref": str(i["number"]), "due": i["due_date"],
                          "debit": open_by_inv[i["id"]], "credit": 0, "id": i["id"], "total": i["total"]})
    if credit:
        lines.append({"date": as_of or date.today().isoformat(), "type": "Unapplied payment", "ref": "advance",
                      "debit": 0, "credit": credit})
    _add_summaries(lines)
    add_po_req(lines)
    run = 0
    for l in lines:
        run += l["debit"] - l["credit"]
        l["balance"] = run
    return {"start": None, "end": as_of or date.today().isoformat(), "brought_forward": 0, "lines": lines,
            "closing": run, "invoiced": sum(l["debit"] for l in lines), "paid": sum(l["credit"] for l in lines),
            "open_mode": True, "po_req": any(l.get("po") or l.get("req") for l in lines)}


def _no_key(n):
    """Sorts invoice numbers like 46200 and 46200A together (numbers can be text)."""
    t = str(n)
    d = "".join(ch for ch in t if ch.isdigit())
    return (int(d) if d else 0, t)


def unpaid_bills(customer_rows, as_of=None):
    """For the 'Unpaid bills' download: one group per customer with each bill still owed (part paid ones at what is left),
    its submission (summary) date and summary number, plus any opening balance or advance, so the total is the balance."""
    from .billsum import single_customers
    single = single_customers()          # their bills stay one line each
    groups = []
    for c in customer_rows:
        open_by_inv, opening_left, credit = open_items(c["id"])
        ids = [k for k, v in open_by_inv.items() if v]
        rows = []
        if opening_left:
            cc = q("SELECT opening_date FROM customers WHERE id = ?", (c["id"],), one=True)
            rows.append({"date": cc["opening_date"] or "", "submitted": "", "number": "Opening balance", "summary": "", "amount": opening_left})
        if ids:
            sm, sd, pr = summary_map(ids), summary_dates(ids), po_req_map(ids)
            marks = ",".join("?" * len(ids))
            by_sum = {}
            for i in q(f"SELECT id, number, date, total FROM invoices WHERE id IN ({marks}) ORDER BY date, number", ids):
                owed = open_by_inv[i["id"]]
                sn = sm.get(i["id"], "")
                if sn and sn in by_sum and c["id"] not in single:                    # the bills of one summary make one line
                    g = by_sum[sn]
                    g["amount"] += owed
                    g["bills"].append(i["number"])
                    g["ids"].append(i["id"])
                    g["part"] = g["part"] or owed != i["total"]
                    g["date"], g["date_to"] = min(g["date"], i["date"]), max(g["date_to"], i["date"])
                    continue
                row = {"date": i["date"], "date_to": i["date"], "submitted": sd.get(i["id"], ""), "summary": sn, "amount": owed,
                       "bills": [i["number"]], "ids": [i["id"]], "part": owed != i["total"]}
                rows.append(row)
                if sn:
                    by_sum[sn] = row
            for r in rows:
                if "bills" in r:
                    b = r.pop("bills")
                    got = [pr.get(i, ("", "")) for i in r.pop("ids")]
                    r["po"], r["req"] = one_or_multiple(g[0] for g in got), one_or_multiple(g[1] for g in got)
                    r["number"] = (str(b[0]) if len(b) == 1 else f"{len(b)} bills ({min(b, key=_no_key)} to {max(b, key=_no_key)})") + (" (part paid)" if r.pop("part") else "")
        if credit:
            rows.append({"date": as_of or "", "submitted": "", "number": "Advance (not yet used)", "summary": "", "amount": -credit})
        if not rows:
            continue
        title = c["name"] + "".join(f"  ·  {v}" for v in (c["code"], c["city"]) if v)
        groups.append({"name": c["name"], "title": title, "rows": rows, "total": sum(r["amount"] for r in rows)})
    return groups
