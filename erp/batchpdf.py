"""Batch printing of ticked invoices in the HBL pack page style: BILL (with the totals box at the end), DELIVERY CHALLAN, ADDRESS SLIP,
SUMMARY (one row per invoice) and ITEM SUMMARY. Works for any customer, not only HBL."""
import io
import os
from collections import OrderedDict
from datetime import date as _date

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, Table, TableStyle
from xml.sax.saxutils import escape

from .db import fmt, q, rnd

W, H = A4
LM, RM = 12, 198                                      # left / right edge of the content, in mm
GREY = colors.HexColor("#e6e6e6")


def track_url(company_id, number):
    """What the QR code holds: a link that opens the invoice's status page (which phase it is in)."""
    from flask import has_request_context, request
    from .db import settings
    base = (settings().get("qr_base_url") or "").strip().rstrip("/")
    if not base and has_request_context():
        base = request.host_url.rstrip("/")
    return f"{base}/t/{number}?c={company_id}"


def safe_name(text, limit=40):
    import re
    t = re.sub(r"[^A-Za-z0-9 _.\-]+", "", str(text or "")).strip()
    return re.sub(r"\s+", "_", t)[:limit] or "customer"


def money(p):
    return f"{(p or 0) / 100:.2f}"


def _dmy(iso):
    try:
        d = _date.fromisoformat(str(iso)[:10])
        return f"{d.day}-{d.strftime('%b')}-{d.strftime('%y')}"
    except ValueError:
        return str(iso or "")


# ---- collecting the data ------------------------------------------------------------------------------
def collect(ids):
    """One dict per invoice (in invoice date / number order) with everything the pages need."""
    marks = ",".join("?" * len(ids))
    rows = q(f"""SELECT i.*, c.name AS cname, c.address AS caddress, c.phone AS cphone, c.whatsapp AS cwa, c.contact AS ccontact,
                 d.dc_no AS hbl_dc, d.req AS hbl_req, d.cc AS hbl_cc, d.loc AS hbl_loc, d.person AS hbl_person, d.phone AS hbl_phone,
                 b.name AS bname, b.code AS bcode, b.address AS baddress, b.phone AS bphone, b.region AS bregion
                 FROM invoices i JOIN customers c ON c.id = i.customer_id LEFT JOIN hbl_dcs d ON d.invoice_id = i.id
                 LEFT JOIN customer_branches b ON b.id = i.branch_id WHERE i.id IN ({marks}) ORDER BY i.date, i.number""", list(ids))
    out = []
    for r in rows:
        lines = q("SELECT * FROM invoice_lines WHERE invoice_id = ? AND kind != 'subtotal' ORDER BY sort", (r["id"],))
        rate = r["tax_rate"] or 0
        addr = (r["deliver_to"] or "").strip() or r["hbl_loc"] or " ".join(v for v in (r["bname"], r["baddress"]) if v) or r["caddress"] or ""
        out.append({"inv": r, "lines": lines, "dc": r["hbl_dc"] or r["number"], "req": r["hbl_req"] or r["ref_no"] or "",
                    "cc": r["hbl_cc"] or r["bcode"] or "", "loc": r["hbl_loc"] or r["bname"] or "", "addr": addr, "po": r["po_no"] or "", "tax_rate": rate,
                    "taxable": r["subtotal"] if r["tax"] else 0, "nontax": 0 if r["tax"] else r["subtotal"],
                    "person": r["hbl_person"] or r["ccontact"] or "", "phone": r["hbl_phone"] or r["bphone"] or r["cphone"] or r["cwa"] or ""})
    return out


# ---- drawing helpers -------------------------------------------------------------------------------------
class Doc:
    def __init__(self, path_or_buf, s, imgs, page=A4):
        self.c = canvas.Canvas(path_or_buf, pagesize=page)
        self.s, self.imgs, self.pw, self.ph = s, imgs or {}, page[0], page[1]
        self.pages = 0

    def y(self, mm_top):
        return self.ph - mm_top * mm

    def text(self, x, ytop, t, font="Helvetica", size=9, align="l", under=False):
        c = self.c
        c.setFont(font, size)
        base = self.y(ytop) - size * 0.8
        t = str(t or "")
        w = c.stringWidth(t, font, size)
        xx = x * mm if align == "l" else (x * mm - w / 2 if align == "c" else x * mm - w)
        c.drawString(xx, base, t)
        if under and t:
            c.setLineWidth(0.6)
            c.line(xx, base - 1.2, xx + w, base - 1.2)
        return w

    def hline(self, x1, x2, ytop, width=0.8):
        self.c.setLineWidth(width)
        self.c.line(x1 * mm, self.y(ytop), x2 * mm, self.y(ytop))

    def header(self, title):
        s, c = self.s, self.c
        if title:
            self.text(105, 8, title, "Helvetica-Oblique", 8, "c", True)
        logo = self.imgs.get("logo")
        if logo and os.path.exists(logo):
            try:
                iw, ih = ImageReader(logo).getSize()
                w, h = 26 * mm, 26 * mm * ih / iw
                if h > 24 * mm:
                    w, h = 24 * mm * iw / ih, 24 * mm
                c.drawImage(logo, LM * mm, self.y(15) - h, w, h, mask="auto", preserveAspectRatio=True)
            except Exception:  # noqa: BLE001
                pass
        name = (s.get("company_name") or "").upper()
        size = 22
        while size > 12 and c.stringWidth(name, "Times-Bold", size) > 120 * mm:
            size -= 1
        self.text(105, 12, name, "Times-Bold", size, "c")
        self.text(105, 22.5, s.get("company_address") or "", "Helvetica-Bold", 7, "c")
        ids = [f"N.T.NO {s['company_tax_no']}" if s.get("company_tax_no") else "", f"G.S.T.#. {s['company_gst_no']}" if s.get("company_gst_no") else ""]
        for n, t in enumerate(v for v in ids if v):
            self.text(40, 29 + n * 3.8, t, "Helvetica-Bold", 6.5)
        right = [v for v in (s.get("company_phone"), s.get("company_email"), s.get("company_website")) if v]
        for n, t in enumerate(right):
            self.text(RM, 27 + n * 3.8, t, "Helvetica-Bold", 6.5, "r")

    def qr(self, xmm, ytop, size_mm, url, caption=""):
        """A QR code (what phase is this invoice in?) with the invoice number under it."""
        try:
            w = QrCodeWidget(url, barLevel="M", barBorder=0)
            b = w.getBounds()
            d = Drawing(size_mm * mm, size_mm * mm, transform=[size_mm * mm / (b[2] - b[0]), 0, 0, size_mm * mm / (b[3] - b[1]), 0, 0])
            d.add(w)
            renderPDF.draw(d, self.c, xmm * mm, self.y(ytop + size_mm))
        except Exception:  # noqa: BLE001 - a missing QR must never stop a bill from printing
            return
        if caption:
            self.text(xmm + size_mm / 2, ytop + size_mm + 0.8, caption, "Helvetica-Bold", 6.5, "c")

    def keytable(self, ytop, rows):
        for n, (k, v) in enumerate(rows):
            y = ytop + n * 4.7
            self.text(155, y, k, "Helvetica-BoldOblique", 8.5, "r", True)
            self.text(177, y, v, "Helvetica-Bold", 8.5, "c")
            self.hline(156, RM, y + 3.9, 0.6)
        return ytop + len(rows) * 4.7

    def ms(self, ytop, name):
        self.text(105, ytop, f"M/S {name}", "Helvetica-BoldOblique", 12, "c", True)
        return ytop + 7

    def footer(self, n, total):
        self.text(RM, 286, f"Page {n} of {total}", "Helvetica", 8, "r")

    def table(self, ytop, widths_pct, head, rows, aligns, avail_mm=None, fonts=(7.5, 8), bold_cols=()):
        """Draws a gridded table; returns the next y (mm). rows are lists of strings."""
        cw = [(RM - LM) * mm * p / sum(widths_pct) for p in widths_pct]
        hs = ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=fonts[0], leading=fonts[0] * 1.15, alignment=1)
        data = [[Paragraph(escape(h).replace("\n", "<br/>"), hs) for h in head]]
        for r in rows:
            row = []
            for i, v in enumerate(r):
                st = ParagraphStyle("b", fontName="Helvetica-Bold" if i in bold_cols else "Helvetica", fontSize=fonts[1], leading=fonts[1] * 1.15,
                                    alignment={"l": 0, "c": 1, "r": 2}[aligns[i]])
                row.append(Paragraph(escape(str(v)).replace("\n", "<br/>"), st))
            data.append(row)
        t = Table(data, colWidths=cw, repeatRows=1)
        t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.7, colors.black), ("BACKGROUND", (0, 0), (-1, 0), GREY), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                               ("TOPPADDING", (0, 0), (-1, -1), 2.2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2), ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3)]))
        tw, th = t.wrapOn(self.c, (RM - LM) * mm, 400 * mm)
        t.drawOn(self.c, LM * mm, self.y(ytop) - th)
        return ytop + th / mm

    def box5(self, ytop, taxable, nontax, ex, gst, net, width_pct=55):
        w = (RM - LM) * width_pct / 100
        x0 = RM - w
        rows = [("SUB TOTAL (TAX ITEMS )", fmt(taxable)), ("SUB TOTAL (NON TAX ITEMS )", fmt(nontax) if nontax else "-"),
                ("TOTAL VALUE (EXCLUDING TAX)", fmt(ex)), ("ADD: ( TOTAL TAX AMOUNT )", fmt(gst))]
        h = 3.9 * 4 + 4 + 4.8
        self.c.setLineWidth(0.8)
        self.c.rect(x0 * mm, self.y(ytop + h), w * mm, h * mm)
        y = ytop + 0.5
        for k, v in rows:
            self.text(x0 + 1.5, y, k, "Helvetica-Bold", 8)
            self.text(RM - 1.5, y, v, "Helvetica-Bold", 8, "r")
            y += 3.9
        y += 4
        self.text(x0 + 1.5, y, "NET AMOUNT (TOTAL INCL. TAX)", "Helvetica-Bold", 8)
        self.text(RM - 1.5, y, fmt(net), "Helvetica-Bold", 8, "r")
        self.hline(x0, RM, y + 3.9, 1.6)
        self.hline(x0, RM, y + 4.4, 0.6)
        return ytop + h


def centers(widths_pct):
    """x centre (mm) of every table column."""
    tot, x, out = sum(widths_pct), LM, []
    for w in widths_pct:
        cw = (RM - LM) * w / tot
        out.append(x + cw / 2)
        x += cw
    return out


def _pack(heights, first_avail, other_avail, last_reserve):
    """Split row heights (mm) into pages; the last page keeps `last_reserve` mm free for the totals."""
    pages, cur, room = [], [], first_avail
    for i, h in enumerate(heights):
        if cur and h > room:
            pages.append(cur)
            cur, room = [], other_avail
        cur.append(i)
        room -= h
    if cur and room < last_reserve:
        pages.append(cur)
        cur = []
    if cur or not pages:
        pages.append(cur)
    return pages


def _row_heights(doc, widths_pct, head, rows, aligns, fonts=(7.5, 8), bold_cols=()):
    """Height in mm of the header and of each row once the text is wrapped."""
    cw = [(RM - LM) * mm * p / sum(widths_pct) for p in widths_pct]
    out = []
    hs = ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=fonts[0], leading=fonts[0] * 1.15, alignment=1)
    for r in [head] + rows:
        mx = 0
        for i, v in enumerate(r):
            st = hs if r is head else ParagraphStyle("b", fontName="Helvetica", fontSize=fonts[1], leading=fonts[1] * 1.15)
            p = Paragraph(escape(str(v)).replace("\n", "<br/>"), st)
            _, h = p.wrap(cw[i] - 6, 1000)
            mx = max(mx, h)
        out.append((mx + 4.4) / mm)
    return out[0], out[1:]


# ---- the pages -----------------------------------------------------------------------------------------------
def party_block(doc, d, y):
    """M/S customer, the complete address, the contact number and the person's name (as on the printed HBL challan). Returns the next y."""
    inv = d["inv"]
    y = doc.ms(y, inv["cname"])
    for ln in simpleSplit(d["addr"] or "", "Helvetica-Bold", 10, 175 * mm)[:3]:
        doc.text(105, y - 1, ln, "Helvetica-Bold", 10, "c", True)
        y += 4.8
    for v in (d["phone"], d["person"]):
        if v:
            doc.text(105, y, str(v).upper() if v == d["person"] else v, "Helvetica-Bold", 10 if v == d["phone"] else 9.5, "c", True)
            y += 4.8
    return y


def _po_for_bill(doc, d):
    """The non-GST firm keeps the PO number off its bills (it is printed on the delivery challan only)."""
    return d["po"] if doc.s.get("company_gst") == "1" else ""


def bill_pages(doc, d):
    inv, rate = d["inv"], d["tax_rate"]
    rows = []
    for l in d["lines"]:
        pct = l["percent"] is not None
        am = l["amount"]
        t = rnd(am * rate / 100) if inv["tax"] else 0
        rows.append(["" if pct or l["qty"] is None else f"{l['qty']:g}", (l["description"] or l["code"] or "Discount"), l["unit"] or "",
                     "" if pct else (f"{l['rate'] / 100:.2f}" if l["rate"] else ""), money(am), f"{rate:g}%" if inv["tax"] else "0%", money(t), money(am + t)])
    widths = [9, 42, 7, 9, 12, 7, 10, 13]
    head = ["DENO", "NAME OF ITEMS", "UNIT", "PRICE", "AMOUNT\nEXCL S.Tax", "TAX %", "TAX VALUE", "TOTAL AMOUNT\nINCLS TAX"]
    hh, rh = _row_heights(doc, widths, head, rows, ["c"] * 8)
    top = 100
    pages = _pack(rh, 286 - top - hh - 2, 286 - 20 - hh - 2, 6)
    url = track_url(inv["company_id"], inv["number"])
    for pn, idx in enumerate(pages, 1):
        doc.header("BILL")
        doc.text(RM, 40, _dmy(inv["date"]), "Helvetica-Bold", 8.5, "r")
        y = doc.keytable(44, [("INVOICE #", inv["number"]), ("DC #", d["dc"]), ("PO #", _po_for_bill(doc, d)), ("REQ #", d["req"]), ("BR. CODE #", d["cc"])])
        doc.qr(LM, 41, 24, url, f"INV {inv['number']}")
        y = party_block(doc, d, y + 3)
        y = doc.table(max(y + 3, top - 6), widths, head, [rows[i] for i in idx], ["c", "l", "c", "c", "c", "c", "c", "c"], bold_cols=(0,))
        if pn == len(pages):
            ex, gst, net = inv["subtotal"], inv["tax"], inv["total"]
            cx = centers(widths)
            doc.text(cx[4], y + 2, money(ex), "Helvetica", 8, "c")
            doc.text(cx[6], y + 2, money(gst), "Helvetica", 8, "c")
            doc.text(cx[7], y + 2, money(net), "Helvetica", 8, "c")
            doc.box5(max(y + 8, 238), d["taxable"], d["nontax"], ex, gst, net)         # the totals box sits at the end of the page
        doc.footer(pn, len(pages))
        doc.c.showPage()
        doc.pages += 1


def dc_pages(doc, d):
    inv = d["inv"]
    rows = [[f"{l['qty']:g}" if l["qty"] is not None else "", l["unit"] or "", l["description"] or "", l["code"] or ""] for l in d["lines"] if l["percent"] is None]
    widths, head = [9, 9, 60, 22], ["DENO", "UNIT", "NAME OF ITEMS", "EXP CODE"]
    hh, rh = _row_heights(doc, widths, head, rows, ["c"] * 4)
    top = 106
    pages = _pack(rh, 270 - top - hh, 270 - 22 - hh, 0)
    url = track_url(inv["company_id"], inv["number"])
    for pn, idx in enumerate(pages, 1):
        doc.header("DELIVERY CHALLAN")
        doc.text(LM, 40, _dmy(inv["date"]), "Helvetica-BoldOblique", 9, "l", True)
        y = doc.keytable(44, [("DC #", d["dc"]), ("PO NO", d["po"]), ("PR NO", d["req"]), ("BRANCH/COST CODE", d["cc"])])
        doc.qr(LM, 47, 24, url, f"INV {inv['number']}")
        y = party_block(doc, d, y + 3)
        doc.table(max(y + 3, top - 6), widths, head, [rows[i] for i in idx], ["c", "c", "l", "l"], bold_cols=(0, 2, 3))
        for k, (lab, x0, wline) in enumerate((("COURIER ID", LM, 38), ("Parcel Count", 82, 24), ("Dispatch Date", 148, 36))):
            doc.text(x0, 273, lab, "Helvetica", 8)
            doc.hline(x0 + doc.c.stringWidth(lab, "Helvetica", 8) / mm + 1, x0 + doc.c.stringWidth(lab, "Helvetica", 8) / mm + 1 + wline, 276.5, 0.6)
        doc.footer(pn, len(pages))
        doc.c.showPage()
        doc.pages += 1


def summary_pages(doc, items, title_no=""):
    rows = []
    for n, d in enumerate(items, 1):
        inv = d["inv"]
        rows.append([n, d["cc"], d["dc"], inv["number"], d["req"], d["po"], d["loc"] or inv["cname"], money(d["nontax"]), money(inv["subtotal"]), money(inv["tax"]), money(inv["total"])])
    g = [sum(d["inv"]["subtotal"] for d in items), sum(d["inv"]["tax"] for d in items), sum(d["inv"]["total"] for d in items), sum(d["nontax"] for d in items)]
    widths = [4, 6, 6.5, 8, 7, 10, 24, 9, 9, 8.5, 9.5]
    widths = [w * 100 / sum(widths) for w in widths]
    head = ["SR.\nNO.", "BR. /\nCOST\nCODE", "DC NO.", "INVOICE\nNO.", "RQ. NO.", "P.O NO.", "BRANCH NAME / DEPARTMENT", "EXEMPTED\nAMOUNT", "AMOUNT\nWITHOUT\nGST", "GST\nAMOUNT", "NET\nAMOUNT"]
    hh, rh = _row_heights(doc, widths, head, rows, ["c"] * 11, fonts=(6.5, 8))
    pages = _pack(rh, 286 - 78 - hh, 286 - 20 - hh, 10)
    names = sorted({d["inv"]["cname"] for d in items})
    for pn, idx in enumerate(pages, 1):
        doc.header("SUMMARY")
        doc.text(105, 55, "M/S " + (names[0] if len(names) == 1 else "CUSTOMERS"), "Helvetica-BoldOblique", 12, "c", True)
        doc.text(LM, 66, f"SUMMARY NO : {title_no}", "Helvetica-Bold", 10)
        doc.text(RM, 66, "DATED: " + _dmy(items[0]["inv"]["date"]), "Helvetica-Bold", 10, "r")
        y = doc.table(72, widths, head, [rows[i] for i in idx], ["c", "c", "c", "c", "c", "c", "l", "c", "c", "c", "c"], fonts=(6.5, 8))
        if pn == len(pages):
            cx = centers(widths)
            doc.hline(cx[6] - 10, RM, y + 3, 1.6)
            doc.hline(cx[6] - 10, RM, y + 3.6, 0.6)
            doc.text(cx[6] + 14, y + 5.5, "GRAND TOTAL", "Helvetica-Bold", 8.5, "c")
            for k, v in ((7, g[3]), (8, g[0]), (9, g[1]), (10, g[2])):
                doc.text(cx[k], y + 5.5, money(v), "Helvetica-Bold", 8.5, "c")
        doc.footer(pn, len(pages))
        doc.c.showPage()
        doc.pages += 1


def item_pages(doc, items, ref=""):
    merged = OrderedDict()
    for d in items:
        rate = d["tax_rate"] if d["inv"]["tax"] else 0
        for l in d["lines"]:
            if l["percent"] is not None:
                key = ("", "Discount", "", 0, rate)
            else:
                key = (l["code"] or "", l["description"] or "", l["unit"] or "", l["rate"], rate)
            m = merged.setdefault(key, {"code": key[0], "name": key[1], "unit": key[2], "price": key[3], "rate": key[4], "qty": 0.0, "amt": 0})
            m["qty"] += l["qty"] or 0
            m["amt"] += l["amount"]
    its = sorted(merged.values(), key=lambda a: (a["name"] == "Discount", a["code"], a["name"]))
    rows = []
    tx, nt, gs = sum(d["taxable"] for d in items), sum(d["nontax"] for d in items), sum(d["inv"]["tax"] for d in items)       # exactly the invoices' own totals
    for a in its:
        t = rnd(a["amt"] * a["rate"] / 100)
        rows.append([f"{a['qty']:g}" if a["qty"] else "", a["name"] + (f"\n{a['code']}" if a["code"] else ""), a["unit"], f"{a['price'] / 100:.2f}" if a["price"] else "",
                     money(a["amt"]), f"{a['rate']:g}%", money(t), money(a["amt"] + t), a["code"]])
    widths = [7, 38, 7, 9, 11, 7, 10, 12, 12]
    widths = [w * 100 / sum(widths) for w in widths]
    head = ["DENO", "NAME OF ITEMS", "UNIT", "PRICE", "AMOUNT\nEXCL S.Tax", "TAX %", "TAX VALUE", "TOTAL\nAMOUNT INCLS\nTAX", "COST CODE"]
    hh, rh = _row_heights(doc, widths, head, rows, ["c"] * 9)
    pages = _pack(rh, 286 - 86 - hh, 286 - 20 - hh, 38)
    names = sorted({d["inv"]["cname"] for d in items})
    for pn, idx in enumerate(pages, 1):
        doc.header("ITEM SUMMARY")
        doc.text(RM, 48, _dmy(items[0]["inv"]["date"]), "Helvetica-Bold", 8.5, "r")
        y = doc.keytable(52, [("ITEM SUMMRY #", ref), ("PO #", ", ".join(sorted({d["po"] for d in items if d["po"]}))[:40])])
        doc.text(105, y + 4, "M/S " + (names[0] if len(names) == 1 else "CUSTOMERS"), "Helvetica-BoldOblique", 12, "c", True)
        y = doc.table(max(y + 14, 86), widths, head, [rows[i] for i in idx], ["c", "l", "c", "c", "c", "c", "c", "c", "c"], bold_cols=(0,))
        if pn == len(pages):
            cx = centers(widths)
            doc.text(cx[3], y + 2, "TOTAL", "Helvetica-Bold", 8.5, "c")
            doc.text(cx[4], y + 2, money(tx + nt), "Helvetica-Bold", 8.5, "c")
            doc.text(cx[6], y + 2, money(gs), "Helvetica-Bold", 8.5, "c")
            doc.text(cx[7], y + 2, money(tx + nt + gs), "Helvetica-Bold", 8.5, "c")
            doc.box5(y + 8, tx, nt, tx + nt, gs, tx + nt + gs, 62)
        doc.footer(pn, len(pages))
        doc.c.showPage()
        doc.pages += 1


def slip_page(doc, d):
    """Address slip, A5 landscape: the 'original' slip of the HBL pack."""
    c, s, inv = doc.c, doc.s, d["inv"]
    pw, ph = doc.pw, doc.ph                                  # A5 landscape: 210 x 148 mm
    x0, y0, bw, bh = 9, 7, 192, 134                          # outer frame in mm (top-left origin)
    c.setLineWidth(2)
    c.rect(x0 * mm, doc.y(y0 + bh), bw * mm, bh * mm)
    addr = (inv["deliver_to"] or "").strip() or inv["baddress"] or inv["caddress"] or ""
    name_branch = d["loc"] or ""
    doc.text(105, y0 + 2.5, f"M/S {inv['cname']}".upper(), "Helvetica-BoldOblique", 24, "c", True)
    y = y0 + 15
    doc.hline(x0, x0 + bw, y, 1.2)

    def row(label, val, size, y, h):
        doc.text(x0 + 3, y + 1.8, label, "Helvetica-Bold", 12)
        lines = simpleSplit(val or "", "Helvetica-Bold", size, 128 * mm)[:4] or [""]
        ly = y + (h - len(lines) * size * 0.4) / 2
        for ln in lines:
            doc.text(x0 + 52 + 64, ly, ln, "Helvetica-Bold", size, "c", True)
            ly += size * 0.43
        doc.hline(x0, x0 + bw, y + h, 1.2)
        return y + h
    size = 18 if len(addr) <= 70 else 15 if len(addr) <= 110 else 13 if len(addr) <= 160 else 11
    y = row("ADDRESS:", addr, size, y, 30)
    y = row("BRANCH / NAME:", name_branch or inv["cname"], 12, y, 10)
    y = row("BRANCH NO:", d["cc"], 12, y, 8)
    y = row("REGION:", inv["bregion"] or "", 14, y, 9)
    left_w = bw * 0.6
    doc.text(x0 + 4, y + 3, "NAME / DEPARTMENT:", "Helvetica-Bold", 13)
    doc.text(x0 + 12, y + 10, d["person"], "Helvetica-Bold", 13, "l", True)
    doc.text(x0 + 4, y + 20, "CONTACT:", "Helvetica-Bold", 13)
    doc.text(x0 + 12, y + 27, d["phone"], "Helvetica-Bold", 13, "l", True)
    c.setLineWidth(1.2)
    c.line((x0 + left_w) * mm, doc.y(y), (x0 + left_w) * mm, doc.y(y0 + bh - 9))
    cx = x0 + left_w + (bw - left_w) / 2
    mid = y + (y0 + bh - 9 - y) / 2
    doc.hline(x0 + left_w, x0 + bw, mid, 1.2)
    doc.text(cx, y + 2.5, "Branch Code", "Helvetica-Bold", 12, "c")
    doc.text(cx, y + 8.5, str(d["cc"]), "Helvetica-Bold", 22, "c")
    doc.text(cx, mid + 2.5, "DC NO.", "Helvetica-Bold", 12, "c")
    doc.text(cx, mid + 8.5, str(d["dc"]), "Helvetica-Bold", 22, "c")
    doc.hline(x0, x0 + bw, y0 + bh - 9, 1.2)
    frm = f"FROM: {(s.get('company_name') or '').upper()}, {s.get('company_address') or ''}   {s.get('company_phone') or ''}"
    doc.text(105, y0 + bh - 6.6, frm[:150], "Helvetica-Bold", 7.5, "c")
    c.showPage()
    doc.pages += 1


# ---- entry point -----------------------------------------------------------------------------------------------
def build(items, what, s, imgs, summary_no="", item_ref=""):
    """what: 'invoices' | 'dcs' | 'slips' | 'summary' | 'items' | 'all' (summary + item summary + all bills). Returns the PDF bytes."""
    buf = io.BytesIO()
    if what == "slips":
        doc = Doc(buf, s, imgs, page=(210 * mm, 148 * mm))
        for d in items:
            slip_page(doc, d)
    else:
        doc = Doc(buf, s, imgs)
        if what in ("summary", "all"):
            summary_pages(doc, items, summary_no)
        if what in ("items", "all"):
            item_pages(doc, items, item_ref)
        if what in ("invoices", "all"):
            for d in items:
                bill_pages(doc, d)
        if what == "dcs":
            for d in items:
                dc_pages(doc, d)
    doc.c.save()
    return buf.getvalue()
