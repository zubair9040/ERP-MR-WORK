"""Old bills of one customer from a checked Excel file (tabs BILLS and ITEMS): read, plan (nothing written) and load.
Every bill keeps its number, items, branch, summary and payment. Used for customers whose bills are sent and paid one by one (JS Bank)."""
import re
from datetime import date, timedelta

from .db import next_number, now, q, to_rate, x, commit
from .importer import cell, norm, to_date
from .lines import compute

MARK = "Old bill file, no"
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
BILL_COLS = {"number": "invoice no", "dc": "dc no", "date": "bill date", "delivered": "delivered on", "po": "po no", "req": "req no", "bcode": "branch code", "branch": "branch",
             "city": "city", "to": "deliver to", "person": "contact person", "phone": "contact no", "summary": "summary no", "stage": "bill status", "excl": "amount excl gst",
             "total": "amount with gst", "status": "paid / unpaid", "paid_on": "paid on", "received": "bank paid"}
# columns that may be left out: when the bill was sent to the customer (empty = the bill date) and how it was paid (Cash, empty = Bank)
MORE_COLS = {"sent": "submitted on", "how": "paid how"}
ITEM_COLS = {"number": "invoice no", "code": "item code", "name": "item", "unit": "u/m", "qty": "qty", "price": "price excl gst", "amount": "amount excl gst", "bcode": "branch code", "branch": "branch"}


def _t(v):
    if v is None:
        return ""
    return " ".join((str(int(v)) if isinstance(v, float) and v == int(v) else str(v)).split())


def _n(v):
    return float(v) if isinstance(v, (int, float)) else None


def _rows(ws, cols, more=None):
    """The rows under the heading row as dicts; the headings must be the ones of the file ("INVOICE NO", ...)."""
    pos = None
    for row in ws.iter_rows(values_only=True):
        if pos is None:
            heads = [norm(c) for c in row]
            if cols["number"] in heads:
                missing = [v.upper() for v in cols.values() if v not in heads]
                if missing:
                    raise ValueError(f"The tab {ws.title} has no column {', '.join(missing)}.")
                pos = {k: heads.index(v) for k, v in cols.items()}
                pos.update({k: heads.index(v) for k, v in (more or {}).items() if v in heads})
            continue
        if cell(row, pos["number"]) not in (None, ""):
            yield {k: cell(row, c) for k, c in pos.items()}
    if pos is None:
        raise ValueError(f"The tab {ws.title} needs the heading INVOICE NO.")


def read_file(path):
    """[bill, ...] in file order, each with its lines."""
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        tabs = {n.strip().upper(): wb[n] for n in wb.sheetnames}
        if "BILLS" not in tabs or "ITEMS" not in tabs:
            raise ValueError("The file needs the tabs BILLS and ITEMS.")
        bills, order = {}, []
        for r in _rows(tabs["BILLS"], BILL_COLS, MORE_COLS):
            b = {k: _t(r[k]) for k in ("number", "dc", "po", "req", "bcode", "branch", "city", "to", "person", "phone", "stage", "status")}
            if b["number"] in bills:
                raise ValueError(f"Invoice {b['number']} is twice in the tab BILLS.")
            b.update({k: to_date(r[k]) for k in ("date", "delivered", "paid_on")}, summary=int(r["summary"]) if _t(r["summary"]).isdigit() else None,
                     excl=_n(r["excl"]), total=_n(r["total"]), received=_n(r["received"]), paid=b["status"].lower() == "paid", lines=[],
                     sent=to_date(r.get("sent")), how="Cash" if _t(r.get("how")).lower() == "cash" else "Bank")
            if not b["date"] or b["total"] is None or b["excl"] is None:
                raise ValueError(f"Invoice {b['number']}: the date or the amount is missing in the tab BILLS.")
            if b["status"].lower() not in ("paid", "unpaid"):
                raise ValueError(f"Invoice {b['number']}: PAID / UNPAID must say Paid or Unpaid.")
            bills[b["number"]] = b
            order.append(b)
        for r in _rows(tabs["ITEMS"], ITEM_COLS):
            b = bills.get(_t(r["number"]))
            if b is None:
                raise ValueError(f"The tab ITEMS has invoice {_t(r['number'])}, which is not in the tab BILLS.")
            qty, price = _n(r["qty"]), _n(r["price"])
            if qty is None or price is None:
                qty, price = None, _n(r["amount"])
            if price is None:
                raise ValueError(f"Invoice {b['number']}: an item has no price ({_t(r['name'])}).")
            b["lines"].append({"code": _t(r["code"]).upper(), "description": _t(r["name"]), "unit": _t(r["unit"]), "qty": qty, "rate": to_rate(f"{price:.4f}"), "percent": None,
                               "kind": "item", "ctn_qty": "", "branch": (_t(r["bcode"]), _t(r["branch"]))})
    finally:
        wb.close()
    if not order:
        raise ValueError("The tab BILLS has no bills.")
    return order


def _branch_key(code, name):
    code = str(code or "").strip().lstrip("0").upper()
    return ("c", code) if code else ("n", " ".join(str(name or "").split()).upper())


def _po(v):
    """PO-JS-72147, PO JS-72147 and JS-72147 are the same PO (the PO reader keeps the bank's PO- in front, the old files do not)."""
    return re.sub(r"^P\.?O\.?[\s#:-]*", "", " ".join(str(v or "").upper().split()))


def plan(cust_id, bills):
    """What loading would do; nothing is written. Every bill gets 'what' (new / there / bad), 'as' (its number in the ERP) and 'why'."""
    co = q("SELECT company_id FROM customers WHERE id = ?", (cust_id,), one=True)["company_id"]
    have, own, loaded, same = set(), set(), set(), {}
    for r in q("SELECT number, customer_id, notes, po_no, total, void FROM invoices WHERE company_id = ?", (co,)):
        n = str(r["number"])
        have.add(n.upper())
        if r["customer_id"] != cust_id:
            continue
        m = re.match(re.escape(MARK) + r" (\S+)", r["notes"] or "")
        if m:
            loaded.add(m.group(1))
            continue
        own.add(n)
        if r["po_no"] and not r["void"]:
            same.setdefault(_po(r["po_no"]), []).append((r["total"], n))
    sums = {}                                            # summary number -> does it hold another customer's bills?
    for r in q("""SELECT s.number, i.customer_id FROM bill_summaries s LEFT JOIN bill_summary_invoices l ON l.summary_id = s.id LEFT JOIN invoices i ON i.id = l.invoice_id
                  WHERE s.company_id = ?""", (co,)):
        sums[r["number"]] = sums.get(r["number"], False) or r["customer_id"] != cust_id
    for b in bills:
        b["target"] = int(round(b["total"] * 100))
        if not b["lines"]:
            b["lines"] = [{"code": "", "description": f"Stationery items as per DC {b['dc'] or b['number']} (item list not in the file)", "unit": "", "qty": None,
                           "rate": to_rate(f"{b['excl']:.4f}"), "percent": None, "kind": "item", "ctn_qty": "", "branch": ("", "")}]
            b["no_items"] = True
        b["subtotal"] = compute(b["lines"])
        b["tax"] = b["target"] - b["subtotal"]
        expect = round(b["subtotal"] * 0.18)
        b["what"], b["as"], b["why"], b["badsum"] = "new", b["number"], "", False
        if b["number"] in loaded:
            b["what"], b["why"] = "there", "loaded before"
        elif b["number"] in own:
            b["what"], b["why"] = "there", "already in the ERP for this customer"
        elif b["po"] and any(abs(t - b["target"]) <= 200 for t, _ in same.get(_po(b["po"]), ())):
            b["what"], b["why"] = "there", f"already in the ERP as {next(n for t, n in same[_po(b['po'])] if abs(t - b['target']) <= 200)} (same PO and amount)"
        elif abs(b["tax"] - expect) > 200:
            b["what"], b["why"] = "bad", f"its items do not add up to the bill amount (difference {(b['tax'] - expect) / 100:,.2f})"
        elif b["number"].upper() in have:
            b["as"] = next((f"{b['number']}{c}" for c in LETTERS if f"{b['number']}{c}" not in have), "")
            if not b["as"]:
                b["what"], b["why"] = "bad", "every letter A-Z of this number is used"
        if b["what"] == "new":
            have.add(b["as"].upper())
            b["badsum"] = bool(b["summary"] and sums.get(b["summary"]))
    return bills


def _apart(cust_id, bills):
    """The summary numbers of the file that stay outside the series of the company: they are higher than the next number the other customers use now, so counting
    them would make the next summary of every customer jump. Empty when this customer already has summaries in the ERP, or no other customer of the company has."""
    from .billsum import next_summary_no
    co = q("SELECT company_id FROM customers WHERE id = ?", (cust_id,), one=True)["company_id"]
    nxt = next_summary_no(co)
    high = sorted({b["summary"] for b in bills if b["what"] == "new" and b["summary"] and not b["badsum"] and b["summary"] >= nxt})
    has = {r["mine"] for r in q("""SELECT DISTINCT i.customer_id = ? AS mine FROM bill_summaries s JOIN bill_summary_invoices l ON l.summary_id = s.id JOIN invoices i ON i.id = l.invoice_id
                                   WHERE s.company_id = ?""", (cust_id, co))} if high else set()
    return high if has == {0} else []


def overview(cust_id, bills):
    """The totals and lists of the preview page (plain numbers and texts, so they can be kept as JSON)."""
    from .billsum import next_summary_no
    from .companies import next_invoice_number
    from .ledger import balance
    c = q("SELECT name, company_id, opening_balance FROM customers WHERE id = ?", (cust_id,), one=True)
    new = [b for b in bills if b["what"] == "new"]
    years = {}
    for b in new:
        y = years.setdefault(b["date"][:4], [0, 0, 0, 0, 0, 0])
        for n, v in enumerate((1, b["target"], int(b["paid"]), b["target"] if b["paid"] else 0, int(not b["paid"]), 0 if b["paid"] else b["target"])):
            y[n] += v
    codes = {r["code"].strip().upper() for r in q("SELECT code FROM items WHERE TRIM(COALESCE(code, '')) != ''")}
    miss = {}
    for b in new:
        for l in b["lines"]:
            if l["code"] and l["code"] not in codes:
                miss[l["code"]] = l["description"]
    have_br = {_branch_key(r["code"], r["name"]) for r in q("SELECT code, name FROM customer_branches WHERE customer_id = ?", (cust_id,))}
    want_br = {_branch_key(*k) for b in new for k in [(b["bcode"], b["branch"])] + [l["branch"] for l in b["lines"]] if any(k)}
    short = [b for b in new if b["paid"] and b["received"] is not None and b["target"] - round(b["received"] * 100) > 200]
    unpaid = [b for b in new if not b["paid"]]
    now_ = q("SELECT COUNT(*) AS n FROM invoices WHERE customer_id = ? AND void = 0", (cust_id,), one=True)["n"]
    nums = sorted({b["summary"] for b in new if b["summary"]})
    left = sum(b["target"] for b in unpaid)
    bal = balance(cust_id)
    return {"customer": c["name"], "opening": c["opening_balance"] or 0, "now_bills": now_, "now_balance": bal, "after_balance": bal + left,
            "new": len(new), "total": sum(b["target"] for b in new), "years": [[k] + years[k] for k in sorted(years)], "unpaid": len(unpaid), "unpaid_total": left,
            "letters": len([b for b in new if b["as"] != b["number"]]), "letter_eg": [f"{b['number']} → {b['as']}" for b in new if b["as"] != b["number"]][-1:],
            "letters_unpaid": len([b for b in unpaid if b["as"] != b["number"]]),
            "apart": _apart(cust_id, bills), "sum_next": next_summary_no(c["company_id"]),
            "pays": len({(b["paid_on"] or b["date"], b["how"]) for b in new if b["paid"]}), "short": len(short), "short_total": sum(b["target"] - round(b["received"] * 100) for b in short),
            "summaries": [len(nums), nums[0], nums[-1]] if nums else [0, 0, 0], "badsum": sorted({b["summary"] for b in new if b["badsum"]}),
            "not_done": len([b for b in new if b["stage"].lower() == "not submitted"]), "branches": len(want_br - have_br), "miss": [f"{k} ({v})" for k, v in sorted(miss.items())],
            "no_items": len([b for b in new if b.get("no_items")]), "lines": sum(len(b["lines"]) for b in new),
            "next_now": next_invoice_number(c["company_id"]), "next_after": max([next_invoice_number(c["company_id"])] + [int(re.match(r"\d*", b["as"]).group() or 0) + 1 for b in new]),
            "there": [[b["number"], b["date"], b["target"], b["why"]] for b in bills if b["what"] == "there"], "bad": [[b["number"], b["date"], b["target"], b["why"]] for b in bills if b["what"] == "bad"],
            "open": [[b["number"], b["as"], b["date"], b["summary"] or "", b["branch"], b["po"], len(b["lines"]), b["target"], b["stage"]] for b in unpaid]}


def _branches(cust_id, bills):
    """{branch key: id}; a branch of the file that the customer does not have yet is added."""
    ids = {}
    for r in q("SELECT id, code, name FROM customer_branches WHERE customer_id = ? ORDER BY active DESC, id", (cust_id,)):
        ids.setdefault(_branch_key(r["code"], r["name"]), r["id"])
    for b in bills:
        for code, name, city in [(b["bcode"], b["branch"], b["city"])] + [(*l["branch"], "") for l in b["lines"]]:
            key = _branch_key(code, name)
            if (code or name) and key not in ids:
                ids[key] = x("INSERT INTO customer_branches (customer_id, code, name, city, created_at) VALUES (?,?,?,?,?)", (cust_id, code, name or code, city, now()))
    return ids


def load(cust_id, bills, user, progress=None):
    """Writes the planned new bills with their items, branch, summary and payments, all in one go (an error leaves the ERP as it was). Returns a short text."""
    c = q("SELECT company_id, rep_id, terms_days, bill_mode, recv_next FROM customers WHERE id = ?", (cust_id,), one=True)
    co, new = c["company_id"], [b for b in bills if b["what"] == "new"]
    items = {}
    for r in q("SELECT id, code FROM items WHERE TRIM(COALESCE(code, '')) != '' ORDER BY active, id DESC"):
        items[r["code"].strip().upper()] = r["id"]
    apart = _apart(cust_id, bills)
    br, sums, pays = _branches(cust_id, new), {}, {}
    for n, b in enumerate(new, start=1):
        number = int(b["as"]) if b["as"].isdigit() else b["as"]
        done, sent = b["stage"].lower() != "not submitted", b["sent"] or b["date"]
        due = b["date"] if b["paid"] else (date.fromisoformat(b["date"]) + timedelta(days=c["terms_days"] or 0)).isoformat()
        delivered = b["delivered"] or b["date"]
        iid = x("""INSERT INTO invoices (number, date, due_date, customer_id, rep_id, notes, tax_rate, subtotal, discount, tax, total, ref_no, po_no, old_dc, deliver_to, contact_person, contact_phone,
                   branch_code, branch_id, created_by, created_at, company_id, delivered_on, delivered_by, billed_on, billed_by, submitted_on, submitted_by)
                   VALUES (?,?,?,?,?,?,18,?,0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (number, b["date"], due, cust_id, c["rep_id"], f"{MARK} {b['number']}" + (f" (DC {b['dc']})" if b["dc"] else ""), b["subtotal"], b["tax"], b["target"], b["req"], b["po"], b["dc"],
                 b["to"], b["person"], b["phone"], b["bcode"], br.get(_branch_key(b["bcode"], b["branch"])) if b["bcode"] or b["branch"] else None, user, now(), co, delivered, "Imported",
                 sent if done else "", "Imported" if done else "", sent if done else "", "Imported" if done else ""))
        for s, l in enumerate(b["lines"], start=1):
            x("""INSERT INTO invoice_lines (invoice_id, item_id, code, description, unit, ctn_qty, qty, rate, percent, amount, kind, sort, branch_id) VALUES (?,?,?,?,?,'',?,?,NULL,?,'item',?,?)""",
              (iid, items.get(l["code"]) if l["code"] else None, l["code"], l["description"], l["unit"], l["qty"], l["rate"], l["amount"], s, br.get(_branch_key(*l["branch"])) if any(l["branch"]) else None))
        if b["summary"] and not b["badsum"]:
            if b["summary"] not in sums:
                old = q("SELECT id FROM bill_summaries WHERE company_id = ? AND number = ?", (co, b["summary"]), one=True)
                sums[b["summary"]] = old["id"] if old else x("INSERT INTO bill_summaries (company_id, number, date, apart, created_by, created_at) VALUES (?,?,?,?,?,?)",
                                                                         (co, b["summary"], sent, int(b["summary"] in apart), user, now()))
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sums[b["summary"]], iid))
        if b["paid"]:
            less = max(0, b["target"] - round(b["received"] * 100)) if b["received"] is not None else 0
            pays.setdefault((b["paid_on"] or b["date"], b["how"]), []).append((iid, b["target"], less))
        if progress and n % 200 == 0:
            progress(n, len(new))
    pno = next_number("payments", "next_payment_number")
    for (day, how), lst in sorted(pays.items()):             # one payment for each day the customer paid (cash apart), applied bill by bill; what was paid short is in its tax-deducted box
        pid = x("""INSERT INTO payments (number, date, customer_id, amount, wht, method, reference, notes, apply_mode, created_by, created_at, company_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pno, day, cust_id, sum(t for _, t, _w in lst), sum(w for *_, w in lst), how, "Old bill file", f"{len(lst)} bills paid on this day (from the old bill file)", "manual", user, now(), co))
        pno += 1
        for iid, t, _w in lst:
            x("INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)", (pid, iid, t))
    for r in q("SELECT id, branch_code FROM invoices WHERE customer_id = ? AND branch_id IS NULL AND TRIM(COALESCE(branch_code, '')) != ''", (cust_id,)):
        m = re.fullmatch(r"(?:DEPT|BUSINESS CODE|CODE)?[\s.:#-]*(\d{3,4})", r["branch_code"].strip().upper())          # its bills made in the ERP join the same branch in the reports
        if m and _branch_key(m.group(1), "") in br:
            x("UPDATE invoices SET branch_id = ? WHERE id = ?", (br[_branch_key(m.group(1), "")], r["id"]))
    if c["bill_mode"] == "single" and sums:                  # its own receiving pages go on after the last summary of the file
        x("UPDATE customers SET recv_next = MAX(COALESCE(recv_next, 1), ?) WHERE id = ?", (max(sums) + 1, cust_id))
    commit()
    left = [b for b in new if not b["paid"]]
    return (f"{len(new):,} bills loaded with their items: {len(new) - len(left):,} paid ({len(pays)} payments) and {len(left):,} unpaid ({sum(b['target'] for b in left) / 100:,.2f}). "
            f"{len(sums):,} summaries made.")
