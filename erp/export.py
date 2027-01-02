"""Excel and PDF downloads for any table, plus the statement as Excel."""
import io
import re
from datetime import datetime

from flask import Response
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from xml.sax.saxutils import escape

from .db import fmt, nice_date, q, settings

MONEY_FMT = '#,##0.00;[Red]-#,##0.00'
HEAD_FILL = PatternFill("solid", fgColor="1F4E79")
THIN = Side(style="thin", color="BBBBBB")


def _filename(title, ext):
    base = re.sub(r"[^A-Za-z0-9]+", "_", title).strip("_") or "export"
    return f"{base}_{datetime.now():%Y%m%d}.{ext}"


def _send(data, mimetype, name):
    return Response(data, mimetype=mimetype, headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _xl_value(v, is_money):
    if is_money and isinstance(v, int):
        return v / 100
    return v


def _xl_company(cid=None):
    """The company name for the top of an Excel sheet: the given company, else the one picked in the company bar, else the group name from Settings."""
    from .auth import current_company
    cid = cid or current_company()
    co = q("SELECT name FROM companies WHERE id = ?", (cid,), one=True) if cid else None
    return co["name"] if co else settings().get("company_name", "")


def table_xlsx(title, headers, rows, money_cols=(), totals=None, subtitle="", bold_rows=(), band_rows=(), head_rows=(), no_head=False, mark=None, pct_cols=()):
    """head_rows: rows that repeat the column headings (e.g. under each customer); no_head: no heading row at the top.
    mark: {column: '#colour'} = highlighted columns; pct_cols: columns with a percent (48.9 is written as 48.9%)."""
    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r"[\\/*?:\[\]]", "", title)[:31] or "Sheet1"
    from . import cocheck
    cocheck.stamp(wb)
    ws.append([_xl_company()])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([title])
    ws["A2"].font = Font(bold=True, size=12)
    ws.append([subtitle or f"Printed {datetime.now():%d-%b-%Y %H:%M}"])
    ws.append([])
    def head_style(row_no):
        for k in range(1, len(headers) + 1):
            c = ws.cell(row=row_no, column=k)
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = HEAD_FILL
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    if not no_head:
        ws.append(list(headers))
        head_style(ws.max_row)
    hr = ws.max_row
    band = PatternFill("solid", fgColor="DCE6F1")
    for n, r in enumerate(rows):
        ws.append([v / 100 if i in pct_cols and isinstance(v, (int, float)) else _xl_value(v, i in money_cols) for i, v in enumerate(r)])
        if n in head_rows:
            head_style(ws.max_row)
        elif n in bold_rows or n in band_rows:
            for k in range(1, len(headers) + 1):
                c = ws.cell(row=ws.max_row, column=k)
                c.font = Font(bold=True)
                if n in band_rows:
                    c.fill = band
                    if k == 1:
                        ws.merge_cells(start_row=ws.max_row, start_column=1, end_row=ws.max_row, end_column=len(headers))
                else:
                    c.border = Border(top=THIN)
    if totals:
        ws.append([v / 100 if i in pct_cols and isinstance(v, (int, float)) else _xl_value(v, i in money_cols) for i, v in enumerate(totals)])
        for k in range(1, len(headers) + 1):
            c = ws.cell(row=ws.max_row, column=k)
            c.font = Font(bold=True)
            c.border = Border(top=Side(style="medium"))
    for i in money_cols:
        for row in ws.iter_rows(min_row=hr + 1, min_col=i + 1, max_col=i + 1):
            for c in row:
                c.number_format = MONEY_FMT
    for i in pct_cols:
        for n in range(hr + 1, ws.max_row + 1):
            ws.cell(row=n, column=i + 1).number_format = "0.0%"
    for i, hexa in (mark or {}).items():
        for n in range(hr + 1, hr + 1 + len(rows)):
            c = ws.cell(row=n, column=i + 1)
            c.fill, c.font, c.alignment = PatternFill("solid", fgColor=hexa.lstrip("#")), Font(bold=True), Alignment(horizontal="right")
    for k, h in enumerate(headers, start=1):
        width = max([len(str(h))] + [len(f"{r[k - 1]:,.2f}" if (k - 1) in money_cols and isinstance(r[k - 1], (int, float))
                                          else str(r[k - 1])) for n, r in enumerate(rows[:500]) if n not in band_rows and n not in head_rows] or [10])
        ws.column_dimensions[get_column_letter(k)].width = min(max(width + 2, 9), 60)
    if not no_head:
        ws.freeze_panes = ws.cell(row=hr + 1, column=1)
    ws.sheet_properties.pageSetUpPr.fitToPage = True          # prints all the columns on the page width
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


STRIPE, ROW_LINE = colors.HexColor("#dfe5f0"), colors.HexColor("#8c96a8")          # every second row and the line under a row: dark enough to follow on a paper print


def _frame(s, ac, title, subtitle, page):
    """The company heading (logo, name, address, title) and the page decoration (top bar, page number) of a table PDF."""
    from . import tfpdf
    from .pdfs import GREY, INK, LINE, _f, _image
    if tfpdf.on(s):
        x0, x1 = 12, page[0] / mm - 12
        return (tfpdf.Head(s, title.upper(), subtitle=subtitle or f"Printed {datetime.now():%d-%b-%Y %H:%M}"),
                lambda canvas, d: tfpdf.draw_foot(canvas, s, f"Page {d.page}", x0, x1, petals=False, k=0.85))
    co = [Paragraph(escape(s.get("company_name", "")), ParagraphStyle("co", fontName=_f(True), fontSize=12, leading=15, textColor=INK)),
          Paragraph(escape(" · ".join(x for x in (s.get("company_address", "").replace("\n", ", "), s.get("company_phone")) if x)),
                    ParagraphStyle("ca", fontName=_f(), fontSize=7.5, leading=9.5, textColor=GREY))]
    right = [Paragraph(escape(title.upper()), ParagraphStyle("ti", fontName=_f(True), fontSize=13, leading=16, textColor=ac, alignment=2)),
             Paragraph(escape(subtitle or f"Printed {datetime.now():%d-%b-%Y %H:%M}"),
                       ParagraphStyle("su", fontName=_f(), fontSize=7.5, leading=9.5, textColor=GREY, alignment=2))]
    logo = _image(s["_logo"], 32 * mm, 16 * mm) if s.get("_logo") else None
    avail_w = page[0] - 24 * mm
    if logo:
        logo.hAlign = "LEFT"
        head_t = Table([[logo, co, right]], colWidths=[36 * mm, avail_w * 0.5 - 36 * mm, avail_w * 0.5])
    else:
        head_t = Table([[co, right]], colWidths=[avail_w * 0.5, avail_w * 0.5])
    head_t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("LINEBELOW", (0, 0), (-1, 0), 0.6, LINE),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))

    def page_no(canvas, d):
        canvas.saveState()
        canvas.setFillColor(ac)
        canvas.rect(0, page[1] - 2.5 * mm, page[0], 2.5 * mm, stroke=0, fill=1)
        canvas.setFont(_f(), 7)
        canvas.setFillColor(GREY)
        canvas.drawString(12 * mm, 7 * mm, s.get("company_name", ""))
        canvas.drawRightString(page[0] - 12 * mm, 7 * mm, f"Page {d.page}")
        canvas.restoreState()
    return head_t, page_no


def _sections_pdf(buf, doc, page, s, ac, title, subtitle, data, widths, money_cols, totals, sections, band, heads, bold):
    """One table per section (e.g. per customer): its name row and column headings repeat at the top of every page it runs on to."""
    from .pdfs import INK, SOFT
    head_t, page_no = _frame(s, ac, title, subtitle, page)
    story = [head_t, Spacer(1, 8)]
    for a, b in sections:
        rows = data[a:b]
        rep = 0
        while rep < len(rows) and (a + rep) in band | heads:
            rep += 1
        st = [("FONTSIZE", (0, 0), (-1, -1), 7.5), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 3),
              ("BOTTOMPADDING", (0, 0), (-1, -1), 3), ("LINEBELOW", (0, rep), (-1, -1), 0.5, ROW_LINE),
              ("ROWBACKGROUNDS", (0, rep), (-1, -1), [colors.white, STRIPE])]
        for i in money_cols:
            st.append(("ALIGN", (i, rep), (i, -1), "RIGHT"))
        for k in range(len(rows)):
            n = a + k
            if n in band:
                st += [("SPAN", (0, k), (-1, k)), ("BACKGROUND", (0, k), (-1, k), _mix_white(ac, 0.85)), ("TOPPADDING", (0, k), (-1, k), 5)]
            elif n in heads:
                st += [("BACKGROUND", (0, k), (-1, k), ac)]
            elif n in bold:
                st += [("LINEABOVE", (0, k), (-1, k), 0.8, INK), ("BACKGROUND", (0, k), (-1, k), colors.white)]
                if money_cols and min(money_cols) > 1:      # the 'Total ...' label in the first cell runs up to the amount
                    st += [("SPAN", (0, k), (min(money_cols) - 1, k)), ("ALIGN", (0, k), (0, k), "RIGHT")]
        t = Table(rows, colWidths=widths, repeatRows=rep)
        t.setStyle(TableStyle(st))
        story += [t, Spacer(1, 10)]
    if totals:
        t = Table([data[-1]], colWidths=widths)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), SOFT), ("LINEABOVE", (0, 0), (-1, 0), 1, INK), ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                               ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
        story.append(t)
    doc.build(story, onFirstPage=page_no, onLaterPages=page_no)
    return buf.getvalue()


def table_pdf(title, headers, rows, money_cols=(), totals=None, subtitle="", bold_rows=(), band_rows=(), widths_pct=None, portrait=False,
              head_rows=(), no_head=False, sections=None, company=None, mark=None, pct_cols=()):
    """bold_rows: rows (0 = first data row) in bold; band_rows: heading rows across the whole width (e.g. a customer name).
    sections: [(first row, last row + 1)] - each its own table whose first `repeat` rows (name + column headings) repeat on every page."""
    from .companies import pdf_settings
    from .pdfs import GREY, INK, SOFT, _accent, _f, _image
    s = pdf_settings(company)
    ac = _accent(s)
    wide = len(headers) > 5 and not portrait
    page = landscape(A4) if wide else A4
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=page, leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm,
                            bottomMargin=12 * mm, title=title)
    cell = ParagraphStyle("c", fontName=_f(), fontSize=7.5, leading=9.5, textColor=INK)
    bcell = ParagraphStyle("cb", parent=cell, fontName=_f(True))
    bright = ParagraphStyle("cbr", parent=bcell, alignment=2)
    head = ParagraphStyle("h", parent=cell, fontName=_f(True), textColor=colors.white)

    mark = mark or {}

    def txt(i, v, bold=False):
        if i in pct_cols and isinstance(v, (int, float)):
            return f"{v:,.1f}%"
        if i in mark:                                    # a highlighted column: bold, to the right, also its words ("no rate")
            return Paragraph(fmt(v) if isinstance(v, int) else escape(str(v or "")), bright)
        if i in money_cols and isinstance(v, int):
            return Paragraph(fmt(v), bright) if bold else fmt(v)
        return Paragraph(escape(str(v if v is not None else "")).replace("\n", "<br/>"), bcell if bold else cell)

    head_r = ParagraphStyle("hr", parent=head, alignment=2)
    head_cells = lambda: [Paragraph(escape(str(h)), head_r if i in money_cols or i in pct_cols else head) for i, h in enumerate(headers)]
    off = 0 if no_head else 1
    data = [] if no_head else [head_cells()]
    data += [head_cells() if n in head_rows else [txt(i, v, n in bold_rows or n in band_rows) for i, v in enumerate(r)] for n, r in enumerate(rows)]
    if totals:
        data.append([Paragraph(escape(fmt(v) if i in money_cols and isinstance(v, int) else f"{v:,.1f}%" if i in pct_cols and isinstance(v, (int, float)) else str(v)),
                               ParagraphStyle("t", parent=cell, fontName=_f(True), alignment=2 if i in money_cols or i in pct_cols else 0))
                     for i, v in enumerate(totals)])
    avail = page[0] - 24 * mm
    lens = [max([len(str(h))] + [len(str(r[i])) for r in rows[:200]] or [6]) for i, h in enumerate(headers)]
    lens = [min(max(l, 6), 45) for l in lens]
    widths = [avail * l / sum(lens) for l in lens]
    if widths_pct:
        widths = [avail * p / sum(widths_pct) for p in widths_pct]
    if sections:
        return _sections_pdf(buf, doc, page, s, ac, title, subtitle, data, widths, money_cols, totals, sections, set(band_rows), set(head_rows), set(bold_rows))
    t = Table(data, colWidths=widths, repeatRows=off)
    st = ([] if no_head else [("BACKGROUND", (0, 0), (-1, 0), ac)]) + [("FONTSIZE", (0, 0), (-1, -1), 7.5),
          ("LINEBELOW", (0, off), (-1, -1), 0.5, ROW_LINE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
          ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
          ("ROWBACKGROUNDS", (0, off), (-1, -1 if not totals else -2), [colors.white, STRIPE])]
    for i in (*money_cols, *pct_cols):
        st.append(("ALIGN", (i, off), (i, -1), "RIGHT"))
    for i, hexa in mark.items():
        c_ = colors.HexColor(hexa)
        st.append(("BACKGROUND", (i, off), (i, off + len(rows) - 1), c_))
        st += [("BACKGROUND", (i, off + n), (i, off + n), colors.Color(c_.red * 0.9, c_.green * 0.9, c_.blue * 0.9)) for n in range(1, len(rows), 2)]       # the stripe goes on through the coloured column
    if totals:
        st += [("BACKGROUND", (0, -1), (-1, -1), SOFT), ("LINEABOVE", (0, -1), (-1, -1), 1, INK)]
    for n in band_rows:
        st += [("SPAN", (0, n + off), (-1, n + off)), ("BACKGROUND", (0, n + off), (-1, n + off), _mix_white(ac, 0.85)), ("TOPPADDING", (0, n + off), (-1, n + off), 5)]
    for n in head_rows:
        st += [("BACKGROUND", (0, n + off), (-1, n + off), ac)]
    for n in bold_rows:
        st += [("LINEABOVE", (0, n + off), (-1, n + off), 0.8, INK), ("BACKGROUND", (0, n + off), (-1, n + off), colors.white)]
    t.setStyle(TableStyle(st))
    head_t, page_no = _frame(s, ac, title, subtitle, page)
    story = [head_t, Spacer(1, 8), t]
    doc.build(story, onFirstPage=page_no, onLaterPages=page_no)
    return buf.getvalue()


def _mix_white(c, k):
    return colors.Color(c.red + (1 - c.red) * k, c.green + (1 - c.green) * k, c.blue + (1 - c.blue) * k)


def table_response(fmt_, title, headers, rows, money_cols=(), totals=None, subtitle="", widths_pct=None, portrait=False, company=None, mark=None, pct_cols=()):
    """company = whose letterhead the PDF has (the warehouse prints on its own firm's); without it the company of the top bar."""
    if fmt_ == "pdf":
        return _send(table_pdf(title, headers, rows, money_cols, totals, subtitle, widths_pct=widths_pct, portrait=portrait, company=company, mark=mark, pct_cols=pct_cols), "application/pdf", _filename(title, "pdf"))
    return _send(table_xlsx(title, headers, rows, money_cols, totals, subtitle, mark=mark, pct_cols=pct_cols),
                 "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", _filename(title, "xlsx"))


def statement_xlsx(customer, st, aging=None, details=None):
    from .ledger import BUCKETS
    from .lines import price_text, qty_text
    from .pdfs import _tx_text
    s = settings()
    cur = s.get("currency", "Rs")
    wb = Workbook()
    ws = wb.active
    ws.title = "Statement"
    bold = Font(bold=True)
    ws.append([_xl_company(customer["company_id"] if "company_id" in customer.keys() else None)])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append(["STATEMENT", "", "", f"Date: {nice_date(st['end'])}"])
    ws["A2"].font = Font(bold=True, size=12)
    ws.append([])
    ws.append(["To:", customer["name"]])
    ws["B4"].font = bold
    for ln in (customer["address"] or "").splitlines():
        ws.append(["", ln])
    if customer["whatsapp"] or customer["phone"]:
        ws.append(["", customer["whatsapp"] or customer["phone"]])
    ws.append([])
    ws.append(["Amount due", st["closing"] / 100])
    ws.cell(row=ws.max_row, column=2).number_format = MONEY_FMT
    ws.cell(row=ws.max_row, column=1).font = bold
    ws.cell(row=ws.max_row, column=2).font = bold
    ws.append([f"All open transactions as of {nice_date(st['end'])}" if st.get("open_mode")
               else f"Statement period {nice_date(st['start'])} to {nice_date(st['end'])}"])
    ws.append([])
    pon = bool(st.get("paid_on"))
    prq = bool(st.get("po_req"))            # PO no. and REQ no. columns (when any bill has one)
    sh = 2 if prq else 0                    # how far the money columns move right
    pq = ["", ""] if prq else []
    ws.append(["Date", "Transaction"] + (["PO no.", "REQ no."] if prq else []) + ["Amount", "Balance"] + (["Item amount"] if details else []) +
              (["Paid on"] if pon else []))
    hr = ws.max_row
    pcol = (6 if details else 5) + sh
    for k in range(1, pcol + (1 if pon else 0)):
        c = ws.cell(row=hr, column=k)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = HEAD_FILL
    if not st.get("open_mode"):
        ws.append([nice_date(st["start"]), "Balance forward"] + pq + [None, st["brought_forward"] / 100])
    for l in st["lines"]:
        ws.append([nice_date(l["date"]), _tx_text(l)] + ([l.get("po") or "", l.get("req") or ""] if prq else []) +
                  [(l["debit"] - l["credit"]) / 100, l["balance"] / 100])
        if pon and l.get("paid_on"):
            ws.cell(row=ws.max_row, column=pcol, value=l["paid_on"]).font = Font(bold=l["paid_on"].startswith("✓"), color="047857" if l["paid_on"].startswith("✓") else "B45309")
        if details and l["type"] == "Invoice" and l.get("id") in details:
            for d in details[l["id"]]:
                t = " ".join(x for x in [qty_text(d), d["unit"] or "", d["code"] or "", "-", d["description"] or ""] if x)
                pr = price_text(d)
                ws.append(["", f"    {t}" + (f" @ {pr}" if pr and d["kind"] != "subtotal" else "")] + pq + [None, None, d["amount"] / 100])
                ws.cell(row=ws.max_row, column=2).font = Font(italic=True, color="555555")
                ws.cell(row=ws.max_row, column=5 + sh).number_format = MONEY_FMT
    for row in ws.iter_rows(min_row=hr + 1, min_col=3 + sh, max_col=4 + sh):
        for c in row:
            c.number_format = MONEY_FMT
    if aging:
        ws.append([])
        keys = list(aging.keys())
        labels = ([f"{k} days old" if k != "180+" else "Over 180 days" for k in keys] if "0-30" in aging else
                  ["Current", "1-30 days past due", "31-60 days past due", "61-90 days past due", "Over 90 days past due"]) + ["Amount due"]
        ws.append(labels)
        for k in range(1, 7):
            ws.cell(row=ws.max_row, column=k).font = bold
            ws.cell(row=ws.max_row, column=k).alignment = Alignment(wrap_text=True, horizontal="center")
        ws.append([aging[b] / 100 for b in keys] + [st["closing"] / 100])
        for k in range(1, 7):
            ws.cell(row=ws.max_row, column=k).number_format = MONEY_FMT
    for col_, w in zip("ABCDEFGH", (14, 62) + ((14, 16) if prq else ()) + (16, 18, 16, 16)):
        ws.column_dimensions[col_].width = w
    if pon:
        ws.column_dimensions["ABCDEFGH"[pcol - 1]].width = 25
    buf = io.BytesIO()
    wb.save(buf)
    name = _filename(f"Statement {customer['name']}", "xlsx")
    return _send(buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", name)


def unpaid_bills_response(fmt_, groups, subtitle=""):
    """Unpaid bills, customer by customer: the customer's name, the column headings, then each unpaid summary (one line for
    all its bills) or loose bill, and the customer's total; the grand total at the end."""
    headers = ["Invoice date", "Submitted", "Invoice #", "Summary #", "PO #", "REQ #", "Unpaid amount"]
    blank = [""] * len(headers)
    rows, bold, band, heads, sections = [], [], [], [], []
    for g in groups:
        if rows and fmt_ != "pdf":
            rows.append(list(blank))
        start = len(rows)
        band.append(len(rows))
        rows.append([g["title"]] + blank[1:])
        heads.append(len(rows))
        rows.append(list(headers))
        for r in g["rows"]:
            d = nice_date(r["date"]) if r["date"] else ""
            if r.get("date_to") and r["date_to"] != r["date"]:
                d += ("\nto " if fmt_ == "pdf" else " to ") + nice_date(r["date_to"])
            rows.append([d, nice_date(r["submitted"]) if r["submitted"] else "", r["number"], r["summary"], r.get("po") or "", r.get("req") or "",
                         r["amount"]])
        bold.append(len(rows))
        rows.append([f"Total {g['name']}"[:60], "", "", "", "", "", g["total"]])
        sections.append((start, len(rows)))
    totals = [f"{len(groups)} customer{'s' if len(groups) != 1 else ''}", "", "", "", "", "Grand total", sum(g["total"] for g in groups)]
    title = "Unpaid bills"
    if fmt_ == "pdf":
        return _send(table_pdf(title, headers, rows, {6}, totals, subtitle, bold, band, widths_pct=[14, 13, 19, 12, 13, 12, 17], portrait=True,
                               head_rows=heads, no_head=True, sections=sections), "application/pdf", _filename(title, "pdf"))
    return _send(table_xlsx(title, headers, rows, {6}, totals, subtitle, bold, band, heads, no_head=True),
                 "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", _filename(title, "xlsx"))
