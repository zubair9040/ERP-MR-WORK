"""Reports, month-end statements and the WhatsApp message log."""
import csv
import io
import re
from datetime import date, timedelta

from flask import Blueprint, Response, flash, redirect, render_template, request, url_for

from . import notify
from .auth import co_filter, is_rep, rep_filter
from .hr import allowed as hr_allowed
from .db import fmt, fmt_rate, nice_date, parse_date, q, settings, today
from .export import table_response
from .ledger import BUCKETS, aging as aging_calc, customers_with_balance, one_or_multiple, open_items, po_req_map

bp = Blueprint("reports", __name__, url_prefix="/reports")


def _period():
    t = date.today()
    start = parse_date(request.args.get("from")) or t.replace(day=1).isoformat()
    end = parse_date(request.args.get("to")) or t.isoformat()
    return start, end


def _table(title, headers, rows, money_cols, totals=None, filters=None, note="", export=None):
    """Renders a report table, or a CSV download with ?csv=1.
    export: {"headers", "rows", "money_cols", "totals", "widths_pct"} - a slimmer layout for the PDF / Excel download (portrait PDF)."""
    if request.args.get("export") in ("xlsx", "pdf"):
        if export:
            sub = ""
            if "dates" in (filters or []):
                s_, e_ = _period()
                sub = f"{nice_date(s_)} to {nice_date(e_)}"
            return table_response(request.args["export"], title, export["headers"], export["rows"], export["money_cols"], export["totals"], sub,
                                  widths_pct=export.get("widths_pct"), portrait=True)
        sub = ""
        if "dates" in (filters or []):
            s_, e_ = _period()
            sub = f"{nice_date(s_)} to {nice_date(e_)}"
        return table_response(request.args["export"], title, headers, rows, money_cols, totals, sub)
    if request.args.get("csv"):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(headers)
        for r in rows:
            w.writerow([(r[i] / 100 if i in money_cols and isinstance(r[i], int) else r[i]) for i in range(len(headers))])
        if totals:
            w.writerow([(t / 100 if i in money_cols and isinstance(t, int) else t) for i, t in enumerate(totals)])
        name = title.lower().replace(" ", "_") + ".csv"
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename={name}"})
    extra = {}
    f_ = filters or []
    if "reps" in f_:
        extra["reps"] = q("SELECT * FROM reps ORDER BY code")
    if "city" in f_:
        extra["cities"] = [r["city"] for r in q("SELECT DISTINCT city FROM customers WHERE city != '' ORDER BY city COLLATE NOCASE")]
    if "group" in f_:
        extra["groups"] = [r["grp"] for r in q("SELECT DISTINCT grp FROM items WHERE grp != '' ORDER BY grp COLLATE NOCASE")]
    if "cust" in f_:
        extra["cust_names"] = [r["name"] for r in q("SELECT name FROM customers WHERE active = 1 ORDER BY name COLLATE NOCASE LIMIT 2000")]
    if "item" in f_:
        extra["item_codes"] = [r["code"] for r in q("SELECT code FROM items WHERE kind = 'item' AND active = 1 AND code != '' ORDER BY code")]
        extra["item_list"] = [(r["code"], r["d"]) for r in q("""SELECT code, COALESCE(NULLIF(description, ''), name, '') AS d FROM items
                                                                  WHERE kind = 'item' AND active = 1 AND code != '' ORDER BY code""")]
    return render_template("report.html", title=title, headers=headers, rows=rows, money_cols=money_cols,
                           totals=totals, filters=filters or [], note=note, scales=AGING_SCALES, sorts=SORTS, **extra)


CUST_F = ["cust", "reps", "city"]   # customer filter boxes
ITEM_F = ["item", "group"]          # item filter boxes


def _cust_where(alias="c"):
    """Customer filters from the report's filter bar: name / code, ticked reps, ticked cities."""
    a = request.args
    w, args = "", {}
    if a.get("cust", "").strip():
        w += f" AND ({alias}.name LIKE :f_cust OR {alias}.code LIKE :f_cust)"
        args["f_cust"] = f"%{a['cust'].strip()}%"
    reps = [int(v) for v in a.getlist("rep") if v.isdigit()]
    if reps and not is_rep():
        w += f" AND {alias}.rep_id IN ({','.join(str(v) for v in reps)})"
    cities = [v for v in a.getlist("city") if v]
    for n, v in enumerate(cities):
        args[f"f_city{n}"] = v
    if cities:
        w += f" AND {alias}.city IN ({','.join(f':f_city{n}' for n in range(len(cities)))})"
    return w, args


def _item_where(line="l", item="it"):
    """Item filters: code / name / description text, ticked item groups."""
    a = request.args
    w, args = "", {}
    if a.get("item", "").strip():
        w += f" AND ({line}.code LIKE :f_item OR {line}.description LIKE :f_item OR {item}.name LIKE :f_item)"
        args["f_item"] = f"%{a['item'].strip()}%"
    picked = [v.strip() for v in a.getlist("items") if v.strip()]           # items ticked in the Items box
    if picked:
        for n, v in enumerate(picked):
            args[f"f_it{n}"] = v.upper()
        w += f" AND UPPER({line}.code) IN ({', '.join(f':f_it{n}' for n in range(len(picked)))})"
    groups = [v for v in a.getlist("group") if v]
    for n, v in enumerate(groups):
        args[f"f_grp{n}"] = "" if v == "(none)" else v
    if groups:
        w += f" AND COALESCE({item}.grp, '') IN ({','.join(f':f_grp{n}' for n in range(len(groups)))})"
    return w, args


def _scope(alias="c"):
    where, args = rep_filter(alias)
    w2, a2 = _cust_where(alias)
    return where + w2, {**args, **a2}


@bp.route("/")
def index():
    return render_template("reports.html")


_COST = re.compile(r"\b((?:SE|SS)\d{6,})\b", re.I)


def _item_rows(where, args, iw):
    """Sales by item, one row per item of YOUR item list and cost code. HBL bills loaded earlier carry HBL's cost code (SE... / SS...) as the line code, or only
    inside the description, and the loads also left items whose code IS the cost code. Each line is matched to your item list: by its cost code (this
    customer's own row first), else by its name; items whose code is just a cost code never win. One-line 'HBL summary N' imports have no item inside and are left out."""
    lines = q(f"""SELECT i.id AS iid, i.customer_id AS cust, l.code AS lcode, l.description AS ldesc, l.qty, l.amount, l.kind, l.unit AS lunit, it.unit AS iunit, it.code AS icode, it.name AS iname
                  FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id JOIN customers c ON c.id = i.customer_id LEFT JOIN items it ON it.id = l.item_id
                  WHERE i.void = 0 AND l.kind != 'subtotal' AND i.date BETWEEN :a AND :b {where} {iw} AND l.description NOT LIKE 'HBL summary %'""", args)
    costlike = lambda v: bool(_COST.fullmatch((v or "").strip()))
    norm = lambda v: " ".join(str(v or "").upper().split())
    by_cust, by_cost, by_name = {}, {}, {}
    for r in q("""SELECT cp.customer_id AS cust, UPPER(TRIM(cp.cost_code)) AS cc, it.code, it.name FROM customer_prices cp JOIN items it ON it.id = cp.item_id
                  WHERE TRIM(COALESCE(cp.cost_code, '')) != '' ORDER BY it.id DESC"""):
        if not costlike(r["code"]):
            by_cust[(r["cust"], r["cc"])] = (r["code"], r["name"] or r["code"])
            by_cost[r["cc"]] = (r["code"], r["name"] or r["code"])
    for r in q("SELECT UPPER(TRIM(hbl_code)) AS cc, code, name FROM items WHERE TRIM(COALESCE(hbl_code, '')) != '' ORDER BY id DESC"):
        if not costlike(r["code"]):
            by_cost.setdefault(r["cc"], (r["code"], r["name"] or r["code"]))
    for r in q("SELECT code, name FROM items WHERE kind = 'item' ORDER BY id DESC"):
        if r["code"] and not costlike(r["code"]):
            by_name[norm(r["name"] or r["code"])] = (r["code"], r["name"] or r["code"])
            by_name[norm(r["code"])] = (r["code"], r["name"] or r["code"])
    agg = {}
    for l in lines:
        code, desc = (l["lcode"] or "").strip(), (l["ldesc"] or "").strip()
        m = _COST.fullmatch(code) or _COST.search(code) or _COST.search(desc)
        cc = m.group(1).upper() if m else ""
        clean = _COST.sub("", desc).strip()
        # this customer's own cost-code row first; then the item the line is really linked to / its own name; another customer's
        # cost code is only the last guess (two banks can use the same SE code for different things, e.g. HBL and Bank Islami)
        hit = by_cust.get((l["cust"], cc)) if cc else None
        if not hit and l["icode"] and not costlike(l["icode"]):
            hit = (l["icode"], l["iname"] or l["icode"])
        hit = hit or by_name.get(norm(clean)) or by_name.get(norm(l["iname"]))
        if not hit and cc:
            hit = by_cost.get(cc)
        if hit:
            icode, name = hit
        elif l["icode"] and not costlike(l["icode"]):
            icode, name = l["icode"], l["iname"] or clean
        else:
            icode = name = clean or code or "(no code)"            # not in the item list: the name without the cost code
        a = agg.setdefault((icode, cc), {"name": icode, "descr": name, "qty": 0.0, "amt": 0, "inv": set(), "cust": set(), "cost": cc, "words": {}, "units": {}})
        u = (l["lunit"] or l["iunit"] or "").strip().upper()
        if u:
            a["units"][u] = a["units"].get(u, 0) + 1
        if clean and not costlike(clean):
            a["words"][clean] = a["words"].get(clean, 0) + 1
        a["qty"] += (l["qty"] or 0) if l["kind"] == "item" else 0
        a["amt"] += l["amount"] or 0
        a["inv"].add(l["iid"])
        a["cust"].add(l["cust"])
    out = [{"name": a["name"], "descr": max(a["words"], key=a["words"].get) if a["words"] else a["descr"], "qty": a["qty"], "amt": a["amt"], "n": len(a["inv"]), "nc": len(a["cust"]), "cost": a["cost"], "unit": max(a["units"], key=a["units"].get) if a["units"] else ""}
           for a in agg.values()]
    return sorted(out, key=lambda r: -r["amt"])


BRANCH_SQL = "COALESCE(NULLIF(TRIM(COALESCE(NULLIF(i.branch_code, ''), cb.code, '') || ' ' || COALESCE(cb.name, i.deliver_to, '')), ''), '(no branch)')"
TIME_BY = {"month": ("Month", "SUBSTR(i.date, 1, 7)"), "day": ("Date", "i.date"), "branch": ("Branch", BRANCH_SQL)}


def _by_name(by, v):
    """2026-12 -> December 2026, 2026-12-23 -> the normal date; branches as they are."""
    if by == "month":
        return date.fromisoformat(v + "-01").strftime("%B %Y")
    return nice_date(v) if by == "day" else v


def _sales_by_time(by, where, args, flt):
    """Month-wise, date-wise or branch-wise sale: bills, amount without and with GST, and how much of it is paid / still unpaid today."""
    head, key = TIME_BY[by]
    rows = q(f"""SELECT {key} AS k, i.id, i.customer_id AS cust, i.subtotal - i.discount AS net, i.total FROM invoices i JOIN customers c ON c.id = i.customer_id
                 LEFT JOIN customer_branches cb ON cb.id = i.branch_id WHERE i.void = 0 AND i.date BETWEEN :a AND :b {where}""", args)
    open_ = {}
    for cid in {r["cust"] for r in rows}:
        open_.update(open_items(cid)[0])
    split = {}                           # a bill whose items went to several branches is shared out over them by the amount of the items
    if by == "branch":
        ids = {r["id"] for r in rows}
        for s in q("""SELECT l.invoice_id, TRIM(COALESCE(b.code, '') || ' ' || b.name) AS k, SUM(l.amount) AS amt FROM invoice_lines l JOIN customer_branches b ON b.id = l.branch_id
                      GROUP BY l.invoice_id, b.id"""):
            if s["invoice_id"] in ids and s["amt"] > 0:
                split.setdefault(s["invoice_id"], []).append((s["k"], s["amt"]))
    agg = {}
    for r in rows:
        left = open_.get(r["id"], 0)
        vals = (r["net"] or 0, r["total"] or 0, (r["total"] or 0) - left, left)
        parts = split.get(r["id"]) or [(r["k"], 1)]
        whole, run, used = sum(p for _, p in parts), 0, [0] * 4
        for k, p in parts:
            a = agg.setdefault(k, [0, 0, 0, 0, 0])
            a[0] += 1
            run += p
            for n, v in enumerate(vals):         # running shares, so the parts always add up to the bill
                upto = round(v * run / whole)
                a[n + 1] += upto - used[n]
                used[n] = upto
    keys = sorted(agg, key=lambda k: -agg[k][2]) if by == "branch" else sorted(agg, reverse=True)
    data = [[_by_name(by, k)] + agg[k] for k in keys]
    return _table(f"Sales by {head.lower()}", [head, "Invoices", "Without GST", "With GST", "Paid", "Unpaid"], data, {2, 3, 4, 5},
                  ["Total", len(rows)] + [sum(d[n] for d in data) for n in range(2, 6)], flt, "Paid and unpaid are as of today, for the bills made in these dates."
                  + (" A bill for several branches is counted in each of them, with the amount of its own items." if split else ""))


@bp.route("/sales")
def sales():
    start, end = _period()
    by = request.args.get("by", "rep")
    where, args = _scope()
    args.update(a=start, b=end)
    iw, ia = _item_where()
    args.update(ia)
    flt = ["dates", "by"] + CUST_F + ITEM_F
    if by in TIME_BY and not iw:
        return _sales_by_time(by, where, args, flt)
    if by in ("item", "group") or iw:
        # from the invoice lines, so item / group filters work for every grouping
        key = {"item": "COALESCE(NULLIF(it.code, ''), NULLIF(l.code, ''), it.name, l.description)", "group": "COALESCE(NULLIF(it.grp, ''), '(no group)')",
               "rep": "COALESCE(r.code || ' · ' || r.name, '(no rep)')", "customer": "c.name", **{k: v[1] for k, v in TIME_BY.items()},
               "branch": f"COALESCE((SELECT TRIM(COALESCE(lb.code, '') || ' ' || lb.name) FROM customer_branches lb WHERE lb.id = l.branch_id), {BRANCH_SQL})"}.get(by, "c.name")
        if by == "item":
            rows = _item_rows(where, args, iw)
        else:
            rows = q(f"""SELECT {key} AS name, MAX(COALESCE(it.name, l.description)) AS descr, SUM(CASE WHEN l.kind = 'item' THEN COALESCE(l.qty, 0) ELSE 0 END) AS qty,
                                SUM(l.amount) AS amt, COUNT(DISTINCT i.id) AS n, COUNT(DISTINCT i.customer_id) AS nc, '' AS cost
                         FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id JOIN customers c ON c.id = i.customer_id
                         LEFT JOIN items it ON it.id = l.item_id LEFT JOIN reps r ON r.id = i.rep_id LEFT JOIN customer_branches cb ON cb.id = i.branch_id
                         WHERE i.void = 0 AND l.kind != 'subtotal' AND i.date BETWEEN :a AND :b {where} {iw}
                         GROUP BY {key} ORDER BY {"1 DESC" if by in ("month", "day") else "amt DESC"}""", args)
            if by in TIME_BY:
                rows = [dict(r, name=_by_name(by, r["name"])) for r in rows]
        head = {"item": "Item", "group": "Item group", "rep": "Rep", "customer": "Customer", **{k: v[0] for k, v in TIME_BY.items()}}.get(by, "Customer")
        it_ = by == "item"
        cols = [head] + (["Description", "Cost code"] if it_ else []) + ["Qty"] + (["U/M"] if it_ else []) + ["Invoices", "Customers"] + (["Rate (before tax)"] if it_ else []) + ["Amount (before tax)"]
        data = [[r["name"]] + ([r["descr"] or "", r["cost"] or ""] if it_ else []) +
                [f"{r['qty']:g}"] + ([r["unit"]] if it_ else []) + [r["n"], r["nc"]] + ([int(round(r["amt"] / r["qty"])) if r["qty"] else None] if it_ else []) + [r["amt"]] for r in rows]
        k = len(cols) - 1
        note = ""
        if it_:
            n_stub = q(f"""SELECT COUNT(DISTINCT i.id) AS n FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id JOIN customers c ON c.id = i.customer_id
                           WHERE i.void = 0 AND l.description LIKE 'HBL summary %' AND i.date BETWEEN :a AND :b {where}""", args, one=True)["n"]
            if n_stub:
                note = f" {n_stub} old one-line HBL summaries (no items inside) are not listed here."
        slim = None
        if it_:       # the download: no Item column (the description says it), one line per item, portrait
            slim = {"headers": cols[1:], "rows": [[d[1] or d[0]] + d[2:] for d in data], "money_cols": {k - 1, k - 2},
                    "totals": ["Total", ""] + [f"{sum(r['qty'] for r in rows):g}", "", "", "", "", sum(r["amt"] for r in rows)],
                    "widths_pct": [27, 13, 8, 6, 9, 12, 12, 13]}
        return _table(f"Sales by {head.lower()}", cols, data, {k} | ({k - 1} if it_ else set()),
                      ["Total"] + (["", ""] if it_ else []) + [f"{sum(r['qty'] for r in rows):g}"] + ([""] if it_ else []) + ["", ""] + ([""] if it_ else []) + [sum(r["amt"] for r in rows)], flt,
                      "Amounts are before sales tax. Rate = amount / qty." + (" Filtered by item / group." if iw else "") + note, export=slim)
    key = {"rep": "COALESCE(r.code || ' · ' || r.name, '(no rep)')", "customer": "c.name"}.get(by, "c.name")
    rows = q(f"""SELECT {key} AS name, COUNT(*) AS n, SUM(i.subtotal - i.discount) AS net, SUM(i.tax) AS tax, SUM(i.total) AS total
                 FROM invoices i JOIN customers c ON c.id = i.customer_id LEFT JOIN reps r ON r.id = i.rep_id
                 WHERE i.void = 0 AND i.date BETWEEN :a AND :b {where}
                 GROUP BY {key} ORDER BY total DESC""", args)
    data = [[r["name"], r["n"], r["net"], r["tax"], r["total"]] for r in rows]
    tot = ["Total", sum(r["n"] for r in rows), sum(r["net"] for r in rows), sum(r["tax"] for r in rows),
           sum(r["total"] for r in rows)]
    title = "Sales by rep" if by == "rep" else "Sales by customer"
    return _table(title, ["Rep" if by == "rep" else "Customer", "Invoices", "Net sales", "Tax", "Total"], data,
                  {2, 3, 4}, tot, flt)


@bp.route("/payments")
def payments():
    start, end = _period()
    where, args = _scope()
    args.update(a=start, b=end)
    by = request.args.get("by", "method")
    key = {"method": "p.method", "day": "p.date", "customer": "c.name"}.get(by, "p.method")
    rows = q(f"""SELECT {key} AS name, COUNT(*) AS n, SUM(p.amount) AS amt FROM payments p
                 JOIN customers c ON c.id = p.customer_id
                 WHERE p.void = 0 AND p.date BETWEEN :a AND :b {where} GROUP BY {key} ORDER BY {key}""", args)
    label = {"method": "Method", "day": "Date", "customer": "Customer"}.get(by, "Method")
    return _table("Payments received", [label, "Payments", "Amount"], [[r["name"], r["n"], r["amt"]] for r in rows],
                  {2}, ["Total", sum(r["n"] for r in rows), sum(r["amt"] for r in rows)], ["dates", "pby"] + CUST_F)


@bp.route("/balances")
def balances():
    as_of = parse_date(request.args.get("as_of")) or today()
    where, args = _scope()
    rows = [c for c in customers_with_balance(as_of, where, args) if c["balance"]]
    rows = _sorted(rows)
    data = [[c["code"] or "", c["name"], c["city"] or "", c["rep_code"] or "", c["whatsapp"] or "", c["balance"]] for c in rows]
    return _table("Customer balances", ["Code", "Customer", "City", "Rep", "WhatsApp", "Balance"], data, {5},
                  ["Total", "", "", "", "", sum(c["balance"] for c in rows)], ["as_of", "sort"] + CUST_F)


SORTS = [("name", "Name A → Z"), ("name_desc", "Name Z → A"), ("bal_desc", "Balance: highest first"), ("bal_asc", "Balance: lowest first"),
         ("code", "Customer code")]


def _sorted(rows, bal="balance", name="name"):
    k = request.args.get("sort", "name")
    if k in ("bal_desc", "bal_asc"):
        return sorted(rows, key=lambda r: r[bal], reverse=k == "bal_desc")
    if k == "code":
        return sorted(rows, key=lambda r: (r["code"] or ""))
    return sorted(rows, key=lambda r: (r[name] or "").lower(), reverse=k == "name_desc")


def _scale(n):
    out, lo = [], 1
    for hi in range(30, n + 1, 30):
        out.append((hi, f"{lo}-{hi}"))
        lo = hi + 1
    return out + [(None, f"{n}+")]


AGING_SCALES = {str(n): _scale(n) for n in (30, 60, 90, 120, 150, 180)}


def _aging_opts():
    a = request.args
    scale = a.get("scale") if a.get("scale") in AGING_SCALES else "180"
    basis = "due" if a.get("basis") == "due" else "invoice"  # days are counted from the invoice date unless asked otherwise
    try:
        min_days = max(0, int(a.get("min") or 0))
    except ValueError:
        min_days = 0
    buckets = ["Current"] + [lbl for _, lbl in AGING_SCALES[scale]]
    return scale, basis, min_days, buckets


def bucket_of(days, scale):
    if days <= 0:
        return "Current"
    for limit, label in AGING_SCALES[scale]:
        if limit is None or days <= limit:
            return label
    return AGING_SCALES[scale][-1][1]


def _age(r, basis):
    return r["age_inv"] if basis == "invoice" else r["days"]


@bp.route("/aging")
def aging():
    where, args = _scope()
    scale, basis, min_days, buckets = _aging_opts()
    by_c = {}
    for r in _open_rows(where, args, with_credit=True):
        c = r["c"]
        e = by_c.setdefault(c["id"], {"c": c, "b": dict.fromkeys(buckets, 0), "oldest": 0})
        age = _age(r, basis)
        e["b"][bucket_of(age, scale)] += r["open"]
        if r["open"] > 0:
            e["oldest"] = max(e["oldest"], age)
    rows = [e for e in by_c.values() if sum(e["b"].values()) and e["oldest"] >= min_days]
    rows.sort(key=lambda e: -sum(e["b"].values()))
    data = [[e["c"]["name"], e["c"]["rep_code"] or ""] + [e["b"][k] for k in buckets] + [sum(e["b"].values()), e["oldest"]]
            for e in rows]
    n = len(buckets)
    totals = ["Total", ""] + [sum(e["b"][k] for e in rows) for k in buckets] + [sum(d[2 + n] for d in data), ""]
    return _table("Aging (overdue by days)", ["Customer", "Rep"] + buckets + ["Total", "Oldest (days)"], data, set(range(2, 3 + n)),
                  totals, ["aging"] + CUST_F,
                  f"Days are counted from each bill's {'invoice date' if basis == 'invoice' else 'due date'}. "
                  "Payments are applied to the oldest bills first." + (f" Showing customers with bills {min_days}+ days old." if min_days else ""))


# ---- month-end -----------------------------------------------------------------------------
def _month_bounds(m):
    try:
        y, mo = map(int, m.split("-"))
        start = date(y, mo, 1)
    except (ValueError, AttributeError):
        start = (date.today().replace(day=1) - timedelta(days=1)).replace(day=1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return start.isoformat(), min(end, date.today()).isoformat() if start <= date.today() else end.isoformat()


@bp.route("/month-end", methods=["GET", "POST"])
def month_end():
    month = request.values.get("month") or (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    start, end = _month_bounds(month)
    month = start[:7]
    period = f"{start}..{end}"
    where, args = rep_filter()
    custs = [c for c in customers_with_balance(end, where + " AND c.active = 1", args) if c["balance"] > 0]

    src = request.values
    type_choice = src.get("type", "customer")
    aging_vals = src.getlist("aging")
    opts = {"aging": (aging_vals[-1] if aging_vals else "1") == "1", "details": src.get("details") == "1"}

    def mode_for(c):
        if type_choice in ("period", "open"):
            return type_choice
        return "open" if c["statement_mode"] == "open" else "period"

    action = src.get("action", "")
    if request.method == "POST" and action == "send":
        chosen = {int(i) for i in request.form.getlist("cid")}
        ok_n, fail = 0, []
        for c in custs:
            if c["id"] in chosen:
                for ok, msg in notify.send_by(c, lambda: notify.send_statement(c["id"], start, end, None, mode_for(c), opts),
                                              lambda: notify.email_statement(c["id"], start, end, None, mode_for(c), opts)):
                    if ok:
                        ok_n += 1
                    else:
                        fail.append(msg)
        flash(f"{ok_n} statement(s) processed for {month}.", "ok")
        for m in fail[:10]:
            flash(m, "err")
        if len(fail) > 10:
            flash(f"...and {len(fail) - 10} more failures. See the WhatsApp log.", "err")
        return redirect(url_for("reports.month_end", month=month, type=type_choice, aging="1" if opts["aging"] else "0",
                                details="1" if opts["details"] else ""))

    if action == "all_pdf":
        chosen = {int(i) for i in src.getlist("cid")} or {c["id"] for c in custs}
        from pypdf import PdfWriter
        w = PdfWriter()
        for c in custs:
            if c["id"] in chosen:
                w.append(notify.statement_pdf(c["id"], start, end, mode_for(c), opts))
        buf = io.BytesIO()
        w.write(buf)
        return Response(buf.getvalue(), mimetype="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="Statements_{month}.pdf"'})

    rows = [{"c": c, "wa": notify.normalize(c["whatsapp"]), "sent": notify.last_sent("statement", c["id"], period),
             "mode": mode_for(c)} for c in custs]
    if src.get("export") in ("xlsx", "pdf"):
        data = [[r["c"]["name"], r["c"]["rep_code"] or "", r["wa"] or "", "Unpaid bills only" if r["mode"] == "open" else "All activity",
                 r["c"]["balance"], r["sent"] or ""] for r in rows]
        return table_response(src["export"], f"Month-end {month}", ["Customer", "Rep", "WhatsApp", "Statement type",
                              f"Balance at {nice_date(end)}", "Sent"], data, {4},
                              ["Total", "", "", "", sum(r["c"]["balance"] for r in rows), ""],
                              f"Statement period {nice_date(start)} to {nice_date(end)}")
    return render_template("month_end.html", rows=rows, month=month, start=start, end=end, type_choice=type_choice,
                           opts=opts, total=sum(c["balance"] for c in custs))


@bp.route("/messages")
def messages():
    where, args = rep_filter()
    from .perms import has
    sup = has("purchases.view") or has("supplier_payments.view")
    if sup:  # supplier messages have no customer: keep them when the customer filter would drop them
        where = f" AND (m.supplier_id IS NOT NULL OR (1 = 1 {where}))"
    status = request.args.get("status", "")
    if status in ("sent", "failed", "test"):
        where += " AND m.status = :st"
        args["st"] = status
    rows = q(f"""SELECT m.*, COALESCE(c.name, sp.name || ' (supplier)', e.name || ' (payslip)') AS customer FROM messages m
                 LEFT JOIN customers c ON c.id = m.customer_id LEFT JOIN employees e ON m.kind = 'payslip' AND e.id = m.ref_id
                 LEFT JOIN suppliers sp ON sp.id = m.supplier_id
                 WHERE 1 = 1 {where} AND (m.kind != 'payslip' OR :hr = 1) AND (m.supplier_id IS NULL OR :sup = 1)
                 ORDER BY m.id DESC LIMIT 500""", {**args, "hr": 1 if hr_allowed() else 0, "sup": 1 if sup else 0})
    return render_template("messages.html", rows=rows)


def pnl_figures(start, end):
    """Profit & loss numbers for a period (used by the P&L report and the dashboard)."""
    from .auth import current_companies
    from .hr import salary_expense
    from .stock import levels
    args = {"a": start, "b": end}
    cos = current_companies()
    cf = lambda col: (f" AND {col} IN ({', '.join(f':co{k}' for k in range(len(cos)))})" if cos else "")  # noqa: E731
    args.update({f"co{k}": v for k, v in enumerate(cos)})
    sales = q(f"SELECT COALESCE(SUM(subtotal - discount), 0) AS s FROM invoices WHERE void = 0 AND date BETWEEN :a AND :b {cf('company_id')}",
              args, one=True)["s"]
    returns = q(f"SELECT COALESCE(SUM(subtotal), 0) AS s FROM credit_notes WHERE void = 0 AND date BETWEEN :a AND :b {cf('company_id')}",
                args, one=True)["s"]
    lv = levels()
    sold = q(f"""SELECT il.item_id, SUM(COALESCE(il.qty, 0)) AS qty FROM invoice_lines il JOIN invoices i ON i.id = il.invoice_id
                WHERE i.void = 0 AND il.kind = 'item' AND il.item_id IS NOT NULL AND i.date BETWEEN :a AND :b {cf('i.company_id')}
                GROUP BY il.item_id""", args)
    back = q(f"""SELECT cl.item_id, SUM(COALESCE(cl.qty, 0)) AS qty FROM credit_note_lines cl JOIN credit_notes n ON n.id = cl.credit_note_id
                WHERE n.void = 0 AND cl.item_id IS NOT NULL AND n.date BETWEEN :a AND :b {cf('n.company_id')} GROUP BY cl.item_id""", args)
    cogs = sum(int(round(r["qty"] * lv[r["item_id"]]["avg_cost"])) for r in sold if r["item_id"] in lv)
    cogs -= sum(int(round(r["qty"] * lv[r["item_id"]]["avg_cost"])) for r in back if r["item_id"] in lv)
    exp = [dict(e) for e in q(f"""SELECT category, SUM(amount) AS s FROM expenses WHERE void = 0 AND date BETWEEN :a AND :b
                                  {cf('company_id')} GROUP BY category ORDER BY s DESC""", args)]
    salaries = salary_expense(start, end) if (not cos or settings().get("salary_company") in [str(c) for c in cos]) else 0
    if salaries:
        exp.insert(0, {"category": "Salaries & wages", "s": salaries})
    net_sales = sales - returns
    gross = net_sales - cogs
    total_exp = sum(e["s"] for e in exp)
    return {"sales": sales, "returns": returns, "net_sales": net_sales, "cogs": cogs, "gross": gross, "exp": exp,
            "total_exp": total_exp, "net": gross - total_exp, "salaries": salaries,
            "margin": (gross * 100 / net_sales) if net_sales else 0}


# ---- more QuickBooks-style reports ---------------------------------------------------------
def _open_rows(where, args, with_credit=False):
    """Every unpaid invoice (and unpaid opening balance) for the customers in scope.
    days = days past the due date; age_inv = days since the invoice date."""
    today_d = date.today()
    out = []
    for c in customers_with_balance(None, where, args):
        if c["balance"] <= 0:
            continue
        open_by_inv, opening_left, credit = open_items(c["id"])
        if opening_left:
            od = c["opening_date"]
            age = (today_d - date.fromisoformat(od)).days if od else 999
            out.append({"c": c, "type": "Opening balance", "date": od or "", "num": "", "due": od or "",
                        "days": age, "age_inv": age, "open": opening_left, "total": opening_left})
        if with_credit and credit:
            out.append({"c": c, "type": "Unapplied payment", "date": today_d.isoformat(), "num": "", "due": "", "days": 0,
                        "age_inv": 0, "open": -credit, "total": -credit})
        ids = [k for k, v in open_by_inv.items() if v]
        if ids:
            for i in q(f"SELECT id, number, date, due_date, total FROM invoices WHERE id IN ({','.join('?' * len(ids))}) "
                       "ORDER BY date, number", ids):
                due = i["due_date"] or i["date"]
                out.append({"c": c, "type": "Invoice", "id": i["id"], "date": i["date"], "num": i["number"], "due": due,
                            "days": (today_d - date.fromisoformat(due)).days, "age_inv": (today_d - date.fromisoformat(i["date"])).days,
                            "open": open_by_inv[i["id"]], "total": i["total"]})
    pr = po_req_map([r["id"] for r in out if r.get("id")])
    for r in out:
        r["po"], r["req"] = pr.get(r.get("id"), ("", ""))
    return out


@bp.route("/aging-detail")
def aging_detail():
    where, args = _scope()
    scale, basis, min_days, buckets = _aging_opts()
    rows = [r for r in _open_rows(where, args) if _age(r, basis) >= min_days]
    order = {b: k for k, b in enumerate(buckets)}
    rows.sort(key=lambda r: (-order[bucket_of(_age(r, basis), scale)], -_age(r, basis), r["c"]["name"].lower()))
    data = [[bucket_of(_age(r, basis), scale), r["c"]["name"], r["type"], nice_date(r["date"]), r["num"], r["po"], r["req"], nice_date(r["due"]),
             r["age_inv"], max(r["days"], 0), r["open"]] for r in rows]
    return _table("A/R aging detail", ["Aging", "Customer", "Type", "Date", "Num", "PO no.", "REQ no.", "Due date", "Days since bill", "Days overdue",
                                       "Open balance"], data, {10}, ["Total", f"{len(data)} bills", "", "", "", "", "", "", "", "",
                                                                     sum(r["open"] for r in rows)], ["aging"] + CUST_F,
                  "Exact days for every bill: days since the invoice date and days past the due date. "
                  f"The Aging column uses the {'invoice date' if basis == 'invoice' else 'due date'}.")


@bp.route("/open-invoices")
def open_invoices():
    """All customers' unpaid bills, grouped by customer with a subtotal for each."""
    where, args = _scope()
    a = request.args
    try:
        min_days = max(0, int(a.get("min") or 0))
    except ValueError:
        min_days = 0
    rows = _open_rows(where, args)
    if a.get("bills") != "each":
        rows = _by_summary(rows)
    rows = [r for r in rows if r["age_inv"] >= min_days]
    rows.sort(key=lambda r: (r["c"]["name"].lower(), r["date"], str(r["num"])))
    data, cur_c, sub_open, sub_n = [], None, 0, 0

    def flush():
        if cur_c is not None and sub_n > 1:
            data.append([f"   Total {cur_c}", "", "", "", "", "", "", "", None, sub_open])

    for r in rows:
        if r["c"]["name"] != cur_c:
            flush()
            cur_c, sub_open, sub_n = r["c"]["name"], 0, 0
        sub_open += r["open"]
        sub_n += 1
        data.append([r["c"]["name"], r["type"], nice_date(r["date"]), r["num"], r.get("po", ""), r.get("req", ""), nice_date(r["due"]), r["age_inv"],
                     r["total"], r["open"]])
    flush()
    custs = len({r["c"]["id"] for r in rows})
    n_bills = sum(r.get("n", 1) for r in rows)
    n_sums = sum(1 for r in rows if r.get("n"))
    return _table("Unpaid bills - all customers", ["Customer", "Type", "Date", "Num", "PO no.", "REQ no.", "Due date", "Days old", "Bill amount",
                                                   "Open balance"],
                  data, {8, 9}, [f"Total · {custs} customers", f"{n_bills} bills" + (f" ({n_sums} summaries)" if n_sums else ""), "", "", "", "", "", "",
                                 sum(r["total"] for r in rows), sum(r["open"] for r in rows)], ["min", "sumview"] + CUST_F,
                  "Every unpaid bill for every customer. Bills that are on a summary show as one line with the summary number "
                  "(choose 'Each bill' to see them one by one). Payments are applied to the oldest bills first.")


def _by_summary(rows):
    """Unpaid invoices that are on a bill summary become one line per summary (Num = summary number)."""
    ids = [r["id"] for r in rows if r.get("id")]
    on = {}
    for k in range(0, len(ids), 500):
        part = ids[k:k + 500]
        for m in q(f"""SELECT bi.invoice_id, s.id, s.number, s.date FROM bill_summary_invoices bi JOIN bill_summaries s ON s.id = bi.summary_id
                       WHERE bi.invoice_id IN ({','.join('?' * len(part))}) ORDER BY s.id""", part):
            on[m["invoice_id"]] = m                      # the latest summary wins
    from .billsum import single_customers
    single = single_customers()
    out, groups = [], {}
    for r in rows:
        m = on.get(r.get("id")) if r["c"]["id"] not in single else None      # separate bills stay one line each
        if not m:
            out.append(r)
            continue
        g_ = groups.get(m["id"])
        if g_ is None:
            g_ = groups[m["id"]] = {"c": r["c"], "type": "", "date": m["date"] or r["date"], "num": m["number"], "due": r["due"], "days": r["days"],
                                    "age_inv": r["age_inv"], "open": 0, "total": 0, "n": 0, "pos": [], "reqs": []}
            out.append(g_)
        g_["n"] += 1
        g_["pos"].append(r.get("po"))
        g_["reqs"].append(r.get("req"))
        g_["open"] += r["open"]
        g_["total"] += r["total"]
        g_["due"] = min(g_["due"], r["due"])
        g_["days"], g_["age_inv"] = max(g_["days"], r["days"]), max(g_["age_inv"], r["age_inv"])
    for g_ in groups.values():
        g_["type"] = f"Summary ({g_['n']} bill{'s' if g_['n'] != 1 else ''})"
        g_["po"], g_["req"] = one_or_multiple(g_.pop("pos")), one_or_multiple(g_.pop("reqs"))
    return out


@bp.route("/collections")
def collections():
    where, args = _scope()
    rows = [r for r in _open_rows(where, args) if r["days"] > 0]
    rows.sort(key=lambda r: (r["c"]["name"].lower(), r["date"]))
    data = [[r["c"]["name"], r["c"]["whatsapp"] or r["c"]["phone"] or "", r["c"]["rep_code"] or "", nice_date(r["date"]),
             r["num"], r["po"], r["req"], nice_date(r["due"]), r["days"], r["open"]] for r in rows]
    return _table("Payments due (overdue bills)", ["Customer", "Phone", "Rep", "Date", "Num", "PO no.", "REQ no.", "Due date", "Days overdue",
                  "Open balance"], data, {9}, ["Total", "", "", "", "", "", "", "", "", sum(r["open"] for r in rows)], CUST_F)


@bp.route("/transactions")
def transactions():
    start, end = _period()
    where, args = _scope()
    args.update(a=start, b=end)
    rows = q(f"""SELECT * FROM (
                   SELECT c.name AS customer, 'Invoice' AS type, i.date, i.number AS num, i.via AS memo, i.total AS amount, i.void
                   FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE i.date BETWEEN :a AND :b {where}
                   UNION ALL
                   SELECT c.name, 'Payment', p.date, p.number, p.method || ' ' || p.reference, -p.amount, p.void
                   FROM payments p JOIN customers c ON c.id = p.customer_id WHERE p.date BETWEEN :a AND :b {where})
                 ORDER BY customer COLLATE NOCASE, date, type""", args)
    data = [[r["customer"], r["type"] + (" (void)" if r["void"] else ""), nice_date(r["date"]), r["num"], r["memo"] or "",
             0 if r["void"] else r["amount"]] for r in rows]
    return _table("Transaction list by customer", ["Customer", "Type", "Date", "Num", "Memo", "Amount"], data, {5},
                  ["Net", "", "", "", "", sum(d[5] for d in data)], ["dates"] + CUST_F)


@bp.route("/sales-detail")
def sales_detail():
    start, end = _period()
    where, args = _scope()
    iw, ia = _item_where()
    args.update(a=start, b=end, **ia)
    by = request.args.get("by", "customer")
    order = {"customer": "c.name COLLATE NOCASE", "item": "l.code", "rep": "r.code",
             "group": "COALESCE(NULLIF(it.grp, ''), 'zzz') COLLATE NOCASE, l.code"}.get(by, "c.name")
    rows = q(f"""SELECT i.date, i.number, c.name AS customer, r.code AS rep, l.code, l.description, l.qty, l.unit, l.rate,
                        l.percent, l.amount, l.kind, COALESCE(NULLIF(it.grp, ''), '(no group)') AS grp
                 FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id JOIN customers c ON c.id = i.customer_id
                 LEFT JOIN reps r ON r.id = i.rep_id LEFT JOIN items it ON it.id = l.item_id
                 WHERE i.void = 0 AND l.kind != 'subtotal' AND i.date BETWEEN :a AND :b {where} {iw}
                 ORDER BY {order}, i.date, i.number, l.sort""", args)
    data = [[{"customer": x["customer"], "item": x["code"] or "(no code)", "rep": x["rep"] or "(no rep)", "group": x["grp"]}[by if by in ("customer", "item", "rep", "group") else "customer"],
             nice_date(x["date"]), x["number"], x["customer"] if by != "customer" else (x["rep"] or ""), x["description"],
             "" if x["qty"] is None else f"{x['qty']:g} {x['unit'] or ''}".strip(),
             f"{x['percent']:g}%" if x["percent"] is not None else fmt_rate(x["rate"]), x["amount"]] for x in rows]
    title = {"customer": "Sales by customer detail", "item": "Sales by item detail", "rep": "Sales by rep detail",
             "group": "Sales by item group detail"}.get(by, "Sales detail")
    head = {"customer": "Customer", "item": "Item code", "rep": "Rep", "group": "Item group"}.get(by, "Customer")
    qty_total = sum((x["qty"] or 0) for x in rows if x["kind"] == "item")
    # subtotal rows per group (customer / item / rep / group)
    out, cur_k, sub_amt, sub_qty, sub_n = [], None, 0, 0, 0

    def flush():
        if cur_k is not None and sub_n > 1:
            out.append([f"   Total {cur_k}", "", "", "", "", f"{sub_qty:g}", "", sub_amt])
    for d, x in zip(data, rows):
        if d[0] != cur_k:
            flush()
            cur_k, sub_amt, sub_qty, sub_n = d[0], 0, 0, 0
        sub_amt += x["amount"]
        sub_qty += (x["qty"] or 0) if x["kind"] == "item" else 0
        sub_n += 1
        out.append(d)
    flush()
    return _table(title, [head, "Date", "Num", "Rep" if by == "customer" else "Customer", "Description", "Qty", "Price", "Amount"],
                  out, {7}, ["Total", f"{len(rows)} lines", "", "", "", f"{qty_total:g}", "", sum(x["amount"] for x in rows)],
                  ["dates", "dby"] + CUST_F + ITEM_F, "Every invoice line, with a subtotal for each " + head.lower() + ".")


@bp.route("/phone-list")
def phone_list():
    where, args = rep_filter()
    rows = customers_with_balance(None, where + " AND c.active = 1", args)
    return _table("Customer phone list", ["Customer", "WhatsApp", "Phone", "Rep"],
                  [[c["name"], c["whatsapp"] or "", c["phone"] or "", c["rep_code"] or ""] for c in rows], set())


@bp.route("/contact-list")
def contact_list():
    where, args = rep_filter()
    rows = customers_with_balance(None, where + " AND c.active = 1", args)
    return _table("Customer contact list", ["Customer", "Contact", "Address", "WhatsApp", "Phone", "Rep", "Terms", "Balance"],
                  [[c["name"], c["contact"] or "", (c["address"] or "").replace("\n", ", "), c["whatsapp"] or "", c["phone"] or "",
                    c["rep_code"] or "", f"{c['terms_days']} days", c["balance"]] for c in rows], {7},
                  ["Total", "", "", "", "", "", "", sum(c["balance"] for c in rows)])


@bp.route("/item-prices")
def item_prices():
    rows = q("SELECT * FROM items WHERE active = 1 AND kind IN ('item', 'service') ORDER BY code, name")
    return _table("Item price list", ["Item code", "Name", "Description", "U/M", "Price"],
                  [[i["code"], i["name"], i["description"], i["unit"], i["price"]] for i in rows], {4})


# ---- accounts, purchasing and inventory reports -------------------------------------------
def _staff():
    if is_rep():
        from flask import abort
        abort(403)


@bp.route("/profit-loss")
def profit_loss():
    _staff()
    start, end = _period()
    F = pnl_figures(start, end)
    sales, returns, net_sales, cogs, gross, exp, total_exp, net = (F[k] for k in (
        "sales", "returns", "net_sales", "cogs", "gross", "exp", "total_exp", "net"))
    rows = [["Sales (before tax)", sales], ["Less: returns", -returns], ["Net sales", net_sales],
            ["Cost of goods sold", -cogs], ["Gross profit", gross]]
    rows += [[f"   {e['category']}", -e["s"]] for e in exp]
    rows += [["Total expenses", -total_exp], ["NET PROFIT", net]]
    if request.args.get("export") in ("xlsx", "pdf"):
        return table_response(request.args["export"], "Profit and loss", ["", "Amount"], rows, {1}, None,
                              f"{nice_date(start)} to {nice_date(end)}")
    return render_template("pnl.html", sales=sales, returns=returns, net_sales=net_sales, cogs=cogs, gross=gross, exp=exp,
                           total_exp=total_exp, net=net, start=start, end=end,
                           margin=(gross * 100 / net_sales) if net_sales else 0)


@bp.route("/payables")
def payables():
    _staff()
    from .ops import supplier_open_bills, suppliers_with_balance
    today_d = date.today()
    out = []
    for s in suppliers_with_balance(" AND s.active = 1"):
        if not s["balance"]:
            continue
        bills, opening_left, advance = supplier_open_bills(s["id"])
        b = dict.fromkeys(BUCKETS, 0)
        from .ledger import _bucket
        if opening_left:
            b["90+"] += opening_left
        for x_ in bills:
            if x_["open"]:
                due = date.fromisoformat(x_["b"]["due_date"] or x_["b"]["date"])
                b[_bucket((today_d - due).days)] += x_["open"]
        b["Current"] -= advance
        out.append([s["name"]] + [b[k] for k in BUCKETS] + [s["balance"]])
    out.sort(key=lambda r: -r[-1])
    totals = ["Total"] + [sum(r[i] for r in out) for i in range(1, 7)]
    return _table("Payables (what we owe suppliers)", ["Supplier"] + BUCKETS + ["Total"], out, set(range(1, 7)), totals, [],
                  "Days are counted from each bill's due date. Supplier payments pay the oldest bills first.")


@bp.route("/purchases")
def purchases_report():
    _staff()
    start, end = _period()
    by = request.args.get("by", "supplier")
    args = {"a": start, "b": end}
    iw, ia = _item_where("pl", "it")
    sw = ""
    if request.args.get("sup", "").strip():
        sw = " AND s.name LIKE :f_sup"
        args["f_sup"] = f"%{request.args['sup'].strip()}%"
    args.update(ia)
    flt = ["dates", "puby", "sup"] + ITEM_F
    if by in ("item", "group", "detail") or iw:
        cw, ca = co_filter("p.company_id")
        args.update(ca)
        if by == "detail":
            rows = q(f"""SELECT p.date, p.number, p.bill_no, s.name AS sup, pl.code, pl.description, pl.qty, pl.unit, pl.rate, pl.amount,
                                COALESCE(NULLIF(it.grp, ''), '(no group)') AS grp
                         FROM purchase_lines pl JOIN purchases p ON p.id = pl.purchase_id JOIN suppliers s ON s.id = p.supplier_id
                         LEFT JOIN items it ON it.id = pl.item_id
                         WHERE p.void = 0 AND p.date BETWEEN :a AND :b {cw} {sw} {iw} ORDER BY p.date, p.number, pl.sort""", args)
            data = [[nice_date(r["date"]), r["number"], r["sup"], r["bill_no"] or "", r["code"] or "", r["description"] or "", r["grp"],
                     f"{(r['qty'] or 0):g} {r['unit'] or ''}".strip(), fmt_rate(r["rate"]), r["amount"]] for r in rows]
            return _table("Purchases detail", ["Date", "Bill #", "Supplier", "Their bill no.", "Item", "Description", "Group", "Qty", "Cost",
                                                "Amount"], data, {9}, ["Total", f"{len(rows)} lines", "", "", "", "", "",
                                                                       f"{sum((r['qty'] or 0) for r in rows):g}", "", sum(r["amount"] for r in rows)], flt)
        key = {"group": "COALESCE(NULLIF(it.grp, ''), '(no group)')", "supplier": "s.name"}.get(by, "COALESCE(NULLIF(pl.code, ''), pl.description)")
        rows = q(f"""SELECT {key} AS name, SUM(COALESCE(pl.qty, 0)) AS qty, SUM(pl.amount) AS amt, COUNT(DISTINCT p.id) AS n
                     FROM purchase_lines pl JOIN purchases p ON p.id = pl.purchase_id JOIN suppliers s ON s.id = p.supplier_id
                     LEFT JOIN items it ON it.id = pl.item_id
                     WHERE p.void = 0 AND p.date BETWEEN :a AND :b {cw} {sw} {iw} GROUP BY 1 ORDER BY amt DESC""", args)
        head = {"group": "Item group", "supplier": "Supplier"}.get(by, "Item")
        return _table(f"Purchases by {head.lower()}", [head, "Qty", "Bills", "Amount"], [[r["name"], f"{r['qty']:g}", r["n"], r["amt"]] for r in rows],
                      {3}, ["Total", f"{sum(r['qty'] for r in rows):g}", "", sum(r["amt"] for r in rows)], flt)
    rows = q("""SELECT s.name, COUNT(*) AS n, SUM(p.total) AS amt FROM purchases p JOIN suppliers s ON s.id = p.supplier_id
                WHERE p.void = 0 AND p.date BETWEEN :a AND :b {cof} {sw} GROUP BY s.id ORDER BY amt DESC""".replace("{cof}", co_filter("p.company_id")[0]).replace("{sw}", sw),
             {**args, **co_filter("p.company_id")[1]})
    return _table("Purchases by supplier", ["Supplier", "Bills", "Amount"], [[r["name"], r["n"], r["amt"]] for r in rows], {2},
                  ["Total", sum(r["n"] for r in rows), sum(r["amt"] for r in rows)], flt)


@bp.route("/expenses")
def expenses_report():
    _staff()
    start, end = _period()
    cw, ca = co_filter("company_id")
    rows = q(f"""SELECT category, COUNT(*) AS n, SUM(amount) AS amt FROM expenses WHERE void = 0 AND date BETWEEN :a AND :b
                {cw} GROUP BY category ORDER BY amt DESC""", {"a": start, "b": end, **ca})
    return _table("Expenses by category", ["Category", "Entries", "Amount"], [[r["category"], r["n"], r["amt"]] for r in rows], {2},
                  ["Total", sum(r["n"] for r in rows), sum(r["amt"] for r in rows)], ["dates"])
