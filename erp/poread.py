"""Upload a customer's purchase order (PDF or Excel) and let the ERP make the invoice(s) from it.

A PDF can carry several request (REQ) numbers: every REQ number becomes its own invoice (own branch, own REQ no.), all with the same PO no.
An Excel order sheet has no PO / REQ number inside, so those are typed on the preview screen. Nothing is saved until the preview is confirmed."""
import difflib
import io
import re

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from .auth import check_customer_access, rep_filter
from .companies import customer_company, get_company
from .db import commit, q, settings, to_rate, x

bp = Blueprint("poread", __name__, url_prefix="/po-read")


def _norm(s):
    s = (s or "").lower().replace("\xa0", " ")
    s = re.sub(r"[–—−]", "-", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def _num(s):
    try:
        return float(str(s).replace(",", "").strip())
    except ValueError:
        return None


# ---- readers ----------------------------------------------------------------------------------------------------
def read_pdf(data):
    """BankIslami-style purchase order PDF. Returns {po_no, date, note, incl_tax, rows:[{desc, unit, req, branch, location, ship_to, qty, price}]}."""
    import pymupdf
    doc = pymupdf.open(stream=data, filetype="pdf")
    out = {"po_no": "", "date": "", "note": "", "incl_tax": False, "rows": []}
    for page in doc:
        words = page.get_text("words")
        text = page.get_text()
        if not out["po_no"]:
            m = re.search(r"Order\s*No\s*:?\s*([A-Z0-9][A-Z0-9\-/]+)", text)
            out["po_no"] = m.group(1).strip() if m else ""
            m = re.search(r"Dated\s*:?\s*(\d{2}-\d{2}-\d{4})", text)
            out["date"] = m.group(1) if m else ""
            m = re.search(r"Description:\s*\n(.+)", text)
            out["note"] = m.group(1).strip() if m else ""
        if re.search(r"Inclusive\s*\n?\s*of\s*\n?\s*Tax", text):
            out["incl_tax"] = True
        head = {}
        for w in words:
            if w[4] == "Description" and "desc" not in head:
                head["desc"] = w
            elif w[4] == "Unit" and "unit" not in head:
                head["unit"] = w
            elif w[4] == "Qty" and "qty" not in head:
                head["qty"] = w
        if len(head) < 3:
            continue
        hy = head["desc"][1]
        cols = {}                                   # column name -> centre x of its header words
        for key, label in (("sn", ("S.", "No")), ("desc", ("Description",)), ("unit", ("Unit",)), ("prep", ("Prepared",)), ("req", ("Number",)),
                           ("branch", ("Branch/Dept",)), ("loc", ("Location",)), ("ship", ("Ship",)), ("qty", ("Qty",)), ("price", ("Price",)), ("total", ("Total",))):
            ws = [w for w in words if w[4] in label and abs(w[1] - hy) < 40 and w[0] < 600]
            if key == "loc":
                ws = [w for w in ws if w[0] < 380]      # "Location Code", not "Ship To Location"
            if key == "total":
                ws = [w for w in ws if w[0] > 500]
            if key == "sn":
                ws = ws[:1]
            if ws:
                cols[key] = (min(w[0] for w in ws) + max(w[2] for w in ws)) / 2
        order = [k for k in ("sn", "desc", "unit", "prep", "req", "branch", "loc", "ship", "qty", "price", "total") if k in cols]
        if not {"desc", "qty", "price", "req"} <= set(order):
            continue
        no_w = next((w for w in words if w[4] == "No" and abs(w[1] - hy) < 40 and w[0] < 60), None)
        sn_edge = (no_w[2] + 6) if no_w else cols["desc"] - 40
        edges = [(cols[a] + cols[b]) / 2 for a, b in zip(order, order[1:])]

        def col_of(w):
            if "sn" in order and w[0] < sn_edge:
                return "sn"
            xc = (w[0] + w[2]) / 2
            k = 1 if "sn" in order else 0
            while k < len(order) - 1 and xc > edges[k]:
                k += 1
            return order[k]
        bottom = min([w[1] for w in words if w[4] == "Total:" and w[1] > hy] or [page.rect.height])
        body = [w for w in words if hy + 20 < w[1] < bottom - 3]
        anchors = sorted([w for w in body if col_of(w) == "sn" and w[4].isdigit()], key=lambda w: w[1])
        if not anchors:
            continue
        ys = [(a[1] + a[3]) / 2 for a in anchors]
        cuts = [hy + 20] + [(ys[i] + ys[i + 1]) / 2 for i in range(len(ys) - 1)] + [bottom]
        for i in range(len(anchors)):
            cell = {k: [] for k in order}
            for w in body:
                yc = (w[1] + w[3]) / 2
                if cuts[i] <= yc < cuts[i + 1]:
                    cell[col_of(w)].append(w)

            def txt(k):
                lines = {}
                for w in sorted(cell.get(k, []), key=lambda w: (round(w[1]), w[0])):
                    lines.setdefault(round(w[1] / 4), []).append(w[4])
                joined = ""
                for ln in (" ".join(v) for _, v in sorted(lines.items())):
                    joined = joined + ln if (joined.endswith(("-", "/")) and not joined.endswith(" -")) else (joined + " " + ln).strip()
                return joined.strip()
            qty, price = _num(txt("qty")), _num(txt("price"))
            if txt("desc") and qty is not None:
                out["rows"].append({"desc": txt("desc"), "unit": txt("unit"), "req": txt("req"), "branch": txt("branch"), "location": txt("loc"),
                                    "ship_to": txt("ship"), "qty": qty, "price": price or 0})
    return out


def read_xlsx(data):
    """An order sheet with columns Item Description / UOM / Price / Order Quantity (rows with no quantity are skipped)."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
    out = {"po_no": "", "date": "", "note": "", "incl_tax": True, "rows": []}
    for ws in wb:
        rows = list(ws.iter_rows(values_only=True))
        hdr = None
        for n, r in enumerate(rows[:15]):
            cells = [_norm(str(c)) if c is not None else "" for c in r]
            if any(c.startswith("itemdescription") or c == "description" for c in cells) and any(c.startswith("orderquantity") or c in ("qty", "quantity") for c in cells):
                hdr = (n, cells)
                break
        if not hdr:
            continue
        n0, cells = hdr
        def find(*names):
            for nm in names:
                for k, c in enumerate(cells):
                    if c.startswith(nm):
                        return k
            return None
        c_d, c_u, c_p, c_q = find("itemdescription", "description"), find("uom", "unit"), find("price", "rate"), find("orderquantity", "qty", "quantity")
        for r in rows[n0 + 1:]:
            qty = _num(r[c_q]) if c_q is not None and c_q < len(r) and r[c_q] is not None else None
            desc = str(r[c_d] or "").replace("\xa0", " ").strip() if c_d is not None else ""
            if not desc or not qty:
                continue
            out["rows"].append({"desc": desc, "unit": str(r[c_u] or "") if c_u is not None else "", "req": "", "branch": "", "location": "", "ship_to": "",
                                "qty": qty, "price": _num(r[c_p]) or 0 if c_p is not None else 0})
        break
    return out


# ---- matching -------------------------------------------------------------------------------------------------
def match_items(descs, company_id):
    """{desc: (item row, 'exact' | 'close')} using the item name, DC name or code. Items of another company are left out."""
    items = q("SELECT id, code, name, dc_name, unit, price FROM items WHERE active = 1 AND kind IN ('item','service') AND (company_id IS NULL OR company_id = ?)", (company_id,))
    by = {}
    for it in items:
        for key in (it["name"], it["dc_name"], it["code"]):
            if key:
                by.setdefault(_norm(key), it)
    out = {}
    for d in descs:
        n = _norm(d)
        if n in by:
            out[d] = (by[n], "exact")
            continue
        best = difflib.get_close_matches(n, list(by), n=1, cutoff=0.86)
        if best:
            out[d] = (by[best[0]], "close")
    return out


def erp_price(customer_id, co, item):
    """The price saved in the ERP: this customer's own price (where the company prices per customer), else the company's price, else the item's price. In rupees."""
    from .companies import price_mode
    if price_mode(co) == "customer":
        r = q("SELECT price FROM customer_prices WHERE customer_id = ? AND item_id = ?", (customer_id, item["id"]), one=True)
        if r and r["price"]:
            return r["price"] / 100
    if co:
        r = q("SELECT price FROM item_company_prices WHERE company_id = ? AND item_id = ?", (co["id"], item["id"]), one=True)
        if r and r["price"]:
            return r["price"] / 100
    return (item["price"] or 0) / 100


def _branch_code(customer_id, code):
    """The branch code exactly as written (0275 stays 0275). If the customer already has this branch saved, its stored spelling is used."""
    if not code:
        return ""
    for b in q("SELECT code FROM customer_branches WHERE customer_id = ? AND code != ''", (customer_id,)):
        sc = b["code"].strip()
        if sc.lstrip("0") == code.lstrip("0") and len(sc) > len(code):      # the PO shows 275 but the branch is saved as 0275
            return sc
    return code


def build(parsed, customer_id, incl_tax):
    """The prices always come from the ERP's saved lists, never from the PO."""
    co = get_company(customer_company(customer_id))
    m = match_items({r["desc"] for r in parsed["rows"]}, co["id"] if co else None)
    groups = {}
    for r in parsed["rows"]:
        key = r["req"] or ""
        g_ = groups.setdefault(key, {"req": key, "branch": r["branch"], "location": r["location"], "ship_to": r["ship_to"], "lines": [],
                                     "po_no": parsed.get("po_no", ""), "date": parsed.get("date", ""), "src": parsed.get("src", ""), "incl": bool(parsed.get("incl_tax"))})
        it, how = m.get(r["desc"], (None, ""))
        price_ex = erp_price(customer_id, co, it) if it else 0
        g_["lines"].append({**r, "code": it["code"] if it else "", "how": how, "item_name": it["name"] if it else "", "unit_out": (it["unit"] if it and it["unit"] else r["unit"]),
                            "price_ex": round(price_ex, 4), "po_price": r["price"]})
    tax = float(co["default_tax_rate"] or 0) / 100 if co and co["gst_registered"] else 0.0
    for g_ in groups.values():
        g_["po_total"] = round(sum(l["qty"] * l["po_price"] for l in g_["lines"]), 2)             # as printed on the PO (prices include tax)
        g_["erp_total"] = round(sum(l["qty"] * l["price_ex"] for l in g_["lines"]) * (1 + tax), 2)  # what the invoice will come to, with GST
        g_["tax"] = tax
        mb = re.match(r"\s*(\d+)", g_["branch"] or "")
        g_["branch_code"] = _branch_code(customer_id, mb.group(1) if mb else "")
        g_["deliver_to"] = (g_["ship_to"] + (f" ({g_['location']})" if g_["location"] else "")).strip()
    return list(groups.values())


# ---- routes -----------------------------------------------------------------------------------------------------
@bp.route("/", methods=["GET", "POST"])
def index():
    w, a = rep_filter()
    custs = q(f"SELECT c.id, c.name FROM customers c WHERE c.active = 1 {w} ORDER BY c.name COLLATE NOCASE", a)
    if request.method == "POST":
        files = [f for f in request.files.getlist("files") if f and f.filename]
        cid = request.form.get("customer_id", type=int)
        if not files or not cid:
            flash("Choose the customer and the PO file(s).", "err")
            return render_template("poread/index.html", custs=custs, cid=cid)
        check_customer_access(cid)
        groups, problems = [], []
        for f in files:
            try:
                parsed = read_pdf(f.read()) if f.filename.lower().endswith(".pdf") else read_xlsx(f.read())
            except Exception as e:  # noqa: BLE001 - tell which file is bad, keep the others
                problems.append(f"{f.filename}: could not be read ({e})")
                continue
            parsed["src"] = f.filename
            if not parsed["rows"]:
                problems.append(f"{f.filename}: no items with a quantity were found")
                continue
            if not parsed["po_no"]:
                parsed["po_no"] = re.sub(r"\.[A-Za-z]+$", "", f.filename)         # an Excel order sheet has no PO number inside: its file name is offered, change it if needed
            groups += build(parsed, cid, bool(parsed["incl_tax"]))
        for pr in problems:
            flash(pr, "err")
        if not groups:
            return render_template("poread/index.html", custs=custs, cid=cid)
        co = get_company(customer_company(cid))
        return render_template("poread/preview.html", groups=groups, nfiles=len(files), cid=cid, cname=next((c["name"] for c in custs if c["id"] == cid), ""),
                               gst=bool(co and co["gst_registered"]), cur=settings().get("currency", "Rs"))
    return render_template("poread/index.html", custs=custs, cid=request.args.get("customer_id", type=int))


@bp.route("/make", methods=["POST"])
def make():
    from .orders import make_invoice
    f = request.form
    cid = f.get("customer_id", type=int)
    check_customer_access(cid)
    made = []
    for gi in range(f.get("ngroups", type=int) or 0):
        n = f.get("nlines_%d" % gi, type=int) or 0
        lines = []
        for li in range(n):
            if not f.get(f"on_{gi}_{li}"):
                continue
            code = f.get(f"code_{gi}_{li}", "").strip().upper()
            it = q("SELECT * FROM items WHERE code = ?", (code,), one=True) if code else None
            try:
                qty = float(f.get(f"qty_{gi}_{li}") or 0)
                rate = to_rate(f.get(f"price_{gi}_{li}"))
            except ValueError:
                continue
            lines.append({"item_id": it["id"] if it else None, "code": code if it else "", "description": (it["name"] if it else f.get(f"desc_{gi}_{li}", "").strip()),
                          "unit": f.get(f"unit_{gi}_{li}", "").strip(), "qty": qty, "rate": rate, "amount": round(qty * rate), "ctn_qty": ""})
        if not lines:
            continue
        po_amt = f.get("pototal_%d" % gi, "").strip()
        iid = make_invoice(cid, None, f"From PO {f.get('po_no_%d' % gi, '')}" + (f". Amount on the PO: {po_amt}" if po_amt else ""), lines)
        x("UPDATE invoices SET po_no = ?, ref_no = ?, branch_code = ?, deliver_to = ? WHERE id = ?",
          (f.get("po_no_%d" % gi, "").strip(), f.get("req_%d" % gi, "").strip(), f.get("bc_%d" % gi, "").strip(), f.get("to_%d" % gi, "").strip(), iid))
        made.append(iid)
    commit()
    if not made:
        flash("Nothing was ticked, so no invoice was made.", "err")
        return redirect(url_for("poread.index", customer_id=cid))
    nums = [r["number"] for r in q(f"SELECT number FROM invoices WHERE id IN ({','.join('?' * len(made))}) ORDER BY id", made)]
    flash(f"{len(made)} invoice(s) made from the PO: {', '.join(str(n) for n in nums)}.", "ok")
    return redirect(url_for("sales.invoices", q=request.form.get("po_no_0", "")) if len(made) > 1 else url_for("sales.invoice_view", iid=made[0]))
