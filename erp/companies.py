"""Several companies in one system: the company bar, company details, and per-company printing."""
import os

from flask import Blueprint, abort, flash, g, redirect, render_template, request, session, url_for

from .auth import current_company, roles
from .db import commit, q, settings, to_paisa, x

bp = Blueprint("co", __name__)


def companies(active_only=True):
    key = "companies_all" if not active_only else "companies_active"
    if key not in g:
        from .auth import allowed_companies
        rows = q(f"SELECT * FROM companies {'WHERE active = 1' if active_only else ''} ORDER BY sort, id")
        allowed = allowed_companies()
        g.__setattr__(key, [r for r in rows if r["id"] in allowed] if allowed else rows)
    return g.get(key)


def get_company(cid):
    return q("SELECT * FROM companies WHERE id = ?", (cid,), one=True) if cid else None


def default_company_id():
    cur = current_company()
    if cur:
        return cur
    rows = companies()
    return rows[0]["id"] if rows else None


def co_settings(cid):
    """Global settings with this company's name, address, NTN/GST, phone etc. laid over them (for PDFs)."""
    s = dict(settings())
    c = get_company(cid)
    if c:
        s.update(company_name=c["name"], company_address=c["address"] or "", company_phone=c["phone"] or "",
                 company_email=c["email"] or "", company_website=c["website"] or "", company_tax_no=c["ntn"] or "",
                 company_gst_no=c["gst_no"] or "", company_gst=str(c["gst_registered"]), company_code=c["code"],
                 company_id=str(c["id"]), company_color=c["color"] or "#4f46e5")
        if c["invoice_note"]:
            s["invoice_note"] = c["invoice_note"]
        from .docdata import design_of
        s["company_design"] = design_of("invoice", c["id"])
        if s["company_design"] == "flowers":         # one look on every paper: the blue of the letterhead
            from .tfpdf import ACCENT
            s["company_color"] = ACCENT
    return s


def save_letterhead(cid, fs):
    """Your own letterhead (PDF or picture) becomes the page background of this company's papers.
    Also works out how much room the header and the footer take, so the table starts below the header."""
    from PIL import Image
    from .core import upload_dir
    name = (fs.filename or "").lower()
    dest = os.path.join(upload_dir(), f"lh_c{cid}.png")
    if name.endswith(".pdf"):
        import pymupdf
        try:
            doc = pymupdf.open(stream=fs.read(), filetype="pdf")
            pix = doc[0].get_pixmap(dpi=110)
            pix.save(dest)
            page_h_mm = doc[0].rect.height / 72 * 25.4
            page_w_mm = doc[0].rect.width / 72 * 25.4
        except Exception:  # noqa: BLE001
            raise ValueError("Could not read that PDF. Save the letterhead again as a PDF or a PNG picture.")
    elif name.endswith((".png", ".jpg", ".jpeg")):
        fs.save(dest + ".tmp")
        with Image.open(dest + ".tmp") as im:
            im.convert("RGB").save(dest)
        os.remove(dest + ".tmp")
        page_w_mm = page_h_mm = None
    else:
        raise ValueError("The letterhead must be a PDF, PNG or JPG file.")
    with Image.open(dest) as im:
        g = im.convert("L")
        w, h = g.size
        mm_h = 210 / w * h                   # shown at A4 width
        px = g.load()

        def inked(row):
            return any(px[x_, row] < 215 for x_ in range(int(w * 0.03), int(w * 0.97), 2))   # edges are ignored (thin page borders)
        top_rows = [r for r in range(int(h * 0.01), int(h * 0.45)) if inked(r)]
        foot_rows = [r for r in range(int(h * 0.99), int(h * 0.88), -1) if inked(r)]
    top = round((max(top_rows) / h * mm_h + 5) if top_rows else 40, 1)
    foot = round(((h - min(foot_rows)) / h * mm_h + 4) if foot_rows else 12, 1)
    x("UPDATE companies SET lh_top = ?, lh_foot = ? WHERE id = ?", (top, max(foot, 10), cid))


def pdf_settings(cid=None):
    """Settings for a PDF: the given company, else the one picked in the company bar, else the first company."""
    cid = cid or default_company_id()
    s = co_settings(cid)
    s["_logo"] = co_images(cid).get("logo")
    return s


def co_images(cid):
    from .core import image_path
    return {"logo": (image_path(f"logo_c{cid}") if cid else None) or image_path("logo"), "terms": image_path("terms"),
            "letterhead": image_path(f"lh_c{cid}") if cid else None}


# boxes of the invoice entry screen that a company can switch off (everything is shown unless you untick it)
INVOICE_FIELDS = [("bilti_no", "Bilti no."), ("via", "Via"), ("ref_no", "REQ no."), ("ctn_count", "No. of CTN"), ("due_date", "Due date"), ("po_no", "PO no."),
                  ("branch_id", "Ship to (branch)"), ("branch_code", "Branch code"), ("delivery_mode", "Delivery by (courier / self)"), ("courier", "Courier"), ("tracking_no", "CN / tracking no."),
                  ("contact_person", "Contact person"), ("contact_phone", "Contact no."), ("deliver_to", "Deliver to (address)"), ("customer_message", "Customer message"),
                  ("notes", "Memo")]


def hidden_fields(co):
    raw = (co["hide_fields"] or "") if co and "hide_fields" in co.keys() else ""
    ok = {k for k, _ in INVOICE_FIELDS}
    return [k for k in raw.split(",") if k in ok]


def price_mode(co):
    """'customer' = every customer has their own price per item; 'catalogue' = one price for everybody (the item's own price, or this company's price for it).
    Unset: the GST firms price per customer, the non-GST firm uses the catalogue."""
    if not co:
        return "catalogue"
    m = (co["price_mode"] or "") if "price_mode" in co.keys() else ""
    return m if m in ("customer", "catalogue") else ("customer" if co["gst_registered"] else "catalogue")


def next_invoice_number(cid):
    c = get_company(cid)
    start = (c["next_invoice_number"] if c else 1) or 1
    cur = q("SELECT MAX(CAST(number AS INTEGER)) AS m FROM invoices WHERE company_id = ?", (cid,), one=True)["m"] or 0     # 44250A counts as 44250
    return max(start, cur + 1)


def next_quote_number(cid):
    """The company's own quotation series: it runs on from its first number, up to where the next company's series starts. A number is never given twice."""
    start = (q("SELECT next_quote_number AS n FROM companies WHERE id = ?", (cid,), one=True) or {"n": 1})["n"] or 1
    end = q("SELECT MIN(next_quote_number) AS n FROM companies WHERE next_quote_number > ?", (start,), one=True)["n"] or 10 ** 12
    n = max(start, (q("SELECT MAX(number) AS m FROM quotes WHERE company_id = ? AND number >= ? AND number < ?", (cid, start, end), one=True)["m"] or 0) + 1)
    while q("SELECT 1 FROM quotes WHERE number = ?", (n,)):
        n += 1
    return n


def customer_company(customer_id):
    r = q("SELECT company_id FROM customers WHERE id = ?", (customer_id,), one=True)
    return r["company_id"] if r else None


@bp.route("/company/<int:cid>")
def switch(cid):
    from .auth import allowed_companies
    if cid and not get_company(cid):
        abort(404)
    allowed = allowed_companies()
    if allowed and cid not in allowed:
        cid = min(allowed)  # a distributor cannot look at other companies
    session["cos"] = [cid] if cid else []
    session.pop("co", None)
    return _back()


@bp.route("/company/select")
def select():
    """Several companies at once: /company/select?c=1&c=3 (the ticked boxes in the company bar). Nothing ticked = all."""
    from .auth import allowed_companies
    ids = sorted({i for i in request.args.getlist("c", type=int) if get_company(i)})
    allowed = allowed_companies()
    if allowed:
        ids = [i for i in ids if i in allowed] or [min(allowed)]
    session["cos"] = ids
    session.pop("co", None)
    return _back()


def _back():
    back = request.args.get("next") or request.referrer or url_for("core.dashboard")
    if not back.startswith("/") and "://" in back:
        from urllib.parse import urlparse
        u = urlparse(back)
        back = u.path + ("?" + u.query if u.query else "")
    if not back.startswith("/") or back.startswith("//"):
        back = url_for("core.dashboard")
    return redirect(back)


FIELDS = ("code", "name", "ntn", "gst_no", "address", "phone", "email", "website", "invoice_note", "color", "hbl_lines")


@bp.route("/settings/companies", methods=["GET", "POST"])
@roles("admin")
def manage():
    from .core import save_image
    edit = request.args.get("edit", type=int)
    if request.method == "POST":
        f = request.form
        cid = f.get("id", type=int)
        vals = {k: f.get(k, "").strip() for k in FIELDS}
        if not vals["name"] or not vals["code"]:
            flash("Company name and short code are required.", "err")
            return redirect(request.full_path)
        vals["code"] = vals["code"].upper()[:12]
        vals["gst_registered"] = 1 if f.get("gst_registered") else 0
        vals["hbl_enabled"] = 1 if f.get("hbl_enabled") else 0
        vals["price_mode"] = f.get("price_mode") if f.get("price_mode") in ("customer", "catalogue") else ""
        vals["hide_fields"] = ",".join(k for k, _ in INVOICE_FIELDS if not f.get("show_" + k))
        try:
            vals["default_tax_rate"] = float(f.get("default_tax_rate") or 0) if vals["gst_registered"] else 0
            vals["next_invoice_number"] = int(f.get("next_invoice_number") or 1)
            if (f.get("next_quote_number") or "").strip():
                vals["next_quote_number"] = max(1, int(f["next_quote_number"]))
            vals["sort"] = int(f.get("sort") or 0)
        except ValueError:
            flash("Tax %, next invoice number, first quotation number and order must be numbers.", "err")
            return redirect(request.full_path)
        vals["active"] = 1 if f.get("active") or not cid else 0
        if cid:
            if not vals["active"] and len(companies()) <= 1:
                flash("At least one company must stay active.", "err")
                return redirect(url_for("co.manage"))
            x(f"UPDATE companies SET {', '.join(k + ' = :' + k for k in vals)} WHERE id = :id", {**vals, "id": cid})
        else:
            cid = x(f"INSERT INTO companies ({', '.join(vals)}) VALUES ({', '.join(':' + k for k in vals)})", vals)
        commit()
        fs = request.files.get("logo")
        if fs and fs.filename:
            try:
                save_image(f"logo_c{cid}", fs)
            except ValueError as e:
                flash(str(e), "err")
        fl = request.files.get("letterhead")
        if fl and fl.filename:
            try:
                save_letterhead(cid, fl)
            except ValueError as e:
                flash(str(e), "err")
        if f.get("remove_letterhead"):
            from .core import image_path
            p = image_path(f"lh_c{cid}")
            if p:
                os.remove(p)
        if f.get("lh_top") or f.get("lh_foot"):
            try:
                x("UPDATE companies SET lh_top = COALESCE(?, lh_top), lh_foot = COALESCE(?, lh_foot) WHERE id = ?",
                  (float(f["lh_top"]) if f.get("lh_top") else None, float(f["lh_foot"]) if f.get("lh_foot") else None, cid))
            except ValueError:
                flash("Header and footer room must be numbers (millimetres).", "err")
        commit()
        if f.get("remove_logo"):
            from .core import image_path
            p = image_path(f"logo_c{cid}")
            if p:
                os.remove(p)
        flash(f"{vals['name']} saved.", "ok")
        return redirect(url_for("co.manage"))
    rows = []
    from .core import image_path
    for c in companies(active_only=False):
        n_c = q("SELECT COUNT(*) AS n FROM customers WHERE company_id = ?", (c["id"],), one=True)["n"]
        n_i = q("SELECT COUNT(*) AS n FROM invoices WHERE company_id = ? AND void = 0", (c["id"],), one=True)["n"]
        rows.append({"c": c, "customers": n_c, "invoices": n_i, "logo": bool(image_path(f"logo_c{c['id']}")),
                     "next": next_invoice_number(c["id"])})
    s = settings()
    return render_template("companies.html", rows=rows, edit=edit, purchase_co=s.get("default_purchase_company"), invoice_fields=INVOICE_FIELDS,
                           salary_co=s.get("salary_company"))


@bp.route("/settings/companies/defaults", methods=["POST"])
@roles("admin")
def defaults():
    from .db import set_setting
    for k in ("default_purchase_company", "salary_company"):
        v = request.form.get(k, type=int)
        if v and get_company(v):
            set_setting(k, str(v))
    commit()
    flash("Saved.", "ok")
    return redirect(url_for("co.manage"))


@bp.route("/settings/companies/<int:cid>/logo")
def logo(cid):
    from flask import send_file
    from .core import image_path
    p = image_path(f"logo_c{cid}")
    if not p:
        abort(404)
    return send_file(p)
