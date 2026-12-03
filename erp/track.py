"""Scan the QR code on a bill or DC: see which phase that invoice is in (with the dispatch department, dispatched, delivered, bill done, submitted, paid)."""
from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request, url_for
from reportlab.graphics import renderSVG
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing

from .auth import allowed_companies, check_customer_access, current_company
from .batchpdf import qr_value, track_url
from .db import commit, nice_date, now, q, today, x
from .ledger import open_items

bp = Blueprint("track", __name__)


def _find(number):
    cid = request.args.get("c", type=int)
    rows = q("SELECT * FROM invoices WHERE number = ?" + (" AND company_id = ?" if cid else "") + " ORDER BY id", [number] + ([cid] if cid else []))
    if not rows:
        abort(404)
    mine = current_company()
    inv = next((r for r in rows if r["company_id"] == mine), rows[0]) if len(rows) > 1 else rows[0]
    al = allowed_companies()
    if al and inv["company_id"] not in al:
        abort(403)
    check_customer_access(q("SELECT * FROM customers WHERE id = ?", (inv["customer_id"],), one=True))
    return inv


def phases(inv, open_amt):
    """The steps an invoice goes through, and which one it is at now."""
    steps = [("Invoice made", inv["date"], inv["created_by"] and "", True),
             ("Dispatched", inv["dispatched_on"], inv["dispatched_by"], bool(inv["dispatched_on"])),
             ("Delivered", inv["delivered_on"], inv["delivered_by"], bool(inv["delivered_on"])),
             ("Bill done", inv["billed_on"], inv["billed_by"], bool(inv["billed_on"] or inv["submitted_on"])),
             ("Bill submitted", inv["submitted_on"], inv["submitted_by"], bool(inv["submitted_on"])),
             ("Paid", "", "", inv["total"] > 0 and open_amt <= 0)]
    out = [{"name": n, "date": d, "by": b, "done": done} for n, d, b, done in steps]
    if inv["void"]:
        return out, "VOID"
    cur = "With the dispatch department (not dispatched yet)"
    for s in out[:-1]:                     # the phase = how far the paperwork and goods have got; payment is shown separately
        if s["done"]:
            cur = s["name"]
    if cur == "Invoice made":
        cur = "With the dispatch department (not dispatched yet)"
    return out, cur


@bp.route("/t/<int:number>")
def view(number):
    inv = _find(number)
    cust = q("SELECT * FROM customers WHERE id = ?", (inv["customer_id"],), one=True)
    open_amt = open_items(inv["customer_id"])[0].get(inv["id"], 0)
    steps, current = phases(inv, open_amt)
    dc = q("SELECT dc_no, loc FROM hbl_dcs WHERE invoice_id = ?", (inv["id"],), one=True)
    return render_template("track.html", inv=inv, cust=cust, steps=steps, current=current, open_amt=open_amt, dc=dc, back=request.full_path)


@bp.route("/t/<int:number>/dispatch", methods=["POST"])
def dispatch(number):
    inv = _find(number)
    if inv["void"]:
        abort(400)
    if inv["dispatched_on"]:
        x("UPDATE invoices SET dispatched_on = '', dispatched_by = '' WHERE id = ?", (inv["id"],))
        flash(f"Invoice {number}: dispatch cleared.", "ok")
    else:
        x("UPDATE invoices SET dispatched_on = ?, dispatched_by = ? WHERE id = ?", (today(), g.user["name"], inv["id"]))
        flash(f"Invoice {number} marked as dispatched.", "ok")
    commit()
    return redirect(url_for("track.view", number=number, c=inv["company_id"]))


@bp.route("/qr/<int:number>.svg")
def qr(number):
    """The QR code picture (used by the HBL pack pages)."""
    from .db import settings
    if settings().get("qr_link") == "1":
        inv = _find(number)
        text = track_url(inv["company_id"], number)
    else:
        text = str(number)                      # the DC / invoice number as printed on the page
    w = QrCodeWidget(text, barLevel="M", barBorder=0)
    b = w.getBounds()
    d = Drawing(100, 100, transform=[100 / (b[2] - b[0]), 0, 0, 100 / (b[3] - b[1]), 0, 0])
    d.add(w)
    return Response(renderSVG.drawToString(d), mimetype="image/svg+xml", headers={"Cache-Control": "max-age=3600"})
