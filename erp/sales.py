"""Customers, items, invoices and payments."""
import datetime
import json
import io
import re
import os
from datetime import date, timedelta
from decimal import Decimal

from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   send_file, url_for)

from . import notify
from . import wording
from .auth import can, check_customer_access, co_in, current_companies, is_rep, rep_filter, roles
from .db import commit, fmt, fmt_rate, next_number, pct_rnd, nice_date, now, parse_date, plain, q, rnd, settings, to_paisa, to_rate, rate_str, today, x
from .ledger import apply_payments, balance, customers_with_balance, open_items, statement, summary_map
from .export import table_response
from .companies import co_images, co_settings, companies, customer_company, default_company_id, get_company, hidden_fields, next_invoice_number
from .lines import compute, parse_price, parse_qty, price_text, qty_text

bp = Blueprint("sales", __name__)

METHODS = ["Cash", "Cheque", "Bank transfer", "Online", "Other"]


def _fmt():
    """PDF or picture chosen on the spot (blank = the Settings default)."""
    v = request.form.get("fmt")
    return v if v in ("pdf", "image") else None


def staff_only():
    if is_rep():
        abort(403)


def get_customer(cid):
    return check_customer_access(q("SELECT * FROM customers WHERE id = ?", (cid,), one=True))


def scoped_customer_list(active_only=True):
    where, args = rep_filter()
    if active_only:
        where += " AND c.active = 1"
    return q(f"""SELECT c.id, c.name, c.rep_id, c.terms_days, c.whatsapp, c.company_id FROM customers c
                 WHERE 1 = 1 {where} ORDER BY c.name COLLATE NOCASE""", args)


def inv_status(inv, open_amt):
    if inv["void"]:
        return "void", "Void"
    if open_amt <= 0:
        return "paid", "Paid"
    if (inv["due_date"] or inv["date"]) < today():
        return "over", "Overdue"
    if open_amt < inv["total"]:
        return "open", "Part paid"
    return "open", "Open"


# ---- customers ---------------------------------------------------------------------------
@bp.route("/customers")
def customers():
    where, args = rep_filter()
    a = request.args
    s = a.get("q", "").strip()
    if s:
        where += " AND (c.name LIKE :s OR c.code LIKE :s OR c.whatsapp LIKE :s OR c.phone LIKE :s OR c.contact LIKE :s OR c.address LIKE :s)"
        args["s"] = f"%{s}%"
    reps_sel = [int(v) for v in a.getlist("rep") if v.isdigit()]
    if reps_sel and not is_rep():
        where += f" AND c.rep_id IN ({','.join(str(v) for v in reps_sel)})"
    cities = [v for v in a.getlist("city") if v]
    if cities:
        marks = []
        for n, v in enumerate(cities):
            args[f"city{n}"] = v
            marks.append(f":city{n}")
        where += f" AND c.city IN ({','.join(marks)})"
    if not a.get("inactive"):
        where += " AND c.active = 1"
    picked = [int(v) for v in a.getlist("cust") if str(v).isdigit()]
    pick_list = q(f"SELECT c.id, c.name, c.code, c.city FROM customers c WHERE 1=1 {where} ORDER BY c.name COLLATE NOCASE", args)     # for the 'Customers' tick list
    if picked:
        where += f" AND c.id IN ({','.join(str(v) for v in picked)})"
    sort = a.get("sort", "name")
    order = {"name": "c.name COLLATE NOCASE", "name_desc": "c.name COLLATE NOCASE DESC", "code": "c.code",
             "city": "c.city COLLATE NOCASE, c.name COLLATE NOCASE"}.get(sort, "c.name COLLATE NOCASE")
    rows = customers_with_balance(None, where, args, order=order)
    if a.get("due"):
        rows = [r for r in rows if r["balance"] > 0]
    if sort in ("bal_desc", "bal_asc"):
        rows = sorted(rows, key=lambda r: r["balance"], reverse=sort == "bal_desc")
    if a.get("export") in ("unpaid_pdf", "unpaid_xlsx"):
        from .export import unpaid_bills_response
        from .ledger import unpaid_bills
        groups = unpaid_bills([r for r in rows if r["balance"] > 0], today())
        return unpaid_bills_response(a["export"].split("_")[1], groups, f"Unpaid bills as of {nice_date(today())}")
    if a.get("export") in ("xlsx", "pdf"):
        data = [[r["code"] or "", r["name"], r["city"] or "", r["contact"] or "", r["whatsapp"] or "", r["phone"] or "", r["rep_code"] or "",
                 r["balance"]] for r in rows]
        return table_response(a["export"], "Customers", ["Code", "Customer", "City", "Contact", "WhatsApp", "Phone", "Rep", "Balance"],
                              data, {7}, ["Total", "", "", "", "", "", "", sum(r["balance"] for r in rows)])
    reps = q("SELECT * FROM reps ORDER BY name")
    all_cities = [r["city"] for r in q("SELECT DISTINCT city FROM customers WHERE city != '' ORDER BY city COLLATE NOCASE")]
    filtered = bool(s or reps_sel or cities or picked or a.get("due") or a.get("inactive") or a.get("sort", "name") != "name")
    return render_template("customers.html", rows=rows, reps=reps, total=sum(r["balance"] for r in rows), all_cities=all_cities, pick_list=pick_list, picked=picked,
                           reps_sel=reps_sel, cities_sel=cities, sort=sort, filtered=filtered)


@bp.route("/customers/new", methods=["GET", "POST"])
@bp.route("/customers/<int:cid>/edit", methods=["GET", "POST"])
def customer_form(cid=None):
    staff_only()
    c = get_customer(cid) if cid else None
    reps = q("SELECT * FROM reps WHERE active = 1 OR id = ? ORDER BY name", (c["rep_id"] if c else -1,))
    if request.method == "POST":
        f = request.form
        try:
            vals = dict(
                name=f["name"].strip(), code=f.get("code", "").strip().upper(), city=f.get("city", "").strip(),
                contact=f.get("contact", "").strip(), whatsapp=f.get("whatsapp", "").strip(),
                phone=f.get("phone", "").strip(), email=f.get("email", "").strip(), address=f.get("address", "").strip(),
                ntn=f.get("ntn", "").strip()[:30], strn=f.get("strn", "").strip()[:30],
                rep_id=int(f["rep_id"]) if f.get("rep_id") else None, terms_days=int(f.get("terms_days") or 0),
                credit_limit=to_paisa(f.get("credit_limit")), opening_balance=to_paisa(f.get("opening_balance")),
                opening_date=parse_date(f.get("opening_date")), notes=f.get("notes", "").strip(),
                active=1 if f.get("active") else 0, bill_submit=1 if f.get("bill_submit") else 0, price_lock=1 if f.get("price_lock") else 0,
                bill_mode="single" if f.get("bill_mode") == "single" else "", recv_next=f.get("recv_next", type=int) or None,
                payment_mode="billwise" if f.get("payment_mode") == "billwise" else "fifo",
                statement_mode="open" if f.get("statement_mode") == "open" else "activity",
                send_by=f.get("send_by") if f.get("send_by") in ("whatsapp", "email", "both") else "whatsapp",
                company_id=f.get("company_id", type=int) or (c["company_id"] if c else default_company_id()),
            )
            if not get_company(vals["company_id"]):
                raise ValueError("Please choose the company this customer buys from.")
            if c and c["company_id"] and vals["company_id"] != c["company_id"] and q(
                    "SELECT 1 FROM invoices WHERE customer_id = ? UNION SELECT 1 FROM payments WHERE customer_id = ?", (cid, cid)):
                raise ValueError("This customer already has invoices or payments under another company, so the company can't be changed. "
                                 "Make a new customer under the other company instead.")
        except ValueError as e:
            flash(str(e), "err")
            return render_template("customer_form.html", c=c, reps=reps, f=f)
        from .db import guess_city, next_customer_code
        if not vals["code"]:
            vals["code"] = c["code"] if c and c["code"] else next_customer_code()
        if not vals["city"]:
            vals["city"] = guess_city(vals["address"])
        if q("SELECT 1 FROM customers WHERE code = ? COLLATE NOCASE AND id != ?", (vals["code"], cid or -1)):
            flash(f"Customer code {vals['code']} is already used by another customer.", "err")
            return render_template("customer_form.html", c=c, reps=reps, f=f)
        if not vals["name"]:
            flash("Name is required.", "err")
            return render_template("customer_form.html", c=c, reps=reps, f=f)
        if vals["email"] and not notify.valid_emails(vals["email"]):
            flash("That email address doesn't look right. You can put more than one, separated by commas.", "err")
            return render_template("customer_form.html", c=c, reps=reps, f=f)
        if vals["send_by"] != "whatsapp" and not vals["email"]:
            flash("Add an email address to send this customer's documents by email.", "err")
            return render_template("customer_form.html", c=c, reps=reps, f=f)
        if vals["whatsapp"] and not notify.normalize(vals["whatsapp"]):
            flash("That WhatsApp number doesn't look right. Use e.g. 0300-1234567 or +92 300 1234567.", "err")
            return render_template("customer_form.html", c=c, reps=reps, f=f)
        cols = ", ".join(f"{k} = :{k}" for k in vals)
        if c:
            x(f"UPDATE customers SET {cols} WHERE id = :id", {**vals, "id": cid})
        else:
            cid = x(f"INSERT INTO customers ({', '.join(vals)}, created_at) VALUES ({', '.join(':' + k for k in vals)}, :ca)",
                    {**vals, "ca": now()})
        commit()
        if request.args.get("popup") and not c:          # added from an invoice / order / quotation in another tab: tell that tab and close
            return render_template("party_added.html", kind="customer", pid=cid, name=vals["name"], back=url_for("sales.customer_view", cid=cid))
        flash("Customer saved.", "ok")
        return redirect(url_for("sales.customer_view", cid=cid))
    return render_template("customer_form.html", c=c, reps=reps, f={})


@bp.route("/customers/<int:cid>/prices/import", methods=["POST"])
def customer_prices_import(cid):
    """Load this customer's price list from an Excel sheet (item code + 'Rates GST exclusive'). Items not in the list yet are added."""
    from . import importer
    c = get_customer(cid)
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Choose the Excel file.", "err")
        return redirect(url_for("sales.customer_prices", cid=cid))
    rows, err = [], None
    try:
        for table in importer.read_tables(f):
            try:
                rows = importer.parse_items(table)
            except ValueError as e:
                err = err or e
                continue
            if rows:
                break
    except Exception as e:  # noqa: BLE001
        err = e
    if not rows:
        flash(f"Couldn't read prices from that file: {err or 'no rows found'}", "err")
        return redirect(url_for("sales.customer_prices", cid=cid))
    st = importer.do_import("items", rows, {"price_customer": cid})
    flash(f"{len(rows)} prices loaded for {c['name']} ({st['added']} new items added to the item list).", "ok")
    return redirect(url_for("sales.customer_prices", cid=cid))


@bp.route("/customers/<int:cid>/prices", methods=["GET", "POST"])
def customer_prices(cid):
    """This customer's own price for each item (GST firms). Saved automatically from invoices; edit or delete here."""
    c = get_customer(cid)
    if request.method == "POST" and request.form.get("do") in ("hide", "unhide"):
        ids, hide = [int(v) for v in request.form.getlist("iid") if v.isdigit()], request.form["do"] == "hide"
        for iid_ in ids:
            x("UPDATE customer_prices SET hidden = ? WHERE customer_id = ? AND item_id = ?", (int(hide), cid, iid_))
        commit()
        flash("Tick the items first." if not ids else f"{len(ids)} item(s) will not show on new invoices of {c['name']}. Old bills are not changed." if hide
              else f"{len(ids)} item(s) show on new invoices of {c['name']} again.", "ok" if ids else "err")
        return redirect(url_for("sales.customer_prices", cid=cid, **({"show": request.form["show"]} if request.form.get("show") else {})))
    if request.method == "POST" and request.form.get("do") in ("remove", "remove_items"):
        ids = [int(v) for v in request.form.getlist("iid") if v.isdigit()]
        if not ids:
            flash("Tick the items first.", "err")
        elif request.form["do"] == "remove":
            for iid_ in ids:
                x("DELETE FROM customer_prices WHERE customer_id = ? AND item_id = ?", (cid, iid_))
            commit()
            flash(f"{len(ids)} price(s) removed from {c['name']}. The items stay in the item list.", "ok")
        else:
            staff_only()
            gone, kept = _delete_items(ids)
            commit()
            flash(f"{gone} item(s) deleted from the item list." + (f" {kept} were already used on bills, so they were made inactive instead." if kept else ""), "ok")
        return redirect(url_for("sales.customer_prices", cid=cid, **({"show": request.form["show"]} if request.form.get("show") else {})))
    if request.method == "POST":
        for key, val in request.form.items():
            if key.startswith("p_") and key[2:].isdigit():
                iid_ = int(key[2:])
                try:
                    rate = to_rate(val)
                except ValueError:
                    flash(f"'{val}' is not a valid price.", "err")
                    continue
                if rate:
                    x("""INSERT INTO customer_prices (customer_id, item_id, price, updated_at) VALUES (?,?,?,?)
                         ON CONFLICT(customer_id, item_id) DO UPDATE SET price = excluded.price, updated_at = excluded.updated_at""", (cid, iid_, rate, now()))
                else:                              # price cleared: it is 0 until a new one is set; the customer's own wording stays
                    x("UPDATE customer_prices SET price = 0, updated_at = ? WHERE customer_id = ? AND item_id = ? AND price != 0", (now(), cid, iid_))
        code = request.form.get("new_code", "").strip().upper()
        if code:
            it = q("SELECT id FROM items WHERE code = ? COLLATE NOCASE AND kind = 'item'", (code,), one=True)
            try:
                rate = to_rate(request.form.get("new_price"))
            except ValueError:
                rate = 0
            if it and rate:
                x("""INSERT INTO customer_prices (customer_id, item_id, price, updated_at) VALUES (?,?,?,?)
                     ON CONFLICT(customer_id, item_id) DO UPDATE SET price = excluded.price, updated_at = excluded.updated_at""", (cid, it["id"], rate, now()))
            else:
                flash("To add a price, give an item code from your item list and a price.", "err")
        commit()
        flash("Prices saved.", "ok")
        return redirect(url_for("sales.customer_prices", cid=cid))
    show = request.args.get("show", "")
    if show == "all":           # every item of the list, with this customer's price (blank = none): tick the unwanted / 0-price ones and delete
        rows = q("""SELECT i.id, i.code, COALESCE(NULLIF(p.description, ''), i.name) AS name, i.price AS catalogue, p.price, p.updated_at, COALESCE(p.hidden, 0) AS hidden FROM items i
                    LEFT JOIN customer_prices p ON p.item_id = i.id AND p.customer_id = ?
                    WHERE i.kind = 'item' AND i.active = 1 ORDER BY i.code, i.name""", (cid,))
    else:
        rows = q("""SELECT i.id, i.code, COALESCE(NULLIF(p.description, ''), i.name) AS name, i.price AS catalogue, p.price, p.updated_at, COALESCE(p.hidden, 0) AS hidden FROM customer_prices p JOIN items i ON i.id = p.item_id
                    WHERE p.customer_id = ? AND COALESCE(p.hidden, 0) = ? ORDER BY i.code, i.name""", (cid, int(show == "old")))
    from .companies import customer_company, price_mode
    n_old = len(wording.old_items(cid))
    return render_template("customer_prices.html", c=c, n_old=n_old, rows=rows, show=show, own=price_mode(get_company(customer_company(cid))) == "customer")


@bp.route("/customers/<int:cid>")
def customer_view(cid):
    c = get_customer(cid)
    rep = q("SELECT * FROM reps WHERE id = ?", (c["rep_id"],), one=True) if c["rep_id"] else None
    tab = request.args.get("tab", "statement")
    t = date.today()
    start = parse_date(request.args.get("from")) or (t.replace(day=1) - timedelta(days=60)).replace(day=1).isoformat()
    end = parse_date(request.args.get("to")) or t.isoformat()
    open_by_inv, opening_left, credit = open_items(cid)
    invs = q("SELECT * FROM invoices WHERE customer_id = ? ORDER BY date DESC, number DESC", (cid,))
    inv_rows = []
    smap_ = summary_map([i["id"] for i in invs])
    for i in invs:
        o = open_by_inv.get(i["id"], 0)
        cls, label = inv_status(i, o)
        inv_rows.append({"i": i, "summary": smap_.get(i["id"], ""), "open": o, "cls": cls, "label": label, "sent": notify.last_sent("invoice", i["id"])})
    pays = q("SELECT * FROM payments WHERE customer_id = ? ORDER BY date DESC, number DESC", (cid,))
    branches = q("SELECT * FROM customer_branches WHERE customer_id = ? ORDER BY active DESC, name COLLATE NOCASE", (cid,))
    pos = q("SELECT * FROM po_batches WHERE customer_id = ? AND void = 0 ORDER BY date DESC, id DESC", (cid,))
    hbl_old = None
    comp = get_company(c["company_id"]) if c["company_id"] else None
    if comp and comp["hbl_customer_id"] == cid and not is_rep() and can("invoices.view"):
        tot = q("SELECT COUNT(*) AS n, SUM(net) AS net, SUM(paid_amt) AS paid FROM hbl_hist_summaries WHERE company_id = ?", (comp["id"],), one=True)
        if tot["n"]:
            hbl_old = {"n": tot["n"], "net": tot["net"] or 0, "paid": tot["paid"] or 0,
                       "unpaid": q("SELECT COUNT(*) AS n FROM hbl_hist_summaries WHERE company_id = ? AND status != 'PAID'", (comp["id"],), one=True)["n"],
                       "pays": q("""SELECT p.*, s.po AS po FROM hbl_hist_pay p LEFT JOIN hbl_hist_summaries s ON s.company_id = p.company_id AND s.sno = p.sno
                                    WHERE p.company_id = ? ORDER BY p.pay_date DESC, p.sno DESC LIMIT 12""", (comp["id"],))}
    from .ledger import paid_by_invoice, paid_status
    _pinfo = paid_by_invoice(cid)
    paid_on = {iid: paid_status([iid], _pinfo)["text"] for iid in _pinfo}
    return render_template("customer_view.html", c=c, rep=rep, tab=tab, st=statement(cid, start, end), branches=branches, pos=pos, hbl_old=hbl_old, paid_on=paid_on,
                           bal=balance(cid), inv_rows=inv_rows, pays=pays, opening_left=opening_left, credit=credit,
                           wa=notify.normalize(c["whatsapp"]) or "", presets=_period_presets(t))


def _period_presets(t):
    this_m = t.replace(day=1)
    last_m_end = this_m - timedelta(days=1)
    last_m = last_m_end.replace(day=1)
    return [("This month", this_m.isoformat(), t.isoformat()),
            ("Last month", last_m.isoformat(), last_m_end.isoformat()),
            ("Last 3 months", (this_m - timedelta(days=62)).replace(day=1).isoformat(), t.isoformat()),
            ("This year", t.replace(month=1, day=1).isoformat(), t.isoformat())]


def statement_options(src):
    """Reads the statement option boxes from a form or query string."""
    start = parse_date(src.get("from")) or date.today().replace(day=1).isoformat()
    end = parse_date(src.get("to")) or today()
    mode = src.get("mode") if src.get("mode") in ("period", "open", "balance") else "period"
    aging = src.getlist("aging") if hasattr(src, "getlist") else [src.get("aging")]
    bys = src.getlist("by_summary") if hasattr(src, "getlist") else [src.get("by_summary")]
    pon = src.getlist("paid_on") if hasattr(src, "getlist") else [src.get("paid_on")]
    opts = {"aging": (aging[-1] if aging and aging[-1] is not None else "1") == "1", "details": src.get("details") == "1",
            "by_summary": (bys[-1] if bys and bys[-1] is not None else "1") == "1",
            "paid_on": (pon[-1] if pon and pon[-1] is not None else "1") == "1"}
    return start, end, mode, opts


@bp.route("/customers/<int:cid>/statement.pdf")
def statement_pdf(cid):
    get_customer(cid)
    start, end, mode, opts = statement_options(request.args)
    return send_file(notify.statement_pdf(cid, start, end, "open" if mode == "open" else "period", opts),
                     mimetype="application/pdf")


@bp.route("/customers/<int:cid>/statement.xlsx")
def statement_xlsx(cid):
    get_customer(cid)
    start, end, mode, opts = statement_options(request.args)
    from .export import statement_xlsx as build
    c, st, aging, details = notify.statement_data(cid, start, end, "open" if mode == "open" else "period", opts)
    return build(c, st, aging, details)


@bp.route("/customers/<int:cid>/statement/send", methods=["POST"])
def statement_send(cid):
    get_customer(cid)
    start, end, mode, opts = statement_options(request.form)
    if request.form.get("channel") == "email":
        if mode == "balance":
            ok, msg = notify.email_balance(cid, request.form.get("email"))
        else:
            ok, msg = notify.email_statement(cid, start, end, request.form.get("email"), mode, opts)
    elif mode == "balance":
        ok, msg = notify.send_balance(cid, request.form.get("phone"))
    else:
        ok, msg = notify.send_statement(cid, start, end, request.form.get("phone"), mode, opts)
    flash(msg, "ok" if ok else "err")
    return redirect(url_for("sales.customer_view", cid=cid, **{"from": start, "to": end}))


@bp.route("/customers/<int:cid>/whatsapp/<what>", methods=["POST"])
def customer_whatsapp(cid, what):
    get_customer(cid)
    if what == "balance":
        ok, msg = notify.send_balance(cid, request.form.get("phone"))
    elif what == "statement":
        ok, msg = notify.send_quick_statement(cid, request.form.get("phone"))
    elif what == "email_balance":
        ok, msg = notify.email_balance(cid)
    elif what == "email_statement":
        c_ = get_customer(cid)
        start, end, mode = notify.default_period(c_)
        ok, msg = notify.email_statement(cid, start, end, None, mode)
    else:
        abort(404)
    flash(msg, "ok" if ok else "err")
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.customer_view", cid=cid))


@bp.route("/api/customer/<int:cid>/bills")
def customer_bills_api(cid):
    """Bills of this customer by number, open or not: on which summary, and when they were paid (for the bank's list of paid invoices)."""
    from .ledger import paid_by_invoice
    get_customer(cid)
    want = [v.strip().upper() for v in request.args.get("n", "").split(",") if v.strip()][:500]
    info, out = paid_by_invoice(cid), {}
    for n in want:
        r = q("""SELECT i.id, (SELECT s.number FROM bill_summary_invoices l JOIN bill_summaries s ON s.id = l.summary_id WHERE l.invoice_id = i.id) AS sno
                 FROM invoices i WHERE i.customer_id = ? AND i.void = 0 AND (CAST(i.number AS TEXT) = ? OR (CAST(i.number AS TEXT) GLOB ? || '[A-Z]')) ORDER BY LENGTH(i.number) LIMIT 1""", (cid, n, n), one=True)
        if r:
            d = info.get(r["id"]) or {"open": 0, "pays": []}
            out[n] = {"summary": r["sno"] or "", "paid": nice_date(max(p["date"] for p in d["pays"])) if d["pays"] and not d["open"] else ""}
    return jsonify(out)


@bp.route("/api/customer/<int:cid>")
def customer_api(cid):
    c = get_customer(cid)
    open_by_inv, opening_left, credit = open_items(cid, exclude_payment=request.args.get("exclude", type=int))
    open_list = []
    ids = [k for k, v in open_by_inv.items() if v]
    sums = {}
    if ids:
        for r in q(f"""SELECT bi.invoice_id, s.number, s.id,
                         COALESCE((SELECT g.prefix || g.number FROM gst_invoices g WHERE g.id = s.gst_id AND g.void = 0),
                                  (SELECT bl.sinv FROM hbl_billings bl JOIN hbl_dcs d ON d.batch_id = bl.batch_id WHERE d.invoice_id = bi.invoice_id
                                   AND bl.sumno = CAST(s.number AS TEXT) LIMIT 1), '') AS gst
                       FROM bill_summary_invoices bi JOIN bill_summaries s ON s.id = bi.summary_id
                       WHERE bi.invoice_id IN ({','.join('?' * len(ids))})""", ids):
            sums[r["invoice_id"]] = {"no": r["number"], "id": r["id"], "gst": "" if str(r["gst"]) == str(r["number"]) else (r["gst"] or "")}
    if ids:
        for i in q(f"""SELECT i.id, i.number, i.date, i.due_date, i.total, i.po_no AS inv_po, b.id AS po_id, b.po_no, b.combined_no
                        FROM invoices i LEFT JOIN po_batches b ON b.id = i.batch_id AND b.void = 0
                        WHERE i.id IN ({','.join('?' * len(ids))}) ORDER BY i.date, i.number""", ids):
            open_list.append({"id": i["id"], "number": i["number"], "inv_po": i["inv_po"] or "", "date": nice_date(i["date"]),
                              "due": nice_date(i["due_date"]), "overdue": (i["due_date"] or i["date"]) < today(),
                              "total": plain(i["total"]), "open": plain(open_by_inv[i["id"]]), "summary": None if c["bill_mode"] == "single" else sums.get(i["id"]), "recv": (sums.get(i["id"]) or {}).get("no", ""),
                              "po": ({"id": i["po_id"], "po_no": i["po_no"], "combined_no": i["combined_no"]}
                                     if i["po_id"] and i["combined_no"] else None)})
    recent = q("""SELECT * FROM (
                    SELECT 'Invoice' AS type, id, number, date, total AS amount FROM invoices WHERE customer_id = :c AND void = 0
                    UNION ALL
                    SELECT 'Payment', id, number, date, amount FROM payments WHERE customer_id = :c AND void = 0)
                  ORDER BY date DESC, number DESC LIMIT 6""", {"c": cid})
    co = get_company(c["company_id"])
    from .companies import price_mode
    mode = price_mode(co)
    prices = {str(k): rate_str(v) for k, v in wording.own_prices(cid).items()}      # 0 = no price set, or another customer's item: nothing is borrowed
    comp_prices = {str(r["item_id"]): rate_str(r["price"]) for r in q("SELECT item_id, price FROM item_company_prices WHERE company_id = ?", (co["id"],))} if co else {}
    last = q("SELECT id, number, date FROM invoices WHERE customer_id = ? AND void = 0 AND id != ? AND EXISTS "
             "(SELECT 1 FROM invoice_lines l WHERE l.invoice_id = invoices.id AND l.percent IS NOT NULL) ORDER BY date DESC, number DESC LIMIT 1",
             (cid, request.args.get("exclude_invoice", type=int) or -1), one=True)
    last_discount = None
    if last:
        pcts = [r["percent"] for r in q("SELECT percent FROM invoice_lines WHERE invoice_id = ? AND percent IS NOT NULL ORDER BY sort", (last["id"],))]
        last_discount = {"number": last["number"], "date": nice_date(last["date"]), "percents": pcts}
    mine, show = wording.own(cid), wording.offered(cid)
    descs, units = ({str(k): r[col] for k, r in mine.items() if (r[col] or "").strip()} for col in ("description", "unit"))
    return jsonify(own_items=sorted(mine if show is None else show), old_items=sorted(wording.old_items(cid)), limit_items=show is not None, descs=descs, units=units, prices=prices, company_prices=comp_prices, price_mode=mode, price_lock=bool(c["price_lock"]) and mode == "customer", last_discount=last_discount, company=({"id": co["id"], "name": co["name"], "code": co["code"], "color": co["color"], "gst": co["gst_registered"],
                             "tax": co["default_tax_rate"], "next_invoice": next_invoice_number(co["id"]), "hide": hidden_fields(co)} if co else None),
                   id=c["id"], name=c["name"], payment_mode="billwise" if c["bill_mode"] == "single" else c["payment_mode"] or "fifo", address=c["address"], phone=c["whatsapp"] or c["phone"],
                   rep_id=c["rep_id"], terms_days=c["terms_days"], whatsapp=c["whatsapp"],
                   balance=plain(balance(cid)), credit_limit=plain(c["credit_limit"]),
                   opening_open=plain(opening_left), credit=plain(credit), open_invoices=open_list,
                   branches=[{"id": b["id"], "name": b["name"], "code": b["code"], "address": b["address"], "phone": b["phone"], "type": b["branch_type"] or "", "city": b["city"] or "", "region": b["region"] or "", "contact": b["contact"] or ""}
                             for b in q("SELECT * FROM customer_branches WHERE customer_id = ? AND active = 1 ORDER BY name", (cid,))],
                   recent=[{"type": r["type"], "date": nice_date(r["date"]), "number": r["number"],
                            "amount": plain(r["amount"]),
                            "url": url_for("sales.invoice_view" if r["type"] == "Invoice" else "sales.payment_view",
                                           **({"iid": r["id"]} if r["type"] == "Invoice" else {"pid": r["id"]}))}
                           for r in recent])


@bp.route("/api/wording/<int:cid>")
def wording_api(cid):
    """For the order and quotation screens: items = {ITEM CODE: how this customer calls it and its own price}, only = the codes to offer (null = all)."""
    get_customer(cid)
    prices, show, mine = wording.own_prices(cid), wording.offered(cid), wording.own(cid)
    out, only = {}, []
    for it in q("SELECT id, code FROM items WHERE code != ''"):
        d, k = {}, it["code"].upper()
        if it["id"] in mine:
            d = {"desc": mine[it["id"]]["description"] or "", "unit": mine[it["id"]]["unit"] or ""}
        if it["id"] in prices:
            d["price"] = prices[it["id"]] / 100
        if d:
            out[k] = d
        if show is not None and it["id"] in show:
            only.append(k)
    return jsonify(items=out, only=None if show is None else only)


# ---- a new item straight from the invoice --------------------------------------------------
QUICK_UNITS = ["PCS", "PKT", "BOX", "SET", "DOZ", "REAM", "ROLL", "BOTTLE", "PAD", "CTN", "KG"]


def quick_code(name, taken):
    """A short free item code made from the name: DESK CALENDAR 2027 -> DC2027, PEN STAND -> PEST, MOUSE -> MOUSE, and -2, -3 ... when every short form is taken."""
    words = re.findall(r"[A-Z]+|[0-9]+", (name or "").upper())
    if not words:
        return ""
    tries = ["".join(w if w.isdigit() else w[:n] for w in words)[:12] for n in (1, 2, 3)]
    if sum(w.isalpha() for w in words) < 2:
        tries = [""] + ["".join(w[:8] for w in words)[:12]]
    for code in tries:
        if len(code) > 2 and not taken(code):
            return code
    n = 2
    while taken(f"{tries[-1]}-{n}"):
        n += 1
    return f"{tries[-1]}-{n}"


def _quick_code(name):
    return quick_code(name, lambda c: q("SELECT 1 FROM items WHERE code = ? COLLATE NOCASE", (c,), one=True))


@bp.route("/customers/<int:cid>/new-item", methods=["GET", "POST"])
def item_quick(cid):
    """The '+ New item' box on the invoice. GET ?name= suggests a free code. POST saves the item: in a firm with a price per customer it goes into THIS customer's
    own list only, in a firm with one price list it becomes an item of that firm. An old (hidden) item of this customer is put back in the list with the new texts."""
    from .companies import price_mode
    staff_only()
    c = get_customer(cid)
    if request.method == "GET":
        return jsonify(code=_quick_code(request.args.get("name", "")))
    f = request.form
    one = lambda k: " ".join((f.get(k) or "").split())  # noqa: E731
    name, code, unit = one("name"), one("code").upper(), one("unit").upper()[:20]
    dc = one("dc_name") or name
    bad = lambda t: (jsonify(error=t), 400)  # noqa: E731
    if not name:
        return bad("Write the item name.")
    try:
        rate = to_rate(f.get("price")) if (f.get("price") or "").strip() else 0
    except ValueError:
        return bad("The price is not a valid number.")
    if rate < 0:
        return bad("The price cannot be less than 0.")
    code = code or _quick_code(name)
    if not code:
        return bad("Write an item code.")
    co = get_company(c["company_id"])
    per_customer = price_mode(co) == "customer"
    cat = f.get("category") if f.get("category") in ITEM_CATEGORIES else ""
    it = q("SELECT * FROM items WHERE code = ? COLLATE NOCASE ORDER BY active DESC LIMIT 1", (code,), one=True)
    if per_customer:
        twin = q("""SELECT i.code FROM customer_prices p JOIN items i ON i.id = p.item_id WHERE p.customer_id = ? AND COALESCE(p.hidden, 0) = 0 AND i.active = 1
                    AND UPPER(TRIM(p.description)) = UPPER(?) AND i.id != ? LIMIT 1""", (cid, name, it["id"] if it else -1), one=True)
        if twin:
            return bad(f"{name} is already in {c['name']}'s list with the code {twin['code']}.")
        mine = q("SELECT hidden FROM customer_prices WHERE customer_id = ? AND item_id = ?", (cid, it["id"]), one=True) if it else None
        if mine and not mine["hidden"]:
            return bad(f"The code {code} is already in {c['name']}'s list. Use another code.")
        if it and it["kind"] != "item" or it and not mine and it["company_id"] not in (None, c["company_id"]):
            return bad(f"The code {code} is already used by another item ({it['name']}). Use another code, for example {_quick_code(name)}.")
        iid_ = it["id"] if it else x("INSERT INTO items (code, name, description, unit, price, kind, active, category, dc_name) VALUES (?,?,?,?,0,'item',1,?,?)", (code, name, name, unit, cat, dc))
        if it:
            x("UPDATE items SET active = 1, category = CASE WHEN COALESCE(category, '') = '' THEN ? ELSE category END WHERE id = ?", (cat, iid_))
        x("""INSERT INTO customer_prices (customer_id, item_id, price, updated_at, dc_name, description, unit, checked, hidden) VALUES (?,?,?,?,?,?,?,1,0)
             ON CONFLICT(customer_id, item_id) DO UPDATE SET price = excluded.price, updated_at = excluded.updated_at, dc_name = excluded.dc_name,
               description = excluded.description, unit = excluded.unit, checked = 1, hidden = 0""", (cid, iid_, rate, now(), dc, name, unit))
    else:
        if it:
            return bad(f"The code {code} is already used by another item ({it['name']}). Use another code, for example {_quick_code(name)}.")
        iid_ = x("INSERT INTO items (code, name, description, unit, price, kind, active, category, dc_name, company_id) VALUES (?,?,?,?,?,'item',1,?,?,?)",
                 (code, name, name, unit, rate, cat, dc, co["id"] if co else None))
    commit()
    return jsonify(id=iid_, code=(it["code"] if it else code).upper(), name=name, desc=name, unit=unit, price=rate_str(rate), kind="item", own=per_customer)


# ---- items -------------------------------------------------------------------------------
@bp.route("/items")
def items():
    """Every customer's own items: one row per customer and item. Items that no customer has, and the price list of a firm with one price for everybody, are a separate view."""
    from .auth import current_companies
    from .companies import price_mode
    a = request.args
    s = a.get("q", "").strip()
    cust_txt, cust_id, co_f = a.get("customer", "").strip(), a.get("cust", type=int), a.get("company", type=int)
    here = current_companies()
    firms = [c_ for c_ in companies() if (not here or c_["id"] in here) and (not co_f or c_["id"] == co_f)]
    fixed = [c_ for c_ in firms if price_mode(c_) != "customer"]                  # firms with one price list for all their customers
    general = a.get("view") == "general" or (a.get("view") != "own" and bool(firms) and len(fixed) == len(firms) and not (cust_id or cust_txt or a.get("todo")))
    where, args = [], {}
    if s:
        args["s"] = f"%{s}%"
    cats_sel = [c_ for c_ in a.getlist("category") if c_]
    if cats_sel:
        keys = {f"cat{n}": ("" if c_ == "(none)" else c_) for n, c_ in enumerate(cats_sel)}
        where.append(f"COALESCE(i.category, '') IN ({','.join(':' + k for k in keys)})")
        args.update(keys)
    if not a.get("inactive"):
        where.append("i.active = 1")
    iw = (" AND " + " AND ".join(where)) if where else ""
    ow, oa = item_scope("i.company_id")                  # an item added to one company stays in that company
    iw += ow
    args.update(oa)
    sw = " AND (i.name LIKE :s OR i.code LIKE :s OR i.description LIKE :s OR i.dc_name LIKE :s OR i.brand LIKE :s OR i.hbl_code LIKE :s OR i.retail_code LIKE :s OR i.stock_code LIKE :s)" if s else ""
    csw = " AND (i.code LIKE :s OR cp.description LIKE :s OR cp.dc_name LIKE :s OR cp.brand LIKE :s OR cp.cost_code LIKE :s)" if s else ""      # a customer's row is found by ITS wording
    # the separate view: items no customer has, and (only when a firm has one price for everybody) the items with a normal price
    gw = " AND (i.kind != 'item' OR NOT EXISTS (SELECT 1 FROM customer_prices z WHERE z.item_id = i.id)" + (" OR i.price > 0" if fixed else "") + ")"
    cw, ca = rep_filter()
    todo = a.get("todo") == "1" and not general          # only the rows whose wording a person still has to look at
    if general:
        rows = [dict(r) for r in q(f"""SELECT i.*, NULL AS cust_id, '' AS cust_name, i.price AS shown_price, i.hbl_code AS shown_cost, 1 AS checked,
                       COALESCE(NULLIF(i.description, ''), i.name) AS p_inv, COALESCE(NULLIF(i.dc_name, ''), NULLIF(i.description, ''), i.name) AS p_dc, i.unit AS p_unit
                       FROM items i WHERE 1 = 1 {iw}{sw}{gw} ORDER BY i.code LIMIT 3001""", args)]
    else:
        cond, cargs = "", {**args, **ca}
        if cust_id:
            cond += " AND c.id = :cid"
            cargs["cid"] = cust_id
        elif cust_txt:
            cond += " AND c.name LIKE :ct"
            cargs["ct"] = f"%{cust_txt}%"
        if co_f:
            cond += " AND c.company_id = :cof"
            cargs["cof"] = co_f
        rows = [dict(r) for r in q(f"""SELECT i.*, c.id AS cust_id, c.name AS cust_name, c.company_id AS cust_co, cp.price AS shown_price, COALESCE(cp.cost_code, '') AS shown_cost, cp.checked, cp.hidden,
                          cp.description AS p_inv, cp.dc_name AS p_dc, cp.unit AS p_unit FROM customer_prices cp JOIN items i ON i.id = cp.item_id
                   JOIN customers c ON c.id = cp.customer_id WHERE 1 = 1 {iw}{csw} {"AND cp.checked = 0" if todo else ""} {cw} {cond} ORDER BY i.code, c.name COLLATE NOCASE LIMIT 3001""", cargs)]
    rows.sort(key=lambda r: (r["kind"] != "item", (r["code"] or "").upper(), (r["cust_name"] or "").upper()))
    if a.get("sort") == "category":
        rows.sort(key=lambda r: ((r["category"] or "zzz").upper(), (r["code"] or "").upper(), (r["cust_name"] or "").upper()))
    gst = {c_["id"]: float(c_["default_tax_rate"] or 0) if c_["gst_registered"] else 0.0 for c_ in companies()}       # the GST each company adds on its bills (0 = not registered)
    base = max((gst[c_["id"]] for c_ in (fixed or firms)), default=0.0)                    # an item without a customer and without a company
    for r in rows:
        r["gst_rate"] = gst.get(r["cust_co"] or default_company_id(), 0.0) if r["cust_id"] else gst.get(r["company_id"], base)
        r["price_incl"] = rnd(Decimal(repr(r["shown_price"] or 0)) * (100 + Decimal(repr(r["gst_rate"]))) / 100)          # the price keeps 4 decimals: 508.4746 -> 600.00
    act = "" if a.get("inactive") else " AND i.active = 1"
    with_items = q(f"""SELECT c.id, c.name, COUNT(*) AS n FROM customer_prices cp JOIN items i ON i.id = cp.item_id JOIN customers c ON c.id = cp.customer_id
                       WHERE 1 = 1 {act}{ow} {cw} {"AND c.company_id = :cof" if co_f else ""} GROUP BY c.id ORDER BY c.name COLLATE NOCASE""", {**ca, **oa, **({"cof": co_f} if co_f else {})})
    n_general = q(f"SELECT COUNT(*) AS n FROM items i WHERE i.kind = 'item' {act}{ow}{gw}", oa, one=True)["n"]
    keep = {k: a.getlist(k) for k in ("q", "category", "company", "sort", "inactive") if a.get(k)}        # choosing another customer keeps the search
    n_last = len(_number_last_changes()[0]) if general and can("items.edit") else 0
    return render_template("items.html", n_last=n_last, rows=rows[:3000], kinds=ITEM_KINDS, co_f=co_f, comps=companies(), cust_id=cust_id, cust_txt=cust_txt, with_items=with_items, general=general,
                           tabs=sorted(with_items, key=lambda r: -r["n"])[:8], n_all=sum(r["n"] for r in with_items), n_general=n_general, fixed=fixed, keep=keep,
                           cats=ITEM_CATEGORIES, cats_sel=cats_sel, truncated=len(rows) > 3000,
                           filtered=bool(s or cats_sel or cust_id or cust_txt or a.get("inactive") or a.get("sort") or co_f or todo), n_todo=_n_todo(),
                           n_inactive=q("SELECT COUNT(*) AS n FROM items WHERE active = 0", one=True)["n"])


def _n_todo(cid=None):
    """How many customer rows still wait for a person to check their wording (in the companies you see; or of one customer)."""
    cw, ca = rep_filter()
    ow, oa = item_scope("i.company_id")
    return q(f"""SELECT COUNT(*) AS n FROM customer_prices cp JOIN items i ON i.id = cp.item_id JOIN customers c ON c.id = cp.customer_id
                 WHERE cp.checked = 0 AND i.active = 1 {ow} {cw}""" + (" AND c.id = :onlyc" if cid else ""), {**ca, **oa, **({"onlyc": cid} if cid else {})}, one=True)["n"]


@bp.route("/items/wording-ok", methods=["POST"])
def items_wording_ok():
    """The ticked customer rows were looked at: their wording is right."""
    n = 0
    for v in request.form.getlist("cp"):
        c_, _, i_ = v.partition("-")
        if c_.isdigit() and i_.isdigit():
            x("UPDATE customer_prices SET checked = 1 WHERE customer_id = ? AND item_id = ?", (int(c_), int(i_)))
            n += 1
    commit()
    flash(f"{n} row(s) marked OK." if n else "Tick the customers' rows first.", "ok" if n else "err")
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.items"))


@bp.route("/items/<int:item_id>/customer", methods=["GET", "POST"])
@bp.route("/items/<int:item_id>/customer/<int:cid>", methods=["GET", "POST"])
def item_customer(item_id, cid=None):
    """One item code for ONE customer: what prints on its DC and on its invoice, its price, unit, cost code and brand. Nothing of another customer is changed here."""
    it = q("SELECT * FROM items WHERE id = ? AND kind IN ('item','service')", (item_id,), one=True) or abort(404)
    f = request.form
    c = get_customer(cid) if cid else None
    row = q("SELECT * FROM customer_prices WHERE customer_id = ? AND item_id = ?", (cid, item_id), one=True) if cid else None
    if cid and not row:
        abort(404)
    cw, ca = rep_filter()
    others = q(f"""SELECT c.id, c.name, cp.checked FROM customer_prices cp JOIN customers c ON c.id = cp.customer_id WHERE cp.item_id = :it {cw} ORDER BY c.name COLLATE NOCASE""", {**ca, "it": item_id})
    names = [r["name"] for r in q(f"SELECT c.name FROM customers c WHERE c.active = 1 {cw} ORDER BY c.name COLLATE NOCASE LIMIT 2000", ca)] if not cid else []

    def page(err=None):
        if err:
            flash(err, "err")
        vals = {k: f.get(k, "") for k in ("dc_name", "description", "price", "unit", "cost_code", "brand", "customer")} if request.method == "POST" else {
            "dc_name": row["dc_name"] if row else "", "description": row["description"] if row else "", "price": (rate_str(row["price"]) if row["price"] else "") if row else "",
            "unit": row["unit"] if row else it["unit"], "cost_code": row["cost_code"] if row else "", "brand": row["brand"] if row else "", "customer": ""}
        return render_template("item_customer.html", it=it, c=c, row=row, v=vals, others=others, names=names, todo=_n_todo())
    if request.method == "GET":
        return page()
    if row and f.get("do") == "remove":
        x("DELETE FROM customer_prices WHERE customer_id = ? AND item_id = ?", (cid, item_id))
        commit()
        flash(f"{it['code']} was removed from {c['name']}'s list. Old bills are not changed.", "ok")
        return redirect(url_for("sales.items"))
    if not c:
        nm = " ".join(f.get("customer", "").split())
        c = q(f"SELECT c.* FROM customers c WHERE LOWER(TRIM(c.name)) = LOWER(:nm) {cw} ORDER BY c.active DESC LIMIT 1", {**ca, "nm": nm}, one=True) if nm else None
        if not c:
            return page("Pick the customer from the list.")
        if any(o["id"] == c["id"] for o in others):
            nm, c = c["name"], None
            return page(f"{nm} already has this item. Open its own row to change it.")
    dc, desc = " ".join(f.get("dc_name", "").split()), " ".join(f.get("description", "").split())
    if not dc or not desc:
        nm = c["name"]
        c = c if cid else None
        return page(f"Fill both boxes for {nm}: what prints on the DC and what prints on the invoice.")
    try:
        rate = to_rate(f.get("price")) if f.get("price", "").strip() else 0
    except ValueError:
        c = c if cid else None
        return page("The price is not a valid number.")
    x("""INSERT INTO customer_prices (customer_id, item_id, price, updated_at, cost_code, dc_name, description, brand, unit, checked) VALUES (?,?,?,?,?,?,?,?,?,1)
         ON CONFLICT(customer_id, item_id) DO UPDATE SET price = excluded.price, updated_at = excluded.updated_at, cost_code = excluded.cost_code, dc_name = excluded.dc_name,
           description = excluded.description, brand = excluded.brand, unit = excluded.unit, checked = 1""",
      (c["id"], item_id, rate, now(), f.get("cost_code", "").strip().upper(), dc, desc, f.get("brand", "").strip(), f.get("unit", "").strip()))
    commit()
    flash(f"{it['code']} saved for {c['name']} only.", "ok")
    if f.get("do") == "next":
        n = q(f"""SELECT cp.item_id, cp.customer_id FROM customer_prices cp JOIN items i ON i.id = cp.item_id JOIN customers c ON c.id = cp.customer_id
                  WHERE cp.checked = 0 AND i.active = 1 {cw} ORDER BY c.id != :thisc, i.code LIMIT 1""", {**ca, "thisc": c["id"]}, one=True)
        if n:
            return redirect(url_for("sales.item_customer", item_id=n["item_id"], cid=n["customer_id"]))
        flash("Every row is checked.", "ok")
    return redirect(url_for("sales.item_customer", item_id=item_id, cid=c["id"]))


def item_scope(col):
    """(' AND (col IS NULL OR col IN ticked companies)', args): items with no company are shared by all; the others show only in their own company."""
    cw, ca = co_in(col, "itco")
    if not ca:
        return " ", {}
    return f" AND ({col} IS NULL {cw.replace(' AND ', ' OR ', 1)}) ", ca


def item_groups():
    return [r["grp"] for r in q("SELECT DISTINCT grp FROM items WHERE grp != '' ORDER BY grp COLLATE NOCASE")]


@bp.route("/items/set-group", methods=["POST"])
def items_set_group():
    """Put the ticked items into a group (or take them out with an empty group)."""
    ids = [int(v) for v in request.form.getlist("iid") if v.isdigit()]
    grp = " ".join(request.form.get("grp", "").split())[:60]
    if not ids:
        flash("Tick the items first.", "err")
    else:
        x(f"UPDATE items SET grp = ? WHERE id IN ({','.join('?' * len(ids))})", [grp] + ids)
        commit()
        flash(f"{len(ids)} item(s) " + (f"put in group '{grp}'." if grp else "taken out of their group."), "ok")
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.items"))


ITEM_CATEGORIES = ["Stationery item", "Hygiene product", "Note binding", "Paper", "Crockery", "Crockery ABEP", "Medicine", "Pantry", "Shrink wrapping"]


@bp.route("/items/set-category", methods=["POST"])
def items_set_category():
    """Put the ticked items in one of the ITEM_CATEGORIES, or take them out."""
    ids = [int(v) for v in request.form.getlist("iid") if v.isdigit()]
    cat = request.form.get("category", "").strip()
    cat = cat if cat in ITEM_CATEGORIES else ""
    if not ids:
        flash("Tick the items first.", "err")
    else:
        x(f"UPDATE items SET category = ? WHERE id IN ({','.join('?' * len(ids))})", [cat] + ids)
        commit()
        flash(f"{len(ids)} item(s) " + (f"put in '{cat}'." if cat else "taken out of their category."), "ok")
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.items"))


ITEM_KINDS = {"item": "Item / product", "service": "Service or charge", "subtotal": "Sub total line",
              "discount": "Discount (percent)"}


def _item_company(f):
    """The company an item belongs to (None = shared by all companies). A new item defaults to the company ticked in the company bar."""
    v = f.get("item_company")
    if v is None:
        ids = current_companies()
        return ids[0] if len(ids) == 1 else None
    return int(v) if v.isdigit() and q("SELECT 1 FROM companies WHERE id = ?", (int(v),)) else None


def _delete_items(ids):
    """Delete the items; one already used on a bill / document is made inactive instead. Returns (deleted, made inactive)."""
    gone = kept = 0
    for iid in ids:
        used = any(q(f"SELECT 1 FROM {t} WHERE item_id = ? LIMIT 1", (iid,)) for t in ("invoice_lines", "purchase_lines", "wh_lines", "order_lines", "quote_lines"))
        if used:
            x("UPDATE items SET active = 0 WHERE id = ?", (iid,))
            kept += 1
        else:
            x("DELETE FROM customer_prices WHERE item_id = ?", (iid,))
            x("DELETE FROM item_company_prices WHERE item_id = ?", (iid,))
            x("DELETE FROM items WHERE id = ?", (iid,))
            gone += 1
    return gone, kept


@bp.route("/items/delete", methods=["POST"])
def items_delete():
    """Delete the ticked items, or every item of one company (or all items). An item already used on a bill / document is switched to inactive instead."""
    staff_only()
    f = request.form
    if f.get("scope"):
        sc = f["scope"]
        if sc == "all":
            ids = [r["id"] for r in q("SELECT id FROM items")]
        elif sc == "shared":
            ids = [r["id"] for r in q("SELECT id FROM items WHERE company_id IS NULL")]
        elif sc.isdigit():
            ids = [r["id"] for r in q("SELECT id FROM items WHERE company_id = ?", (int(sc),))]
        else:
            ids = []
        if f.get("confirm", "").strip().upper() != "DELETE":
            flash("Type DELETE in the box to delete a whole list of items.", "err")
            return redirect(url_for("sales.items"))
    else:
        ids = [int(v) for v in f.getlist("iid") if v.isdigit()]
        own = [v.split("-") for v in f.getlist("cp") if v.count("-") == 1 and all(p.isdigit() for p in v.split("-"))]
        for cu_, it_ in own:                         # a ticked customer-price row removes only that customer's price, not the item
            x("DELETE FROM customer_prices WHERE customer_id = ? AND item_id = ?", (int(cu_), int(it_)))
        if own:
            commit()
            flash(f"{len(own)} customer price(s) removed." + ("" if ids else " The items stay in the item list."), "ok")
            if not ids:
                return redirect(request.form.get("back") if request.form.get("back", "").startswith("/") and not request.form.get("back", "").startswith("//") else url_for("sales.items"))
    if not ids:
        flash("Tick the items first.", "err")
        return redirect(url_for("sales.items"))
    gone, kept = _delete_items(ids)
    commit()
    flash(f"{gone} item(s) deleted." + (f" {kept} item(s) were already used on bills or documents, so they were made inactive instead (they stay in old bills)." if kept else ""), "ok")
    return redirect(url_for("sales.items"))


@bp.route("/items/activate", methods=["POST"])
def items_activate():
    """Switch items back to active: the ticked ones, or (scope=all) every inactive item at once."""
    staff_only()
    f = request.form
    if f.get("scope") == "all":
        n = q("SELECT COUNT(*) AS n FROM items WHERE active = 0", one=True)["n"]
        x("UPDATE items SET active = 1 WHERE active = 0")
    else:
        ids = {int(v) for v in f.getlist("iid") if v.isdigit()}
        ids |= {int(v.split("-")[1]) for v in f.getlist("cp") if v.count("-") == 1 and all(p.isdigit() for p in v.split("-"))}
        if not ids:
            flash("Tick the items first.", "err")
            return _back_items()
        n = q(f"SELECT COUNT(*) AS n FROM items WHERE active = 0 AND id IN ({','.join('?' * len(ids))})", list(ids), one=True)["n"]
        x(f"UPDATE items SET active = 1 WHERE id IN ({','.join('?' * len(ids))})", list(ids))
    commit()
    flash(f"{n} item(s) are active again.", "ok")
    return _back_items()


def _back_items():
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.items"))


def _number_last_changes():
    """The descriptions of the firms with their own item list (Three Flowers) where the TF / DL number is not at the end, and those without one."""
    from .companies import price_mode
    from .tfnames import changes
    here = current_companies()
    ids = [c_["id"] for c_ in companies() if price_mode(c_) != "customer" and (not here or c_["id"] in here)]
    if not ids:
        return [], []
    return changes(q(f"SELECT id, code, name, description FROM items WHERE kind = 'item' AND company_id IN ({','.join('?' * len(ids))}) ORDER BY code", ids))


@bp.route("/items/number-last", methods=["GET", "POST"])
def items_number_last():
    """Old and new description side by side; only the ticked ones are saved."""
    staff_only()
    move, missing = _number_last_changes()
    if request.method == "POST":
        pick = set(request.form.getlist("pick"))
        n = 0
        for r in move + missing:
            if f"{r['id']}:{r['field']}" in pick:
                x(f"UPDATE items SET {r['field']} = ? WHERE id = ?", (r["new"], r["id"]))          # field is 'name' or 'description' (tfnames.changes)
                n += 1
        commit()
        flash(f"{n} description(s) saved: the item number is at the end." if n else "Nothing was ticked, so nothing was changed.", "ok" if n else "err")
        return redirect(url_for("sales.items"))
    return render_template("items_number_last.html", move=move, missing=missing)


@bp.route("/items/change-price", methods=["POST"])
def items_change_price():
    """Put the price of the ticked items up or down by a percent or a fixed amount (the normal price and each company's own price)."""
    staff_only()
    ids = [int(v) for v in request.form.getlist("iid") if v.isdigit()]
    mode, way = request.form.get("mode"), request.form.get("way")
    try:
        val = float(request.form.get("value") or 0)
    except ValueError:
        val = 0
    if not ids or val <= 0 or mode not in ("percent", "amount") or way not in ("up", "down"):
        flash("Tick the items, choose up or down, and type the percent or amount.", "err")
        return redirect(url_for("sales.items"))
    sign = 1 if way == "up" else -1

    def new(p):
        n = p * (1 + sign * val / 100) if mode == "percent" else p + sign * val * 100
        return max(0, round(n, 2))
    marks = ",".join("?" * len(ids))
    for r in q(f"SELECT id, price FROM items WHERE id IN ({marks}) AND kind IN ('item', 'service')", ids):
        x("UPDATE items SET price = ? WHERE id = ?", (new(r["price"]), r["id"]))
    for r in q(f"SELECT item_id, company_id, price FROM item_company_prices WHERE item_id IN ({marks})", ids):
        x("UPDATE item_company_prices SET price = ?, updated_at = ? WHERE item_id = ? AND company_id = ?", (new(r["price"]), now(), r["item_id"], r["company_id"]))
    commit()
    flash(f"Price of {len(ids)} item(s) put {way} by {val:g}{'%' if mode == 'percent' else ''}. Customers' own special prices were not changed.", "ok")
    return redirect(request.form.get("back") if (request.form.get("back") or "").startswith("/") and not (request.form.get("back") or "").startswith("//") else url_for("sales.items"))


@bp.route("/items/new", methods=["GET", "POST"])
@bp.route("/items/<int:item_id>/edit", methods=["GET", "POST"])
def item_form(item_id=None):
    staff_only()
    it = q("SELECT * FROM items WHERE id = ?", (item_id,), one=True) if item_id else None
    if item_id and not it:
        abort(404)
    if request.method == "POST":
        f = request.form
        kind = f.get("kind") if f.get("kind") in ITEM_KINDS else "item"
        try:
            percent = float(f.get("percent") or 0) if kind == "discount" else 0
            if kind == "discount" and percent > 0:
                percent = -percent
            vals = (f.get("code", "").strip().upper(), f["name"].strip(), f.get("description", "").strip(),
                    f.get("unit", "").strip(), to_rate(f.get("price")) if kind in ("item", "service") else 0,
                    kind, percent, 1 if f.get("active") else 0,
                    float(f.get("reorder_level") or 0), to_paisa(f.get("opening_cost")),
                    f.get("barcode", "").strip(), f.get("location", "").strip(), float(f.get("pcs_per_ctn") or 0),
                    " ".join(f.get("grp", "").split())[:60])
        except ValueError as e:
            flash(str(e) if "valid" in str(e) else "Percent, reorder level and opening quantity must be numbers.", "err")
            return render_template("item_form.html", it=it, kinds=ITEM_KINDS, groups=item_groups(), cats=ITEM_CATEGORIES, comps=companies(), cp={}, cur_co=_item_company({}) if not it else "", **_item_form_extra(item_id))
        dup = q("SELECT id FROM items WHERE code = ? AND code != '' AND id != ?", (vals[0], item_id or -1), one=True)
        if vals[-4] and q("SELECT 1 FROM items WHERE barcode = ? AND id != ?", (vals[-4], item_id or -1)):
            flash(f"Barcode {vals[-4]} is already used by another item.", "err")
            return render_template("item_form.html", it=it, kinds=ITEM_KINDS, groups=item_groups(), cats=ITEM_CATEGORIES, comps=companies(), cp={}, cur_co=_item_company({}) if not it else "", **_item_form_extra(item_id))
        cname = " ".join((f.get("for_cust") or "").split()) if not it else ""
        cust = None
        if cname:
            cust = q("SELECT id, name FROM customers WHERE LOWER(TRIM(name)) = LOWER(?) ORDER BY active DESC LIMIT 1", (cname,), one=True)
            if not cust:
                flash(f"Customer '{cname}' was not found. Pick a name from the list, or leave the customer empty for a catalog item.", "err")
                return render_template("item_form.html", it=it, kinds=ITEM_KINDS, groups=item_groups(), cats=ITEM_CATEGORIES, comps=companies(), cp={}, cur_co=_item_company({}), **_item_form_extra(item_id))
        if dup and cust and kind in ("item", "service"):
            # same code already exists (maybe made for another customer): reuse it and give THIS customer its own price
            dup_co = q("SELECT company_id FROM items WHERE id = ?", (dup["id"],), one=True)["company_id"]
            if dup_co is not None and dup_co != _item_company(f):
                x("INSERT OR IGNORE INTO item_company_prices (item_id, company_id, price, updated_at) SELECT id, company_id, price, ? FROM items WHERE id = ? AND price > 0", (now(), dup["id"]))       # the firm it came from keeps offering it
                x("UPDATE items SET company_id = NULL WHERE id = ?", (dup["id"],))
            x("""INSERT INTO customer_prices (customer_id, item_id, price, updated_at, cost_code, dc_name, description, brand) VALUES (?,?,?,?,?,?,?,?)
                 ON CONFLICT(customer_id, item_id) DO UPDATE SET price = excluded.price, cost_code = excluded.cost_code, dc_name = excluded.dc_name,
                   description = excluded.description, brand = excluded.brand, updated_at = excluded.updated_at""",
              (cust["id"], dup["id"], vals[4], now(), (f.get("hbl_code") or "").strip().upper(), " ".join((f.get("dc_name") or f.get("description") or vals[1]).split()),
               (f.get("description") or vals[1]).strip(), (f.get("brand") or "").strip()))
            x("UPDATE customer_prices SET unit = CASE WHEN ? != '' THEN ? ELSE unit END, checked = 1 WHERE customer_id = ? AND item_id = ?", (vals[3], vals[3], cust["id"], dup["id"]))
            commit()
            flash(f"Item code {vals[0]} already existed, so it was kept and {cust['name']} now has its own price for it. Other customers are not changed.", "ok")
            return redirect(url_for("sales.items"))
        if dup:
            users = [r["name"] for r in q("SELECT c.name FROM customer_prices cp JOIN customers c ON c.id = cp.customer_id WHERE cp.item_id = ? ORDER BY c.name LIMIT 5", (dup["id"],))]
            flash(f"Item code {vals[0]} is already used by another item" + (f" (own price for: {', '.join(users)})" if users else "")
                  + ". To give it to one more customer, choose that customer in 'This item is for' and save again, or open the existing item and add the customer there.", "err")
            return render_template("item_form.html", it=it, kinds=ITEM_KINDS, groups=item_groups(), cats=ITEM_CATEGORIES, comps=companies(), cp={}, cur_co=_item_company({}) if not it else "", **_item_form_extra(item_id))
        if it:
            x("""UPDATE items SET code=?, name=?, description=?, unit=?, price=?, kind=?, percent=?, active=?, reorder_level=?,
                 opening_cost=?, barcode=?, location=?, pcs_per_ctn=?, grp=? WHERE id=?""", vals + (item_id,))
            x("UPDATE items SET hbl_code = ?, category = ?, brand = ? WHERE id = ?", (f.get("hbl_code", "").strip().upper(), f.get("category") if f.get("category") in ITEM_CATEGORIES else "",
                                                                                   f.get("brand", "").strip(), item_id))
            x("UPDATE items SET company_id = ?, dc_name = ? WHERE id = ?", (_item_company(f), f.get("dc_name", "").strip(), item_id))
        else:
            cust_only = bool(cust) and kind in ("item", "service")
            new_id = x("""INSERT INTO items (code, name, description, unit, price, kind, percent, active, reorder_level,
                 opening_cost, barcode, location, pcs_per_ctn, grp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", vals[:4] + (0 if cust_only else vals[4],) + vals[5:])
            if cust_only:                                  # the typed price + cost code belong to this customer only
                x("""INSERT INTO customer_prices (customer_id, item_id, price, updated_at, cost_code, dc_name, description, brand) VALUES (?,?,?,?,?,?,?,?)""",
                  (cust["id"], new_id, vals[4], now(), (f.get("hbl_code") or "").strip().upper(), " ".join((f.get("dc_name") or f.get("description") or vals[1]).split()),
                   (f.get("description") or vals[1]).strip(), (f.get("brand") or "").strip()))
            x("UPDATE items SET hbl_code = ?, category = ?, brand = ? WHERE id = ?", ("" if cust_only else f.get("hbl_code", "").strip().upper(), f.get("category") if f.get("category") in ITEM_CATEGORIES else "",
                                                                                   f.get("brand", "").strip(), new_id))
            x("UPDATE items SET company_id = ?, dc_name = ? WHERE id = ?", (_item_company(f), f.get("dc_name", "").strip(), new_id))
        iid_now = item_id or new_id
        if "retail_code" in f:                         # the codes of the same item in the retail list and in the old stock software (only for finding it)
            x("UPDATE items SET retail_code = ?, stock_code = ? WHERE id = ?", (" ".join(f["retail_code"].split()).upper(), " ".join(f.get("stock_code", "").split()).upper(), iid_now))
        from .companies import price_mode
        own_co = q("SELECT company_id FROM items WHERE id = ?", (iid_now,), one=True)["company_id"]
        for co_ in companies():                        # this item's price for each company (blank = the normal price above)
            raw = (f.get(f"cp_{co_['id']}") or "").strip()
            try:
                rate = to_rate(raw) if raw else 0
            except ValueError:
                rate = 0
            if rate and co_["id"] == own_co and price_mode(co_) == "catalogue":        # the firm the item belongs to has ONE price: the bill and the warehouse read the same one
                x("UPDATE items SET price = ? WHERE id = ?", (rate, iid_now))
                x("DELETE FROM item_company_prices WHERE item_id = ? AND company_id = ?", (iid_now, own_co))
            elif rate:
                x("""INSERT INTO item_company_prices (item_id, company_id, price, updated_at) VALUES (?,?,?,?)
                     ON CONFLICT(item_id, company_id) DO UPDATE SET price = excluded.price, updated_at = excluded.updated_at""", (iid_now, co_["id"], rate, now()))
            else:
                x("DELETE FROM item_company_prices WHERE item_id = ? AND company_id = ?", (iid_now, co_["id"]))
        commit()
        flash("Item saved.", "ok")
        return redirect(url_for("sales.items"))
    return render_template("item_form.html", it=it, kinds=ITEM_KINDS, groups=item_groups(), cats=ITEM_CATEGORIES, comps=companies(), cur_co=_item_company({}) if not it else "",
                           cp={r["company_id"]: r["price"] for r in q("SELECT company_id, price FROM item_company_prices WHERE item_id = ?", (item_id,))} if item_id else {},
                           **_item_form_extra(item_id))


def _item_form_extra(item_id):
    rows = q("""SELECT cp.customer_id, cp.price, cp.dc_name, cp.description, cp.checked, c.name FROM customer_prices cp JOIN customers c ON c.id = cp.customer_id
                WHERE cp.item_id = ? ORDER BY c.name COLLATE NOCASE""", (item_id,)) if item_id else []
    return {"cust_prices": rows, "cust_names": [r["name"] for r in q("SELECT name FROM customers WHERE active = 1 ORDER BY name COLLATE NOCASE LIMIT 2000")]}


# ---- invoices ----------------------------------------------------------------------------
# Everything an invoice can be found by (used by the Invoices tab, All transactions and the top search box)
# Invoice ids that match a typed text on any field: each source table is scanned once (fast), instead of building one long text per invoice
INV_IDS = """(SELECT id FROM invoices WHERE (COALESCE(po_no,'') || ' ' || COALESCE(ref_no,'') || ' ' || COALESCE(notes,'') || ' ' || COALESCE(deliver_to,'') || ' ' ||
    COALESCE(contact_person,'') || ' ' || COALESCE(contact_phone,'') || ' ' || COALESCE(courier,'') || ' ' || COALESCE(tracking_no,'') || ' ' ||
    COALESCE(bilti_no,'') || ' ' || COALESCE(via,'') || ' ' || COALESCE(customer_message,'') || ' ' || COALESCE(old_dc,'')) LIKE {p}
  UNION SELECT invoice_id FROM hbl_dcs WHERE (COALESCE(req,'') || ' ' || COALESCE(dc_no,'') || ' ' || COALESCE(cc,'') || ' ' || COALESCE(loc,'') || ' ' || COALESCE(person,'') || ' ' || COALESCE(phone,'')) LIKE {p}
  UNION SELECT l.invoice_id FROM bill_summary_invoices l JOIN bill_summaries bs ON bs.id = l.summary_id WHERE CAST(bs.number AS TEXT) LIKE {p}
  UNION SELECT hl.invoice_id FROM hbl_billing_lines hl JOIN hbl_billings bl ON bl.id = hl.billing_id WHERE (bl.sumno || ' ' || bl.sinv) LIKE {p}
  UNION SELECT gl.invoice_id FROM gst_invoice_links gl JOIN gst_invoices g ON g.id = gl.gst_id WHERE (COALESCE(g.prefix,'') || g.number) LIKE {p}
  UNION SELECT invoice_id FROM invoice_lines WHERE description LIKE {p} OR code LIKE {p})"""
PAY_HAY = """(COALESCE({a}.reference,'') || ' ' || COALESCE({a}.notes,'') || ' ' || COALESCE({a}.method,'') || ' ' || {a}.date || ' ' ||
  COALESCE((SELECT group_concat(CAST(ai.number AS TEXT) || ' ' || COALESCE(ai.po_no,'') || ' ' || COALESCE(ai.ref_no,'') || ' summary ' || COALESCE((SELECT group_concat(bs.number, ' ') FROM bill_summary_invoices bsi JOIN bill_summaries bs ON bs.id = bsi.summary_id WHERE bsi.invoice_id = ai.id), ''), ' ') FROM payment_allocations pa JOIN invoices ai ON ai.id = pa.invoice_id WHERE pa.payment_id = {a}.id), ''))"""


def _amount_arg(text):
    """A typed number as paisa to match an amount exactly, or -1."""
    try:
        v = to_paisa(str(text).replace(",", ""))
        return v if v else -1
    except Exception:  # noqa: BLE001
        return -1


@bp.route("/invoices")
def invoices():
    where, args = rep_filter()
    a = request.args
    if a.get("q"):
        where += (" AND (c.name LIKE :s OR CAST(i.number AS TEXT) LIKE :s OR i.total = :amt OR i.subtotal = :amt OR i.id IN " + INV_IDS.format(p=":s") + ")")
        args.update(s=f"%{a['q'].strip()}%", amt=_amount_arg(a["q"]))
    if a.get("customer"):
        where += " AND c.name LIKE :cust"
        args["cust"] = f"%{a['customer'].strip()}%"
    if a.get("rep", type=int) and not is_rep():
        where += " AND i.rep_id = :rep"
        args["rep"] = a.get("rep", type=int)
    if a.get("po"):
        where += " AND i.po_no = :po"
        args["po"] = a["po"].strip()
    if a.get("corp"):
        where += " AND c.bill_submit = 1"
    if a.get("bill") == "none":
        where += " AND i.billed_on = '' AND i.submitted_on = '' AND i.void = 0"
    elif a.get("bill") == "done":
        where += " AND i.billed_on != '' AND i.submitted_on = ''"
    elif a.get("bill") == "submitted":
        where += " AND i.submitted_on != ''"
    if a.get("submitted") == "yes":
        where += " AND i.submitted_on != ''"
    elif a.get("submitted") == "no":
        where += " AND i.submitted_on = '' AND i.void = 0"
    if a.get("dispatch") == "no":
        where += " AND i.dispatched_on = '' AND i.delivered_on = '' AND i.void = 0"
    if a.get("delivered") == "yes":
        where += " AND i.delivered_on != ''"
    elif a.get("delivered") == "no":
        where += " AND i.delivered_on = '' AND i.void = 0"
    if a.get("summary") == "none":            # not on any summary yet (the ones to make a summary of)
        where += f" AND i.void = 0 AND {NO_SUMMARY_SQL}"
    elif a.get("summary") == "yes":
        where += f" AND NOT {NO_SUMMARY_SQL}"
    if (a.get("sumno") or "").strip():
        sn = a["sumno"].strip()
        where += """ AND (i.id IN (SELECT l.invoice_id FROM bill_summary_invoices l JOIN bill_summaries bs ON bs.id = l.summary_id WHERE CAST(bs.number AS TEXT) = :sumno)
                     OR i.id IN (SELECT hl.invoice_id FROM hbl_billing_lines hl JOIN hbl_billings bl ON bl.id = hl.billing_id WHERE TRIM(bl.sumno) = :sumno))"""
        args["sumno"] = sn
    if a.get("btype") in ("Conventional", "Islamic"):
        where += f" AND {BTYPE_SQL} = :btype"
        args["btype"] = a["btype"]
    elif a.get("btype") == "none":
        where += f" AND {BTYPE_SQL} = ''"
    if parse_date(a.get("from")):
        where += " AND i.date >= :from"
        args["from"] = a["from"]
    if parse_date(a.get("to")):
        where += " AND i.date <= :to"
        args["to"] = a["to"]
    # the 500 rows to show are picked first (cheap), and only those get their summary number etc. (that is what keeps a 100,000-invoice list fast)
    rows = q(f"""SELECT i.*, c.name AS customer, r.code AS rep_code, hd.dc_no AS hbl_dc, hd.po_no AS hbl_po, {BTYPE_SQL} AS btype,
                 COALESCE(NULLIF(hd.req, ''), i.ref_no, '') AS req_no, COALESCE(NULLIF(hd.cc, ''), NULLIF(i.branch_code, ''), br.code, '') AS br_code,
                 COALESCE(NULLIF(i.deliver_to, ''), NULLIF(hd.loc, ''), TRIM(COALESCE(br.name, '') || ' ' || COALESCE(br.address, '')), '') AS addr,
                 (SELECT bs.id FROM bill_summary_invoices bsi JOIN bill_summaries bs ON bs.id = bsi.summary_id WHERE bsi.invoice_id = i.id ORDER BY bs.id DESC LIMIT 1) AS summary_id,
                 COALESCE((SELECT bs.number FROM bill_summary_invoices bsi JOIN bill_summaries bs ON bs.id = bsi.summary_id WHERE bsi.invoice_id = i.id ORDER BY bs.id DESC LIMIT 1),
                          (SELECT CAST(bl.sumno AS INTEGER) FROM hbl_billing_lines l JOIN hbl_billings bl ON bl.id = l.billing_id WHERE l.invoice_id = i.id ORDER BY bl.id DESC LIMIT 1)) AS summary_no
                 FROM (SELECT i.* FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE 1 = 1 {where} ORDER BY i.date DESC, i.number DESC LIMIT 500) i
                 JOIN customers c ON c.id = i.customer_id LEFT JOIN reps r ON r.id = i.rep_id LEFT JOIN hbl_dcs hd ON hd.invoice_id = i.id
                 LEFT JOIN customer_branches br ON br.id = i.branch_id
                 ORDER BY i.date DESC, i.number DESC""", args)
    cache, out = {}, []
    status = a.get("status", "")
    for i in rows:
        if i["customer_id"] not in cache:
            cache[i["customer_id"]] = open_items(i["customer_id"])[0]
        o = cache[i["customer_id"]].get(i["id"], 0)
        cls, label = inv_status(i, o)
        if status and not ((status == "open" and cls in ("open", "over")) or status == cls):
            continue
        out.append({"i": i, "open": 0 if i["void"] else o, "cls": cls, "label": label})
    if a.get("export") == "xlsx":
        return _invoices_workbook(out)
    if a.get("export") in ("xlsx", "pdf"):
        data = [[r["i"]["number"], nice_date(r["i"]["date"]), r["i"]["customer"], r["i"]["po_no"] or "", r["i"]["req_no"] or "", r["i"]["br_code"] or "", (r["i"]["addr"] or "").replace("\n", ", "),
                 r["i"]["rep_code"] or "", nice_date(r["i"]["due_date"]), r["i"]["total"], r["open"], r["label"],
                 nice_date(r["i"]["delivered_on"]) if r["i"]["delivered_on"] else "Not delivered",
                 delivery_text(r["i"]), ("Submitted " + nice_date(r["i"]["submitted_on"])) if r["i"]["submitted_on"] else (("Done " + nice_date(r["i"]["billed_on"])) if r["i"]["billed_on"] else "Not done")] for r in out]
        return table_response(a["export"], "Invoices", ["Num", "Date", "Customer", "PO no", "REQ no", "Branch code", "Address", "Rep", "Due", "Total", "Open", "Status", "Delivered", "Delivery", "Bill status"],
                              data, {9, 10}, ["Total", "", "", "", "", "", "", "", "", sum(r["i"]["total"] for r in out if not r["i"]["void"]),
                                              sum(r["open"] for r in out), "", "", "", ""])
    from .hbl import co as hbl_co
    from .perms import has
    hbl = hbl_co() if has("invoices.edit") else None
    pend = pending_counts()[2]
    return render_template("invoices.html", any_single=q("SELECT 1 FROM customers WHERE bill_mode = 'single' LIMIT 1", one=True), today_iso=today(), custs=scoped_customer_list(False), show_type=any(r["i"]["btype"] for r in out) or bool(a.get("btype")), pend=pend, rows=out, delivery_text=delivery_text, hbl=hbl, any_hbl=any(r["i"]["hbl_dc"] for r in out), reps=q("SELECT * FROM reps ORDER BY name"),
                           total=sum(r["i"]["total"] for r in out if not r["i"]["void"]),
                           open_total=sum(r["open"] for r in out))


def inv_no_key(n):
    """Sort key for invoice numbers that may carry a letter (46200 < 46200A < 46201): plain numbers and lettered ones sort together."""
    t = str(n or "")
    d = "".join(ch for ch in t if ch.isdigit())
    return (int(d) if d else 0, t)


# an invoice that is on no summary (neither one made from the Invoices tab nor an HBL batch billing)
NO_SUMMARY_SQL = """NOT EXISTS (SELECT 1 FROM bill_summary_invoices nsl WHERE nsl.invoice_id = i.id)
                    AND NOT EXISTS (SELECT 1 FROM hbl_billing_lines nhl WHERE nhl.invoice_id = i.id)"""

# an invoice's branch type (Conventional / Islamic): its own, else its branch's
BTYPE_SQL = "COALESCE(NULLIF(i.branch_type, ''), (SELECT NULLIF(bb.branch_type, '') FROM customer_branches bb WHERE bb.id = i.branch_id), '')"


def _invoices_workbook(out):
    """The Excel download of the Invoices tab: one tab with every invoice (all its data, invoice-wise) and one tab with every item line (item-wise)."""
    import io

    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    ids = [r["i"]["id"] for r in out]
    gst = {}
    for k in range(0, len(ids), 500):
        part = ids[k:k + 500]
        for r in q(f"""SELECT gl.invoice_id, group_concat(g.prefix || g.number, ', ') AS no FROM gst_invoice_links gl JOIN gst_invoices g ON g.id = gl.gst_id AND g.void = 0
                       WHERE gl.invoice_id IN ({','.join('?' * len(part))}) GROUP BY gl.invoice_id""", part):
            gst[r["invoice_id"]] = r["no"]
    co_names = {c["id"]: c["name"] for c in companies()}
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Invoices"
    from . import cocheck
    cocheck.stamp(wb)
    head = ["Invoice no", "Date", "Due date", "Customer", "Company", "PO no", "REQ no", "Branch code", "Address", "DC no", "Summary no", "GST invoice", "Rep",
            "Sub total", "Discount", "Tax", "Total", "Paid", "Open", "Status", "Delivered on", "Delivery", "Courier", "CN / tracking no", "Bilti no", "Contact person", "Contact no",
            "Bill done on", "Submitted on", "Memo"]
    ws.append(head)
    money_cols = {14, 15, 16, 17, 18, 19}
    for r in out:
        i = r["i"]
        paid = 0 if i["void"] else max(0, i["total"] - r["open"])
        ws.append([i["number"], i["date"], i["due_date"] or "", i["customer"], co_names.get(i["company_id"], ""), i["po_no"] or "", str(i["req_no"] or ""), str(i["br_code"] or ""),
                   (i["addr"] or "").replace("\n", ", "), i["hbl_dc"] or "", i["summary_no"] or "", gst.get(i["id"], ""), i["rep_code"] or "",
                   i["subtotal"] / 100, (i["discount"] or 0) / 100, (i["tax"] or 0) / 100, i["total"] / 100, paid / 100, r["open"] / 100, "VOID" if i["void"] else r["label"],
                   i["delivered_on"] or "", delivery_text(i), i["courier"] or "", i["tracking_no"] or "", i["bilti_no"] or "", i["contact_person"] or "", i["contact_phone"] or "",
                   i["billed_on"] or "", i["submitted_on"] or "", i["notes"] or ""])
    ws2 = wb.create_sheet("Items")
    ws2.append(["Invoice no", "Date", "Customer", "PO no", "REQ no", "Branch code", "DC no", "Delivery address", "Item code", "Item", "Unit", "Qty", "Price (each)", "Amount (excl. GST)", "GST %", "GST amount", "Amount incl. GST"])
    by_id = {r["i"]["id"]: r["i"] for r in out}
    for k in range(0, len(ids), 500):
        part = ids[k:k + 500]
        for l in q(f"""SELECT l.* FROM invoice_lines l WHERE l.invoice_id IN ({','.join('?' * len(part))}) AND l.kind = 'item' ORDER BY l.invoice_id, l.sort""", part):
            i = by_id[l["invoice_id"]]
            sub = i["subtotal"] or 0
            gst_amt = round(l["amount"] * (i["tax"] or 0) / sub) if sub else 0      # this line's share of the invoice's GST
            pct = round((i["tax"] or 0) * 100 / sub, 2) if sub else 0
            ws2.append([i["number"], i["date"], i["customer"], i["po_no"] or "", str(i["req_no"] or ""), str(i["br_code"] or ""), i["hbl_dc"] or "", (i["addr"] or "").replace("\n", ", "), l["code"] or "",
                        l["description"] or "", l["unit"] or "", l["qty"] if l["qty"] is not None else "", (l["rate"] or 0) / 100 if l["percent"] is None else f"{l['percent']:g}%", l["amount"] / 100,
                        pct, gst_amt / 100, (l["amount"] + gst_amt) / 100])
    for sheet, mcols in ((ws, money_cols), (ws2, {13, 14, 16, 17})):
        for c in sheet[1]:
            c.font, c.fill, c.alignment = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E79"), Alignment(horizontal="center", vertical="center", wrap_text=True)
        for row in sheet.iter_rows(min_row=2):
            for c in row:
                if c.column in mcols and isinstance(c.value, (int, float)):
                    c.number_format = "#,##0.00"
        for n in range(1, sheet.max_column + 1):
            sheet.column_dimensions[get_column_letter(n)].width = 14
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
    ws.column_dimensions["D"].width = 30
    ws.column_dimensions["I"].width = 40
    ws2.column_dimensions["C"].width = 30
    ws2.column_dimensions["H"].width = 40
    ws2.column_dimensions["J"].width = 40
    buf = io.BytesIO()
    wb.save(buf)
    return send_file(io.BytesIO(buf.getvalue()), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True,
                     download_name=f"Invoices {today()}.xlsx")


LINE_FIELDS = ("qty", "po_qty", "unit", "ctn_qty", "code", "description", "price", "item_id", "kind")


def _form_lines(f):
    """Raw line values from the posted grid, for re-showing the form."""
    cols = [f.getlist(k) for k in LINE_FIELDS]
    n = max((len(c) for c in cols), default=0)
    out = []
    for i in range(n):
        row = {k: (cols[j][i] if i < len(cols[j]) else "") for j, k in enumerate(LINE_FIELDS)}
        if any(str(row[k]).strip() for k in ("qty", "code", "description", "price", "ctn_qty")):
            out.append(row)
    return out


def _read_lines(f):
    items_by_code = {" ".join(r["code"].upper().split()): r for r in q("SELECT * FROM items WHERE code != ''")}
    lines = []
    for n, row in enumerate(_form_lines(f), start=1):
        code = " ".join(row["code"].upper().split())
        it = items_by_code.get(code) if code else None
        kind = it["kind"] if it else "item"
        try:
            qty = parse_qty(row["qty"])
            po_qty = parse_qty(row["po_qty"]) if str(row["po_qty"]).strip() else None
            rate, percent = parse_price(row["price"])
        except ValueError as e:
            raise ValueError(f"Line {n}: {e}")
        if kind == "subtotal":
            qty, rate, percent = None, 0, None
        elif kind == "discount" and percent is None and not rate:
            percent = it["percent"]
        lines.append({"item_id": it["id"] if it else None, "code": code, "description": row["description"].strip(),
                      "unit": row["unit"].strip(), "ctn_qty": row["ctn_qty"].strip(), "qty": qty, "po_qty": po_qty, "rate": rate,
                      "percent": percent, "kind": "subtotal" if kind == "subtotal" else (
                          "discount" if percent is not None else kind), "sort": n})
    compute(lines)
    return lines


def _grid_rows(iid):
    rows = []
    for l in q("SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY sort", (iid,)):
        rows.append({"qty": qty_text(l), "po_qty": "" if l["po_qty"] is None else f"{l['po_qty']:g}", "unit": l["unit"] or "", "ctn_qty": l["ctn_qty"] or "",
                     "code": l["code"] or "", "description": l["description"] or "", "price": price_text(l),
                     "item_id": l["item_id"] or "", "kind": l["kind"] or "item"})
    return rows


def _nav_ids(iid):
    """Previous / next invoice (by number) that this user may see."""
    where, args = rep_filter()
    cur = q("SELECT number, company_id FROM invoices WHERE id = ?", (iid,), one=True) if iid else None
    n = cur["number"] if cur else 10 ** 12
    base = f"SELECT i.id FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE 1 = 1 {where}"
    co = cur["company_id"] if cur else (default_company_id() if len(companies()) > 1 else None)
    if co:
        base += " AND i.company_id = :navco"
        args["navco"] = co
    prev = q(base + " AND i.number < :n ORDER BY i.number DESC LIMIT 1", {**args, "n": n}, one=True)
    nxt = q(base + " AND i.number > :n ORDER BY i.number LIMIT 1", {**args, "n": n}, one=True) if cur else None
    return (prev["id"] if prev else None), (nxt["id"] if nxt else None)


def delivery_text(i):
    """'TCS CN 123456', 'Self delivery' or ''."""
    if i["delivery_mode"] == "self":
        return "Self delivery"
    if i["courier"] or i["tracking_no"]:
        return (i["courier"] + (" " if i["courier"] and i["tracking_no"] else "") + (f"CN {i['tracking_no']}" if i["tracking_no"] else "")).strip()
    return ""


def courier_list():
    """Couriers from Settings: one per line, 'Name | tracking link with {no}'."""
    out = []
    for line in (settings().get("couriers") or "").splitlines():
        name, _, link = line.partition("|")
        if name.strip():
            out.append({"name": name.strip(), "link": link.strip()})
    return out


def tracking_link(courier, number):
    if not courier or not number:
        return ""
    from urllib.parse import quote
    for c in courier_list():
        if c["name"].lower() == courier.lower() or c["name"].lower().startswith(courier.lower() + " "):
            return c["link"].replace("{no}", quote(number)) if c["link"] else ""
    return ""


def _render_invoice_form(inv, grid, f):
    s = settings()
    iid = inv["id"] if inv else None
    open_amt, cls, label = None, "", ""
    if inv:
        open_amt = open_items(inv["customer_id"])[0].get(iid, 0)
        cls, label = inv_status(inv, open_amt)
    prev_id, next_id = _nav_ids(iid)
    hd_ = q("SELECT cc, person, phone FROM hbl_dcs WHERE invoice_id = ?", (iid,), one=True) if iid else None
    if hd_:                                                  # an HBL invoice: show the branch code / contact kept on its DC record when the invoice itself has none
        inv = dict(inv)
        for k_, v_ in (("branch_code", hd_["cc"]), ("contact_person", hd_["person"]), ("contact_phone", hd_["phone"])):
            if not (inv.get(k_) or "").strip():
                inv[k_] = v_ or ""
    prev_id, next_id = _nav_ids(iid)
    items_ = q("SELECT id, code, name, description, unit, price, kind, percent FROM items WHERE active = 1 "
               "ORDER BY kind != 'item', code")
    from .stock import levels
    from .auth import current_company, is_distributor
    if is_distributor() and q("SELECT 1 FROM hbl_company_items WHERE company_id = ? LIMIT 1", (current_company(),), one=True):  # a real HBL distributor must not see our catalogue or prices: only its own HBL rates (a user merely limited to a company sees every item)
        mine = {r["code"]: r for r in q("SELECT * FROM hbl_company_items WHERE company_id = ? AND active = 1", (current_company(),))}
        items_ = [dict(i, price=to_rate(repr(mine[i["code"]]["price"])) if i["kind"] == "item" else i["price"]) for i in items_ if i["kind"] != "item" or i["code"] in mine]
        lv = {}
    else:
        lv = levels()
    item_data = [{"id": i["id"], "code": (i["code"] or i["name"]).upper(), "name": i["name"],
                  "stock": "",
                  "desc": i["description"] or i["name"], "unit": i["unit"] or "", "kind": i["kind"],
                  "price": (f"{i['percent']:g}%" if i["kind"] == "discount" else
                            ("" if i["kind"] == "subtotal" else rate_str(i["price"])))} for i in items_]
    vias = [r["via"] for r in q("SELECT DISTINCT via FROM invoices WHERE via != '' ORDER BY via LIMIT 50")]
    msgs = [r["customer_message"] for r in q("""SELECT DISTINCT customer_message FROM invoices
                                               WHERE customer_message != '' ORDER BY customer_message LIMIT 30""")]
    sent = notify.last_sent("invoice", iid) if iid else None
    dcs = q("SELECT id, number FROM wh_docs WHERE invoice_id = ? AND type = 'DC' AND void = 0 ORDER BY id", (iid,)) if iid else []
    bid = (f.get("batch_id") if f else None) or (inv["batch_id"] if inv else None)
    batch = q("SELECT * FROM po_batches WHERE id = ?", (bid,), one=True) if bid else None
    return render_template("invoice_form.html", inv=inv, grid=grid, f=f, s=s, customers=scoped_customer_list(), dcs=dcs,
                           hist=invoice_history(inv) if inv else None, activity=invoice_activity(inv) if inv else None,
                           couriers=courier_list(), batch=batch, quick_units=QUICK_UNITS, cats=ITEM_CATEGORIES,
                           reps=q("SELECT * FROM reps WHERE active = 1 ORDER BY name"), item_data=item_data,
                           vias=vias, cust_msgs=msgs, open_amt=open_amt, cls=cls, label=label, prev_id=prev_id,
                           next_id=next_id, next_number=next_invoice_number(inv["company_id"] if inv else default_company_id()), sent=sent,
                           companies=companies(), inv_company=get_company(inv["company_id"]) if inv else None,
                           form_hide=hidden_fields(get_company(inv["company_id"]) if inv else (get_company(current_companies()[0]) if len(current_companies()) == 1 else None)))


@bp.route("/invoices/<int:iid>/edit", methods=["GET", "POST"])
def invoice_form(iid=None):
    inv = q("SELECT * FROM invoices WHERE id = ?", (iid,), one=True) if iid else None
    if iid:
        if not inv:
            abort(404)
        get_customer(inv["customer_id"])
        if not can("invoices.edit") or inv["void"]:
            return redirect(url_for("sales.invoice_view", iid=iid, summary=1))

    if request.method == "POST":
        f = request.form
        try:
            cid = int(f.get("customer_id") or 0)
            c = get_customer(cid) if cid else None
            if not c:
                raise ValueError("Please choose a customer.")
            lines = _read_lines(f)
            if not any(l["kind"] != "subtotal" and (l["amount"] or l["description"]) for l in lines):
                raise ValueError("Add at least one item line.")
            d = parse_date(f.get("date")) or today()
            due = parse_date(f.get("due_date")) or (date.fromisoformat(d) + timedelta(days=c["terms_days"] or 0)).isoformat()
            rep_id = g.user["rep_id"] if is_rep() else (int(f["rep_id"]) if f.get("rep_id") else c["rep_id"])
            tax_rate = float((f.get("tax_rate") or "0").replace("%", "") or 0)
            co = get_company(c["company_id"]) or get_company(default_company_id())
            if not co["gst_registered"]:
                tax_rate = 0.0
            if inv and inv["company_id"] and inv["company_id"] != co["id"]:
                raise ValueError("This invoice belongs to another company. Choose a customer of the same company, "
                                 "or void it and make a new invoice.")
            branch_id = f.get("branch_id", type=int)
            if branch_id and not q("SELECT 1 FROM customer_branches WHERE id = ? AND customer_id = ?", (branch_id, cid)):
                raise ValueError("That branch belongs to another customer.")
            batch_id = f.get("batch_id", type=int)
            if batch_id and not q("SELECT 1 FROM po_batches WHERE id = ? AND customer_id = ? AND void = 0", (batch_id, cid)):
                batch_id = None
            new_po = (f.get("po_no") or "").strip()
            if new_po and (not inv or (inv["po_no"] or "") != new_po or inv["customer_id"] != cid) and not f.get("confirm_po"):
                dup = po_duplicates(cid, new_po, iid)
                if dup["dcs"] or dup["history"]:
                    nums = ", ".join(f"#{d['number']} ({d['date']})" for d in dup["dcs"][:6])
                    raise ValueError(f"PO {new_po} is already in the ERP" + (f": {nums}" if nums else "") + (". " + dup["history"] if dup["history"] else ".")
                                     + " Tick \"Yes, this is another delivery of the same PO\" if that is what you want, otherwise check you are not entering the same PO twice.")
            if inv and not batch_id and "batch_id" not in f:
                batch_id = inv["batch_id"]
            number = None
            if not is_rep() and f.get("number", "").strip():
                number = int(f["number"].strip())
                clash = q("SELECT id FROM invoices WHERE number = ? AND company_id = ? AND id != ?", (number, co["id"], iid or -1), one=True)
                if clash:
                    raise ValueError(f"Invoice number {number} is already used for {co['name']}.")
        except ValueError as e:
            msg = str(e)
            if "invalid literal" in msg:
                msg = "Invoice number must be a whole number."
            flash(msg, "err")
            return _render_invoice_form(inv, _form_lines(f), f)
        subtotal = sum(l["amount"] for l in lines if l["kind"] != "subtotal")
        tax = pct_rnd(subtotal, tax_rate)
        total = subtotal + tax
        vals = dict(date=d, due_date=due, customer_id=cid, rep_id=rep_id, notes=f.get("notes", "").strip(),
                    tax_rate=tax_rate, subtotal=subtotal, discount=0, tax=tax, total=total, t=now(),
                    bilti_no=f.get("bilti_no", "").strip(), via=f.get("via", "").strip(),
                    ref_no=f.get("ref_no", "").strip(), ctn_count=f.get("ctn_count", "").strip(), po_no=f.get("po_no", "").strip(),
                    customer_message=f.get("customer_message", "").strip(), branch_id=branch_id, batch_id=batch_id,
                    courier=f.get("courier", "").strip(), tracking_no=f.get("tracking_no", "").strip(),
                    delivery_mode=f.get("delivery_mode") if f.get("delivery_mode") in ("courier", "self") else "",
                    contact_person=f.get("contact_person", "").strip(), contact_phone=f.get("contact_phone", "").strip(),
                    deliver_to=f.get("deliver_to", "").strip(), branch_code=f.get("branch_code", "").strip(),
                    branch_type=f.get("branch_type") if f.get("branch_type") in ("Islamic", "Conventional") else "")
        if vals["delivery_mode"] == "self":          # own delivery: no courier / CN number
            vals["courier"], vals["tracking_no"] = "", ""
        if not branch_id and vals["branch_code"]:       # a branch code typed with no branch picked: this customer's branch with that code
            hit = q("SELECT id FROM customer_branches WHERE customer_id = ? AND active = 1 AND LOWER(TRIM(code)) = LOWER(?)", (cid, vals["branch_code"]), one=True)
            if hit:
                branch_id = vals["branch_id"] = hit["id"]
        if branch_id and not vals["branch_code"]:
            vals["branch_code"] = (q("SELECT code FROM customer_branches WHERE id = ?", (branch_id,), one=True) or {"code": ""})["code"] or ""
        if branch_id and not vals["deliver_to"]:
            b_ = q("SELECT * FROM customer_branches WHERE id = ?", (branch_id,), one=True)
            vals["deliver_to"] = "\n".join(v for v in (b_["name"], b_["address"], b_["city"], b_["phone"]) if v)
        if inv:
            x("""UPDATE invoices SET number=COALESCE(:number, number), date=:date, due_date=:due_date,
                 customer_id=:customer_id, rep_id=:rep_id, notes=:notes, tax_rate=:tax_rate, subtotal=:subtotal,
                 discount=:discount, tax=:tax, total=:total, bilti_no=:bilti_no, via=:via, ref_no=:ref_no,
                 ctn_count=:ctn_count, po_no=:po_no, customer_message=:customer_message, branch_id=:branch_id, batch_id=:batch_id,
                 courier=:courier, tracking_no=:tracking_no, delivery_mode=:delivery_mode, contact_person=:contact_person, contact_phone=:contact_phone, deliver_to=:deliver_to, branch_code=:branch_code, branch_type=:branch_type, updated_at=:t WHERE id=:id""",
              {**vals, "number": number, "id": iid})
            for o in q("SELECT code, description, branch_id FROM invoice_lines WHERE invoice_id = ? AND branch_id IS NOT NULL ORDER BY sort", (iid,)):
                hit = next((l for l in lines if "branch_id" not in l and (l["code"], l["description"]) == (o["code"], o["description"])), None)       # an item of an old bill keeps its branch
                if hit:
                    hit["branch_id"] = o["branch_id"]
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (iid,))
            if q("SELECT 1 FROM hbl_dcs WHERE invoice_id = ?", (iid,), one=True):
                # an HBL (PO upload) invoice keeps its branch code / branch name / contact on the DC record too, and the DC record wins on print:
                # what is corrected on the invoice must reach it, or the old (wrong) value keeps showing
                br_ = q("SELECT name FROM customer_branches WHERE id = ?", (branch_id,), one=True) if branch_id else None
                x("""UPDATE hbl_dcs SET cc = ?, loc = CASE WHEN ? != '' THEN ? ELSE loc END, person = CASE WHEN ? != '' THEN ? ELSE person END,
                     phone = CASE WHEN ? != '' THEN ? ELSE phone END WHERE invoice_id = ?""",
                  (vals["branch_code"], (br_["name"] if br_ else "") or "", (br_["name"] if br_ else "") or "", vals["contact_person"], vals["contact_person"],
                   vals["contact_phone"], vals["contact_phone"], iid))
        else:
            vals["number"] = number or next_invoice_number(co["id"])
            iid = x("""INSERT INTO invoices (number, date, due_date, customer_id, rep_id, notes, tax_rate, subtotal,
                       discount, tax, total, bilti_no, via, ref_no, ctn_count, po_no, customer_message, created_by, created_at, company_id,
                       branch_id, batch_id, courier, tracking_no, delivery_mode, contact_person, contact_phone, deliver_to, branch_code, branch_type)
                       VALUES (:number, :date, :due_date, :customer_id, :rep_id, :notes, :tax_rate, :subtotal,
                       :discount, :tax, :total, :bilti_no, :via, :ref_no, :ctn_count, :po_no, :customer_message, :uid, :t, :co,
                       :branch_id, :batch_id, :courier, :tracking_no, :delivery_mode, :contact_person, :contact_phone, :deliver_to, :branch_code, :branch_type)""",
                    {**vals, "uid": g.user["id"], "co": co["id"]})
        for l in lines:
            x("""INSERT INTO invoice_lines (invoice_id, item_id, code, description, unit, ctn_qty, qty, po_qty, rate, percent,
                 amount, kind, sort, branch_id) VALUES (:iid, :item_id, :code, :description, :unit, :ctn_qty, :qty, :po_qty, :rate,
                 :percent, :amount, :kind, :sort, :branch_id)""", {"branch_id": None, **l, "iid": iid})
        from .companies import price_mode
        if price_mode(co) == "customer" and c["price_lock"]:        # a locked customer: the saved prices are not changed by an invoice, only warned about
            off = []
            for l in lines:
                if l["item_id"] and l["kind"] == "item" and l["percent"] is None:
                    cp = q("SELECT price FROM customer_prices WHERE customer_id = ? AND item_id = ?", (cid, l["item_id"]), one=True)
                    nm = l["code"] or l["description"]
                    if not cp:
                        off.append(f"{nm}: no price set for this customer")
                    elif abs((cp["price"] or 0) - (l["rate"] or 0)) > 0.0001:
                        off.append(f"{nm}: list {fmt_rate(cp['price'])}, used {fmt_rate(l['rate'])}")
            if off:
                flash(f"Price lock: {c['name']}'s prices are locked, but this invoice differs: " + "; ".join(off[:8]) + (" …" if len(off) > 8 else "") + ".", "err")
        elif price_mode(co) == "customer":       # each customer's own prices are learned from their invoices
            for l in lines:
                if l["item_id"] and l["kind"] == "item" and l["rate"] and l["percent"] is None:
                    x("""INSERT INTO customer_prices (customer_id, item_id, price, updated_at, description, unit) VALUES (?,?,?,?,?,?)
                         ON CONFLICT(customer_id, item_id) DO UPDATE SET price = excluded.price, updated_at = excluded.updated_at""",
                      (cid, l["item_id"], l["rate"], now(), l["description"], l["unit"]))      # a new row keeps the text of this bill as the customer's own wording
        commit()
        saved = q("SELECT number FROM invoices WHERE id = ?", (iid,), one=True)["number"]
        dup = duplicate_of(iid)
        if dup:
            flash(f"Careful: invoice {saved} looks the same as invoice {dup['number']} ({nice_date(dup['date'])}): same customer, same PO and the same items and quantities. "
                  "If it is a mistake, void one of them.", "err")
        flash(f"Invoice {saved} {'updated' if inv else 'saved'}: {settings().get('currency', 'Rs')} {fmt(total)}.", "ok")
        if c["credit_limit"] and balance(cid) > c["credit_limit"]:
            flash(f"Warning: {c['name']} is now over their credit limit.", "err")
        if not inv and settings().get("auto_send_invoice") == "1" and (c["whatsapp"] or c["email"]):
            for ok, msg in notify.send_by(c, lambda: notify.send_invoice(iid), lambda: notify.email_invoice(iid)):
                flash(msg, "ok" if ok else "err")
        action = f.get("action", "save")
        if action in ("save_wa", "save_wa_img"):
            ok, msg = notify.send_invoice(iid, how="image" if action == "save_wa_img" else None)
            flash(msg, "ok" if ok else "err")
        if action == "save_email":
            ok, msg = notify.email_invoice(iid)
            flash(msg, "ok" if ok else "err")
        if action in ("save_print", "save_dc"):
            return redirect(url_for("sales.invoice_form", iid=iid, open="dc" if action == "save_dc" else "pdf"))
        if action == "save_new":
            return redirect(url_for("sales.invoice_new"))
        if action == "save_close":
            return redirect(url_for("sales.invoices"))
        if action == "save_pay":
            return redirect(url_for("sales.payment_new", customer_id=cid))
        if action == "save_po" and batch_id:
            return redirect(url_for("po.view", bid=batch_id))
        return redirect(url_for("sales.invoice_form", iid=iid) if can("invoices.edit") else url_for("sales.invoice_view", iid=iid, summary=1))

    if inv:
        return _render_invoice_form(inv, _grid_rows(iid), {})
    start = {"customer_id": request.args.get("customer_id", "")}
    bid = request.args.get("po", type=int)
    b = q("SELECT * FROM po_batches WHERE id = ? AND void = 0", (bid,), one=True) if bid else None
    if b:
        start.update(customer_id=str(b["customer_id"]), po_no=b["po_no"], batch_id=b["id"],
                     branch_id=request.args.get("branch", type=int) or "")
    pcid, ppo = request.args.get("pcust", type=int), (request.args.get("ppo") or "").strip()
    if pcid and ppo and q("SELECT 1 FROM customers WHERE id = ?", (pcid,)):
        get_customer(pcid)
        start.update(customer_id=str(pcid), po_no=ppo)
        last = q("""SELECT * FROM invoices WHERE customer_id = ? AND po_no = ? AND void = 0 ORDER BY id DESC LIMIT 1""", (pcid, ppo), one=True)
        if last:                                      # same PO, same delivery details: nothing to type again
            for k in ("branch_id", "branch_code", "branch_type", "contact_person", "contact_phone", "deliver_to", "ref_no", "batch_id", "via", "courier", "delivery_mode"):
                if last[k] not in (None, ""):
                    start[k] = last[k]
        want = set(request.args.getlist("pick"))
        rows = [{"qty": f"{p['pending']:g}", "po_qty": f"{p['ordered']:g}", "unit": p["unit"] or "", "ctn_qty": "", "code": p["code"] or "", "description": p["description"] or "",
                 "price": rate_str(p["rate"]) if p["rate"] else "", "item_id": p["item_id"] or "", "kind": "item"}
                for p in pending_for(pcid, ppo) if not want or pending_key(p) in want]
        return _render_invoice_form(None, rows, start)
    return _render_invoice_form(None, [], start)


@bp.route("/invoices/new", methods=["GET", "POST"])
def invoice_new():
    return invoice_form()


def po_duplicates(cid, po, exclude_id=None):
    """Everything already in the ERP under this customer's PO number: live invoices / DCs, and (HBL) the old record."""
    po = (po or "").strip()
    if not po:
        return {"dcs": [], "pending": [], "history": ""}
    dcs = [{"id": r["id"], "number": r["number"], "date": nice_date(r["date"]), "total": plain(r["total"])}
           for r in q("SELECT id, number, date, total FROM invoices WHERE customer_id = ? AND po_no = ? AND void = 0 AND id != ? ORDER BY date, number",
                      (cid, po, exclude_id or -1))]
    hist = ""
    co_id = customer_company(cid)
    if co_id:
        from .hbl import history_note
        try:
            hist = history_note(po, co_id)
        except Exception:  # noqa: BLE001
            hist = ""
    pend = [{"item": p_["description"] or p_["code"], "ordered": p_["ordered"], "delivered": p_["delivered"], "pending": p_["pending"]} for p_ in pending_for(cid, po)]
    return {"dcs": dcs, "pending": pend, "history": hist}


@bp.route("/api/po-check")
def po_check_api():
    cid, po = request.args.get("customer_id", type=int), (request.args.get("po") or "").strip()
    if not cid or not po:
        return jsonify(dcs=[], pending=[], history="")
    get_customer(cid)
    return jsonify(po_duplicates(cid, po, request.args.get("exclude", type=int)))


def _signature(iid):
    return sorted((str(l["code"] or l["description"] or "").upper(), round(l["qty"] or 0, 4), l["amount"] or 0)
                  for l in q("SELECT code, description, qty, amount FROM invoice_lines WHERE invoice_id = ? AND kind = 'item'", (iid,)))


def duplicate_of(iid):
    """Another live invoice of the same customer with the same PO number (or, with no PO, the same date) and exactly the same items, quantities and amounts."""
    me = q("SELECT * FROM invoices WHERE id = ?", (iid,), one=True)
    if not me or me["void"]:
        return None
    sig = _signature(iid)
    if not sig:
        return None
    if me["po_no"]:
        cands = q("SELECT * FROM invoices WHERE customer_id = ? AND po_no = ? AND id != ? AND void = 0", (me["customer_id"], me["po_no"], iid))
    else:
        cands = q("SELECT * FROM invoices WHERE customer_id = ? AND date = ? AND total = ? AND id != ? AND void = 0", (me["customer_id"], me["date"], me["total"], iid))
    return next((c for c in cands if _signature(c["id"]) == sig), None)


@bp.route("/duplicates")
def duplicates():
    """Possible duplicates: invoices that repeat another (same customer, PO and lines), and bills sitting on two summaries."""
    where, args = rep_filter()
    rows = q(f"""SELECT i.id, i.number, i.date, i.po_no, i.total, i.customer_id, c.name AS customer FROM invoices i JOIN customers c ON c.id = i.customer_id
                 WHERE i.void = 0 {where} ORDER BY i.customer_id, i.date DESC, i.number DESC LIMIT 6000""", args)
    seen, groups = {}, []
    for r in rows:
        key = (r["customer_id"], r["po_no"] or f"date {r['date']} total {r['total']}", tuple(_signature(r["id"])))
        if not key[2]:
            continue
        seen.setdefault(key, []).append(r)
    groups = [g_ for g_ in seen.values() if len(g_) > 1]
    sums = q("""SELECT i.id, i.number, c.name AS customer, group_concat(s.number, ', ') AS sums FROM bill_summary_invoices bi JOIN bill_summaries s ON s.id = bi.summary_id
                JOIN invoices i ON i.id = bi.invoice_id JOIN customers c ON c.id = i.customer_id GROUP BY i.id HAVING COUNT(*) > 1 ORDER BY i.number DESC LIMIT 200""")
    return render_template("duplicates.html", groups=groups, sums=sums)


def pending_for(cid, po):
    """Items of a customer's PO with ordered (PO qty typed on the DC) versus delivered (all DCs of that PO): what is still pending."""
    out = []
    for r in q("""SELECT l.item_id, l.code, l.description, l.unit, MAX(l.po_qty) AS ordered, SUM(l.qty) AS delivered, MAX(l.rate) AS rate
                  FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id
                  WHERE i.void = 0 AND i.customer_id = ? AND i.po_no = ? AND l.kind = 'item'
                  GROUP BY COALESCE(l.item_id, 0), l.code, l.description HAVING MAX(COALESCE(l.po_qty, 0)) > 0""", (cid, po)):
        pend = (r["ordered"] or 0) - (r["delivered"] or 0)
        if pend > 0.0001:
            out.append({**dict(r), "pending": pend, "key": f"{r['item_id'] or 0}|{r['code'] or ''}|{r['description'] or ''}"})
    return out


def pending_key(p):
    return f"{p['item_id'] or 0}|{p['code'] or ''}|{p['description'] or ''}"


def pending_list(where=" ", args=None):
    """[{p: PO row, lines: pending items, days}] for every open PO that still owes goods."""
    pairs = q(f"""SELECT DISTINCT i.customer_id, i.po_no, c.name AS customer, MIN(i.date) AS first_date, COUNT(DISTINCT i.id) AS dcs
                  FROM invoices i JOIN customers c ON c.id = i.customer_id JOIN invoice_lines l ON l.invoice_id = i.id
                  WHERE i.void = 0 AND i.po_no != '' AND l.po_qty > 0 {where}
                    AND NOT EXISTS (SELECT 1 FROM po_closed pc WHERE pc.customer_id = i.customer_id AND pc.po_no = i.po_no)
                  GROUP BY i.customer_id, i.po_no ORDER BY first_date""", args or {})
    rows = []
    for p_ in pairs:
        items = pending_for(p_["customer_id"], p_["po_no"])
        if items:
            rows.append({"p": p_, "lines": items, "days": (date.today() - date.fromisoformat(p_["first_date"])).days})
    return rows


def pending_counts():
    """(POs pending, items pending, {(customer_id, po_no)}) for the dashboard and the Pending tags, limited to what this user may see."""
    where, args = rep_filter()
    rows = pending_list(where, args)
    return len(rows), sum(len(r["lines"]) for r in rows), {(r["p"]["customer_id"], r["p"]["po_no"]) for r in rows}


@bp.route("/pending-pos")
def pending_pos():
    """Customer POs that still owe goods: ordered quantity typed on the DC versus everything delivered so far."""
    where, args = rep_filter()
    return render_template("pending_pos.html", rows=pending_list(where, args))


@bp.route("/api/po-qty")
def po_qty_api():
    """What the customer's PO asked for, per item (so the next DC of the same PO has the PO QTY filled in)."""
    cid, po = request.args.get("customer_id", type=int), (request.args.get("po") or "").strip()
    out = {}
    if cid and po:
        get_customer(cid)
        for r in q("""SELECT l.code, l.description, MAX(l.po_qty) AS ordered FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id
                      WHERE i.void = 0 AND i.customer_id = ? AND i.po_no = ? AND l.kind = 'item' AND l.po_qty > 0 GROUP BY l.code, l.description""", (cid, po)):
            out[(r["code"] or r["description"] or "").upper()] = r["ordered"]
    return jsonify(out)


@bp.route("/pending-pos/close", methods=["POST"])
def pending_po_close():
    cid, po = request.form.get("customer_id", type=int), (request.form.get("po_no") or "").strip()
    if cid and po:
        get_customer(cid)
        x("INSERT OR REPLACE INTO po_closed (customer_id, po_no, closed_at, closed_by) VALUES (?,?,?,?)", (cid, po, now(), g.user["name"]))
        commit()
        flash(f"PO {po} closed: the pending items are cancelled.", "ok")
    return redirect(url_for("sales.pending_pos"))


@bp.route("/invoices/go/<direction>")
def invoice_go(direction):
    prev_id, next_id = _nav_ids(request.args.get("from", type=int))
    target = prev_id if direction == "prev" else next_id
    if not target:
        flash("No more invoices in that direction.", "info")
        return redirect(request.referrer or url_for("sales.invoices"))
    return redirect(url_for("sales.invoice_view", iid=target))


def get_invoice(iid):
    inv = q("""SELECT i.*, c.name AS customer, c.whatsapp, r.code AS rep_code, r.name AS rep_name
               FROM invoices i JOIN customers c ON c.id = i.customer_id LEFT JOIN reps r ON r.id = i.rep_id
               WHERE i.id = ?""", (iid,), one=True)
    if not inv:
        abort(404)
    get_customer(inv["customer_id"])
    return inv


def invoice_history(inv):
    """Every payment on one invoice in date order, with the balance left after each (for part payments)."""
    iid = inv["id"]
    applied = apply_payments(inv["customer_id"])["applied"]
    pays = {r["id"]: r for r in q("""SELECT p.id, p.number, p.date, p.method, p.reference, p.created_at, u.name AS by_name
                                      FROM payments p LEFT JOIN users u ON u.id = p.created_by WHERE p.customer_id = ?""",
                                   (inv["customer_id"],))}
    rows = sorted(({"p": pays[pid_], "amount": a} for pid_, lst in applied.items() for i_, a in lst if i_ == iid and pid_ in pays),
                  key=lambda r: (r["p"]["date"], r["p"]["number"]))
    left = inv["total"]
    for r in rows:
        left -= r["amount"]
        r["left"] = left
    o = open_items(inv["customer_id"])[0].get(iid, 0) if not inv["void"] else 0
    other = left - o if not inv["void"] else 0  # returns / credit notes / opening credit used on this bill
    return {"rows": rows, "paid": inv["total"] - left, "credit": other if other > 0 else 0, "open": o}


ACTIVITY_LABELS = {"invoice_form": "Edited and saved", "invoice_delivered": "Delivery status changed", "invoice_billstage": "Bill stage changed",
                   "invoice_submitted": "Submitted status changed", "invoice_email": "Emailed to the customer", "invoice_send": "Sent on WhatsApp",
                   "invoice_void": "Voided / restored"}


def invoice_activity(inv):
    """Who did what on this invoice, newest first: created, every save / status change (from the audit log), payments received."""
    iid, out = inv["id"], []
    cb = q("SELECT name FROM users WHERE id = ?", (inv["created_by"],), one=True) if inv["created_by"] else None
    out.append({"at": inv["created_at"], "who": cb["name"] if cb else "", "what": "Invoice created", "note": f"#{inv['number']} · total {fmt(inv['total'])}"})
    for r in q("SELECT at, user_name, endpoint, path FROM audit_log WHERE path = ? OR path LIKE ? ORDER BY id",
               (f"/invoices/{iid}/edit", f"/invoices/{iid}/%")):
        ep = (r["endpoint"] or "").split(".")[-1]
        if ep not in ACTIVITY_LABELS:
            continue
        out.append({"at": r["at"], "who": r["user_name"], "what": ACTIVITY_LABELS[ep], "note": ""})
    for r in invoice_history(inv)["rows"]:
        out.append({"at": r["p"]["created_at"], "who": r["p"]["by_name"] or "", "what": f"Payment received #{r['p']['number']}", "note": f"{r['p']['method'] or ''} · {fmt(r['amount'])}"})
    for d in q("SELECT number, created_at FROM wh_docs WHERE invoice_id = ? AND type = 'DC' AND void = 0", (iid,)):
        out.append({"at": d["created_at"], "who": "", "what": f"Delivery challan #{d['number']} made", "note": ""})
    return sorted(out, key=lambda r: str(r["at"] or ""), reverse=True)


@bp.route("/invoices/<int:iid>")
def invoice_view(iid):
    inv = get_invoice(iid)
    if can("invoices.edit") and not inv["void"] and not request.args.get("summary"):
        return redirect(url_for("sales.invoice_form", iid=iid))
    lines = q("SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY sort", (iid,))
    o = open_items(inv["customer_id"])[0].get(iid, 0)
    cls, label = inv_status(inv, o)
    msgs = q("SELECT * FROM messages WHERE kind = 'invoice' AND ref_id = ? ORDER BY id DESC", (iid,))
    prev_id, next_id = _nav_ids(iid)
    hist = invoice_history(inv)
    paid_by = hist["rows"]
    dcs = q("SELECT id, number, date FROM wh_docs WHERE invoice_id = ? AND type = 'DC' AND void = 0 ORDER BY id", (iid,))
    inv_email = q("SELECT email FROM customers WHERE id = ?", (inv["customer_id"],), one=True)["email"]
    return render_template("invoice_view.html", activity=invoice_activity(inv), inv_email=inv_email, paid_by=paid_by, hist=hist, dcs=dcs, inv=inv, lines=lines, open=o, cls=cls, label=label, msgs=msgs,
                           wa=notify.normalize(inv["whatsapp"]) or "", prev_id=prev_id, next_id=next_id,
                           qty_text=qty_text, price_text=price_text)


@bp.route("/invoices/<int:iid>.pdf")
def invoice_pdf(iid):
    get_invoice(iid)
    return send_file(notify.invoice_pdf(iid), mimetype="application/pdf")


IMPORT_COLS = {
    "code": ("item code", "code", "item", "sku", "product code", "item no", "item #"),
    "qty": ("qty", "qty.", "quantity", "pcs"),
    "price": ("price", "price each", "rate", "unit price", "sale price"),
    "description": ("description", "desc", "item name", "name", "product"),
    "unit": ("u/m", "um", "unit", "uom"),
    "ctn_qty": ("ctn qty", "ctn", "carton", "cartons", "ctn qty."),
}


def _read_sheet(fs):
    name = (fs.filename or "").lower()
    data = fs.read()
    if name.endswith(".csv"):
        import csv
        import io
        text = data.decode("utf-8-sig", errors="replace")
        rows_ = [r for r in csv.reader(io.StringIO(text))]
        from . import cocheck
        cocheck.check("", rows_)
        return rows_
    if name.endswith(".xlsx") or name.endswith(".xlsm"):
        import io
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        rows_ = [["" if v is None else v for v in r] for r in wb.active.iter_rows(values_only=True)]
        from . import cocheck
        cocheck.check(wb.properties.title, rows_)
        return rows_
    raise ValueError("Please save the file as Excel (.xlsx) or CSV first.")


@bp.route("/invoices/import-lines", methods=["POST"])
def invoice_import_lines():
    """Reads item lines from an Excel/CSV file for the invoice screen. Nothing is saved until the invoice is saved."""
    from .ops import item_data
    fs = request.files.get("file")
    if not fs:
        return jsonify(error="Choose a file."), 400
    try:
        rows = _read_sheet(fs)
    except Exception as e:  # noqa: BLE001 - show the user what went wrong
        return jsonify(error=str(e) if isinstance(e, ValueError) else "Couldn't read that file. Save it as .xlsx or .csv and try again."), 400
    rows = [[str(v).strip() if not isinstance(v, (int, float)) else v for v in r] for r in rows if any(str(v).strip() for v in r)]
    cols, start = {}, 0
    for n, r in enumerate(rows[:10]):
        found = {}
        for k, names in IMPORT_COLS.items():
            for i, v in enumerate(r):
                if str(v).strip().lower() in names and k not in found and i not in found.values():
                    found[k] = i
        if "code" in found or ("description" in found and "qty" in found):
            cols, start = found, n + 1
            break
    if not cols:
        cols = {"code": 0, "qty": 1, "price": 2}
    items = {i["code"]: i for i in item_data()}
    out, unknown = [], []

    def cell(r, k):
        i = cols.get(k)
        return r[i] if i is not None and i < len(r) else ""

    for r in rows[start:]:
        code = str(cell(r, "code")).strip().upper()
        if isinstance(cell(r, "code"), float) and float(cell(r, "code")).is_integer():
            code = str(int(cell(r, "code")))
        qty, price = cell(r, "qty"), cell(r, "price")
        desc = str(cell(r, "description")).strip()
        if not code and not desc:
            continue
        it = items.get(code)
        if code and not it:
            unknown.append(code)
        fmtn = lambda v: (f"{v:g}" if isinstance(v, float) else str(v)).strip()  # noqa: E731
        out.append({"code": code, "qty": fmtn(qty), "unit": str(cell(r, "unit")) or (it["unit"] if it else ""),
                    "ctn_qty": fmtn(cell(r, "ctn_qty")), "description": desc or (it["desc"] if it else ""),
                    "price": fmtn(price) if str(price).strip() != "" else (it["price"] if it else ""),
                    "item_id": it["id"] if it else "", "kind": "item"})
    if not out:
        return jsonify(error="No item lines found. The file needs columns like: Item code, Qty, Price."), 400
    return jsonify(rows=out, unknown=unknown[:20])


ITEM_SHEET_HEAD = ["Item code", "Item", "DC name (printed on the DC)", "Brand (record only)", "Cost code", "Category", "Group", "Unit", "Customer", "Rates GST exclusive"]


def _items_workbook(rows, cust_rows):
    """rows = the items at their normal price (Customer left empty); cust_rows = [(item row, customer name, price)] one per customer's own price."""
    import io

    import openpyxl
    from openpyxl.styles import Font, PatternFill
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "price"
    from . import cocheck
    cocheck.stamp(wb)
    ws.append([f"Company: {cocheck.label()}" if cocheck.label() else ""])
    ws["A1"].font = Font(bold=True, size=12)
    ws.append(ITEM_SHEET_HEAD)
    for c in ws[2]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E79")

    def line(it, cust, price, cost=None, own=None):
        """own = the customer's own (invoice text, DC name, brand, unit): the Item column is what prints on the invoice, the DC name column what prints on the DC."""
        name, dc, brand, unit = own or (it["name"], (it["dc_name"] if "dc_name" in it.keys() else "") or "", it["brand"] or "", it["unit"] or "")
        return [it["code"], name, dc, brand, (it["hbl_code"] if cost is None else cost) or "", it["category"] or "", it["grp"] or "", unit, cust, round((price or 0) / 100, 4)]
    for it in rows:
        ws.append(line(it, "", it["price"]))
    for it, cust, price, *more in cust_rows:                 # a customer's own row carries THAT customer's cost code and wording
        ws.append(line(it, cust, price, more[0] if more else None, more[1] if len(more) > 1 else None))
    for col, w in zip("ABCDEFGHIJ", (14, 34, 34, 28, 16, 18, 16, 8, 30, 20)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A3"
    ws.auto_filter.ref = f"A2:J{ws.max_row}"
    note = wb.create_sheet("How to use")
    for t in ("One row per item and price. A row with the Customer cell EMPTY is the item's normal price. A row with a customer name is THAT customer's own price for the item.",
              "The same item can appear many times, once for every customer who has a different price. When you choose a customer on an invoice only that customer's price is used.",
              "Change anything, then load the file with Items > Import from Excel and tick 'Update records that already exist'. The customer name must match a customer in the system.",
              "'Rates GST exclusive' is the price WITHOUT the 18% GST (the GST is added on the bill). Up to 4 decimals.",
              "The invoice prints the Item name. The DC prints the DC name next to it (empty = the item name is printed). Brand is only for your record and is never printed.",
              "On a row with a customer name, the Item and DC name are THAT customer's own wording: the same item code can have a different Item and DC name for every customer.",
              "Cost code = the code printed as EXP CODE on HBL memos (leave empty if there is none). Category: " + ", ".join(ITEM_CATEGORIES) + ".",
              "Never change the Item code of a row you want to update. Columns you delete from the file are simply not changed."):
        note.append([t])
    note.column_dimensions["A"].width = 160
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@bp.route("/items/import-sample")
def items_import_sample():
    """A ready-made Excel sheet with every column, to fill in and load with Items > Import from Excel."""
    def it(code, name, brand, cost, cat, unit, price, desc=""):
        return {"code": code, "name": name, "description": desc, "brand": brand, "hbl_code": cost, "category": cat, "grp": "", "unit": unit, "price": price}
    att, clip = it("ATT", "Attendance Register", "Noble / Solo as per our sample", "", "Stationery item", "Pcs", 12000), it("19MM", "Binder Clip 19mm", "Diamond", "SE00000123", "Stationery item", "Pkt", 4500)
    san = it("HS1", "Hand Sanitizer 500ml", "Dettol", "", "Hygiene product", "Pcs", 46000, "Hand sanitizer 500 ml")
    data = _items_workbook([att, clip, san], [(att, "Meezan Bank", 11440.68), (clip, "Meezan Bank", 3983.05), (att, "Another Customer Ltd", 11800)])
    return send_file(io.BytesIO(data), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True, download_name="items_import_sample.xlsx")


@bp.route("/items/export", methods=["GET", "POST"])
def items_export():
    """Every item and every customer's own price in one Excel sheet: edit in bulk and load it back (Import from Excel, tick Update).
    Sent from the Items page with items ticked (POST), only those come out: a ticked normal row gives the item and all its customer prices, a ticked customer row just that price."""
    cw, ca = rep_filter()
    ticked_items, ticked_cp = set(), set()
    if request.method == "POST":
        ticked_items = {int(v) for v in request.form.getlist("iid") if v.isdigit()}
        for v in request.form.getlist("cp"):
            c_, _, i_ = v.partition("-")
            if c_.isdigit() and i_.isdigit():
                ticked_cp.add((int(c_), int(i_)))
        if not ticked_items and not ticked_cp:
            flash("Tick the items you want to export first.", "err")
            return redirect(url_for("sales.items"))
    want = ticked_items | {i_ for _, i_ in ticked_cp}
    rows = [r for r in q("SELECT * FROM items WHERE kind IN ('item', 'service') AND active = 1 ORDER BY code") if request.method == "GET" or r["id"] in want]
    by_id = {r["id"]: r for r in rows}
    cust = [(by_id[r["item_id"]], r["cname"], r["price"], r["cost"] or "", (r["descr"] or "", r["dcn"] or "", r["brand"] or "", r["un"] or "")) for r in q(f"""SELECT cp.item_id, cp.customer_id, cp.price, cp.cost_code AS cost, cp.dc_name AS dcn, cp.description AS descr, cp.brand AS brand, cp.unit AS un, c.name AS cname FROM customer_prices cp JOIN customers c ON c.id = cp.customer_id
                                                                          WHERE 1 = 1 {cw} ORDER BY c.name COLLATE NOCASE""", ca)
            if r["item_id"] in by_id and (request.method == "GET" or r["item_id"] in ticked_items or (r["customer_id"], r["item_id"]) in ticked_cp)]
    if request.method == "POST":
        rows = [r for r in rows if r["id"] in ticked_items]              # a ticked customer row is exported as that customer's row only, not as the normal price
    cust.sort(key=lambda t: ((t[0]["code"] or "").upper(), (t[1] or "").upper()))
    return send_file(io.BytesIO(_items_workbook(rows, cust)), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name=f"items {today()}.xlsx")


@bp.route("/invoices/import-template")
def invoice_import_template():
    from .export import table_response
    sample = q("SELECT code, description, unit, price FROM items WHERE active = 1 AND kind = 'item' ORDER BY code LIMIT 3")
    rows = [[i["code"], 10, i["unit"] or "", "", i["price"], i["description"] or ""] for i in sample] or [["ITEM1", 10, "Box", "", 25000, ""]]
    return table_response("xlsx", "Invoice lines import", ["Item code", "Qty", "U/M", "CTN qty", "Price", "Description"], rows, {4})


@bp.route("/invoices/<int:iid>/dc.pdf")
def invoice_dc_pdf(iid):
    get_invoice(iid)
    return send_file(notify.dc_pdf(iid), mimetype="application/pdf")


@bp.route("/invoices/<int:iid>/delivered", methods=["POST"])
def invoice_delivered(iid):
    inv = get_invoice(iid)
    if inv["delivered_on"]:
        x("UPDATE invoices SET delivered_on = '', delivered_by = '' WHERE id = ?", (iid,))
        flash(f"Invoice {inv['number']} marked as NOT delivered.", "ok")
    else:
        x("UPDATE invoices SET delivered_on = ?, delivered_by = ? WHERE id = ?",
          (parse_date(request.form.get("date")) or today(), g.user["name"], iid))
        flash(f"Invoice {inv['number']} marked as delivered.", "ok")
    commit()
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.invoice_form", iid=iid))


def _ticked_ids():
    ids = [int(i) for i in request.form.getlist("inv") if str(i).isdigit()]
    for i in ids:
        get_invoice(i)               # access check: a rep or a locked login only reaches its own
    return ids


def _back_to_list():
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.invoices"))


@bp.route("/invoices/bulk-delivered", methods=["POST"])
def bulk_delivered():
    ids, yes = _ticked_ids(), request.form.get("state", "yes") == "yes"
    for i in ids:
        if yes:
            x("UPDATE invoices SET delivered_on = ?, delivered_by = ? WHERE id = ? AND void = 0", (today(), g.user["name"], i))
        else:
            x("UPDATE invoices SET delivered_on = '', delivered_by = '' WHERE id = ?", (i,))
    commit()
    flash(f"{len(ids)} invoice(s) marked {'delivered' if yes else 'NOT delivered'}.", "ok")
    return _back_to_list()


def stage_of(inv):
    """0 = bill not done, 1 = bill done, 2 = bill submitted."""
    return 2 if inv["submitted_on"] else (1 if inv["billed_on"] else 0)


def set_stage(iid, stage, who, on=None):
    """on = the submitted date (default today)."""
    if stage == 0:
        x("UPDATE invoices SET billed_on = '', billed_by = '', submitted_on = '', submitted_by = '' WHERE id = ?", (iid,))
    elif stage == 1:
        x("UPDATE invoices SET billed_on = ?, billed_by = ?, submitted_on = '', submitted_by = '' WHERE id = ?", (today(), who, iid))
    else:
        x("UPDATE invoices SET billed_on = CASE WHEN billed_on = '' THEN ? ELSE billed_on END, billed_by = CASE WHEN billed_on = '' THEN ? ELSE billed_by END, "
          "submitted_on = ?, submitted_by = ? WHERE id = ?", (on or today(), who, on or today(), who, iid))


@bp.route("/invoices/<int:iid>/billstage", methods=["POST"])
def invoice_billstage(iid):
    """One button: 1st click = bill done, 2nd click = bill submitted, 3rd click = back to not done."""
    inv = get_invoice(iid)
    if inv["void"]:
        abort(400, "A void invoice has no bill status.")
    cur = stage_of(inv)
    nxt = max(cur - 1, 0) if request.form.get("undo") else (cur + 1) % 3          # "undo" = back one step (submitted -> done -> not done)
    set_stage(iid, nxt, g.user["name"])
    commit()
    flash(f"Invoice {inv['number']}: {('bill not done', 'bill done', 'bill submitted')[nxt]}.", "ok")
    return _back_to_list() if request.form.get("back") else redirect(url_for("sales.invoice_form", iid=iid))


def _submit_date():
    """The date the bills were handed over (a date box next to the Submitted buttons); today if empty. Not in the future."""
    d = parse_date(request.form.get("sub_date")) or today()
    return min(d, today())


@bp.route("/invoices/bulk-bill", methods=["POST"])
def bulk_bill():
    ids = _ticked_ids()
    st = request.form.get("stage", "done")
    if st == "unsubmit":                 # undo submitted only: the bill stays made
        for i in ids:
            x("UPDATE invoices SET submitted_on = '', submitted_by = '' WHERE id = ?", (i,))
        commit()
        flash(f"{len(ids)} invoice(s): submitted taken off (bill stays made).", "ok")
        return _back_to_list()
    stage = {"done": 1, "submitted": 2, "clear": 0}.get(st, 1)
    on = _submit_date() if stage == 2 else None
    for i in ids:
        set_stage(i, stage, g.user["name"], on)
    commit()
    flash(f"{len(ids)} invoice(s): {('bill not done', 'bill done', 'bill submitted on ' + nice_date(on) if on else '')[stage]}.", "ok")
    return _back_to_list()


@bp.route("/invoices/bulk-submitted", methods=["POST"])
def bulk_submitted():
    ids, yes = _ticked_ids(), request.form.get("state", "yes") == "yes"
    for i in ids:
        if yes:
            x("UPDATE invoices SET submitted_on = ?, submitted_by = ? WHERE id = ? AND void = 0", (today(), g.user["name"], i))
        else:
            x("UPDATE invoices SET submitted_on = '', submitted_by = '' WHERE id = ?", (i,))
    commit()
    flash(f"{len(ids)} bill(s) marked {'submitted' if yes else 'NOT submitted'}.", "ok")
    return _back_to_list()


@bp.route("/invoices/print", methods=["POST"])
def invoices_print():
    """Ticked invoices as one PDF in the HBL pack page style. Summary / item summary / the bill pack take the next summary number (the same series the
    HBL batch billing uses); the pack also makes the linked sales tax invoice (MR- number) for GST companies."""
    from flask import Response
    from . import batchpdf, billsum, gstinv
    from .companies import co_images, co_settings
    what = request.form.get("what")
    if what not in ("invoices", "dcs", "slips", "summary", "items", "pack", "billpack", "invdc", "separate"):
        abort(400)
    ids = _ticked_ids()
    if not ids:
        flash("Tick at least one invoice first.", "err")
        return _back_to_list()
    if len(ids) > 400:
        flash("Tick at most 400 invoices at a time.", "err")
        return _back_to_list()
    items = batchpdf.collect(ids)
    cos = {d["inv"]["company_id"] for d in items}
    if what in ("summary", "items", "pack", "billpack", "separate") and len(cos) > 1:
        flash("A summary is for one company. Tick the invoices of one company.", "err")
        return _back_to_list()
    if what == "separate" and (len({d["inv"]["customer_id"] for d in items}) > 1 or items[0]["inv"]["customer_id"] not in billsum.single_customers()):
        flash("The receiving page is for ONE customer whose bills stay separate (like JS Bank). Tick the bills of that customer only, or switch it on in Customers > Edit > Bills are sent.", "err")
        return _back_to_list()
    if what in ("summary", "items", "pack", "billpack"):
        kinds = {}
        for d in items:
            kinds[d["btype"] or "type not set"] = kinds.get(d["btype"] or "type not set", 0) + 1
        if len(kinds) > 1 and any(k != "type not set" for k in kinds):
            flash("These bills are of different branch types (" + ", ".join(f"{k}: {n}" for k, n in sorted(kinds.items())) + "). A summary holds one type only: "
                  "choose the Type in the filter, tick that group, and make its summary.", "err")
            return _back_to_list()
    cid = items[0]["inv"]["company_id"]
    s_, imgs = co_settings(cid), co_images(cid)
    summ_no = ""
    if what in ("summary", "items", "pack", "billpack", "separate"):
        try:
            sm, _created = billsum.summary_for(cid, ids, g.user["id"], today())
        except billsum.SummaryClash as e:
            flash(str(e), "err")
            return _back_to_list()
        summ_no = sm["number"]
    if what == "pack":
        company = get_company(cid)
        stis, label_no = [], ""
        if company["gst_registered"]:
            gi = gstinv.pack_gst(cid, items, sm, g.user["id"])
            label_no = gstinv.label(gi)
            from .stipdf import sales_tax_invoice
            for lab in ("CUSTOMER COPY", "OFFICE COPY (return signed)"):
                path = notify._pdf_path(f"_sti_{gi['id']}.pdf")
                sales_tax_invoice(path, gi, label_no, s_, lab)
                with open(path, "rb") as fh:
                    stis.append(fh.read())
        hbl_c = company["hbl_customer_id"]
        pdf = batchpdf.build_pack(items, s_, imgs, summ_no, stis, undertaking=bool(hbl_c) and {d["inv"]["customer_id"] for d in items} == {hbl_c}, gst_label=label_no)
    elif what == "separate":      # one receiving page, then every bill followed by its own undertaking
        pdf = batchpdf.build_separate(items, s_, imgs, summ_no)
    elif what == "billpack":      # branch summary, item summary, then for every bill: its invoice followed by its DC
        pdf = batchpdf.build_billpack(items, s_, imgs, summ_no)
    elif what == "invdc":         # no summary: for every bill its invoice, then its DC
        pdf = batchpdf.build_invdc(items, s_, imgs)
    else:
        pdf = batchpdf.build(items, what, s_, imgs, summary_no=summ_no)
    if what in ("invoices", "pack", "billpack", "invdc", "separate"):          # printing the bills = the bills are made: show "Bill done" where nothing was marked yet
        for d in items:
            if not d["inv"]["void"] and stage_of(d["inv"]) == 0:
                set_stage(d["inv"]["id"], 1, g.user["name"])
        commit()
    label = {"invoices": "Invoices", "dcs": "DCs", "slips": "Slips", "summary": "Summary", "items": "Item_summary", "pack": "Bill_pack", "billpack": "Bill_pack", "invdc": "Invoice_DC", "separate": "Receiving"}[what]
    nums = sorted((d["inv"]["number"] for d in items), key=inv_no_key)
    names = {d["inv"]["cname"] for d in items}
    span = str(nums[0]) if nums[0] == nums[-1] else f"{nums[0]}-{nums[-1]}"
    fname = f"{span}_{batchpdf.safe_name(next(iter(names)) if len(names) == 1 else 'customers')}_{label}.pdf"
    return Response(pdf, mimetype="application/pdf", headers={"Content-Disposition": f'inline; filename="{fname}"'})


def _summary_filter(a):
    """The filters of the Summaries tab (same idea as the Invoices tab): search, customer, dates, submitted. Returns (where, args) on bill_summaries s."""
    from .auth import co_in
    cw, ca = co_in("s.company_id")
    where, args = " " + cw + " ", dict(ca)
    on = "SELECT l.summary_id FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id JOIN customers c ON c.id = i.customer_id WHERE "
    sq = (a.get("q") or "").strip()
    if sq.isdigit():                    # a number: the summary itself, or the summary that holds that invoice / DC
        where += f" AND (s.number = :sqn OR s.old_number = :sqn OR s.id IN ({on}i.number = :sqn) OR s.id IN ({on}i.id IN (SELECT invoice_id FROM hbl_dcs WHERE dc_no = :sqn)))"
        args["sqn"] = int(sq)
    elif sq:
        where += f" AND s.id IN ({on}c.name LIKE :sq OR i.po_no LIKE :sq OR i.ref_no LIKE :sq OR CAST(i.number AS TEXT) LIKE :sq OR i.deliver_to LIKE :sq)"
        args["sq"] = f"%{sq}%"
    if (a.get("customer") or "").strip():
        where += f" AND s.id IN ({on}c.name LIKE :cust)"
        args["cust"] = f"%{a['customer'].strip()}%"
    if a.get("rep", type=int) and not is_rep():
        where += f" AND s.id IN ({on}i.rep_id = :rep)"
        args["rep"] = a.get("rep", type=int)
    if (a.get("po") or "").strip():
        where += f" AND s.id IN ({on}i.po_no = :po)"
        args["po"] = a["po"].strip()
    if parse_date(a.get("from")):
        where += " AND s.date >= :from"
        args["from"] = a["from"]
    if parse_date(a.get("to")):
        where += " AND s.date <= :to"
        args["to"] = a["to"]
    live = "FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = s.id AND i.void = 0"
    if a.get("submitted") == "all":
        where += f" AND EXISTS (SELECT 1 {live}) AND NOT EXISTS (SELECT 1 {live} AND i.submitted_on = '')"
    elif a.get("submitted") == "part":
        where += f" AND EXISTS (SELECT 1 {live} AND i.submitted_on != '') AND EXISTS (SELECT 1 {live} AND i.submitted_on = '')"
    elif a.get("submitted") == "none":
        where += f" AND NOT EXISTS (SELECT 1 {live} AND i.submitted_on != '')"
    return where, args


@bp.route("/summaries")
def summaries():
    """Every summary made from the Invoices tab (and the HBL batch billings), with an Undo for the wrong ones."""
    from .auth import co_in
    cw, ca = co_in("s.company_id")
    sf_w, sf_a = _summary_filter(request.args)
    paid_f = request.args.get("paid") if request.args.get("paid") in ("unpaid", "part", "paid", "notpaid") else ""
    rows = q(f"""SELECT s.*, co.code AS cocode,
                   (SELECT COUNT(*) FROM bill_summary_invoices l WHERE l.summary_id = s.id) AS n,
                   (SELECT group_concat(number, ', ') FROM (SELECT i.number FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = s.id ORDER BY i.number LIMIT 6)) AS nums,
                   (SELECT group_concat(name, ', ') FROM (SELECT DISTINCT c.name FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id JOIN customers c ON c.id = i.customer_id WHERE l.summary_id = s.id ORDER BY c.name)) AS custs,
                   (SELECT SUM(i.total) FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = s.id) AS total,
                   (SELECT g.prefix || g.number FROM gst_invoices g WHERE g.id = s.gst_id) AS gst_no,
                   (SELECT COUNT(*) FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = s.id AND i.void = 0) AS n_live,
                   (SELECT COUNT(*) FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = s.id AND i.void = 0 AND i.submitted_on != '') AS n_sub,
                   (SELECT MAX(i.submitted_on) FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = s.id AND i.void = 0) AS sub_last
                 FROM bill_summaries s LEFT JOIN companies co ON co.id = s.company_id WHERE 1 = 1 {sf_w} ORDER BY s.number DESC LIMIT {2000 if paid_f else 300}""", sf_a)
    hbl = q(f"""SELECT bl.sumno, bl.sinv, bl.po_no, bl.date, b.company_id FROM hbl_billings bl JOIN po_batches b ON b.id = bl.batch_id
                WHERE 1 = 1 {cw.replace('s.company_id', 'b.company_id')} ORDER BY bl.id DESC LIMIT 100""", ca)
    groups = {r["id"]: [] for r in rows}
    if groups:
        for r in q(f"""SELECT l.summary_id, i.id, i.customer_id, i.number FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id
                       WHERE i.void = 0 AND l.summary_id IN ({','.join('?' * len(groups))})""", list(groups)):
            groups[r["summary_id"]].append(r)
    pay = _summary_paid(groups)
    if paid_f:
        rows = [r for r in rows if (pay[r["id"]]["state"] in ("unpaid", "part") if paid_f == "notpaid" else pay[r["id"]]["state"] == paid_f)][:300]
    due = sum(pay[r["id"]]["open"] for r in rows)
    free = q(f"""SELECT COUNT(*) AS n FROM invoices i WHERE i.void = 0 {cw.replace('s.company_id', 'i.company_id')} AND {NO_SUMMARY_SQL}""", ca, one=True)["n"]
    return render_template("summaries.html", rows=rows, hbl=hbl, pay=pay, paid_f=paid_f, due=due, total=sum(r["total"] or 0 for r in rows), free=free,
                           custs=scoped_customer_list(False), reps=q("SELECT * FROM reps ORDER BY name"))


def _xlsx_response(wb, name):
    buf = io.BytesIO()
    wb.save(buf)
    return send_file(io.BytesIO(buf.getvalue()), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True, download_name=name)


def _style_head(ws, row=1):
    from openpyxl.styles import Font, PatternFill
    for c in ws[row]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E79")
    ws.freeze_panes = ws.cell(row=row + 1, column=1)


@bp.route("/summaries/export")
def summaries_export():
    """Every summary of the list (same company / search filter as the page) in one Excel with the 3 tabs: Branch summary, Item summary, Item wise."""
    sf_w, sf_a = _summary_filter(request.args)
    sids = [r["id"] for r in q(f"SELECT s.id FROM bill_summaries s WHERE 1 = 1 {sf_w} ORDER BY s.number LIMIT 300", sf_a)]
    return _excel_or_message(lambda: _xlsx_response(_summaries_workbook(sids), f"summaries {today()}.xlsx"))


def _excel_or_message(build):
    """Make the Excel; if anything in the data breaks it, say exactly what (and where) on the Summaries page instead of a blank server error."""
    import traceback
    try:
        return build()
    except Exception as e:  # noqa: BLE001
        tb = traceback.extract_tb(e.__traceback__)
        where = f"{os.path.basename(tb[-1].filename)} line {tb[-1].lineno}" if tb else ""
        try:
            with open(os.path.join(current_app.config["DATA_DIR"], "excel_error.log"), "a") as fh:
                fh.write(now() + "\n" + traceback.format_exc() + "\n")
        except Exception:  # noqa: BLE001
            pass
        flash(f"The Excel could not be made: {type(e).__name__}: {str(e)[:200]} ({where}). Please send this message to support.", "err")
        return redirect(url_for("sales.summaries"))


def _safe_sheet(sheet):
    """Excel refuses control characters (a stray bell / escape character from an old import or a PDF); strip them so one bad cell cannot break the whole export."""
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    plain = sheet.append

    def append(row):
        plain([ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v for v in row])
        n = sheet._current_row
        sheet.last_row = [sheet.cell(n, i + 1) for i in range(len(row))]          # sheet[sheet.max_row] counts every cell again: minutes on a big file
    sheet.append = append
    return sheet


def _summaries_workbook(sids):
    """The Excel of one or more summaries, three tabs holding only what the printed PDFs show: Branch summary, Item summary, Item wise.
    The last column of every tab is the summary number."""
    import copy
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from . import batchpdf
    cw, ca = rep_filter()
    m = lambda p: round((p or 0) / 100, 2)  # noqa: E731
    thin = Side(style="thin", color="999999")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    strong = Font(bold=True)
    per = []
    for sid in sids:
        s = _summary_or_404(sid)
        ids = [r["invoice_id"] for r in q(f"SELECT l.invoice_id FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id JOIN customers c ON c.id = i.customer_id WHERE l.summary_id = :sid {cw}", dict(ca, sid=sid))]
        per.append((s, batchpdf.collect(ids) if ids else []))
    wb = openpyxl.Workbook()
    ws = _safe_sheet(wb.active)
    ws.title = "Branch summary"

    def head(sheet, cols, widths):
        sheet.append(cols)
        for c in sheet[1]:
            c.font, c.fill, c.border = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E79"), box
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        sheet.row_dimensions[1].height = 32
        sheet.freeze_panes = "A2"
        for i, w in enumerate(widths):
            sheet.column_dimensions[openpyxl.utils.get_column_letter(i + 1)].width = w

    def boxed(cells, font=None):
        """Same look for a whole row: made once and copied, a style set cell by cell is slow on a big file."""
        if font:
            cells[0].font = font
        cells[0].border = box
        for c in cells[1:]:
            c._style = copy.copy(cells[0]._style)

    def bold(sheet):
        boxed(sheet.last_row, strong)

    head(ws, ["SR. NO.", "BR. / COST CODE", "DC NO.", "INVOICE NO.", "RQ. NO.", "P.O NO.", "BRANCH NAME / DEPARTMENT", "EXEMPTED AMOUNT", "AMOUNT WITHOUT GST", "GST AMOUNT", "NET AMOUNT",
              "SUMMARY NO"], [7, 12, 10, 12, 12, 16, 40, 14, 16, 13, 14, 12])
    for s, items in per:
        rows = batchpdf.summary_rows(items)
        for r in rows:
            ws.append(r[:7] + [m(r[7]), m(r[8]), m(r[9]), m(r[10]), s["number"]])
            boxed(ws.last_row)
        if rows:
            ws.append(["", "", "", "", "", "", "GRAND TOTAL", sum(m(r[7]) for r in rows), sum(m(r[8]) for r in rows), sum(m(r[9]) for r in rows), sum(m(r[10]) for r in rows), s["number"]])
            bold(ws)
    it = _safe_sheet(wb.create_sheet("Item summary"))
    head(it, ["DENO", "NAME OF ITEMS", "UNIT", "PRICE", "AMOUNT EXCL S.Tax", "TAX %", "TAX VALUE", "TOTAL AMOUNT INCLS TAX", "SUMMARY NO"], [9, 60, 9, 11, 16, 8, 13, 18, 12])
    for s, items in per:
        ex = tax_ = 0
        for a in batchpdf.merged_items(items):
            t = batchpdf.rnd(a["amt"] * a["rate"] / 100)
            it.append([a["qty"] or "", a["name"], a["unit"], round((a["price"] or 0) / 100, 4) if a["price"] else "", m(a["amt"]), a["rate"], m(t), m(a["amt"] + t), s["number"]])
            boxed(it.last_row)
            ex += a["amt"]
            tax_ += t
        if items:
            it.append(["", "", "", "TOTAL", m(ex), "", m(tax_), m(ex + tax_), s["number"]])
            bold(it)
    iw = _safe_sheet(wb.create_sheet("Item wise"))                    # every item line of every invoice, grouped by item
    head(iw, ["Item code", "Description", "Invoice no", "Branch code", "Branch", "PO no", "Unit", "Qty", "Rate", "Amount", "SUMMARY NO"], [14, 46, 11, 12, 34, 16, 8, 10, 12, 16, 12])
    for s, items in per:
        lines = [(d, l) for d in items for l in d["lines"] if l["kind"] == "item" and l["percent"] is None]
        lines.sort(key=lambda t: ((t[1]["hcode"] or t[1]["code"] or "").upper(), (t[1]["description"] or "").upper(), inv_no_key(t[0]["inv"]["number"])))
        prev = prev_key = None
        sub_q = sub_a = 0
        for d, l in lines + [(None, None)]:
            code = (l["hcode"] or l["code"] or "") if l else ""
            key = (code, (l["description"] or "") if l else "")
            if prev is not None and key != prev_key:
                iw.append(["", f"Total {prev}", "", "", "", "", "", sub_q, "", m(sub_a), s["number"]])
                for c_ in iw.last_row:
                    c_.font = strong
                sub_q = sub_a = 0
            if not l:
                break
            prev, prev_key = code or l["description"], key
            iw.append([code, l["description"], d["inv"]["number"], d["cc"], d["loc"], d["po"], l["unit"], l["qty"], round((l["rate"] or 0) / 100, 4) if l["rate"] is not None else "", m(l["amount"]), s["number"]])
            sub_q += l["qty"] or 0
            sub_a += l["amount"] or 0
    return wb


@bp.route("/summaries/<int:sid>/excel")
def summary_excel(sid):
    """One summary in Excel, the same as its printed PDF: tab 1 = Branch summary, tab 2 = Item summary, tab 3 = Item wise."""
    s = _summary_or_404(sid)
    return _excel_or_message(lambda: _xlsx_response(_summaries_workbook([sid]), f"summary {s['number']}.xlsx"))


@bp.route("/summaries/excel", methods=["POST"])
def summaries_excel():
    """The ticked summaries (one or more) in one Excel with the same 3 tabs; the last column says which summary each row belongs to."""
    sids = [int(v) for v in request.form.getlist("sid") if v.isdigit()]
    if not sids:
        flash("Tick one or more summaries first.", "err")
        return redirect(url_for("sales.summaries"))
    for sid in sids:
        _summary_or_404(sid)
    return _excel_or_message(lambda: _xlsx_response(_summaries_workbook(sorted(sids)), "summaries " + ("_".join(str(q("SELECT number FROM bill_summaries WHERE id = ?", (i,), one=True)["number"]) for i in sorted(sids))[:60]) + ".xlsx"))


@bp.route("/summaries/renumber", methods=["GET", "POST"])
def summaries_renumber():
    """Move summary numbers to another series (5000 -> 6000 ...): shows old and new first, changes only when the button is pressed."""
    from . import billsum
    from .auth import allowed_companies
    al = allowed_companies()
    cos = [c for c in companies() if not al or c["id"] in al]
    v = request.values
    cid = v.get("company", type=int) or next((c["id"] for c in cos if "MR2" in f"{c['code']} {c['name']}".upper().replace(" ", "")), cos[0]["id"] if cos else 0)
    if cid not in [c["id"] for c in cos]:
        abort(403)
    d = billsum.renumber_defaults(cid)
    first, last, new = [v.get(k, d[i] if k not in v else 0, type=int) for i, k in enumerate(("first", "last", "new"))]
    rows, problem = billsum.renumber_plan(cid, first, last, new)
    if request.method == "POST":
        ticked = set(request.form.getlist("sid", type=int))
        todo = [r for r in rows if r["id"] in ticked]
        taken = billsum.renumber_taken(cid, todo)
        if problem or not todo:
            flash(problem or "Nothing was changed: tick at least one summary.", "err")
        elif taken:
            flash(f"Nothing was changed: number {', '.join(map(str, taken[:8]))} is already used by another summary.", "err")
        else:
            billsum.renumber(cid, todo)
            flash(f"Done: {len(todo)} summaries changed, {todo[0]['number']} is now {todo[0]['new']}"
                  + (f" and {todo[-1]['number']} is now {todo[-1]['new']}" if len(todo) > 1 else "") + f". The next new summary will be {billsum.next_summary_no(cid)}. "
                  "Print the summaries again so the paper has the new number.", "ok")
            return redirect(url_for("sales.summaries"))
        return redirect(url_for("sales.summaries_renumber", company=cid, first=first, last=last, new=new))
    return render_template("summaries_renumber.html", cos=cos, cid=cid, first=first, last=last, new=new, rows=rows, problem=problem, taken=billsum.renumber_taken(cid, rows))


@bp.route("/summaries/from-file", methods=["GET", "POST"])
def summaries_from_file():
    """Put bills that are already in the ERP on their old summary numbers, from an Excel file: check first, then a button."""
    from . import billsum
    cust = request.form.get("customer", type=int)
    plan, rows = None, []
    if request.method == "POST":
        if not cust:
            flash("Please choose the customer.", "err")
            return redirect(url_for("sales.summaries_from_file"))
        check_customer_access(q("SELECT * FROM customers WHERE id = ?", (cust,), one=True))
        try:
            if request.form.get("rows"):
                rows = [[str(a).strip().upper(), int(b), parse_date(c) or ""] for a, b, c in json.loads(request.form["rows"])]
            else:
                f = request.files.get("file")
                if not f or not f.filename:
                    raise ValueError("Please choose the Excel file.")
                rows = billsum.read_summary_file(io.BytesIO(f.read()))
        except ValueError as e:
            flash(str(e), "err")
            return redirect(url_for("sales.summaries_from_file"))
        plan = billsum.file_plan(cust, rows)
        if request.form.get("go") and plan["groups"]:
            n = billsum.file_apply(cust, plan, g.user["id"], g.user["name"])
            flash(f"Done: {n} bills are on {len(plan['groups'])} summaries ({', '.join(str(k['number']) for k in plan['groups'][:12])}) and marked submitted.", "ok")
            return redirect(url_for("sales.summaries", customer=q("SELECT name FROM customers WHERE id = ?", (cust,), one=True)["name"]))
    return render_template("summaries_from_file.html", custs=scoped_customer_list(False), cust=cust, plan=plan, rows=json.dumps(rows))


def _summary_or_404(sid):
    from .auth import allowed_companies
    s = q("SELECT s.*, co.code AS cocode, (SELECT g.prefix || g.number FROM gst_invoices g WHERE g.id = s.gst_id AND g.void = 0) AS gst_no FROM bill_summaries s LEFT JOIN companies co ON co.id = s.company_id WHERE s.id = ?", (sid,), one=True)
    if not s:
        abort(404)
    al = allowed_companies()
    if al and s["company_id"] not in al:
        abort(403)
    return s


@bp.route("/summaries/<int:sid>")
def summary_view(sid):
    """Click a summary number: its invoices come up again. Open one to change its price, or take it out of the summary (it becomes 'not billed' again)."""
    from . import billsum
    s = _summary_or_404(sid)
    cw, ca = rep_filter()
    rows = q(f"""SELECT i.*, c.name AS customer, b.name AS branch, b.code AS bcode FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id JOIN customers c ON c.id = i.customer_id
                 LEFT JOIN customer_branches b ON b.id = i.branch_id WHERE l.summary_id = :sid {cw} ORDER BY i.number""", dict(ca, sid=sid))
    gst_ok = bool(get_company(s["company_id"])["gst_registered"]) if s["company_id"] else False
    gst = q("SELECT id, prefix || number AS no, total, date FROM gst_invoices WHERE id = ? AND void = 0", (s["gst_id"],), one=True) if s["gst_id"] else None
    live = [r for r in rows if not r["void"]]
    sub_dates = sorted({r["submitted_on"] for r in live if r["submitted_on"]})
    return render_template("summary_view.html", s=s, rows=rows, total=sum(r["total"] or 0 for r in rows), stage_of=stage_of, gst_ok=gst_ok, gst=gst,
                           n_live=len(live), n_sub=sum(1 for r in live if r["submitted_on"]), sub_dates=sub_dates, today=today(), single=bool(rows) and rows[0]["customer_id"] in billsum.single_customers(),
                           pay=_summary_paid({sid: [r for r in live]})[sid])


def _summary_paid(groups):
    """{summary id: paid_status(...)} for {summary id: its invoice rows (need id, customer_id)}. One payment run per customer."""
    from .ledger import paid_by_invoice, paid_status
    info, out = {}, {}
    for sid_, invs in groups.items():
        for r in invs:
            if r["customer_id"] not in info:
                info[r["customer_id"]] = paid_by_invoice(r["customer_id"])
        merged = {}
        for r in invs:
            merged.update(info[r["customer_id"]])
        out[sid_] = paid_status([r["id"] for r in invs], merged)
        out[sid_]["n"] = len(invs)
        out[sid_]["left"] = [r for r in invs if (merged.get(r["id"]) or {}).get("open")]
    return out


@bp.route("/summaries/<int:sid>/date", methods=["POST"])
def summary_date(sid):
    """Change the date printed on a summary (and the sales tax invoice made from it, so both agree)."""
    s = _summary_or_404(sid)
    d = (request.form.get("date") or "").strip()
    try:
        datetime.date.fromisoformat(d)
    except ValueError:
        flash("Please pick a valid date.", "err")
        return redirect(url_for("sales.summary_view", sid=sid))
    x("UPDATE bill_summaries SET date = ? WHERE id = ?", (d, sid))
    if s["gst_id"] and request.form.get("with_gst"):
        x("UPDATE gst_invoices SET date = ? WHERE id = ?", (d, s["gst_id"]))
    commit()
    flash(f"Summary {s['number']} date is now {nice_date(d)}.", "ok")
    return redirect(url_for("sales.summary_view", sid=sid))


@bp.route("/summaries/<int:sid>/remove/<int:iid>", methods=["POST"])
def summary_remove(sid, iid):
    """Take one invoice out of a summary: it is free (and marked 'bill not done') again. The last one out cancels the summary."""
    s = _summary_or_404(sid)
    inv = get_invoice(iid)
    if not q("SELECT 1 FROM bill_summary_invoices WHERE summary_id = ? AND invoice_id = ?", (sid, iid), one=True):
        flash("That invoice is not on this summary.", "err")
        return redirect(url_for("sales.summary_view", sid=sid))
    x("DELETE FROM bill_summary_invoices WHERE summary_id = ? AND invoice_id = ?", (sid, iid))
    set_stage(iid, 0, g.user["name"])
    commit()
    msg = f"Invoice {inv['number']} is out of summary {s['number']} and marked: bill not done."
    if not q("SELECT 1 FROM bill_summary_invoices WHERE summary_id = ?", (sid,), one=True):
        from . import billsum
        flash(msg + " " + billsum.cancel_summary(sid), "ok")
        return redirect(url_for("sales.summaries"))
    if s["gst_no"]:
        msg += f" The sales tax invoice {s['gst_no']} was made with the old list: void it on the GST invoices page, then press Make GST invoice here again."
    flash(msg, "ok")
    return redirect(url_for("sales.summary_view", sid=sid))


@bp.route("/summaries/<int:sid>/add", methods=["POST"])
def summary_add(sid):
    """Put more invoices on a summary (type their numbers). An invoice that is already on another summary is stopped with a warning."""
    from . import billsum
    s = _summary_or_404(sid)
    back = redirect(url_for("sales.summary_view", sid=sid))
    nums = []
    for t in re.split(r"[\s,;]+", request.form.get("nums") or ""):
        d = "".join(ch for ch in t if ch.isdigit())
        if d and int(d) not in nums:
            nums.append(int(d))
    if not nums:
        flash("Type the invoice number(s) to add, e.g. 1203, 1204.", "err")
        return back
    have = q("SELECT i.id, i.number, COALESCE(NULLIF(i.branch_type, ''), b.branch_type, '') AS bt FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id "
             "LEFT JOIN customer_branches b ON b.id = i.branch_id WHERE l.summary_id = ?", (sid,))
    kinds = {r["bt"] for r in have if r["bt"]}
    errs, add, already = [], [], []
    for n in nums:
        r = q("SELECT i.id, i.number, i.void, i.customer_id, COALESCE(NULLIF(i.branch_type, ''), b.branch_type, '') AS bt FROM invoices i "
              "LEFT JOIN customer_branches b ON b.id = i.branch_id WHERE i.company_id = ? AND i.number = ? ORDER BY i.void LIMIT 1", (s["company_id"], n), one=True)
        if not r:
            errs.append(f"invoice {n} was not found in {s['cocode']}")
        elif r["void"]:
            errs.append(f"invoice {n} is voided")
        elif any(h["id"] == r["id"] for h in have):
            already.append(str(n))
        elif r["bt"] and kinds and r["bt"] not in kinds:
            errs.append(f"invoice {n} is branch type {r['bt']}, this summary is {', '.join(sorted(kinds))}")
        else:
            get_customer(r["customer_id"])
            add.append(r)
    taken = billsum.on_summaries([r["id"] for r in add], except_summary=sid)
    if errs or taken:
        msg = (billsum.clash_text(taken) + " ") if taken else "Stopped: "
        if errs:
            msg += "; ".join(errs) + "."
        flash(msg + " Nothing was added.", "err")
        return back
    for r in add:
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, r["id"]))
        inv = q("SELECT billed_on, submitted_on FROM invoices WHERE id = ?", (r["id"],), one=True)
        if stage_of(inv) == 0:
            set_stage(r["id"], 1, g.user["name"])
    commit()
    msg = ""
    if add:
        msg = f"Invoice {', '.join(str(r['number']) for r in add)} added to summary {s['number']} and marked: bill done."
        if s["gst_no"]:
            msg += f" The sales tax invoice {s['gst_no']} was made with the old list: void it on the GST invoices page, then press Make GST invoice here again."
    if already:
        msg += f" Invoice {', '.join(already)} was already on this summary."
    flash(msg.strip(), "ok")
    return back


@bp.route("/summaries/<int:sid>/gst", methods=["POST"])
def summary_gst(sid):
    """Make the sales tax (GST) invoice of this summary: one MR- invoice for all its bills, dated the summary date. If it was made already, it opens."""
    from . import batchpdf, gstinv
    s = _summary_or_404(sid)
    back = redirect(url_for("sales.summary_view", sid=sid))
    if not get_company(s["company_id"])["gst_registered"]:
        flash(f"{s['cocode']} is not GST registered, so it has no sales tax invoice.", "err")
        return back
    ids = [r["invoice_id"] for r in q("SELECT l.invoice_id FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = ? AND i.void = 0", (sid,))]
    if not ids:
        flash("This summary has no invoices.", "err")
        return back
    marks = ",".join("?" * len(ids))
    other = q(f"""SELECT i.number, g.prefix || g.number AS gno, g.id AS gid FROM gst_invoice_links l JOIN gst_invoices g ON g.id = l.gst_id JOIN invoices i ON i.id = l.invoice_id
                  WHERE g.void = 0 AND l.invoice_id IN ({marks}) ORDER BY i.number""", ids)
    if other:
        same = {o["gid"] for o in other}
        if len(same) == 1 and len(other) == len(ids) and q("SELECT COUNT(*) AS n FROM gst_invoice_links WHERE gst_id = ?", (other[0]["gid"],), one=True)["n"] == len(ids):
            x("UPDATE bill_summaries SET gst_id = ? WHERE id = ?", (other[0]["gid"], sid))
            commit()
            flash(f"This summary already has sales tax invoice {other[0]['gno']}.", "ok")
            return redirect(url_for("gst.view", gid=other[0]["gid"]))
        flash("Stopped: " + "; ".join(f"invoice {o['number']} is already on sales tax invoice {o['gno']}" for o in other[:8])
              + ". Void that sales tax invoice first (GST invoices page), then press Make GST invoice again.", "err")
        return back
    custs = q(f"SELECT COUNT(DISTINCT customer_id) AS n FROM invoices WHERE id IN ({marks})", ids, one=True)["n"]
    if custs > 1:
        flash("The invoices on this summary belong to different customers. One sales tax invoice is for one customer.", "err")
        return back
    gi = gstinv.pack_gst(s["company_id"], batchpdf.collect(ids), s, g.user["id"], date=s["date"])
    flash(f"Sales tax invoice {gstinv.label(gi)} made for summary {s['number']} ({len(ids)} bills): total {settings().get('currency', 'Rs')} {fmt(gi['total'])}.", "ok")
    return redirect(url_for("gst.view", gid=gi["id"]))


@bp.route("/summaries/<int:sid>/submitted", methods=["POST"])
def summary_submitted(sid):
    """Mark every bill on this summary submitted on the date given (HBL takes the whole summary at once), or undo that."""
    s = _summary_or_404(sid)
    ids = [r["invoice_id"] for r in q("SELECT l.invoice_id FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = ? AND i.void = 0", (sid,))]
    if request.form.get("state") == "no":
        for i in ids:
            x("UPDATE invoices SET submitted_on = '', submitted_by = '' WHERE id = ?", (i,))
        commit()
        flash(f"Summary {s['number']}: submitted taken off its {len(ids)} bill(s). They stay bill done.", "ok")
    else:
        on = _submit_date()
        for i in ids:
            set_stage(i, 2, g.user["name"], on)
        commit()
        flash(f"Summary {s['number']}: all {len(ids)} bill(s) marked submitted on {nice_date(on)}.", "ok")
    return redirect(url_for("sales.summary_view", sid=sid))


@bp.route("/summaries/<int:sid>/cancel", methods=["POST"])
def summary_cancel(sid):
    from . import billsum
    s = q("SELECT company_id FROM bill_summaries WHERE id = ?", (sid,), one=True)
    if s:
        from .auth import allowed_companies
        al = allowed_companies()
        if al and s["company_id"] not in al:
            abort(403)
    flash(billsum.cancel_summary(sid), "ok")
    return redirect(url_for("sales.summaries"))


@bp.route("/invoices/<int:iid>/submitted", methods=["POST"])
def invoice_submitted(iid):
    """The bill has (or has not) been submitted to the customer / bank for payment."""
    inv = get_invoice(iid)
    if inv["submitted_on"]:
        x("UPDATE invoices SET submitted_on = '', submitted_by = '' WHERE id = ?", (iid,))
        flash(f"Invoice {inv['number']} marked as NOT submitted.", "ok")
    else:
        x("UPDATE invoices SET submitted_on = ?, submitted_by = ? WHERE id = ?",
          (parse_date(request.form.get("date")) or today(), g.user["name"], iid))
        flash(f"Invoice {inv['number']} marked as bill submitted.", "ok")
    commit()
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.invoice_form", iid=iid))


@bp.route("/invoices/<int:iid>/email", methods=["POST"])
def invoice_email(iid):
    inv = get_invoice(iid)
    if inv["void"]:
        abort(400, "A void invoice can't be sent.")
    ok, msg = notify.email_invoice(iid, request.form.get("email"))
    flash(msg, "ok" if ok else "err")
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.invoice_view", iid=iid))


@bp.route("/invoices/<int:iid>/send", methods=["POST"])
def invoice_send(iid):
    inv = get_invoice(iid)
    if inv["void"]:
        abort(400, "A void invoice can't be sent.")
    ok, msg = notify.send_invoice(iid, request.form.get("phone"), _fmt())
    flash(msg, "ok" if ok else "err")
    return redirect(request.form.get("back") or url_for("sales.invoice_view", iid=iid))


@bp.route("/invoices/<int:iid>/void", methods=["POST"])
@roles("admin", "accounts")
def invoice_void(iid):
    from .approvals import void_or_request
    get_invoice(iid)
    flash(*void_or_request("invoice", iid, request.form.get("reason", "").strip()))
    return redirect(url_for("sales.invoice_view", iid=iid, summary=1))


# ---- payments ----------------------------------------------------------------------------
@bp.route("/payments")
def payments():
    where, args = rep_filter()
    a = request.args
    if a.get("q"):
        where += (" AND (c.name LIKE :s OR CAST(p.number AS TEXT) LIKE :s OR p.amount = :amt OR p.wht = :amt OR " + PAY_HAY.format(a="p") + " LIKE :s)")
        args.update(s=f"%{a['q'].strip()}%", amt=_amount_arg(a["q"]))
    if a.get("method") in METHODS:
        where += " AND p.method = :m"
        args["m"] = a["method"]
    if parse_date(a.get("from")):
        where += " AND p.date >= :from"
        args["from"] = a["from"]
    if parse_date(a.get("to")):
        where += " AND p.date <= :to"
        args["to"] = a["to"]
    rows = q(f"""SELECT p.*, c.name AS customer, c.code AS ccode FROM payments p JOIN customers c ON c.id = p.customer_id
                 WHERE 1 = 1 {where} ORDER BY p.date DESC, p.number DESC LIMIT 500""", args)
    if a.get("export") in ("xlsx", "pdf"):
        pinfo = _payment_bill_info(rows)
        data = [[p["number"], p["ccode"] or "", nice_date(p["date"]), p["customer"], p["method"], p["reference"] or "",
                 (pinfo.get(p["id"]) or {}).get("po", ""), (pinfo.get(p["id"]) or {}).get("req", ""), (pinfo.get(p["id"]) or {}).get("cc", ""), (pinfo.get(p["id"]) or {}).get("addr", ""),
                 "Bill-wise" if p["apply_mode"] == "manual" else "Auto", 0 if p["void"] else p["amount"],
                 "VOID" if p["void"] else ""] for p in rows]
        return table_response(a["export"], "Payments received", ["Receipt", "Customer ID", "Date", "Customer", "Method", "Reference", "PO no", "REQ no", "Branch code", "Address",
                              "Applied", "Amount", ""], data, {11}, ["Total", "", "", "", "", "", "", "", "", "", "", sum(d[11] for d in data), ""])
    unpaid = None
    if can("amounts.view"):
        w_, a_ = rep_filter()
        everything = unpaid_rows(w_, a_)
        chosen = {int(v) for v in a.getlist("ucu") if str(v).isdigit()}
        shown = _filter_unpaid(everything, a.get("uq"), set(), 0, chosen)
        unpaid = {"total": sum(r["open"] for r in shown), "n": sum(1 for r in shown if r["inv_id"]), "customers": sorted(_by_customer(everything), key=lambda t: t["name"].lower()), "companies": _by_company(everything), "chosen": chosen,
                  "by_co": {t["id"]: t for t in _by_company(shown)}, "uq": a.get("uq") or "", "top": _by_customer(shown)[:8] if (a.get("uq") or chosen) else []}
    return render_template("payments.html", rows=rows, methods=METHODS, info=_payment_bill_info(rows), unpaid=unpaid,
                           total=sum(p["amount"] for p in rows if not p["void"]))


def unpaid_rows(where, args):
    """Every unpaid bill (and any opening balance) of the customers in view, with its company, summary number and PO number."""
    from .ledger import open_items
    co_names = {r["id"]: f"{r['name']} ({r['code']})" for r in q("SELECT id, name, code FROM companies")}
    today_d = date.today()
    out = []
    for c in q(f"SELECT c.id, c.name, c.company_id FROM customers c WHERE 1 = 1 {where} ORDER BY c.name COLLATE NOCASE", dict(args)):
        o, opening_left, _credit = open_items(c["id"])
        ids = [i for i, v in o.items() if v > 0]
        base = {"cid": c["id"], "customer": c["name"], "company_id": c["company_id"], "company": co_names.get(c["company_id"], "")}
        if opening_left and opening_left > 0:
            out.append({**base, "inv_id": None, "number": "", "label": "Opening balance", "summary": "", "po": "", "date": "", "due": "", "days": 0, "total": opening_left, "open": opening_left})
        smap = summary_map(ids)
        for k in range(0, len(ids), 500):
            part = ids[k:k + 500]
            for r in q(f"""SELECT i.id, i.number, i.date, i.due_date, i.total, i.po_no, COALESCE(NULLIF(hd.req, ''), i.ref_no, '') AS req,
                                  '' AS summary
                           FROM invoices i LEFT JOIN hbl_dcs hd ON hd.invoice_id = i.id WHERE i.id IN ({','.join('?' * len(part))})""", part):
                try:
                    days = (today_d - date.fromisoformat(r["date"])).days
                except (TypeError, ValueError):
                    days = 0
                out.append({**base, "inv_id": r["id"], "number": r["number"], "label": str(r["number"]), "summary": smap.get(r["id"], ""), "po": r["po_no"] or "",
                            "req": r["req"], "date": r["date"], "due": r["due_date"] or "", "days": days, "total": r["total"], "open": o[r["id"]]})
    return out


def _filter_unpaid(rows, text, company_ids, min_days=0, cust_ids=None):
    text = (text or "").strip().lower()
    if text:
        rows = [r for r in rows if text in " ".join(str(r.get(k) or "") for k in ("customer", "company", "number", "summary", "po", "req")).lower()]
    if company_ids:
        rows = [r for r in rows if r["company_id"] in company_ids]
    if cust_ids:
        rows = [r for r in rows if r["cid"] in cust_ids]
    if min_days:
        rows = [r for r in rows if r["days"] >= min_days]
    return rows


def _by_company(rows):
    by = {}
    for r in rows:
        t = by.setdefault(r["company_id"], {"id": r["company_id"], "name": r["company"], "n": 0, "open": 0})
        t["n"] += 1 if r["inv_id"] else 0
        t["open"] += r["open"]
    return sorted(by.values(), key=lambda t: t["name"].lower())


def _by_customer(rows):
    by = {}
    for r in rows:
        t = by.setdefault(r["cid"], {"id": r["cid"], "name": r["customer"], "company": r["company"], "n": 0, "open": 0})
        t["n"] += 1 if r["inv_id"] else 0
        t["open"] += r["open"]
    return sorted(by.values(), key=lambda t: -t["open"])


@bp.route("/payments/unpaid")
def payments_unpaid():
    """All unpaid bills with the invoice number, summary number and PO number, totalled per company. Same company bar and filters as the lists."""
    where, args = rep_filter()
    a = request.args
    try:
        mind = max(0, int(a.get("min") or 0))
    except ValueError:
        mind = 0
    all_rows = unpaid_rows(where, args)
    chosen = {int(v) for v in a.getlist("company") if str(v).isdigit()}
    cchosen = {int(v) for v in a.getlist("customer") if str(v).isdigit()}
    rows = _filter_unpaid(all_rows, a.get("q"), chosen, mind, cchosen)
    rows.sort(key=lambda r: (r["company"].lower(), r["customer"].lower(), r["date"] or "", str(r["number"])))
    show_amt = can("amounts.view")
    if a.get("export") in ("xlsx", "pdf") and show_amt:
        data = [[r["company"], r["customer"], r["label"], r["summary"], r["po"], str(r.get("req") or ""), nice_date(r["date"]) if r["date"] else "", r["days"], r["total"], r["open"]] for r in rows]
        return table_response(a["export"], "Unpaid bills", ["Company", "Customer", "Invoice no", "Summary no", "PO no", "REQ no", "Date", "Days old", "Bill amount", "Open balance"],
                              data, {8, 9}, ["Total", f"{len(rows)} bills", "", "", "", "", "", "", sum(d[8] for d in data), sum(d[9] for d in data)])
    cos = [{"id": r["id"], "name": f"{r['name']} ({r['code']})"} for r in q("SELECT id, name, code FROM companies WHERE active = 1 ORDER BY sort, id")]
    return render_template("payments_unpaid.html", rows=rows[:3000], more=max(0, len(rows) - 3000), by_co=_by_company(all_rows), by_cust=_by_customer(rows)[:25], cos=cos, chosen=chosen,
                           total=sum(r["open"] for r in rows), count=len(rows), show_amt=show_amt)


def _payment_bill_info(rows):
    """For every payment on the list: the PO, REQ no, branch code and address of the bills it paid (the first ones, then '+ n more')."""
    out, by_cust = {}, {}
    for p in rows:
        if not p["void"]:
            by_cust.setdefault(p["customer_id"], []).append(p["id"])
    paid = {}
    for cid, pids in by_cust.items():
        applied = apply_payments(cid)["applied"]
        for pid_ in pids:
            paid[pid_] = [i for i, _ in applied.get(pid_, []) if i]
    ids = sorted({i for lst in paid.values() for i in lst})
    det = {}
    for k in range(0, len(ids), 500):
        part = ids[k:k + 500]
        for r in q(f"""SELECT i.id, i.po_no, COALESCE(NULLIF(hd.req, ''), i.ref_no, '') AS req, COALESCE(NULLIF(hd.cc, ''), br.code, '') AS cc,
                              COALESCE(NULLIF(i.deliver_to, ''), NULLIF(hd.loc, ''), TRIM(COALESCE(br.name, '') || ' ' || COALESCE(br.address, '')), '') AS addr
                       FROM invoices i LEFT JOIN hbl_dcs hd ON hd.invoice_id = i.id LEFT JOIN customer_branches br ON br.id = i.branch_id
                       WHERE i.id IN ({','.join('?' * len(part))})""", part):
            det[r["id"]] = r

    def many(vals):
        vals = list(dict.fromkeys(v for v in vals if v))
        return "" if not vals else (", ".join(vals[:2]) + (f" +{len(vals) - 2} more" if len(vals) > 2 else ""))
    for pid_, lst in paid.items():
        d = [det[i] for i in lst if i in det]
        out[pid_] = {"po": many(r["po_no"] for r in d), "req": many(str(r["req"]) for r in d), "cc": many(str(r["cc"]) for r in d),
                     "addr": many((r["addr"] or "").replace("\n", ", ") for r in d)}
    return out


def old_hbl_payments(a, limit=300):
    """The bank payments of the old HBL record (loaded in HBL > Old HBL record), for looking up. Read-only; not part of any balance."""
    if is_rep() or not can("payments.view") or a.get("method"):
        return []
    from .auth import co_in
    cw, ca = co_in("p.company_id")
    where, args = " ", dict(ca)
    s_ = (a.get("q") or "").strip()
    if s_:
        amt = _amount_arg(s_)
        where += """ AND (CAST(p.sno AS TEXT) LIKE :s OR p.bank_inv LIKE :s OR s.po LIKE :s OR s.bankinv LIKE :s OR p.pay_date LIKE :s OR p.inv_date LIKE :s
                     OR ABS(p.paid - :amr) < 0.006 OR ABS(p.inv_amt - :amr) < 0.006)"""
        args.update(s=f"%{s_}%", amr=(amt / 100.0) if amt > 0 else -1)
    if parse_date(a.get("from")):
        where += " AND p.pay_date >= :f"
        args["f"] = a["from"]
    if parse_date(a.get("to")):
        where += " AND p.pay_date <= :t"
        args["t"] = a["to"]
    return q(f"""SELECT p.*, s.po AS po, s.status AS status FROM hbl_hist_pay p LEFT JOIN hbl_hist_summaries s ON s.company_id = p.company_id AND s.sno = p.sno
                 WHERE 1 = 1 {cw} {where} ORDER BY p.pay_date DESC, p.sno DESC LIMIT {int(limit)}""", args)


TX_TYPES = {"invoice": "Invoice", "payment": "Payment", "credit": "Sales return"}


TX_PAID = {"unpaid": "Unpaid (with part paid)", "part": "Part paid only", "paid": "Paid"}


def _tx_query(a, allowed=None):
    """(sql, args) of the invoices, payments and returns that match one set of filters (the 'All transactions' screen)."""
    where, args = rep_filter()
    parts = []
    types = [t for t in a.getlist("type") if t in TX_TYPES] or list(TX_TYPES)
    # "unpaid" is about bills and a method is about payments: choosing one leaves the other kinds out (unless only those are asked for)
    paid = a.get("paid") if a.get("paid") in TX_PAID and "invoice" in types else ""
    method = (a.get("method") or "").strip() if "payment" in types else ""
    if paid or method:
        types = [t for t in types if (t == "invoice" and paid) or (t == "payment" and method)]
    if allowed is not None:
        types = [t for t in types if t in allowed]
    common = where
    if a.get("customer", type=int):
        common += " AND c.id = :cust"
        args["cust"] = a.get("customer", type=int)
    if parse_date(a.get("from")):
        args["from"] = a["from"]
    if parse_date(a.get("to")):
        args["to"] = a["to"]
    dt = lambda col: (f" AND {col} >= :from" if "from" in args else "") + (f" AND {col} <= :to" if "to" in args else "")
    if "invoice" in types:
        parts.append(f"""SELECT 'invoice' AS t, i.id, i.number, i.date, c.id AS cid, c.name AS customer, c.code AS ccode, i.total AS amount, i.void,
                         TRIM(COALESCE(i.po_no, '') || ' ' || COALESCE(i.ref_no, '')) AS ref, '' AS method, i.created_at, '' AS hay
                         FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE 1 = 1 {common} {dt('i.date')}""")
    if "payment" in types:
        parts.append(f"""SELECT 'payment' AS t, p.id, p.number, p.date, c.id AS cid, c.name AS customer, c.code AS ccode, p.amount AS amount, p.void,
                         COALESCE(p.reference, '') AS ref, p.method AS method, p.created_at, {PAY_HAY.format(a='p')} AS hay
                         FROM payments p JOIN customers c ON c.id = p.customer_id WHERE 1 = 1 {common} {dt('p.date')}""")
    if "credit" in types:
        parts.append(f"""SELECT 'credit' AS t, n.id, n.number, n.date, c.id AS cid, c.name AS customer, c.code AS ccode, n.total AS amount, n.void,
                         COALESCE(n.invoice_ref, '') AS ref, '' AS method, n.created_at, COALESCE(n.invoice_ref, '') || ' ' || COALESCE(n.notes, '') AS hay
                         FROM credit_notes n JOIN customers c ON c.id = n.customer_id WHERE 1 = 1 {common} {dt('n.date')}""")
    if not parts:
        parts.append("SELECT '' AS t, 0 AS id, '' AS number, '' AS date, 0 AS cid, '' AS customer, '' AS ccode, 0 AS amount, 0 AS void, '' AS ref, '' AS method, '' AS created_at, '' AS hay WHERE 0")
    outer = []
    if method:
        args["method"] = method
        outer.append("(t != 'payment' OR method = :method)")
    if paid:
        ids = []
        for c in q(f"SELECT c.id FROM customers c WHERE 1 = 1 {common}", {k: v for k, v in args.items() if k not in ("from", "to", "method")}):
            for iid, o in open_items(c["id"])[0].items():
                if o > 0 or paid == "paid":
                    ids.append([iid, o])
        args["bills"] = json.dumps(ids)
        test = {"unpaid": "o > 0", "part": "o > 0 AND o < i2.total", "paid": "o <= 0"}[paid]
        outer.append(f"""(t != 'invoice' OR id IN (SELECT i2.id FROM (SELECT json_extract(value, '$[0]') AS b, json_extract(value, '$[1]') AS o FROM json_each(:bills)) JOIN invoices i2 ON i2.id = b WHERE {test}))""")
    s_ = (a.get("q") or "").strip()
    if s_:
        args["qs"], args["qn"] = f"%{s_}%", s_
        outer.append("(customer LIKE :qs OR ccode LIKE :qs OR ref LIKE :qs OR CAST(number AS TEXT) LIKE :qs OR method LIKE :qs OR hay LIKE :qs OR (t = 'invoice' AND id IN " + INV_IDS.format(p=":qs") + "))")
    amt = (a.get("amount") or "").replace(",", "").strip()
    if amt:
        try:
            args["amt"] = to_paisa(amt)
            outer.append("amount = :amt")
        except Exception:
            pass
    if a.get("min"):
        args["amin"] = to_paisa(a["min"])
        outer.append("amount >= :amin")
    if a.get("max"):
        args["amax"] = to_paisa(a["max"])
        outer.append("amount <= :amax")
    if a.get("status") == "void":
        outer.append("void = 1")
    elif a.get("status") != "all":
        outer.append("void = 0")
    return f"SELECT * FROM ({' UNION ALL '.join(parts)}) WHERE 1 = 1 {(' AND ' + ' AND '.join(outer)) if outer else ''}", args


def _tx_rows(a, limit=1000, allowed=None, query=None):
    sql, args = query or _tx_query(a, allowed)
    order = {"date_asc": "date, number", "amount_desc": "amount DESC", "amount_asc": "amount", "customer": "customer COLLATE NOCASE, date DESC"
             }.get(a.get("sort"), "date DESC, created_at DESC")
    return q(f"{sql} ORDER BY {order} LIMIT {int(limit)}", args)


@bp.route("/transactions")
def transactions():
    a = request.args
    allowed = [t for t in TX_TYPES if can({"invoice": "invoices.view", "payment": "payments.view", "credit": "returns.view"}[t])]
    custs = scoped_customer_list(False)
    query = _tx_query(a, allowed)
    # the totals count every row that matches, not only the ones on the page
    sums = {r["t"]: r for r in q(f"SELECT t, COUNT(*) AS n, SUM(CASE WHEN void = 0 THEN amount ELSE 0 END) AS s FROM ({query[0]}) GROUP BY t", query[1])}
    tot = {k: (sums[k]["s"] if k in sums else 0) or 0 for k in TX_TYPES}
    count = sum(r["n"] for r in sums.values())
    left = None
    if a.get("paid") in ("unpaid", "part") and "bills" in query[1]:          # a part paid bill counts with what is still to pay
        open_ = dict(json.loads(query[1]["bills"]))
        left = sum(open_.get(r["id"], 0) for r in q(f"SELECT id FROM ({query[0]}) WHERE t = 'invoice' AND void = 0", query[1]))
    if a.get("export") in ("xlsx", "pdf"):
        limit = 3000 if a["export"] == "pdf" else 200000
        rows = _tx_rows(a, limit, query=query)
        data = [[TX_TYPES[r["t"]], r["number"], nice_date(r["date"]), r["customer"], r["ref"], r["method"],
                 0 if r["void"] else (r["amount"] if r["t"] == "invoice" else -r["amount"]), "VOID" if r["void"] else ""] for r in rows]
        name = next((c["name"] for c in custs if c["id"] == a.get("customer", type=int)), "")
        dates = " to ".join(nice_date(a[k]) for k in ("from", "to") if parse_date(a.get(k)))
        note = ", ".join(v for v in (name, dates, TX_PAID.get(a.get("paid"), ""), a.get("method", ""), f"first {limit:,} of {count:,} rows, use Excel for all" if count > limit else "") if v)
        return table_response(a["export"], "All transactions", ["Type", "No.", "Date", "Customer", "Reference", "Method", "Amount", ""],
                              data, {6}, ["Total", "", "", "", "", "", sum(d[6] for d in data), ""] if len(sums) == 1 else None, note)
    rows = _tx_rows(a, query=query)
    filtered = any(a.get(k) for k in ("q", "customer", "paid", "method", "amount", "min", "max", "from", "to", "status", "sort")) or bool([t for t in a.getlist("type") if t])
    return render_template("transactions.html", rows=rows, types=TX_TYPES, allowed=allowed, tot=tot, count=count, left=left, filtered=filtered, custs=custs, paid_opts=TX_PAID,
                           methods=[r["method"] for r in q("SELECT DISTINCT method FROM payments WHERE COALESCE(method, '') != '' ORDER BY method")],
                           sel_types=[t for t in a.getlist("type") if t in TX_TYPES])


@bp.route("/search")
def search():
    """The big search box: customers, invoices, payments, POs and items in one place."""
    s_ = request.args.get("q", "").strip()
    res, inv_sum = {}, {}
    if s_:
        like = f"%{s_}%"
        where, args = rep_filter()
        if can("customers.view"):
            res["customers"] = q(f"""SELECT c.* FROM customers c WHERE 1 = 1 {where} AND (c.name LIKE :s OR c.code LIKE :s OR c.phone LIKE :s
                                    OR c.whatsapp LIKE :s OR c.contact LIKE :s OR c.city LIKE :s OR c.address LIKE :s) ORDER BY c.name LIMIT 30""",
                                 {**args, "s": like})
        tx = _tx_rows(request.args.__class__({"q": s_, "status": "all"}), 60)
        res["tx"] = [r for r in tx if can({"invoice": "invoices.view", "payment": "payments.view", "credit": "returns.view"}[r["t"]])]
        if can("invoices.view"):          # the summary each found invoice is on, and the summaries with this number
            inv_ids = [r["id"] for r in res["tx"] if r["t"] == "invoice"]
            if inv_ids:
                for r in q(f"""SELECT bi.invoice_id, s.id, s.number FROM bill_summary_invoices bi JOIN bill_summaries s ON s.id = bi.summary_id
                               WHERE bi.invoice_id IN ({','.join('?' * len(inv_ids))})""", inv_ids):
                    inv_sum[r["invoice_id"]] = r
            if s_.replace(",", "").isdigit():
                cw_, ca_ = co_in("s.company_id")
                res["summaries"] = q(f"""SELECT s.id, s.number, s.date, co.code AS cocode,
                        (SELECT COUNT(*) FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = s.id AND i.void = 0) AS n,
                        (SELECT SUM(i.total) FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = s.id AND i.void = 0) AS total,
                        (SELECT group_concat(DISTINCT c.name) FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id JOIN customers c ON c.id = i.customer_id WHERE l.summary_id = s.id) AS custs,
                        (SELECT group_concat(i.number) FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = s.id AND i.number = :n) AS hit
                        FROM bill_summaries s LEFT JOIN companies co ON co.id = s.company_id
                        WHERE (s.number = :n OR EXISTS (SELECT 1 FROM bill_summary_invoices l JOIN invoices i ON i.id = l.invoice_id WHERE l.summary_id = s.id AND i.number = :n)) {cw_}
                        ORDER BY s.number DESC LIMIT 20""", {**ca_, "n": int(s_.replace(",", ""))})
        num = s_.replace(",", "")
        try:
            v = to_paisa(num)
            if v:
                res["by_amount"] = [r for r in _tx_rows(request.args.__class__({"amount": num, "status": "all"}), 30)
                                    if can({"invoice": "invoices.view", "payment": "payments.view", "credit": "returns.view"}[r["t"]])]
        except Exception:
            pass
        if can("invoices.view"):
            res["pos"] = q(f"""SELECT b.*, c.name AS customer FROM po_batches b JOIN customers c ON c.id = b.customer_id
                               WHERE b.void = 0 {where} AND (b.po_no LIKE :s OR c.name LIKE :s) ORDER BY b.date DESC LIMIT 20""", {**args, "s": like})
        if can("items.view"):
            res["items"] = q("SELECT * FROM items WHERE active = 1 AND kind = 'item' AND (code LIKE ? OR name LIKE ? OR description LIKE ?) "
                             "ORDER BY code LIMIT 20", (like, like, like))
    return render_template("search.html", s=s_, res=res, types=TX_TYPES, inv_sum=inv_sum)


def _read_allocations(f):
    out = []
    for inv, amt in zip(f.getlist("alloc_invoice"), f.getlist("alloc_amount")):
        a = to_paisa(amt)
        if a > 0:
            out.append((None if inv == "opening" else int(inv), a))
    return out


def _payment_form(p=None):
    """New payment (p=None) or edit an existing one."""
    customers_ = scoped_customer_list()
    s = settings()
    pid = p["id"] if p else None
    if request.method == "POST":
        f = request.form
        try:
            cid = int(f.get("customer_id") or 0)
            c = get_customer(cid) if cid else None
            if not c:
                raise ValueError("Please choose a customer.")
            mode = "manual" if f.get("apply_mode") == "manual" else "auto"
            allocs = _read_allocations(f) if mode == "manual" else []
            amount = to_paisa(f.get("amount"))
            if mode == "manual" and not amount:
                amount = sum(a for _, a in allocs)
            if amount <= 0:
                raise ValueError("Payment amount must be more than zero.")
            wht = to_paisa(f.get("wht"))
            if wht < 0 or wht > amount:
                raise ValueError("Withholding tax can't be negative or more than the payment amount.")
            if sum(a for _, a in allocs) > amount:
                raise ValueError("The amounts applied to bills are more than the payment amount.")
            open_, opening_left, _ = open_items(cid, exclude_payment=pid)
            for inv_id, a in allocs:
                room = opening_left if inv_id is None else open_.get(inv_id)
                if room is None:
                    raise ValueError("One of the selected bills doesn't belong to this customer.")
                if a > room:
                    num = "opening balance" if inv_id is None else "invoice " + str(
                        q("SELECT number FROM invoices WHERE id = ?", (inv_id,), one=True)["number"])
                    raise ValueError(f"Payment on {num} is more than its amount due ({fmt(room)}).")
        except ValueError as e:
            flash(str(e), "err")
            return render_template("payment_form.html", customers=customers_, methods=METHODS, f=f, p=p,
                                   last_id=_pay_nav(pid)[0], next_id=_pay_nav(pid)[1] if pid else None,
                                   posted_allocs=[{"invoice": i, "amount": a} for i, a in
                                                  zip(f.getlist("alloc_invoice"), f.getlist("alloc_amount"))])
        vals = (parse_date(f.get("date")) or today(), cid, amount,
                f.get("method") if f.get("method") in METHODS else "Other", f.get("reference", "").strip(),
                f.get("notes", "").strip(), mode, wht)
        if p:
            x("""UPDATE payments SET date=?, customer_id=?, amount=?, method=?, reference=?, notes=?, apply_mode=?, wht=?,
                 updated_at=? WHERE id=?""", vals + (now(), pid))
            x("DELETE FROM payment_allocations WHERE payment_id = ?", (pid,))
        else:
            pid = x("""INSERT INTO payments (number, date, customer_id, amount, method, reference, notes, apply_mode, wht,
                       created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (next_number("payments", "next_payment_number"),) + vals + (g.user["id"], now()))
        for inv_id, a in allocs:
            x("INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)", (pid, inv_id, a))
        x("UPDATE payments SET company_id = (SELECT company_id FROM customers c WHERE c.id = payments.customer_id) WHERE id = ?", (pid,))
        commit()
        left = amount - sum(a for _, a in allocs)
        how = "applied oldest bills first" if mode == "auto" else (
            f"applied to {len(allocs)} bill(s)" + (f", {fmt(left)} kept as advance" if left else ""))
        flash(f"Payment of {s.get('currency', 'Rs')} {fmt(amount)} from {c['name']} {'updated' if p else 'saved'} ({how})"
              + (f"; withholding tax {fmt(wht)} deducted, cash received {fmt(amount - wht)}." if wht else "."), "ok")
        if not p and s.get("auto_send_receipt") == "1" and (c["whatsapp"] or c["email"]):
            for ok, msg in notify.send_by(c, lambda: notify.send_receipt(pid), lambda: notify.email_receipt(pid)):
                flash(msg, "ok" if ok else "err")
        action = f.get("action", "save")
        if action == "save_new":
            return redirect(url_for("sales.payment_new"))
        if action == "save_close":
            return redirect(url_for("sales.payments"))
        return redirect(url_for("sales.payment_view", pid=pid))

    if p:
        f = {"customer_id": p["customer_id"], "amount": plain(p["amount"]), "date": p["date"], "method": p["method"],
             "reference": p["reference"], "notes": p["notes"], "apply_mode": p["apply_mode"],
             "wht": plain(p["wht"]) if p["wht"] else ""}
        allocs = [{"invoice": a["invoice_id"] if a["invoice_id"] else "opening", "amount": plain(a["amount"])}
                  for a in q("SELECT * FROM payment_allocations WHERE payment_id = ?", (pid,))]
    else:
        cid = request.args.get("customer_id", "")
        f = {"customer_id": cid, "method": "Cash"}
        allocs = []
        bid = request.args.get("po", type=int)
        b = q("SELECT * FROM po_batches WHERE id = ? AND void = 0", (bid,), one=True) if bid else None
        if b:  # head office paying a whole PO: tick every open branch invoice of it
            open_ = open_items(b["customer_id"])[0]
            for i in q("SELECT id FROM invoices WHERE batch_id = ? AND void = 0 ORDER BY date, number", (bid,)):
                if open_.get(i["id"], 0) > 0:
                    allocs.append({"invoice": i["id"], "amount": plain(open_[i["id"]])})
            total = sum(open_.get(i["id"], 0) for i in q("SELECT id FROM invoices WHERE batch_id = ? AND void = 0", (bid,)))
            f.update(customer_id=b["customer_id"], apply_mode="manual", amount=plain(total) if total else "",
                     reference=f"PO {b['po_no']}", notes=f"Payment for PO {b['po_no']}" +
                     (f" (combined invoice {b['combined_no']})" if b["combined_no"] else ""))
    prev_id, next_id = _pay_nav(pid)
    return render_template("payment_form.html", customers=customers_, methods=METHODS, f=f, p=p,
                           last_id=prev_id, next_id=next_id if pid else None, posted_allocs=allocs)


@bp.route("/payments/new", methods=["GET", "POST"])
def payment_new():
    return _payment_form()


@bp.route("/payments/<int:pid>/edit", methods=["GET", "POST"])
@roles("admin", "accounts")
def payment_edit(pid):
    p = get_payment(pid)
    if p["void"]:
        flash("A void payment can't be edited.", "err")
        return redirect(url_for("sales.payment_view", pid=pid))
    return _payment_form(p)


def _pay_nav(pid):
    where, args = rep_filter()
    cur = q("SELECT number FROM payments WHERE id = ?", (pid,), one=True) if pid else None
    n = cur["number"] if cur else 10 ** 12
    base = f"SELECT p.id FROM payments p JOIN customers c ON c.id = p.customer_id WHERE 1 = 1 {where}"
    prev = q(base + " AND p.number < :n ORDER BY p.number DESC LIMIT 1", {**args, "n": n}, one=True)
    nxt = q(base + " AND p.number > :n ORDER BY p.number LIMIT 1", {**args, "n": n}, one=True) if cur else None
    return (prev["id"] if prev else None), (nxt["id"] if nxt else None)


@bp.route("/payments/go/<direction>")
def payment_go(direction):
    prev_id, next_id = _pay_nav(request.args.get("from", type=int))
    target = prev_id if direction == "prev" else next_id
    if not target:
        flash("No more payments in that direction.", "info")
        return redirect(request.referrer or url_for("sales.payments"))
    return redirect(url_for("sales.payment_view", pid=target))


def get_payment(pid):
    p = q("""SELECT p.*, c.name AS customer, c.whatsapp FROM payments p JOIN customers c ON c.id = p.customer_id
             WHERE p.id = ?""", (pid,), one=True)
    if not p:
        abort(404)
    get_customer(p["customer_id"])
    return p


@bp.route("/payments/<int:pid>")
def payment_view(pid):
    p = get_payment(pid)
    msgs = q("SELECT * FROM messages WHERE kind = 'receipt' AND ref_id = ? ORDER BY id DESC", (pid,))
    prev_id, next_id = _pay_nav(pid)
    applied = apply_payments(p["customer_id"])["applied"].get(pid, [])
    nums = {r["id"]: r for r in q("SELECT id, number, date, total FROM invoices WHERE customer_id = ?", (p["customer_id"],))}
    sm = {r["invoice_id"]: f"{r['number']}" + (f" · Sales tax invoice {r['gst']}" if r["gst"] and str(r["gst"]) != str(r["number"]) else "")
          for r in q("""SELECT bi.invoice_id, s.number, COALESCE((SELECT g.prefix || g.number FROM gst_invoices g WHERE g.id = s.gst_id AND g.void = 0),
                          (SELECT bl.sinv FROM hbl_billings bl JOIN hbl_dcs d ON d.batch_id = bl.batch_id WHERE d.invoice_id = bi.invoice_id
                           AND bl.sumno = CAST(s.number AS TEXT) LIMIT 1), '') AS gst
                        FROM bill_summary_invoices bi JOIN bill_summaries s ON s.id = bi.summary_id
                        WHERE bi.invoice_id IN (SELECT id FROM invoices WHERE customer_id = ?)""", (p["customer_id"],))}
    went = [{"inv": nums.get(i), "amount": a, "summary": sm.get(i)} for i, a in applied]
    # bills on a summary: one line per summary (click it to see its invoices); other bills stay one line each
    sinfo = {r["invoice_id"]: r for r in q("""SELECT bi.invoice_id, s.id AS sid, s.number, s.date,
                    (SELECT COUNT(*) FROM bill_summary_invoices b2 JOIN invoices i2 ON i2.id = b2.invoice_id WHERE b2.summary_id = s.id AND i2.void = 0) AS n_all,
                    (SELECT SUM(i2.total) FROM bill_summary_invoices b2 JOIN invoices i2 ON i2.id = b2.invoice_id WHERE b2.summary_id = s.id AND i2.void = 0) AS t_all
                    FROM bill_summary_invoices bi JOIN bill_summaries s ON s.id = bi.summary_id
                    WHERE bi.invoice_id IN (SELECT id FROM invoices WHERE customer_id = ?)""", (p["customer_id"],))}
    if q("SELECT bill_mode FROM customers WHERE id = ?", (p["customer_id"],), one=True)["bill_mode"] == "single":
        sinfo = {}
    grouped, by_sum = [], {}
    for w in went:
        si = sinfo.get(w["inv"]["id"]) if w["inv"] else None
        if not si:
            grouped.append(w)
            continue
        gw = by_sum.get(si["sid"])
        if gw is None:
            gst_txt = (w["summary"] or "").partition(" · ")[2]
            gw = by_sum[si["sid"]] = {"sum": si, "gst": gst_txt, "amount": 0, "bills": 0, "first": w["inv"]["date"], "last": w["inv"]["date"]}
            grouped.append(gw)
        gw["amount"] += w["amount"]
        gw["bills"] += 1
        gw["first"], gw["last"] = min(gw["first"], w["inv"]["date"]), max(gw["last"], w["inv"]["date"])
    went = grouped
    c_email = q("SELECT email FROM customers WHERE id = ?", (p["customer_id"],), one=True)["email"]
    return render_template("payment_view.html", c_email=c_email, p=p, bal=balance(p["customer_id"]), msgs=msgs, went=went,
                           unapplied=p["amount"] - sum(a for _, a in applied),
                           wa=notify.normalize(p["whatsapp"]) or "", prev_id=prev_id, next_id=next_id)


@bp.route("/payments/<int:pid>.pdf")
def payment_pdf(pid):
    get_payment(pid)
    return send_file(notify.receipt_pdf(pid), mimetype="application/pdf")


@bp.route("/payments/<int:pid>/send", methods=["POST"])
def payment_send(pid):
    p = get_payment(pid)
    if p["void"]:
        abort(400, "A void payment can't be sent.")
    ok, msg = notify.send_receipt(pid, request.form.get("phone"), _fmt())
    flash(msg, "ok" if ok else "err")
    return redirect(url_for("sales.payment_view", pid=pid))


@bp.route("/payments/<int:pid>/email", methods=["POST"])
def payment_email(pid):
    p = get_payment(pid)
    if p["void"]:
        abort(400, "A void payment can't be sent.")
    ok, msg = notify.email_receipt(pid, request.form.get("email"))
    flash(msg, "ok" if ok else "err")
    return redirect(url_for("sales.payment_view", pid=pid))


@bp.route("/payments/<int:pid>/void", methods=["POST"])
@roles("admin", "accounts")
def payment_void(pid):
    from .approvals import void_or_request
    get_payment(pid)
    flash(*void_or_request("payment", pid, request.form.get("reason", "").strip()))
    return redirect(url_for("sales.payment_view", pid=pid))
