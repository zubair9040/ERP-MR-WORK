"""GST (sales tax) invoices: a tax document with its own number (MR-50001, MR-50002 ...) that is linked to the invoice(s) it covers.
One invoice -> one GST invoice, or 30-35 HBL DC invoices -> ONE combined GST bill. It is a document only: it never changes balances."""
import re
from collections import OrderedDict

from flask import Blueprint, abort, flash, g, redirect, render_template, request, send_file, url_for

from .auth import current_companies, current_company
from .companies import companies, get_company
from .db import commit, fmt, mul_rnd, nice_date, now, parse_date, pct_rnd, q, set_setting, settings, today, x

bp = Blueprint("gst", __name__, url_prefix="/gst-invoices")


# ---- numbering --------------------------------------------------------------------------------
def prefix_of(cid):
    return settings().get(f"gst_prefix_c{cid}", "MR-")


def next_number(cid):
    start = int(settings().get(f"gst_next_c{cid}") or 50001)
    cur = q("SELECT MAX(number) AS m FROM gst_invoices WHERE company_id = ?", (cid,), one=True)["m"] or 0
    return max(start, cur + 1)


def label(row):
    return f"{row['prefix'] or ''}{row['number']}"


def gst_companies():
    return [c for c in companies() if c["gst_registered"]]


# ---- finding the invoices a GST invoice covers --------------------------------------------------------
def parse_numbers(text):
    """'55225, 30010-30040' -> [55225, 30010, ... 30040]"""
    out = []
    for part in re.split(r"[,\s;]+", (text or "").strip()):
        m = re.fullmatch(r"(\d+)-(\d+)", part)
        if m and int(m.group(2)) >= int(m.group(1)) and int(m.group(2)) - int(m.group(1)) <= 2000:
            out += list(range(int(m.group(1)), int(m.group(2)) + 1))
        elif part.isdigit():
            out.append(int(part))
    return out


def _linked_ids():
    return {r["invoice_id"] for r in q("SELECT l.invoice_id FROM gst_invoice_links l JOIN gst_invoices g ON g.id = l.gst_id WHERE g.void = 0")}


def pick_invoices(form):
    """The invoice rows chosen by ticks and/or typed numbers (and the company they are in). Raises ValueError with a plain message."""
    ids = {int(i) for i in form.getlist("inv") if str(i).isdigit()}
    nums = parse_numbers(form.get("numbers"))
    scope = form.get("from_company", type=int)
    if nums:
        marks = ",".join("?" * len(nums))
        rows = q(f"SELECT id, number, company_id FROM invoices WHERE number IN ({marks}) AND void = 0" + (" AND company_id = ?" if scope else ""),
                 nums + ([scope] if scope else []))
        found = {}
        for r in rows:
            found.setdefault(r["number"], []).append(r)
        missing = [n for n in nums if n not in found]
        if missing:
            raise ValueError("These invoice numbers were not found (or are void): " + ", ".join(map(str, missing[:12])) + ("..." if len(missing) > 12 else ""))
        for n, rs in found.items():
            if len(rs) > 1:
                raise ValueError(f"Invoice number {n} exists in more than one company. Choose the company the invoices are in.")
            ids.add(rs[0]["id"])
    if not ids:
        raise ValueError("Tick the invoices, or type their numbers.")
    marks = ",".join("?" * len(ids))
    rows = q(f"SELECT i.*, c.name AS cname, c.address AS caddress, c.phone AS cphone, c.whatsapp AS cwhatsapp FROM invoices i JOIN customers c ON c.id = i.customer_id "
             f"WHERE i.id IN ({marks}) ORDER BY i.date, i.number", list(ids))
    if len(rows) != len(ids) or any(r["void"] for r in rows):
        raise ValueError("Some of the chosen invoices do not exist or are void.")
    done = _linked_ids()
    dup = [r["number"] for r in rows if r["id"] in done]
    if dup:
        raise ValueError("Already on a GST invoice: " + ", ".join(map(str, dup[:12])) + ". Void that GST invoice first if it was a mistake.")
    if len({r["customer_id"] for r in rows}) > 1:
        raise ValueError("These invoices belong to different customers. One GST invoice is for one customer.")
    from .auth import allowed_companies, is_rep
    al = allowed_companies()
    if al and any(r["company_id"] not in al for r in rows):
        abort(403)
    return rows


def combined_lines(inv_rows):
    """All item lines of the chosen invoices, merged by item + price; discounts become one 'Discount' line."""
    marks = ",".join("?" * len(inv_rows))
    lines = q(f"SELECT * FROM invoice_lines WHERE invoice_id IN ({marks}) ORDER BY invoice_id, sort", [r["id"] for r in inv_rows])
    merged, disc, n = OrderedDict(), 0, 0
    for l in lines:
        if l["kind"] == "subtotal":
            continue
        if l["percent"] is not None or l["kind"] == "discount":
            disc += l["amount"]
            continue
        key = (l["item_id"], l["code"] or "", l["description"] or "", l["unit"] or "", l["rate"])
        m = merged.setdefault(key, {"item_id": l["item_id"], "code": l["code"] or "", "description": l["description"] or "", "unit": l["unit"] or "",
                                    "qty": 0.0, "rate": l["rate"], "amount": 0})
        m["qty"] += l["qty"] if l["qty"] is not None else 1
        m["amount"] += l["amount"]
    out = list(merged.values())
    if disc:
        out.append({"item_id": None, "code": "", "description": "Discount", "unit": "", "qty": None, "rate": 0, "amount": disc, "kind": "item"})
    for i, m in enumerate(out, 1):
        m["sort"] = i
        m.setdefault("kind", "item")
    return out


def totals(lines, tax_rate):
    sub = sum(l["amount"] for l in lines)
    tax = pct_rnd(sub, tax_rate)
    return sub, tax, sub + tax


# ---- pages ---------------------------------------------------------------------------------------
@bp.route("/")
def index():
    a = request.args
    where, args = ["1 = 1"], {}
    cos = current_companies()
    if cos:
        where.append("g.company_id IN (" + ",".join(f":c{i}" for i in range(len(cos))) + ")")
        args.update({f"c{i}": v for i, v in enumerate(cos)})
    s = (a.get("q") or "").strip()
    if s:
        where.append("""(g.customer_name LIKE :s OR CAST(g.number AS TEXT) = :n OR g.po_no LIKE :s OR g.id IN
                        (SELECT l.gst_id FROM gst_invoice_links l JOIN invoices i ON i.id = l.invoice_id WHERE CAST(i.number AS TEXT) = :n))""")
        args.update(s=f"%{s}%", n=s.replace("MR-", "").strip())
    if parse_date(a.get("from")):
        where.append("g.date >= :f")
        args["f"] = a["from"]
    if parse_date(a.get("to")):
        where.append("g.date <= :t")
        args["t"] = a["to"]
    rows = q(f"""SELECT g.*, co.code AS cocode,
                   (SELECT COUNT(*) FROM gst_invoice_links l WHERE l.gst_id = g.id) AS n_inv,
                   (SELECT group_concat(number, ', ') FROM (SELECT i.number FROM gst_invoice_links l JOIN invoices i ON i.id = l.invoice_id
                      WHERE l.gst_id = g.id ORDER BY i.number LIMIT 4)) AS inv_nos
                 FROM gst_invoices g LEFT JOIN companies co ON co.id = g.company_id WHERE {' AND '.join(where)} ORDER BY g.date DESC, g.number DESC LIMIT 500""", args)
    nums = [{"c": c, "prefix": prefix_of(c["id"]), "next": next_number(c["id"])} for c in gst_companies()]
    return render_template("gst/index.html", rows=rows, label=label, numbering=nums,
                           total=sum(r["total"] for r in rows if not r["void"]), multi=len(companies()) > 1)


@bp.route("/numbering", methods=["POST"])
def numbering():
    cid = request.form.get("company_id", type=int)
    if not cid or not get_company(cid):
        abort(404)
    prefix = (request.form.get("prefix") or "").strip()[:12]
    try:
        nxt = int(request.form.get("next") or 0)
    except ValueError:
        nxt = 0
    if nxt < 1:
        flash("The next number must be a whole number.", "err")
        return redirect(url_for("gst.index"))
    set_setting(f"gst_prefix_c{cid}", prefix)
    set_setting(f"gst_next_c{cid}", str(nxt))
    commit()
    flash(f"GST invoice numbers for {get_company(cid)['name']} continue from {prefix}{next_number(cid)}.", "ok")
    return redirect(url_for("gst.index"))


def _candidates(f):
    """Unlinked invoices to tick, filtered by customer / PO / dates / company."""
    where, args = ["i.void = 0", "i.id NOT IN (SELECT l.invoice_id FROM gst_invoice_links l JOIN gst_invoices g ON g.id = l.gst_id WHERE g.void = 0)"], {}
    cos = current_companies()
    scope = f.get("from_company", type=int)
    if scope:
        cos = [scope]
    if cos:
        where.append("i.company_id IN (" + ",".join(f":c{k}" for k in range(len(cos))) + ")")
        args.update({f"c{k}": v for k, v in enumerate(cos)})
    if f.get("customer_id", type=int):
        where.append("i.customer_id = :cu")
        args["cu"] = f.get("customer_id", type=int)
    if (f.get("po") or "").strip():
        where.append("i.po_no = :po")
        args["po"] = f["po"].strip()
    if parse_date(f.get("from")):
        where.append("i.date >= :d1")
        args["d1"] = f["from"]
    if parse_date(f.get("to")):
        where.append("i.date <= :d2")
        args["d2"] = f["to"]
    if not (f.get("customer_id") or (f.get("po") or "").strip() or f.get("from") or f.get("to")):
        return []
    return q(f"""SELECT i.id, i.number, i.date, i.po_no, i.subtotal, i.total, c.name AS customer, i.company_id FROM invoices i JOIN customers c ON c.id = i.customer_id
                 WHERE {' AND '.join(where)} ORDER BY i.date, i.number LIMIT 400""", args)


@bp.route("/new", methods=["GET", "POST"])
def new():
    comps = gst_companies()
    if not comps:
        flash("No company is GST registered yet. Tick 'GST registered' on the company first.", "err")
        return redirect(url_for("gst.index"))
    f = request.form if request.method == "POST" else request.args
    step = f.get("step", "")
    issue_co = f.get("company_id", type=int) or (current_company() if current_company() in [c["id"] for c in comps] else comps[0]["id"])
    ctx = dict(comps=comps, issue_co=issue_co, f=f, customers=q("SELECT id, name FROM customers WHERE active = 1 ORDER BY name COLLATE NOCASE"),
               all_cos=companies(), today=today(), err="")
    if step in ("preview", "save"):
        try:
            rows = pick_invoices(f)
            tax_rate = float(f.get("tax_rate") or 0)
            lines = combined_lines(rows)
            if not lines:
                raise ValueError("The chosen invoices have no item lines.")
        except (ValueError, TypeError) as e:
            ctx.update(err=str(e), cands=_candidates(f))
            return render_template("gst/new.html", **ctx)
        sub, tax, total = totals(lines, tax_rate)
        if step == "preview":
            return render_template("gst/preview.html", rows=rows, lines=lines, sub=sub, tax=tax, total=total, tax_rate=tax_rate, f=f, issue_co=issue_co,
                                   comps=comps, company=get_company(issue_co), number=f"{prefix_of(issue_co)}{next_number(issue_co)}",
                                   date=parse_date(f.get("date")) or today())
        number = next_number(issue_co)
        r0 = rows[0]
        pos = sorted({r["po_no"] for r in rows if r["po_no"]})
        gid = x("""INSERT INTO gst_invoices (company_id, number, prefix, date, customer_id, customer_name, customer_address, customer_phone, po_no, tax_rate,
                   subtotal, tax, total, notes, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (issue_co, number, prefix_of(issue_co), parse_date(f.get("date")) or today(), r0["customer_id"], r0["cname"], r0["caddress"] or "",
                 r0["cphone"] or r0["cwhatsapp"] or "", ", ".join(pos), tax_rate, sub, tax, total, (f.get("notes") or "").strip(), g.user["id"], now()))
        for l in lines:
            x("""INSERT INTO gst_invoice_lines (gst_id, item_id, code, description, unit, qty, rate, amount, kind, sort) VALUES (?,?,?,?,?,?,?,?,?,?)""",
              (gid, l["item_id"], l["code"], l["description"], l["unit"], l["qty"], l["rate"], l["amount"], l["kind"], l["sort"]))
        for r in rows:
            x("INSERT INTO gst_invoice_links (gst_id, invoice_id) VALUES (?,?)", (gid, r["id"]))
        commit()
        flash(f"GST invoice {prefix_of(issue_co)}{number} made for {len(rows)} invoice(s): total {settings().get('currency', 'Rs')} {fmt(total)}.", "ok")
        return redirect(url_for("gst.view", gid=gid))
    pre = [int(i) for i in f.getlist("inv") if str(i).isdigit()]
    ctx["cands"] = _candidates(f)
    ctx["pre"] = set(pre)
    if pre and not ctx["cands"]:        # arriving from the Invoices screen with ticked invoices
        ctx["cands"] = q(f"SELECT i.id, i.number, i.date, i.po_no, i.subtotal, i.total, c.name AS customer, i.company_id FROM invoices i JOIN customers c ON c.id = i.customer_id "
                         f"WHERE i.id IN ({','.join('?' * len(pre))}) ORDER BY i.date, i.number", pre)
    return render_template("gst/new.html", **ctx)


def _doc(gid):
    gi = q("SELECT * FROM gst_invoices WHERE id = ?", (gid,), one=True) or abort(404)
    from .auth import allowed_companies
    al = allowed_companies()
    if al and gi["company_id"] not in al:
        abort(403)
    return gi


@bp.route("/<int:gid>")
def view(gid):
    gi = _doc(gid)
    lines = q("SELECT * FROM gst_invoice_lines WHERE gst_id = ? ORDER BY sort", (gid,))
    invs = q("""SELECT i.id, i.number, i.date, i.po_no, i.total, c.name AS customer FROM gst_invoice_links l JOIN invoices i ON i.id = l.invoice_id
                JOIN customers c ON c.id = i.customer_id WHERE l.gst_id = ? ORDER BY i.number""", (gid,))
    return render_template("gst/view.html", gi=gi, label=label(gi), lines=lines, invs=invs, company=get_company(gi["company_id"]))


@bp.route("/<int:gid>/void", methods=["POST"])
def void(gid):
    gi = _doc(gid)
    x("UPDATE gst_invoices SET void = ? WHERE id = ?", (0 if gi["void"] else 1, gid))
    commit()
    flash(f"GST invoice {label(gi)} {'restored' if gi['void'] else 'voided: its invoices are free to be put on another GST invoice'}.", "ok")
    return redirect(url_for("gst.view", gid=gid))


def pdf_for(gid):
    """Prints through the company's print template (so a letterhead template works too)."""
    from .companies import co_images, co_settings
    from .docdata import invoice_data
    from . import notify, pdfs
    gi = _doc(gid)
    lines = [{"kind": l["kind"] or "item", "qty": l["qty"], "unit": l["unit"], "ctn_qty": "", "code": l["code"], "description": l["description"],
              "rate": l["rate"], "amount": l["amount"], "percent": None, "item_id": l["item_id"], "sort": l["sort"]}
             for l in q("SELECT * FROM gst_invoice_lines WHERE gst_id = ? ORDER BY sort", (gid,))]
    inv = {"number": label(gi), "date": gi["date"], "due_date": None, "bilti_no": "", "via": "", "ref_no": "", "ctn_count": "", "po_no": gi["po_no"],
           "customer_message": gi["notes"] or "", "tax": gi["tax"], "tax_rate": gi["tax_rate"], "subtotal": gi["subtotal"], "total": gi["total"],
           "void": gi["void"], "courier": "", "tracking_no": "", "deliver_to": "", "branch_id": None, "rep_id": None, "company_id": gi["company_id"],
           "customer_id": gi["customer_id"], "discount": 0}
    cust = {"name": gi["customer_name"], "address": gi["customer_address"], "phone": gi["customer_phone"], "whatsapp": "", "code": ""}
    s, imgs = co_settings(gi["company_id"]), co_images(gi["company_id"])
    name = f"GST_{label(gi)}.pdf"
    return (notify._designed("invoice", gi["company_id"], name, lambda: invoice_data(s, inv, lines, cust, None, None, imgs))
            or pdfs.invoice(notify._pdf_path(name), s, inv, lines, cust, None, None, imgs))


@bp.route("/<int:gid>.pdf")
def pdf(gid):
    return send_file(pdf_for(gid), mimetype="application/pdf")
