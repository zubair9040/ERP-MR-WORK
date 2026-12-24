"""HBL PO-to-Bill pack: drop the bank's PO PDF, get the branch DCs / bills / summary pack, using REAL ERP numbers.

The PDF is read and the pack pages are built in the browser (static/hbl/*). The ERP supplies the numbers, keeps every
DC as a normal invoice in the PO batch, and records each billing (summary no + sales tax invoice no) so a PO can be
billed in parts: tick the DCs (and lines / quantities) for this summary now, the rest later."""
import json
import os
from datetime import date, timedelta
from decimal import Decimal

from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, url_for

from .auth import current_company
from .companies import co_images, default_company_id, get_company, next_invoice_number
from .db import commit, get_db, nice_date as nice, now, q, rnd, set_setting, settings, today, x

bp = Blueprint("hbl", __name__, url_prefix="/hbl")

SEED = os.path.join(os.path.dirname(__file__), "hbl_data", "hbl_seed.json")


def _dec(v):
    return Decimal(repr(float(v or 0)))


def co():
    """The company the HBL pack works for: the one picked in the company bar (a distributor is locked to its own).
    None when HBL is not switched on for it. On 'All companies' the first company with HBL switched on is used."""
    cid = current_company()
    if cid:
        c = get_company(cid)
        return c if c and c["hbl_enabled"] else None
    return q("SELECT * FROM companies WHERE active = 1 AND hbl_enabled = 1 ORDER BY sort, id LIMIT 1", one=True)


@bp.before_request
def _needs_company():
    if request.endpoint in ("hbl.index", "hbl.items") or not g.get("user"):
        return None
    if not co():
        abort(403, "The HBL PO pack is not switched on for this company.")


def _key(name, c=None):
    return f"{name}_c{(c or co())['id']}"


def list_hbl_items():
    """Every HBL item (the bank's own code = the expense code) is in the main item list, once. The HBL code and the expense code are the same."""
    if settings().get("hbl_items_listed") == "1":
        return
    try:
        seed = json.load(open(SEED, encoding="utf-8"))
    except (OSError, ValueError):
        return
    from .db import to_rate
    for code, (name, unit, price) in seed["PRICES"].items():
        it = q("SELECT id, hbl_code FROM items WHERE code = ? COLLATE NOCASE", (code,), one=True)
        if it:
            if not it["hbl_code"]:
                x("UPDATE items SET hbl_code = ? WHERE id = ?", (code, it["id"]))
            continue
        x("""INSERT INTO items (code, name, description, unit, price, kind, grp, hbl_code, active) VALUES (?,?,?,?,?,'item','HBL',?,1)""",
          (code, name, name, unit or "PCS", to_rate(repr(price)) if price else 0, code))
    x("UPDATE items SET hbl_code = code WHERE grp = 'HBL' AND (hbl_code IS NULL OR hbl_code = '')")
    set_setting("hbl_items_listed", "1")
    commit()


def ensure_items(c=None):
    """Each company has its own HBL item list and rates. Only our own company (the first one) gets our rates copied in;
    every other company (a distributor) starts with the item codes and names at rate 0 and sets its own."""
    c = c or co()
    if not c or q("SELECT 1 FROM hbl_company_items WHERE company_id = ? LIMIT 1", (c["id"],)):
        return
    first = c["id"] == q("SELECT id FROM companies WHERE active = 1 ORDER BY sort, id LIMIT 1", one=True)["id"]  # our own company
    seed = json.load(open(SEED, encoding="utf-8"))
    for code, (name, unit, price) in seed["PRICES"].items():
        x("INSERT OR IGNORE INTO hbl_company_items (company_id, code, name, unit, price) VALUES (?,?,?,?,?)", (c["id"], code, name, unit or "PCS", price if first else 0.0))
    commit()


def customer():
    """The bank's head-office customer of this company. If none is chosen yet and exactly one customer looks like HBL / Habib Bank, use it."""
    c = co()
    if not c:
        return None
    if not c["hbl_customer_id"]:
        found = q("SELECT id FROM customers WHERE company_id = ? AND active = 1 AND (name LIKE '%HBL%' OR name LIKE '%Habib%')", (c["id"],))
        if len(found) != 1:
            return None
        x("UPDATE companies SET hbl_customer_id = ? WHERE id = ?", (found[0]["id"], c["id"]))
        commit()
        return q("SELECT * FROM customers WHERE id = ?", (found[0]["id"],), one=True)
    return q("SELECT * FROM customers WHERE id = ?", (c["hbl_customer_id"],), one=True)


def ensure_branches(c):
    """The bank's branch list (cost code, name, region, address, phone) is added to the HBL customer the first time it is needed."""
    if not c or q("SELECT COUNT(*) AS n FROM customer_branches WHERE customer_id = ?", (c["id"],), one=True)["n"] >= 100:
        return
    seed = json.load(open(SEED, encoding="utf-8"))
    have = {r["code"] for r in q("SELECT code FROM customer_branches WHERE customer_id = ?", (c["id"],))}
    for code, (name, region, address, phone) in seed["ADDR"].items():
        if code not in have:
            x("INSERT INTO customer_branches (customer_id, name, code, address, phone, region, active, created_at) VALUES (?,?,?,?,?,?,1,?)",
              (c["id"], name, code, address, phone, region, now()))
    commit()


def branding(c):
    """The company's own name, address and numbers for every printed page (never another company's)."""
    lines = [c["phone"]] if c["phone"] else []
    lines += [l.strip() for l in (c["hbl_lines"] or "").splitlines() if l.strip()]
    return {"name": c["name"], "address": (c["address"] or "").replace("\n", ", "), "ntn": c["ntn"] or "", "gst": c["gst_no"] or "", "lines": lines,
            "city": ""}


def _batch(po, c, create=False):
    b = q("SELECT * FROM po_batches WHERE customer_id = ? AND po_no = ? AND void = 0 ORDER BY id DESC", (c["id"], po), one=True)
    if not b and create:
        bid = x("INSERT INTO po_batches (company_id, customer_id, po_no, date, created_by, created_at) VALUES (?,?,?,?,?,?)",
                (c["company_id"] or default_company_id(), c["id"], po, today(), g.user["id"], now()))
        b = q("SELECT * FROM po_batches WHERE id = ?", (bid,), one=True)
    return b


# ---- pages ---------------------------------------------------------------------------------
@bp.route("/")
def index():
    company = co()
    if not company:
        return render_template("hbl/index.html", company=None, cust=None, custs=[], branches=0, pos=[], next_dc="", next_sumno="", next_sinv="")
    ensure_items()
    c = customer()
    custs = q("SELECT id, name FROM customers WHERE active = 1 AND company_id = ? ORDER BY (name LIKE '%HBL%' OR name LIKE '%Habib%') DESC, name COLLATE NOCASE", (company["id"],))
    nb = q("SELECT COUNT(*) AS n FROM customer_branches WHERE customer_id = ?", (c["id"],), one=True)["n"] if c else 0
    s_next, i_next = _next_billing_numbers()
    pos = q("SELECT b.*, (SELECT COUNT(*) FROM hbl_dcs d WHERE d.batch_id = b.id) AS dcs FROM po_batches b WHERE b.customer_id = ? AND b.void = 0 "
            "AND EXISTS (SELECT 1 FROM hbl_dcs d WHERE d.batch_id = b.id) ORDER BY b.id DESC", (c["id"],)) if c else []
    return render_template("hbl/index.html", company=company, cust=c, custs=custs, branches=nb, pos=pos, rule=dc_rule(company), next_dc=next_dc(), next_sumno=s_next, next_sinv=i_next)


@bp.route("/customer", methods=["POST"])
def set_customer():
    cid = request.form.get("customer_id", type=int)
    company = co()
    if cid and q("SELECT 1 FROM customers WHERE id = ? AND company_id = ?", (cid, company["id"])):
        x("UPDATE companies SET hbl_customer_id = ? WHERE id = ?", (cid, company["id"]))
    commit()
    return redirect(url_for("hbl.index"))


@bp.route("/branches/load", methods=["POST"])
def load_branches():
    """Adds the bank's 2,000+ branches (cost code, name, region, address, phone) to the HBL customer."""
    c = customer() or abort(400)
    seed = json.load(open(SEED, encoding="utf-8"))
    have = {r["code"] for r in q("SELECT code FROM customer_branches WHERE customer_id = ?", (c["id"],))}
    n = 0
    for code, (name, region, address, phone) in seed["ADDR"].items():
        if code in have:
            continue
        x("INSERT INTO customer_branches (customer_id, name, code, address, phone, region, active, created_at) VALUES (?,?,?,?,?,?,1,?)",
          (c["id"], name, code, address, phone, region, now()))
        n += 1
    commit()
    flash(f"{n} HBL branches added.", "ok")
    return redirect(url_for("hbl.index"))


@bp.route("/numbers", methods=["POST"])
def set_numbers():
    """Where the DC / summary / sales tax invoice numbers continue from."""
    for key, field in (("hbl_next_dc", "next_dc"), ("hbl_next_sumno", "next_sumno"), ("hbl_next_sinv", "next_sinv")):
        v = "".join(ch for ch in request.form.get(field, "") if ch.isdigit())
        if v:
            set_setting(_key(key), v)
    commit()
    flash("Numbers saved.", "ok")
    return redirect(url_for("hbl.index"))


@bp.route("/record", methods=["POST"])
def read_record():
    """Reads your old HBL_RECORD Excel only to continue the numbers (last DC, last summary no, last sales tax invoice no)."""
    import openpyxl
    f = request.files.get("record")
    if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
        flash("Choose the HBL_RECORD .xlsx file.", "err")
        return redirect(url_for("hbl.index"))
    wb = openpyxl.load_workbook(f, data_only=True, read_only=True)
    ws = next((w for w in wb.worksheets if w.title.strip().upper() == "DATA"), None)
    if not ws:
        flash("That file has no DATA tab.", "err")
        return redirect(url_for("hbl.index"))
    dc = sm = si = 0
    pos = set()
    for row in ws.iter_rows(min_row=2, values_only=True):
        if len(row) < 21:
            continue
        for v, which in ((row[2], "dc"), (row[19], "sm"), (row[20], "si")):
            try:
                n = int(float(str(v).strip()))
            except (TypeError, ValueError):
                continue
            if which == "dc":
                dc = max(dc, n)
            elif which == "sm":
                sm = max(sm, n)
            else:
                si = max(si, n)
        if row[1]:
            pos.add(str(row[1]))
    bw = next((w for w in wb.worksheets if w.title.strip().upper() == "BILLINGS"), None)
    if bw:
        for row in bw.iter_rows(min_row=2, values_only=True):
            for v, which in ((row[16] if len(row) > 16 else None, "sm"), (row[17] if len(row) > 17 else None, "si")):
                try:
                    n = int(float(str(v).strip()))
                except (TypeError, ValueError):
                    continue
                sm, si = (max(sm, n), si) if which == "sm" else (sm, max(si, n))
    if dc:
        set_setting(_key("hbl_next_dc"), str(dc + 1))
    if sm:
        set_setting(_key("hbl_next_sumno"), str(sm + 1))
    if si:
        set_setting(_key("hbl_next_sinv"), str(si + 1))
    commit()
    flash(f"Record read ({len(pos)} PO(s)). Next DC no {dc + 1 if dc else '-'}"
          + (f", next summary no {sm + 1}" if sm else ", no summary numbers in the record yet")
          + (f", next sales tax invoice no {si + 1}." if si else ", no sales tax invoice numbers in the record yet."), "ok")
    return redirect(url_for("hbl.index"))


# ---- history: the whole old record (every summary, bill and bank payment) kept for look-up ---------------
def _d(v):
    """Excel date / text -> 'YYYY-MM-DD' or None."""
    if v in (None, ""):
        return None
    if hasattr(v, "date"):
        try:
            return v.date().isoformat()
        except Exception:  # noqa: BLE001
            return None
    s = str(v).strip()[:10]
    return s if len(s) == 10 and s[4] == "-" else None


def _n(v):
    try:
        return float(str(v).replace(",", "")) if v not in (None, "") else None
    except ValueError:
        return None


def _i(v):
    n = _n(v)
    return int(n) if n is not None else None


def load_history(file_obj, cid):
    """Reads the HBL MASTER workbook (SUMMARY_INVOICES, BILLS, PAYMENTS) into the history tables of company cid and
    returns the numbers to continue from."""
    import openpyxl
    wb = openpyxl.load_workbook(file_obj, data_only=True, read_only=True)
    names = {w.title.strip().upper(): w for w in wb.worksheets}
    if "SUMMARY_INVOICES" not in names or "BILLS" not in names:
        raise ValueError("This is not the HBL MASTER file (it needs the tabs SUMMARY_INVOICES and BILLS).")
    for t in ("hbl_hist_summaries", "hbl_hist_bills", "hbl_hist_pay"):
        x(f"DELETE FROM {t} WHERE company_id = ?", (cid,))
    con = get_db()
    sums = []
    for r in names["SUMMARY_INVOICES"].iter_rows(min_row=2, values_only=True):
        sno = _i(r[0])
        if sno is None:
            continue
        sums.append((cid, sno, _d(r[1]), _i(r[2]), _n(r[3]), _n(r[4]), _n(r[5]), str(r[6] or ""), str(r[7] or ""), _d(r[8]), _n(r[9]), _n(r[10]), str(r[11] or "")))
    con.executemany("INSERT OR REPLACE INTO hbl_hist_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", sums)
    bills, dc_max, binv_max, st_max, offs = [], 0, 0, 0, set()
    for r in names["BILLS"].iter_rows(min_row=2, values_only=True):
        dc = _i(r[3])
        if dc is None:
            continue
        binv, st = _i(r[4]), _i(r[5])
        dc_max = max(dc_max, dc)
        if binv:
            binv_max = max(binv_max, binv)
            offs.add(binv - dc)
        if st:
            st_max = max(st_max, st)
        bills.append((cid, _i(r[0]), _d(r[1]), str(r[2] or ""), dc, binv, st, str(r[6] or ""), str(r[7] or ""), str(r[8] or ""),
                      _n(r[9]), _n(r[10]), _n(r[11]), _n(r[12]), _d(r[13]), str(r[14] or "")))
    con.executemany("INSERT INTO hbl_hist_bills VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", bills)
    pays = []
    if "PAYMENTS" in names:
        for r in names["PAYMENTS"].iter_rows(min_row=2, values_only=True):
            if r[0] is None and r[1] is None:
                continue
            pays.append((cid, str(_i(r[0]) or r[0] or ""), _i(r[1]), _d(r[2]), _d(r[3]), _n(r[4]), _n(r[5]), _n(r[6]), _n(r[7])))
        con.executemany("INSERT INTO hbl_hist_pay VALUES (?,?,?,?,?,?,?,?,?)", pays)
    # the running summary series = the highest number among the most recent summaries (a few odd manual entries have far higher numbers)
    dates = sorted(s[2] for s in sums if s[2])
    recent_from = dates[-1][:8] + "01" if dates else ""
    recent = [s[1] for s in sums if s[2] and s[2] >= (date.fromisoformat(dates[-1]) - timedelta(days=60)).isoformat()] if dates else []
    return {"summaries": len(sums), "bills": len(bills), "payments": len(pays), "dc_max": dc_max, "binv_max": binv_max, "st_max": st_max,
            "sm_max": max(recent) if recent else max((s[1] for s in sums), default=0), "offset": offs.pop() if len(offs) == 1 else None}


@bp.route("/history/upload", methods=["POST"])
def history_upload():
    f = request.files.get("master")
    company = co()
    if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
        flash("Choose the HBL MASTER .xlsx file.", "err")
        return redirect(url_for("hbl.history"))
    try:
        r = load_history(f, company["id"])
    except ValueError as e:
        flash(str(e), "err")
        return redirect(url_for("hbl.history"))
    set_setting(_key("hbl_next_dc"), str(r["dc_max"] + 1))
    set_setting(_key("hbl_next_sumno"), str(r["sm_max"] + 1))
    set_setting(_key("hbl_next_sinv"), str(r["st_max"] + 1))
    if r["binv_max"]:
        cur = q("SELECT next_invoice_number AS n FROM companies WHERE id = ?", (company["id"],), one=True)["n"] or 1
        x("UPDATE companies SET next_invoice_number = ? WHERE id = ?", (max(cur, r["binv_max"] + 1), company["id"]))
    commit()
    flash(f"History loaded: {r['summaries']:,} summaries, {r['bills']:,} bills, {r['payments']:,} bank payments. "
          f"Next DC no {r['dc_max'] + 1}, next summary no {r['sm_max'] + 1}, next sales tax invoice no {r['st_max'] + 1}, next invoice no {r['binv_max'] + 1}."
          + (f" In your record the bill invoice number is always DC + {r['offset']}: choose 'DC = invoice minus 1000' in the setup to continue exactly." if r["offset"] == 1000 else ""), "ok")
    return redirect(url_for("hbl.history"))


def load_item_history(file_obj, cid):
    """Reads HBL_ITEM_HISTORY.xlsx (tab ITEM_LINES: DATE, PO NO, CODE, ITEM, QTY, PRICE, BRANCH, SOURCE, AMOUNT) into item_sales_hist."""
    import openpyxl
    wb = openpyxl.load_workbook(file_obj, data_only=True, read_only=True)
    names = {w.title.strip().upper(): w for w in wb.worksheets}
    if "ITEM_LINES" not in names:
        raise ValueError("This is not the HBL item history file (it needs the tab ITEM_LINES).")
    it = names["ITEM_LINES"].iter_rows(values_only=True)
    head = [str(h or "").strip().upper() for h in next(it)]
    ix = {h: i for i, h in enumerate(head)}
    if any(k not in ix for k in ("DATE", "CODE", "QTY")):
        raise ValueError("The item history file must have the columns DATE, CODE and QTY.")

    def g_(r, k):
        return r[ix[k]] if k in ix and ix[k] < len(r) else None
    rows = []
    for r in it:
        d, qty = _d(g_(r, "DATE")), _n(g_(r, "QTY"))
        if not d or not qty:
            continue
        price = _n(g_(r, "PRICE")) or 0
        amt = _n(g_(r, "AMOUNT"))
        rows.append((cid, d, str(g_(r, "PO NO") or ""), str(g_(r, "CODE") or "").strip(), str(g_(r, "ITEM") or "").strip(), qty, price,
                     amt if amt is not None else round(qty * price, 2), str(g_(r, "BRANCH") or ""), str(g_(r, "SOURCE") or "")))
    x("DELETE FROM item_sales_hist WHERE company_id = ?", (cid,))
    get_db().executemany("INSERT INTO item_sales_hist VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


@bp.route("/item-history/upload", methods=["POST"])
def item_hist_upload():
    f = request.files.get("file")
    company = co()
    if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
        flash("Choose the HBL_ITEM_HISTORY.xlsx file.", "err")
        return redirect(url_for("hbl.item_report"))
    try:
        n = load_item_history(f, company["id"])
    except ValueError as e:
        flash(str(e), "err")
        return redirect(url_for("hbl.item_report"))
    commit()
    flash(f"Item sales history loaded: {n:,} item lines.", "ok")
    return redirect(url_for("hbl.item_report"))


def _months_between(a, b):
    return max(1.0, (b.year - a.year) * 12 + (b.month - a.month) + 1)


def movement(cid, start, end):
    """Every item sold to HBL between two dates: the old history plus the DCs made in this ERP after the history ends."""
    rows = [dict(r) for r in q("SELECT sale_date AS date, po, code, name, qty, price, amount FROM item_sales_hist WHERE company_id = ? AND sale_date BETWEEN ? AND ?",
                               (cid, start, end))]
    last = q("SELECT MAX(sale_date) AS m FROM item_sales_hist WHERE company_id = ?", (cid,), one=True)["m"] or ""
    for r in q("""SELECT i.date, d.po_no AS po, l.code, l.name, l.qty, l.price FROM hbl_lines l JOIN hbl_dcs d ON d.invoice_id = l.invoice_id
                  JOIN po_batches b ON b.id = d.batch_id JOIN invoices i ON i.id = l.invoice_id
                  WHERE b.company_id = ? AND i.void = 0 AND l.cancelled = 0 AND i.date > ? AND i.date BETWEEN ? AND ?""", (cid, last, start, end)):
        rows.append({"date": r["date"], "po": r["po"], "code": r["code"], "name": r["name"], "qty": r["qty"], "price": r["price"],
                     "amount": (r["qty"] or 0) * (r["price"] or 0)})
    return rows, last


@bp.route("/item-report")
def item_report():
    """Which items go fast and which do not: quantity and value per item per year, ranked, with a status and the last sold date."""
    from calendar import month_abbr
    company = co() or abort(404)
    a = request.args
    t = date.today()
    start = a.get("from") or t.replace(year=t.year - 3, day=1).isoformat()
    end = a.get("to") or t.isoformat()
    view = a.get("view", "items")
    show = a.get("show", "")
    qtxt = (a.get("q") or "").strip().lower()
    stale = int(a["months"]) if (a.get("months") or "").isdigit() and int(a["months"]) > 0 else 6
    rows, hist_to = movement(company["id"], start, end)
    ed, sd = date.fromisoformat(end), date.fromisoformat(start)
    years = list(range(sd.year, ed.year + 1))
    if view == "months":
        by = {}
        for r in rows:
            d = by.setdefault(r["date"][:7], {"qty": 0.0, "amt": 0.0, "items": set(), "pos": set()})
            d["qty"] += r["qty"] or 0
            d["amt"] += r["amount"] or 0
            d["items"].add(r["code"])
            d["pos"].add(r["po"])
        out = [[f"{month_abbr[int(m[5:])]} {m[:4]}", len(d["pos"]), len(d["items"]), round(d["qty"]), int(round(d["amt"] * 100))] for m, d in sorted(by.items())]
        headers, money = ["Month", "POs", "Different items", "Qty sold", "Value (excl. tax)"], {4}
        totals = ["Total", "", "", sum(r[3] for r in out), sum(r[4] for r in out)]
        title = "HBL sales by month"
    else:
        by = {}
        for r in rows:
            c = r["code"] or r["name"]
            d = by.setdefault(c, {"name": r["name"], "code": r["code"], "y": {}, "qty": 0.0, "amt": 0.0, "pos": set(), "first": r["date"], "last": r["date"]})
            if r["name"] and not d["name"]:
                d["name"] = r["name"]
            yr = int(r["date"][:4])
            d["y"][yr] = d["y"].get(yr, 0) + (r["qty"] or 0)
            d["qty"] += r["qty"] or 0
            d["amt"] += r["amount"] or 0
            d["pos"].add(r["po"])
            d["first"], d["last"] = min(d["first"], r["date"]), max(d["last"], r["date"])
        for c in q("SELECT code, name FROM hbl_company_items WHERE company_id = ? AND active = 1", (company["id"],)):
            if c["code"] not in by:
                by[c["code"]] = {"name": c["name"], "code": c["code"], "y": {}, "qty": 0.0, "amt": 0.0, "pos": set(), "first": "", "last": ""}
        total_amt = sum(d["amt"] for d in by.values()) or 1
        run, ranked = 0.0, sorted(by.values(), key=lambda d: (-d["amt"], d["code"] or ""))
        for n, d in enumerate(ranked, start=1):
            before = run
            run += d["amt"]
            d["share"] = d["amt"] / total_amt * 100
            if d["qty"] > 0:
                gone = (ed.year - int(d["last"][:4])) * 12 + ed.month - int(d["last"][5:7])
                cls = "A" if before < total_amt * 0.8 else "B" if before < total_amt * 0.95 else "C"
                d["status"] = "Not selling" if gone >= stale else ("Fast" if cls == "A" else "Normal" if cls == "B" else "Slow")
                d["permonth"] = d["qty"] / _months_between(max(date.fromisoformat(d["first"]), sd), ed)
                d["rank"] = n
            else:
                d["status"], d["permonth"], d["rank"] = "Never sold", 0.0, ""
        want = {"fast": "Fast", "normal": "Normal", "slow": "Slow", "dead": "Not selling", "never": "Never sold"}.get(show)
        out = []
        for d in ranked:
            if (want and d["status"] != want) or (qtxt and qtxt not in (d["code"] or "").lower() and qtxt not in (d["name"] or "").lower()):
                continue
            out.append([d["rank"], d["code"], d["name"]] + [round(d["y"].get(y, 0)) for y in years]
                       + [round(d["qty"]), round(d["permonth"], 1), int(round(d["amt"] * 100)), round(d["share"], 1), len(d["pos"]),
                          nice(d["last"]) if d["last"] else "", d["status"]])
        k = len(years)
        headers = ["#", "Code", "Item"] + [str(y) for y in years] + ["Total qty", "Qty / month", "Value (excl. tax)", "% of value", "POs", "Last sold", "Status"]
        money = {k + 5}
        totals = ["", "", f"{len(out)} items"] + [round(sum(r[3 + j] for r in out)) for j in range(k)] + [round(sum(r[3 + k] for r in out)), "",
                  sum(r[k + 5] for r in out), "", "", "", ""]
        title = "HBL item movement"
    if a.get("export") in ("xlsx", "pdf"):
        from .export import table_response
        return table_response(a["export"], title, headers, out, money, totals, f"{nice(start)} to {nice(end)}")
    have = q("SELECT COUNT(*) AS n, MIN(sale_date) AS a, MAX(sale_date) AS b FROM item_sales_hist WHERE company_id = ?", (company["id"],), one=True)
    return render_template("hbl/item_report.html", title=title, headers=headers, rows=out, money=money, totals=totals, start=start, end=end, view=view,
                           show=show, qtxt=a.get("q", ""), months=stale, have=have, nlines=len(rows), hist_to=hist_to)


@bp.route("/convert", methods=["GET", "POST"])
def convert():
    """Admin only: turn the summary-level open invoices into one invoice per DC with the real items (preview first, then confirm)."""
    import os
    import secrets
    from flask import current_app
    from . import hblconvert
    company = co() or abort(404)
    folder = os.path.join(current_app.config["DATA_DIR"], "imports")
    os.makedirs(folder, exist_ok=True)
    pl, token, err = None, "", ""
    if request.method == "POST":
        step = request.form.get("step", "preview")
        if step == "apply":
            token = "".join(ch for ch in request.form.get("token", "") if ch.isalnum())
            path = os.path.join(folder, f"conv_{token}.xlsx")
            if not os.path.exists(path):
                flash("That upload has expired. Please upload the file again.", "err")
                return redirect(url_for("hbl.convert"))
            try:
                done, made, notes = hblconvert.apply(company["id"], hblconvert.read_items(path))
            finally:
                os.remove(path)
            flash(f"Converted {done} summaries into {made:,} DC invoices with their items." + (" " + " ".join(notes[:5]) if notes else ""), "ok")
            return redirect(url_for("hbl.convert"))
        f = request.files.get("file")
        if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
            flash("Choose the HBL_DC_ITEMS.xlsx file.", "err")
            return redirect(url_for("hbl.convert"))
        token = secrets.token_hex(8)
        path = os.path.join(folder, f"conv_{token}.xlsx")
        f.save(path)
        try:
            pl = hblconvert.plan(company["id"], hblconvert.read_items(path))
        except ValueError as e:
            os.remove(path)
            flash(str(e), "err")
            return redirect(url_for("hbl.convert"))
    waiting = len(hblconvert.open_summary_invoices(company["id"]))
    return render_template("hbl/convert.html", plan=pl, token=token, waiting=waiting)


@bp.route("/newsums", methods=["GET", "POST"])
def newsums():
    """Admin only: add the summaries that are in the HBL record file but not in the ERP yet (made after the MASTER file), as real DC invoices with items."""
    import os
    import secrets
    from flask import current_app
    from . import hblconvert
    company = co() or abort(404)
    cust = customer() or None
    if not cust:
        flash("Choose the HBL head-office customer first (HBL setup).", "err")
        return redirect(url_for("hbl.index"))
    folder = os.path.join(current_app.config["DATA_DIR"], "imports")
    os.makedirs(folder, exist_ok=True)
    pl, token, older = None, "", []
    if request.method == "POST":
        if request.form.get("step") == "apply":
            token = "".join(ch for ch in request.form.get("token", "") if ch.isalnum())
            path = os.path.join(folder, f"rec_{token}.xlsx")
            if not os.path.exists(path):
                flash("That upload has expired. Please upload the file again.", "err")
                return redirect(url_for("hbl.newsums"))
            try:
                sums, items = hblconvert.read_record(path)
                ns, made, notes, dc_max, inv_max = hblconvert.apply_new(company["id"], cust["id"], sums, items, request.form.getlist("older"))
            finally:
                os.remove(path)
            if dc_max and dc_max + 1 > int(settings().get(_key("hbl_next_dc")) or 0):
                set_setting(_key("hbl_next_dc"), str(dc_max + 1))
            if inv_max:
                cur = q("SELECT next_invoice_number AS n FROM companies WHERE id = ?", (company["id"],), one=True)["n"] or 1
                x("UPDATE companies SET next_invoice_number = ? WHERE id = ?", (max(cur, inv_max + 1), company["id"]))
            commit()
            from .billsum import next_summary_no
            flash(f"Added {ns} summaries ({made} DC invoices with their items). The next summary number is {next_summary_no(company['id'])}, the next DC number {next_dc()}."
                  + (" " + " ".join(notes[:4]) if notes else ""), "ok")
            return redirect(url_for("hbl.newsums"))
        f = request.files.get("file")
        if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
            flash("Choose the HBL_RECORD .xlsx file.", "err")
            return redirect(url_for("hbl.newsums"))
        token = secrets.token_hex(8)
        path = os.path.join(folder, f"rec_{token}.xlsx")
        f.save(path)
        try:
            sums, items = hblconvert.read_record(path)
            pl, older = hblconvert.plan_new(company["id"], sums, items)
        except ValueError as e:
            os.remove(path)
            flash(str(e), "err")
            return redirect(url_for("hbl.newsums"))
    return render_template("hbl/newsums.html", plan=pl, token=token, older=older)


def _job_file(token, ext="json"):
    import os
    from flask import current_app
    folder = os.path.join(current_app.config["DATA_DIR"], "imports")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, f"yearjob_{token}.{ext}" if ext == "json" else f"year_{token}.{ext}")


def _job_set(path, **kw):
    import json
    import os
    cur = {}
    if os.path.exists(path):
        try:
            cur = json.load(open(path))
        except ValueError:
            cur = {}
    cur.update(kw)
    tmp = path + ".tmp"
    json.dump(cur, open(tmp, "w"))
    os.replace(tmp, path)


def _year_worker(app, kind, job, token, company_id, cust_id, user_id):
    """Runs the check or the load in the background, so the browser (and the NAS web server in front of it) is never kept waiting."""
    import os
    from . import hblconvert
    with app.app_context():
        jpath, xpath = _job_file(job), _job_file(token, "xlsx")
        try:
            sums, items, meta = hblconvert.read_year(xpath)
            _job_set(jpath, step="Checking against the ERP...")
            rows = hblconvert.plan_year(company_id, sums, items, meta)
            if kind == "preview":
                show = [{k: r[k] for k in ("sno", "date", "pos", "dcs", "skipped", "with_items", "net", "submitted", "paid_on", "paid", "problem", "status")} |
                        {"stub": ({"number": r["stub"]["number"], "total": r["stub"]["total"], "paid": r["stub"].get("paid", 0)} if r["stub"] else None)} for r in rows]
                tot = {}
                for key in ("new", "stub", "exists", "skip"):
                    part = [r for r in show if r["status"] == key]
                    tot[key] = {"n": len(part), "bills": sum(r["dcs"] for r in part), "skipped": sum(r["skipped"] for r in part), "net": sum(r["net"] for r in part),
                                "paid": sum((r["stub"]["paid"] if r["stub"] and r["stub"].get("paid") else r["net"] if r["paid"] else 0) for r in part if not r["problem"]), "problems": sum(1 for r in part if r["problem"])}
                _job_set(jpath, state="done", plan=show, tot=tot, left=meta.get("_left", []))
                return
            from .backup import make_backup
            make_backup(app.config["DATABASE"], os.path.join(app.config["DATA_DIR"], "backups"))      # a failed backup stops the load
            ns, made, notes, dc_max, inv_max = hblconvert.apply_year(
                company_id, cust_id, rows, items, user=user_id,
                progress=lambda n, t: _job_set(jpath, step=f"Loading... {n} of {t} summaries done", done=n, total=t))
            key = _key("hbl_next_dc", {"id": company_id})
            if dc_max and dc_max + 1 > int(settings().get(key) or 0):
                set_setting(key, str(dc_max + 1))
            if inv_max:
                cur = q("SELECT next_invoice_number AS n FROM companies WHERE id = ?", (company_id,), one=True)["n"] or 1
                x("UPDATE companies SET next_invoice_number = ? WHERE id = ?", (max(cur, inv_max + 1), company_id))
            commit()
            if os.path.exists(xpath):
                os.remove(xpath)
            _job_set(jpath, state="done", message=f"Loaded {ns} summaries ({made:,} bills with their items)." + (" " + " ".join(notes[:12]) if notes else ""))
        except Exception as e:            # shown on the page; nothing half-done is hidden: a load commits summary by summary
            _job_set(jpath, state="error", message=f"{type(e).__name__}: {e}")


@bp.route("/year", methods=["GET", "POST"])
def year():
    """Admin only: load the checked HBL 2025-2026 workbook (summaries, bills, items, who paid and when). Check first, then load; both run in the background."""
    import json
    import os
    import secrets
    import threading
    from flask import current_app
    company = co() or abort(404)
    cust = customer() or None
    if not cust:
        flash("Choose the HBL head-office customer first (HBL setup).", "err")
        return redirect(url_for("hbl.index"))
    app = current_app._get_current_object()

    def start(kind, token):
        job = secrets.token_hex(8)
        _job_set(_job_file(job), state="running", kind=kind, token=token, step="Reading the file...", started=now())
        threading.Thread(target=_year_worker, args=(app, kind, job, token, company["id"], cust["id"], g.user["id"]), daemon=True).start()
        return redirect(url_for("hbl.year", job=job))
    if request.method == "POST":
        if request.form.get("step") == "apply":
            token = "".join(ch for ch in request.form.get("token", "") if ch.isalnum())
            if not os.path.exists(_job_file(token, "xlsx")):
                flash("That upload has expired. Please upload the file again.", "err")
                return redirect(url_for("hbl.year"))
            return start("apply", token)
        f = request.files.get("file")
        if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
            flash("Choose the HBL 2025-2026 .xlsx file.", "err")
            return redirect(url_for("hbl.year"))
        token = secrets.token_hex(8)
        f.save(_job_file(token, "xlsx"))
        return start("preview", token)
    job = "".join(ch for ch in request.args.get("job", "") if ch.isalnum())
    st = None
    if job and os.path.exists(_job_file(job)):
        st = json.load(open(_job_file(job)))
    return render_template("hbl/year.html", job=job, st=st, plan=(st or {}).get("plan"), token=(st or {}).get("token", ""), tot=(st or {}).get("tot", {}),
                           left=(st or {}).get("left", []))


@bp.route("/year/status/<job>")
def year_status(job):
    import json
    import os
    job = "".join(ch for ch in job if ch.isalnum())
    path = _job_file(job)
    if not os.path.exists(path):
        return {"state": "gone"}
    st = json.load(open(path))
    return {k: st.get(k) for k in ("state", "step", "message", "done", "total")}


@bp.route("/openbills", methods=["GET", "POST"])
def openbills():
    """Admin only: DCs of the HBL record that are delivered but NOT billed yet (status NOT YET BILLED) become open DC invoices with their items, with no summary."""
    import os
    import secrets
    from flask import current_app
    from . import hblconvert
    company = co() or abort(404)
    cust = customer() or None
    if not cust:
        flash("Choose the HBL head-office customer first (HBL setup).", "err")
        return redirect(url_for("hbl.index"))
    folder = os.path.join(current_app.config["DATA_DIR"], "imports")
    os.makedirs(folder, exist_ok=True)
    pl, token, ignored, how = None, "", 0, ""
    if request.method == "POST":
        if request.form.get("step") == "apply":
            token = "".join(ch for ch in request.form.get("token", "") if ch.isalnum())
            path = os.path.join(folder, f"open_{token}.xlsx")
            if not os.path.exists(path):
                flash("That upload has expired. Please upload the file again.", "err")
                return redirect(url_for("hbl.openbills"))
            try:
                open_, items, billed, _ign, _how = hblconvert.read_open(path)
                made, fixed, notes, dc_max, inv_max = hblconvert.apply_open(company["id"], cust["id"], hblconvert.plan_open(company["id"], open_, items, billed), items,
                                                           fallback=request.form.get("fallback") or None)
            finally:
                os.remove(path)
            if dc_max and dc_max + 1 > int(settings().get(_key("hbl_next_dc")) or 0):
                set_setting(_key("hbl_next_dc"), str(dc_max + 1))
            if inv_max:
                cur = q("SELECT next_invoice_number AS n FROM companies WHERE id = ?", (company["id"],), one=True)["n"] or 1
                x("UPDATE companies SET next_invoice_number = ? WHERE id = ?", (max(cur, inv_max + 1), company["id"]))
            commit()
            flash(f"Added {made} open DC invoices (delivered, not billed yet) with their items" + (f" and took {fixed} DCs that were wrongly billed out of their summaries" if fixed else "") + ". Make the summary yourself from the Invoices tab." + (" " + " ".join(notes[:4]) if notes else ""), "ok")
            return redirect(url_for("hbl.openbills"))
        f = request.files.get("file")
        if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
            flash("Choose the HBL_RECORD .xlsx file.", "err")
            return redirect(url_for("hbl.openbills"))
        token = secrets.token_hex(8)
        path = os.path.join(folder, f"open_{token}.xlsx")
        f.save(path)
        try:
            open_, items, billed, ignored, how = hblconvert.read_open(path)
            pl = hblconvert.plan_open(company["id"], open_, items, billed)
        except ValueError as e:
            os.remove(path)
            flash(str(e), "err")
            return redirect(url_for("hbl.openbills"))
    return render_template("hbl/openbills.html", plan=pl, token=token, today=today(), ignored=ignored if pl is not None else 0, how=how if pl is not None else "")


@bp.route("/history")
def history():
    company = co()
    if not company:
        abort(404)
    a = request.args
    qtxt = (a.get("q") or "").strip()
    st = a.get("status", "")
    where, args = ["s.company_id = ?"], [company["id"]]
    if qtxt:
        if qtxt.isdigit():
            where.append("(s.sno = ? OR s.sno IN (SELECT sno FROM hbl_hist_bills WHERE company_id = s.company_id AND (dc = ? OR binv = ? OR st = ?)))")
            args += [int(qtxt)] * 4
        else:
            where.append("(s.po LIKE ? OR s.sno IN (SELECT sno FROM hbl_hist_bills WHERE company_id = s.company_id AND (po LIKE ? OR bname LIKE ? OR req = ?)))")
            args += [f"%{qtxt}%", f"%{qtxt}%", f"%{qtxt}%", qtxt]
    if st == "unpaid":
        where.append("s.status != 'PAID'")
    elif st == "paid":
        where.append("s.status = 'PAID'")
    rows = q(f"SELECT s.* FROM hbl_hist_summaries s WHERE {' AND '.join(where)} ORDER BY s.date DESC, s.sno DESC LIMIT 300", args)
    tot = q("SELECT COUNT(*) AS n, SUM(net) AS net, SUM(paid_amt) AS paid FROM hbl_hist_summaries WHERE company_id = ?", (company["id"],), one=True)
    unpaid = q("SELECT COUNT(*) AS n, SUM(CASE WHEN status = 'PAID - SHORT' THEN bal ELSE net END) AS amt FROM hbl_hist_summaries WHERE company_id = ? AND status != 'PAID'",
               (company["id"],), one=True)
    return render_template("hbl/history.html", rows=rows, qtxt=qtxt, status=st, tot=tot, unpaid=unpaid)


@bp.route("/history/<int:sno>")
def history_view(sno):
    company = co() or abort(404)
    s = q("SELECT * FROM hbl_hist_summaries WHERE company_id = ? AND sno = ?", (company["id"], sno), one=True) or abort(404)
    bills = q("SELECT * FROM hbl_hist_bills WHERE company_id = ? AND sno = ? ORDER BY dc", (company["id"], sno))
    pays = q("SELECT * FROM hbl_hist_pay WHERE company_id = ? AND sno = ? ORDER BY pay_date", (company["id"], sno))
    return render_template("hbl/history_view.html", s=s, bills=bills, pays=pays)


def history_note(po, cid):
    """If this PO is already in the old record, say where: so the same PO isn't billed twice."""
    r = q("SELECT sno, COUNT(*) AS n FROM hbl_hist_bills WHERE company_id = ? AND po = ? GROUP BY sno ORDER BY sno", (cid, po))
    if not r:
        return ""
    return f"PO {po} is already in your old HBL record: " + ", ".join(f"summary {x_['sno']} ({x_['n']} bills)" for x_ in r[:6]) + ". Check it is not billed twice."


@bp.route("/app")
def app_page():
    """Without ?inv= this is the PO import tool. With ?inv=ids (ticked on the Invoices screen) it opens ready to make the bill pack for those DCs."""
    ensure_items()
    pre = None
    ids = [int(p) for v in request.args.getlist("inv") for p in v.split(",") if p.strip().isdigit()]
    if not ids:                      # reading an HBL PO now happens in Upload PO, like every other bank
        c = customer()
        return redirect(url_for("poread.index", customer_id=c["id"]) if c else url_for("poread.index"))
    if ids:
        marks = ",".join("?" * len(ids))
        rows = q(f"""SELECT d.po_no, d.dc_no, i.number FROM hbl_dcs d JOIN invoices i ON i.id = d.invoice_id JOIN po_batches b ON b.id = d.batch_id
                     WHERE i.id IN ({marks}) AND i.void = 0 AND b.company_id = ?""", ids + [co()["id"]])
        pos = sorted({r["po_no"] for r in rows})
        if not rows:
            abort(404)
        if len(pos) > 1:
            flash("The ticked invoices belong to more than one HBL PO (" + ", ".join(pos) + "). Tick the DCs of one PO, make that bill pack, then do the next.", "err")
            return redirect(url_for("sales.invoices"))
        pre = {"po": pos[0], "dcs": [r["dc_no"] or r["number"] for r in rows]}
    return render_template("hbl/app.html", cust=customer(), company=co(), pre=pre)


@bp.route("/delivered", methods=["POST"])
def mark_delivered():
    """Marks the ticked invoices delivered (or not) in one go: LCS / TCS confirmed them."""
    ids = [int(i) for i in request.form.getlist("inv") if i.isdigit()]
    yes = request.form.get("state", "yes") == "yes"
    n = 0
    for iid in ids:
        r = q("SELECT i.id FROM invoices i JOIN hbl_dcs d ON d.invoice_id = i.id JOIN po_batches b ON b.id = d.batch_id WHERE i.id = ? AND b.company_id = ?", (iid, co()["id"]), one=True)
        if r:
            if yes:
                x("UPDATE invoices SET delivered_on = ?, delivered_by = ? WHERE id = ?", (today(), g.user["name"], iid))
            else:
                x("UPDATE invoices SET delivered_on = '', delivered_by = '' WHERE id = ?", (iid,))
            n += 1
    commit()
    flash(f"{n} invoice(s) marked {'delivered' if yes else 'NOT delivered'}.", "ok")
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.invoices"))


@bp.route("/submitted", methods=["POST"])
def mark_submitted():
    """Marks the ticked invoices as bill submitted (to the bank) or not."""
    ids = [int(i) for i in request.form.getlist("inv") if i.isdigit()]
    yes = request.form.get("state", "yes") == "yes"
    n = 0
    for iid in ids:
        r = q("SELECT i.id FROM invoices i JOIN hbl_dcs d ON d.invoice_id = i.id JOIN po_batches b ON b.id = d.batch_id WHERE i.id = ? AND b.company_id = ?", (iid, co()["id"]), one=True)
        if r:
            if yes:
                x("UPDATE invoices SET submitted_on = ?, submitted_by = ? WHERE id = ?", (today(), g.user["name"], iid))
            else:
                x("UPDATE invoices SET submitted_on = '', submitted_by = '' WHERE id = ?", (iid,))
            n += 1
    commit()
    flash(f"{n} bill(s) marked {'submitted' if yes else 'NOT submitted'}.", "ok")
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("sales.invoices"))


@bp.route("/rule", methods=["POST"])
def set_rule():
    v = request.form.get("rule")
    if v in ("same", "minus1000", "series"):
        set_setting(_key("hbl_dc_rule"), v)
        commit()
    return redirect(url_for("hbl.index"))


@bp.route("/items", methods=["GET", "POST"])
def items():
    company = co() or abort(403, "The HBL PO pack is not switched on for this company.")
    ensure_items()
    if request.method == "POST":
        f = request.form
        if f.get("new_code", "").strip():
            x("INSERT OR REPLACE INTO hbl_company_items (company_id, code, name, unit, price, active) VALUES (?,?,?,?,?,1)",
              (company["id"], f["new_code"].strip().upper(), f.get("new_name", "").strip(), f.get("new_unit", "PCS").strip() or "PCS", float(f.get("new_price") or 0)))
        for code in f.getlist("code"):
            x("UPDATE hbl_company_items SET name = ?, unit = ?, price = ? WHERE company_id = ? AND code = ?",
              (f.get("name_" + code, "").strip(), f.get("unit_" + code, "PCS").strip(), float(f.get("price_" + code) or 0), company["id"], code))
        commit()
        flash("HBL item rates saved.", "ok")
        return redirect(url_for("hbl.items"))
    return render_template("hbl/items.html", rows=q("SELECT * FROM hbl_company_items WHERE company_id = ? ORDER BY code", (company["id"],)), company=company)


@bp.route("/logo")
def logo():
    from flask import send_file
    p = co_images(co()["id"]).get("logo")
    if not p:
        abort(404)
    return send_file(p)


# ---- API for the pack page -----------------------------------------------------------------
@bp.route("/api/lookup")
def api_lookup():
    c = customer()
    company = co()
    ensure_items()
    ensure_branches(c)
    names, prices = {}, {}
    seed_names = json.load(open(SEED, encoding="utf-8"))["NAMES"]
    for r in q("SELECT * FROM hbl_company_items WHERE company_id = ? AND active = 1", (company["id"],)):
        prices[r["code"]] = [r["name"], r["unit"], r["price"]]
    for code, v in seed_names.items():
        names[code] = v
    addr = {}
    if c:
        for b in q("SELECT * FROM customer_branches WHERE customer_id = ? AND code != ''", (c["id"],)):
            addr[str(int(b["code"])) if str(b["code"]).isdigit() else b["code"]] = [b["name"], b["region"] or "", b["address"] or "", b["phone"] or ""]
    return jsonify(NAMES=names, PRICES=prices, ADDR=addr, customer=bool(c), company=branding(company), has_logo=bool(co_images(company["id"]).get("logo")))


def next_dc():
    """DC numbers are their own series per company (continues from the old HBL record); invoice numbers come from the ERP's invoice numbering."""
    c = co()
    seed = int(settings().get(_key("hbl_next_dc", c)) or 0)
    m = q("SELECT MAX(d.dc_no) AS m FROM hbl_dcs d JOIN po_batches b ON b.id = d.batch_id WHERE b.company_id = ?", (c["id"],), one=True)["m"] or 0
    return max(seed, m + 1)


def dc_rule(c=None):
    """How the DC number relates to the ERP invoice number: same | minus1000 | series (its own counter)."""
    v = settings().get(_key("hbl_dc_rule", c)) or "same"
    return v if v in ("same", "minus1000", "series") else "same"


def _next_billing_numbers(batch_ids=None):
    c = co()
    s = int(settings().get(_key("hbl_next_sumno", c)) or 1) - 1
    i = int(settings().get(_key("hbl_next_sinv", c)) or 1) - 1
    for r in q("SELECT bl.sumno, bl.sinv FROM hbl_billings bl JOIN po_batches b ON b.id = bl.batch_id WHERE b.company_id = ?", (c["id"],)):
        for v, key in ((r["sumno"], "s"), (r["sinv"], "i")):
            digits = "".join(ch for ch in str(v) if ch.isdigit())
            if digits:
                if key == "s":
                    s = max(s, int(digits))
                else:
                    i = max(i, int(digits))
    from .billsum import next_summary_no
    s = max(s, next_summary_no(c["id"]) - 1)          # summaries made from the Invoices tab count too
    if c["gst_registered"]:        # the sales tax invoice number is the GST invoice series (MR-50001 ...)
        from .gstinv import next_number as gst_next
        return s + 1 if s else "", gst_next(c["id"])
    return s + 1 if s else "", i + 1 if i else ""


@bp.route("/api/pos")
def api_pos():
    c = customer()
    rows = q("SELECT b.po_no FROM po_batches b WHERE b.customer_id = ? AND b.void = 0 AND EXISTS (SELECT 1 FROM hbl_dcs d WHERE d.batch_id = b.id) "
             "ORDER BY b.id", (c["id"],)) if c else []
    return jsonify(pos=[r["po_no"] for r in rows])


@bp.route("/api/next")
def api_next():
    c = customer()
    cid = co()["id"]
    s, i = _next_billing_numbers()
    return jsonify(next_invoice=next_invoice_number(cid), next_dc=next_dc(), next_summary=s, next_sinv=i)


@bp.route("/api/po/<po>")
def api_po(po):
    c = customer()
    if not c:
        return jsonify(error="Choose the HBL head-office customer first: click 'Setup' above this box, pick the customer and Save."), 400
    b = _batch(po, c)
    s, i = _next_billing_numbers()
    if not b or not q("SELECT 1 FROM hbl_dcs WHERE batch_id = ?", (b["id"],)):
        return jsonify(exists=False, next_summary=s, next_sinv=i)
    dcs, bills = [], []
    for d in q("SELECT d.*, i.number, i.void, i.delivered_on, i.courier, i.tracking_no FROM hbl_dcs d JOIN invoices i ON i.id = d.invoice_id WHERE d.batch_id = ? AND i.void = 0 ORDER BY COALESCE(d.dc_no, i.number)", (b["id"],)):
        lines = [{"code": l["code"], "name": l["name"], "unit": l["unit"], "origQty": l["orig_qty"], "qty": l["qty"], "price": l["price"],
                  "tax": l["tax"], "cancelled": bool(l["cancelled"])} for l in q("SELECT * FROM hbl_lines WHERE invoice_id = ? ORDER BY code, id", (d["invoice_id"],))]
        dcs.append({"dc": d["dc_no"] or d["number"], "inv": d["number"], "req": d["req"], "po": po, "cc": d["cc"], "loc": d["loc"], "person": d["person"],
                    "phone": d["phone"], "date": d["date"], "lines": lines, "iid": d["invoice_id"],
                    "delivered": d["delivered_on"] or "", "courier": d["courier"] or "", "tracking": d["tracking_no"] or ""})
    for bl in q("SELECT * FROM hbl_billings WHERE batch_id = ? ORDER BY id", (b["id"],)):
        byinv = {}
        for l in q("SELECT * FROM hbl_billing_lines WHERE billing_id = ?", (bl["id"],)):
            byinv.setdefault(l["invoice_id"], []).append({"code": l["code"], "name": l["name"], "unit": l["unit"], "qty": l["qty"], "price": l["price"], "tax": l["tax"]})
        for d in dcs:
            if d["iid"] in byinv:
                bills.append({"date": bl["date"], "po": po, "dc": d["dc"], "inv": d["inv"], "req": d["req"], "cc": d["cc"], "loc": d["loc"],
                              "sumno": bl["sumno"], "sinv": bl["sinv"], "lines": byinv[d["iid"]]})
    return jsonify(exists=True, po=po, header={"excl": b["po_excl"], "tax": b["po_tax"], "incl": b["po_incl"]}, dcs=dcs, bills=bills,
                   next_summary=s, next_sinv=i, batch_id=b["id"], batch_url=url_for("po.view", bid=b["id"]))


def _line_paisa(qty, price):
    return rnd(_dec(qty) * _dec(price) * 100)


def _sync_invoice(iid):
    """The ERP invoice of a DC = what has been billed so far (all summaries); before the first billing = the DC lines as planned."""
    billed = q("SELECT l.* FROM hbl_billing_lines l WHERE l.invoice_id = ? ORDER BY l.id", (iid,))
    if billed:
        agg = {}
        for l in billed:
            k = (l["code"], float(l["price"]))
            a = agg.setdefault(k, {"code": l["code"], "name": l["name"], "unit": l["unit"], "qty": 0.0, "price": l["price"], "tax": l["tax"]})
            a["qty"] += l["qty"]
        lines = [a for a in agg.values() if a["qty"] > 0]
    else:
        lines = [{"code": l["code"], "name": l["name"], "unit": l["unit"], "qty": l["qty"], "price": l["price"], "tax": l["tax"]}
                 for l in q("SELECT * FROM hbl_lines WHERE invoice_id = ? AND cancelled = 0 AND qty > 0 ORDER BY code, id", (iid,))]
    ex = sum(_dec(l["qty"]) * _dec(l["price"]) for l in lines)
    gst = sum(_dec(l["qty"]) * _dec(l["price"]) * _dec(l["tax"]) for l in lines)
    sub, total = rnd(ex * 100), rnd((ex + gst) * 100)
    x("DELETE FROM invoice_lines WHERE invoice_id = ?", (iid,))
    for n, l in enumerate(lines, start=1):
        item = q("SELECT id FROM items WHERE code = ?", (l["code"],), one=True)
        if not item:
            item_id = x("INSERT INTO items (code, name, description, unit, price, kind, grp, hbl_code) VALUES (?,?,?,?,?,'item','HBL',?)",
                        (l["code"], l["name"], l["name"], l["unit"], rnd(_dec(l["price"]) * 100), l["code"]))
        else:
            item_id = item["id"]
        x("""INSERT INTO invoice_lines (invoice_id, item_id, code, description, unit, ctn_qty, qty, rate, percent, amount, kind, sort)
             VALUES (?,?,?,?,?,'',?,?,NULL,?,'item',?)""", (iid, item_id, l["code"], l["name"], l["unit"], l["qty"], rnd(_dec(l["price"]) * 100),
                                                          _line_paisa(l["qty"], l["price"]), n))
    rate = 18.0 if gst > 0 else 0.0
    x("UPDATE invoices SET subtotal = ?, tax = ?, total = ?, tax_rate = ?, updated_at = ? WHERE id = ?", (sub, total - sub, total, rate, now(), iid))


def import_dcs(c, po, date, header, dcs):
    """Creates the PO batch and one real invoice (= DC number) per branch request. Safe to repeat: existing requests are kept.
    Returns (created, skipped, batch, history note). Used by the HBL page and by Upload PO."""
    note = history_note(po, co()["id"])
    x("UPDATE customers SET bill_submit = 1 WHERE id = ?", (c["id"],))      # the bank's bills must be handed in: show them on the dashboard until submitted
    comp = co()
    b = _batch(po, c, create=True)
    h = header or {}
    x("UPDATE po_batches SET po_excl = ?, po_tax = ?, po_incl = ? WHERE id = ?", (h.get("excl"), h.get("tax"), h.get("incl"), b["id"]))
    have = {r["req"] for r in q("SELECT req FROM hbl_dcs WHERE batch_id = ?", (b["id"],))}
    date = (date or today())[:10]
    created = []
    for d in dcs:
        req = str(d.get("req") or "")
        if req in have:
            continue
        cc = str(d.get("cc") or "")
        norm = str(int(cc)) if cc.isdigit() else cc  # the bank writes 0627, the branch list keeps 627
        br = q("SELECT * FROM customer_branches WHERE customer_id = ? AND code IN (?, ?) LIMIT 1", (c["id"], cc, norm), one=True)
        number = next_invoice_number(comp["id"])
        rule = dc_rule(comp)
        if rule == "same":
            dc_no = number
        elif rule == "minus1000" and number > 1000:
            dc_no = number - 1000
        else:
            dc_no = next_dc()
            set_setting(_key("hbl_next_dc"), str(dc_no + 1))
        due = date
        iid = x("""INSERT INTO invoices (number, date, due_date, customer_id, rep_id, notes, tax_rate, subtotal, discount, tax, total, created_by, created_at,
                   company_id, branch_id, batch_id, ref_no, po_no, deliver_to) VALUES (?,?,?,?,?,?,0,0,0,0,0,?,?,?,?,?,?,?,?)""",
                  (number, date, due, c["id"], c["rep_id"], f"HBL PO {po} request {req}", g.user["id"], now(), comp["id"],
                   br["id"] if br else None, b["id"], req, po,
                   "\n".join(v for v in (br["name"], br["address"], br["phone"]) if v) if br else str(d.get("loc") or "")))
        x("INSERT INTO hbl_dcs (invoice_id, batch_id, po_no, req, cc, loc, person, phone, date, dc_no) VALUES (?,?,?,?,?,?,?,?,?,?)",
          (iid, b["id"], po, req, str(d.get("cc") or ""), str(d.get("loc") or ""), str(d.get("person") or ""), str(d.get("phone") or ""), date, dc_no))
        for n, l in enumerate(d.get("lines") or [], start=1):
            x("INSERT INTO hbl_lines (invoice_id, sort, code, name, unit, orig_qty, qty, price, tax, cancelled) VALUES (?,?,?,?,?,?,?,?,?,0)",
              (iid, n, l["code"], l["name"], l["unit"], float(l.get("origQty") or l["qty"]), float(l["qty"]), float(l["price"]), float(l["tax"])))
        _sync_invoice(iid)
        created.append({"req": req, "dc": dc_no, "inv": number})
    commit()
    return created, len(dcs) - len(created), b, note


@bp.route("/api/import", methods=["POST"])
def api_import():
    """Creates the PO batch and one real invoice (= DC number) per branch request. Safe to repeat: existing requests are kept."""
    c = customer()
    j = request.get_json(silent=True) or {}
    po = str(j.get("po") or "").strip()
    if not c:
        return jsonify(error="Choose the HBL head-office customer first: click 'Setup' above this box, pick the customer and Save."), 400
    if not po or not j.get("dcs"):
        return jsonify(error="Nothing to create."), 400
    created, skipped, b, note = import_dcs(c, po, j.get("date"), j.get("header"), j["dcs"])
    return jsonify(ok=True, created=created, history=note, skipped=skipped, batch_url=url_for("po.view", bid=b["id"]))


@bp.route("/api/bill", methods=["POST"])
def api_bill():
    """Saves one billing (summary no + sales tax invoice no) for the ticked DCs, with the lines / quantities billed now."""
    c = customer()
    j = request.get_json(silent=True) or {}
    po, sumno, sinv = str(j.get("po") or ""), str(j.get("sumno") or "").strip(), str(j.get("sinv") or "").strip()
    b = _batch(po, c) if c else None
    if not b:
        return jsonify(error="This PO has not been created in the ERP yet."), 400
    if not sumno or not sinv:
        return jsonify(error="Type the summary no and the sales tax invoice no."), 400
    other = q("SELECT bl.po_no FROM hbl_billings bl JOIN po_batches pb ON pb.id = bl.batch_id WHERE pb.company_id = ? AND (bl.sumno = ? OR bl.sinv = ?) "
              "AND NOT (bl.batch_id = ? AND bl.sumno = ? AND bl.sinv = ?) LIMIT 1", (co()["id"], sumno, sinv, b["id"], sumno, sinv), one=True)
    if other:
        return jsonify(error=f"Summary no {sumno} or invoice no {sinv} is already used on another billing (PO {other['po_no']}). Use new numbers."), 400
    old = q("SELECT id FROM hbl_billings WHERE batch_id = ? AND sumno = ? AND sinv = ?", (b["id"], sumno, sinv), one=True)
    touched = set()
    if old:  # printing the same billing again: replace its lines
        touched |= {r["invoice_id"] for r in q("SELECT DISTINCT invoice_id FROM hbl_billing_lines WHERE billing_id = ?", (old["id"],))}
        x("DELETE FROM hbl_billing_lines WHERE billing_id = ?", (old["id"],))
        bid = old["id"]
        x("UPDATE hbl_billings SET date = ?, isn = ? WHERE id = ?", (j.get("date") or today(), j.get("isn") or "", bid))
    else:
        bid = x("INSERT INTO hbl_billings (batch_id, po_no, sumno, sinv, isn, date, created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (b["id"], po, sumno, sinv, j.get("isn") or "", j.get("date") or today(), g.user["id"], now()))
    n = 0
    for d in j.get("dcs") or []:
        dc = q("SELECT d.invoice_id FROM hbl_dcs d JOIN invoices i ON i.id = d.invoice_id WHERE d.batch_id = ? AND COALESCE(d.dc_no, i.number) = ?", (b["id"], int(d["dc"])), one=True)
        if not dc:
            return jsonify(error=f"DC {d['dc']} is not in this PO."), 400
        iid = dc["invoice_id"]
        touched.add(iid)
        # remember the live DC lines (cancelled / reduced quantities) on the DC itself
        live = {(l["code"]): l for l in d.get("lines") or []}
        for hl in q("SELECT * FROM hbl_lines WHERE invoice_id = ?", (iid,)):
            lv = live.get(hl["code"])
            x("UPDATE hbl_lines SET qty = ?, cancelled = ? WHERE id = ?", (float(lv["qty"]) if lv else hl["qty"], 0 if lv else 1, hl["id"]))
        for l in d.get("lines") or []:
            if float(l["qty"]) <= 0:
                continue
            x("INSERT INTO hbl_billing_lines (billing_id, invoice_id, code, name, unit, qty, price, tax) VALUES (?,?,?,?,?,?,?,?)",
              (bid, iid, l["code"], l["name"], l["unit"], float(l["qty"]), float(l["price"]), float(l["tax"])))
            n += 1
    for iid in touched:
        _sync_invoice(iid)
    err = _sync_gst(bid, c, sumno, sinv, j.get("date") or today(), po, touched)
    if err:
        return jsonify(error=err), 400
    commit()
    return jsonify(ok=True, billing=bid, lines=n)


def _sync_gst(bid, cust, sumno, sinv, date, po, invoice_ids):
    """The sales tax invoice of a billing is a GST invoice in the MR- series, linked to the DC invoices it covers."""
    comp = co()
    digits = "".join(ch for ch in str(sinv) if ch.isdigit())
    if not comp["gst_registered"] or not digits:
        return ""
    from .gstinv import buyer_defaults, prefix_of, save_gst
    num = int(digits)
    ex = gs = Decimal(0)
    for l in q("SELECT qty, price, tax FROM hbl_billing_lines WHERE billing_id = ?", (bid,)):
        e = _dec(l["qty"]) * _dec(l["price"])
        ex += e
        gs += e * _dec(l["tax"])
    sub, tax = rnd(ex * 100), rnd(gs * 100)
    total, rate = sub + tax, (18.0 if gs > 0 else 0.0)
    mine = q("SELECT id FROM gst_invoices WHERE hbl_billing_id = ?", (bid,), one=True)
    other = q("SELECT id FROM gst_invoices WHERE company_id = ? AND number = ? AND (hbl_billing_id IS NULL OR hbl_billing_id != ?)", (comp["id"], num, bid), one=True)
    if other:
        return f"GST invoice number {prefix_of(comp['id'])}{num} is already used. Use the next number."
    ntn, gst_no = buyer_defaults(cust["id"], cust["name"])
    if mine:
        x("UPDATE gst_invoices SET number = ?, prefix = ?, date = ?, subtotal = ?, tax = ?, total = ?, tax_rate = ?, po_no = ? WHERE id = ?",
          (num, prefix_of(comp["id"]), date, sub, tax, total, rate, po, mine["id"]))
        x("DELETE FROM gst_invoice_links WHERE gst_id = ?", (mine["id"],))
        gid = mine["id"]
        for iid in invoice_ids:
            x("INSERT OR IGNORE INTO gst_invoice_links (gst_id, invoice_id) VALUES (?,?)", (gid, iid))
    else:
        r0 = {"customer_id": cust["id"], "cname": cust["name"], "caddress": cust["address"] or "", "cphone": cust["phone"] or "", "cwhatsapp": cust["whatsapp"] or ""}
        gid = save_gst(comp["id"], date, r0, [{"id": i} for i in invoice_ids], sub, tax, total, rate, "1 LOT", "STATIONERY ITEMS", ntn, gst_no, po,
                       f"HBL summary {sumno}", number=num)
        x("UPDATE gst_invoices SET hbl_billing_id = ? WHERE id = ?", (bid, gid))
    return ""
