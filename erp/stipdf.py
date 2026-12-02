"""The SALES TAX INVOICE page in the statutory format (the same page the HBL pack prints): Serial No, supplier and buyer boxes,
one line (1 LOT - STATIONERY ITEMS), the sales tax, ruled empty rows and the Signature / Total box at the bottom."""
from datetime import date as _date

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, Table, TableStyle
from xml.sax.saxutils import escape

from .db import fmt

W, H = A4
M = 12 * mm


def _p(text, size=8, bold=False, align=0, lead=None):
    st = ParagraphStyle("x", fontName="Helvetica-Bold" if bold else "Helvetica", fontSize=size, leading=lead or size * 1.2, alignment=align)
    return Paragraph(escape(str(text or "")).replace("\n", "<br/>"), st)


def _dmy(iso):
    try:
        d = _date.fromisoformat(str(iso)[:10])
        return f"{d.day:02d}.{d.month:02d}.{d.year}"
    except ValueError:
        return str(iso or "")


def sales_tax_invoice(path, gi, number, s, label=""):
    """gi = the gst_invoices row, number = 'MR-50001', s = the issuing company's settings (name, address, phone, NTN, GST no)."""
    c = canvas.Canvas(path, pagesize=A4)
    c.setTitle(f"Sales Tax Invoice {number}")
    CW = W - 2 * M
    if label:
        c.setFont("Helvetica-Bold", 8)
        c.drawString(M, H - M + 1 * mm, label)
    # Original / Duplicate tick box (top right)
    bx, by, bw = W - M - 32 * mm, H - M - 12 * mm, 32 * mm
    c.setLineWidth(0.8)
    c.rect(bx, by, bw, 12 * mm)
    c.line(bx, by + 6 * mm, bx + bw, by + 6 * mm)
    c.setFont("Helvetica", 9)
    c.drawCentredString(bx + bw / 2, by + 7.8 * mm, "Original")
    c.drawCentredString(bx + bw / 2, by + 1.8 * mm, "Duplicate")
    # title + the serial / date / time of supply row
    c.setFont("Helvetica-Bold", 17)
    c.drawCentredString(W / 2, H - 31 * mm, "SALES TAX INVOICE")
    y = H - 43 * mm
    c.setFont("Helvetica", 10.5)
    c.drawString(M, y, "Serial No:")
    c.setFont("Helvetica-Bold", 10.5)
    c.drawString(M + 18 * mm, y, number)
    c.line(M + 18 * mm, y - 1, M + 18 * mm + c.stringWidth(number, "Helvetica-Bold", 10.5), y - 1)
    c.setFont("Helvetica", 10.5)
    c.drawString(M + 70 * mm, y, "Date:")
    c.setFont("Helvetica-Bold", 10.5)
    d = _dmy(gi["date"])
    c.drawString(M + 82 * mm, y, d)
    c.line(M + 82 * mm, y - 1, M + 82 * mm + c.stringWidth(d, "Helvetica-Bold", 10.5), y - 1)
    c.setFont("Helvetica", 10.5)
    c.drawString(M + 125 * mm, y, "Time of Supply")
    c.line(M + 153 * mm, y - 1, M + CW, y - 1)
    # supplier / buyer boxes
    sup = [("Supplier's Name", (s.get("company_name") or "").upper()), ("&", ""), ("Address", s.get("company_address") or ""), ("", ""), ("", ""),
           ("Telephone No.", s.get("company_phone") or ""), ("N.T.N. NO.", s.get("company_tax_no") or ""), ("ST Reg. No.", s.get("company_gst_no") or "")]
    buy = [("Buyer's Name", (gi["customer_name"] or "").upper()), ("&", ""), ("Address", gi["customer_address"] or ""), ("", ""), ("", ""),
           ("Telephone No.", gi["customer_phone"] or ""), ("N.T.N. NO.", gi["buyer_ntn"] or ""), ("ST Reg. No.", gi["buyer_gst"] or "")]
    rows = []
    for i in range(8):
        rows.append([_p(sup[i][0], 8, True), _p(sup[i][1], 8.5 if i == 0 else 8, i == 0), _p(buy[i][0], 8, True), _p(buy[i][1], 8.5 if i == 0 else 8, i == 0)])
    t = Table(rows, colWidths=[29 * mm, CW / 2 - 29 * mm, 29 * mm, CW / 2 - 29 * mm], rowHeights=[5.6 * mm] * 8)
    t.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 1.4, colors.black), ("LINEAFTER", (1, 0), (1, -1), 0.8, colors.black),
                           ("LINEBELOW", (0, 0), (-1, -2), 0.4, colors.black), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                           ("SPAN", (1, 2), (1, 4)), ("SPAN", (3, 2), (3, 4)), ("SPAN", (0, 2), (0, 4)), ("SPAN", (2, 2), (2, 4)),
                           ("LINEBELOW", (0, 2), (-1, 3), 0, colors.white), ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
    tw, th = t.wrapOn(c, CW, 100 * mm)
    ytop = y - 6 * mm
    t.drawOn(c, M, ytop - th)
    # terms of sale (+ the PO number, when there is one)
    y2 = ytop - th - 7 * mm
    c.setFont("Helvetica", 10)
    c.drawString(M, y2, "Terms of Sale:")
    c.line(M + 24 * mm, y2 - 1, M + 100 * mm, y2 - 1)
    if gi["po_no"]:
        c.drawString(M + 108 * mm, y2, "P.O. No:")
        c.setFont("Helvetica-Bold", 10)
        c.drawString(M + 124 * mm, y2, str(gi["po_no"])[:40])
    # the amounts table
    pct = f"{gi['tax_rate']:g}%"
    head = [_p("Quantity", 9, True, 1), _p("Description of Goods", 9, True, 1), _p("Unit\nPrice", 8.5, True, 1), _p("Value\nExcluding\nSales Tax", 8.5, True, 1),
            _p("S/Tax at\nStandard\nRate of @", 8.5, True, 1), _p("Total Sales\nTax\nPayable", 8.5, True, 1), _p("Value\nIncluding\nSales Tax", 8.5, True, 1)]
    nums = [_p(str(n), 8.5, True, 1) for n in range(1, 8)]
    sub, tax, total = gi["subtotal"], gi["tax"], gi["total"]
    data = [head, nums, [_p(gi["qty_text"] or "1 LOT", 10, False, 1), _p(gi["desc_text"] or "STATIONERY ITEMS", 10, False, 1), "", _p(fmt(sub), 10, False, 1),
                         _p(pct, 10, False, 1), _p(fmt(tax), 10, False, 1), _p(fmt(total), 10, False, 1)]]
    avail = (y2 - 6 * mm) - (M + 6 * mm) - 20 * mm - 5 * mm - 6.4 * mm - 8 * mm      # room left for the empty ruled rows and the total box
    blanks = max(int(avail / (6.4 * mm)), 6)
    data += [[""] * 7 for _ in range(blanks)]
    data.append([_p("Signature", 10), _p("Total", 10, False, 2), "", _p(fmt(sub), 10, True, 1), _p(pct, 10, True, 1), _p(fmt(tax), 10, True, 1), _p(fmt(total), 10, True, 1)])
    cols = [0.15, 0.31, 0.08, 0.12, 0.11, 0.11, 0.12]
    heights = [20 * mm, 5 * mm, 6.4 * mm] + [6.4 * mm] * blanks + [8 * mm]
    tb = Table(data, colWidths=[CW * k for k in cols], rowHeights=heights)
    tb.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.8, colors.black), ("BOX", (0, 0), (-1, -1), 1.4, colors.black), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                            ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2)]))
    _, h2 = tb.wrapOn(c, CW, H)
    tb.drawOn(c, M, y2 - 6 * mm - h2)
    c.showPage()
    c.save()
    return path
