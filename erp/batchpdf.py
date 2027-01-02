"""Batch printing of ticked invoices in the HBL pack page style: BILL (with the totals box at the end), DELIVERY CHALLAN, ADDRESS SLIP,
SUMMARY (one row per invoice) and ITEM SUMMARY. Works for any customer, not only HBL."""
import io
import json
import os
import re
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
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, Table, TableStyle
from xml.sax.saxutils import escape

from . import docdata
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


def qr_value(company_id, inv_number, shown_number):
    """What the QR code holds. By default just the DC / invoice number printed on the page (a scanner types it, and the ERP search finds it).
    With the setting 'QR opens the status page' it holds the link instead."""
    from .db import settings
    if settings().get("qr_link") == "1":
        return track_url(company_id, inv_number)
    return str(shown_number)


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


def _squash(t):
    return " ".join(str(t or "").split())


# where the address starts after a branch name written on one line with it: "Minerva Road.Faisalabad P-64-B, Minerva Road, Faisalabad"
_ADDR = re.compile(r"""[\s,(\["]+(?:
      (?:plot|khasr?a|khasara|khas?hra|khewat|khev\S*|khat+a|khatoo?ni|khatuni|shops?|house|survey|property|mou?za|mauza|muhalla|mohalla|situated|located|opp(?:osite)?|near|adjoining|tehsil|ward|main\s+ground)\b
    | (?:unit|stop|flat|office|sq|chak|deh\s+chak|street|eoi)\s*(?:no\b|\#)
    | (?:ground|\d+\s*(?:st|nd|rd|th))\s+floor\b
    | \#
    | [a-z]{0,2}[-/]?\d+[a-z]?(?:\s*[-/&]\s*[a-z0-9]+)*(?=[\s,)]|$)
    )""", re.I | re.X)
_LOOSE = re.compile(r"[\s,.;:#&(\[\"\-]+$|\s+(?:block|no|sector|street|chak|deh|unit|commercial|at|the|and|of|b\.?\s?a\.?\s+building)$", re.I)


def branch_from_line(text, cname=""):
    """The branch / department name out of a Deliver-to that holds the name AND the address on one line, as bank POs give it. '' only when there is nothing but the customer's name."""
    one = _squash(text).strip(' "')
    if one.lower() == _squash(cname).lower():
        return ""
    if len(one) <= 50:                                # just the name: as it was typed
        return one
    m = re.match(r"\[([^\]]{4,60})\]", one)
    if m:
        return m.group(1).strip()
    own = re.sub(r"\s*(?:ltd|limited|pvt|\(.*)\.?\s*$", "", _squash(cname), flags=re.I)
    if own:                                           # "Manager CPC, Bank Alfalah Ltd. Paris Road" -> the customer's own name says nothing on its own summary
        bare = re.sub(rf"\b{re.escape(own)}\b(?:\s+(?:ltd|limited)\b)?\.?(?!\s+(?:islamic|premier))", " ", one, flags=re.I)
        one = re.sub(r"\s+([,.])", r"\1", _squash(bare)).lstrip(" ,.-")
    # "<branch>.<city> <address> <city>": the city (one to three words) is said again at the very end
    words = one.rstrip(" .,").split()
    for m in re.finditer(r"(?<=\w)\.(?=[A-Za-z]{3})", one[:60]):
        for k in (3, 2, 1):
            city = " ".join(words[-k:])
            if len(city) > 2 and re.match(re.escape(city) + r"(?![A-Za-z])", one[m.end():], re.I) and len(one) > m.end() + 2 * len(city):
                return one[:m.end() + len(city)]
    for m in _ADDR.finditer(one):
        head = one[:m.start()]
        if re.search(r"\b(?:phase|ph|block|sector|askari)$", head, re.I) and re.match(r"\s*[-#]?\d", m.group()):
            continue                                  # "DHA Phase 8" is part of the name
        if len(re.findall(r"[A-Za-z]", re.sub(r"\bIBG\b", "", head))) >= 3:
            one = head
            break
    if len(one) > 60:
        one = one[:61].rsplit(" ", 1)[0]
    while _LOOSE.search(one):
        one = _LOOSE.sub("", one)
    return one


def _branch_label(r):
    """The branch / department name for the summary: the branch record's name, but when that is only the customer's own name ('Bank Islami Ltd' on every branch)
    the name in the invoice's Deliver-to is better: its first line, or the start of it when name and address are on one line. The customer's name only when there is nothing else."""
    cname = _squash(r["cname"]).lower()
    bname = (r["bname"] or "").strip()
    if bname and _squash(bname).lower() != cname:
        return bname
    lines = [l for l in (_squash(l) for l in (r["deliver_to"] or "").splitlines()) if l]
    if len(lines) > 1 and lines[0].lower() == cname:             # the bank's name alone on the first line: the branch comes after it
        lines = lines[1:]
    elif len(lines) > 1 and len(lines[0]) <= 60:
        return lines[0]
    return branch_from_line(" ".join(lines), r["cname"]) or bname


# ---- collecting the data ------------------------------------------------------------------------------
def collect(ids):
    """One dict per invoice (in invoice date / number order) with everything the pages need."""
    marks = ",".join("?" * len(ids))
    rows = q(f"""SELECT i.*, c.name AS cname, c.address AS caddress, c.phone AS cphone, c.whatsapp AS cwa, c.contact AS ccontact,
                 d.dc_no AS hbl_dc, d.req AS hbl_req, d.cc AS hbl_cc, d.loc AS hbl_loc, d.person AS hbl_person, d.phone AS hbl_phone,
                 b.name AS bname, b.code AS bcode, b.address AS baddress, b.phone AS bphone, b.region AS bregion, b.city AS bcity, b.branch_type AS bbtype
                 FROM invoices i JOIN customers c ON c.id = i.customer_id LEFT JOIN hbl_dcs d ON d.invoice_id = i.id
                 LEFT JOIN customer_branches b ON b.id = i.branch_id WHERE i.id IN ({marks}) ORDER BY i.date, i.number""", list(ids))
    out = []
    for r in rows:
        lines = q("""SELECT l.*, COALESCE((SELECT cp.cost_code FROM customer_prices cp WHERE cp.customer_id = ? AND cp.item_id = l.item_id), it.hbl_code, '') AS hcode FROM invoice_lines l LEFT JOIN items it ON it.id = l.item_id
                     WHERE l.invoice_id = ? AND l.kind != 'subtotal' ORDER BY l.sort""", (r["customer_id"], r["id"]))
        dcn = docdata.dc_names(lines, r["customer_id"])
        lines = [dict(l, dcname=docdata.dc_text(dcn, l)) for l in lines]
        rate = r["tax_rate"] or 0
        addr = (r["deliver_to"] or "").strip() or r["hbl_loc"] or " ".join(v for v in (r["bname"], r["baddress"]) if v) or r["caddress"] or ""
        out.append({"inv": r, "btype": (r["branch_type"] or r["bbtype"] or ""), "lines": lines, "dc": r["hbl_dc"] or r["old_dc"] or r["number"], "req": r["hbl_req"] or r["ref_no"] or "",
                    "cc": r["hbl_cc"] or r["branch_code"] or r["bcode"] or "", "loc": r["hbl_loc"] or _branch_label(r), "addr": addr, "po": r["po_no"] or "", "tax_rate": rate,
                    "taxable": r["subtotal"] if r["tax"] else 0, "nontax": 0 if r["tax"] else r["subtotal"],
                    "person": r["contact_person"] or r["hbl_person"] or r["ccontact"] or "",
                    "phone": r["contact_phone"] or r["hbl_phone"] or r["bphone"] or r["cphone"] or r["cwa"] or ""})
    return out


# ---- drawing helpers -------------------------------------------------------------------------------------
INK = colors.HexColor("#0f172a")
SOFT = colors.HexColor("#475569")


def _mix(c, k):
    """The colour c blended with white; k = how much white (0..1)."""
    return colors.Color(c.red + (1 - c.red) * k, c.green + (1 - c.green) * k, c.blue + (1 - c.blue) * k)


class Doc:
    def __init__(self, path_or_buf, s, imgs, page=A4, label=""):
        self.c = canvas.Canvas(path_or_buf, pagesize=page)
        self.s, self.imgs, self.pw, self.ph = s, imgs or {}, page[0], page[1]
        self.pages = 0
        self.label = label
        try:
            self.accent = colors.HexColor((s.get("company_color") or "#1d4ed8").strip())
        except Exception:  # noqa: BLE001
            self.accent = colors.HexColor("#1d4ed8")
        self.tint = _mix(self.accent, 0.90)
        self.tint2 = _mix(self.accent, 0.96)

    def y(self, mm_top):
        return self.ph - mm_top * mm

    def text(self, x, ytop, t, font="Helvetica", size=9, align="l", under=False, color=None):
        c = self.c
        c.setFont(font, size)
        c.setFillColor(color or INK)
        base = self.y(ytop) - size * 0.8
        t = str(t or "")
        w = c.stringWidth(t, font, size)
        xx = x * mm if align == "l" else (x * mm - w / 2 if align == "c" else x * mm - w)
        c.drawString(xx, base, t)
        if under and t:
            c.setStrokeColor(color or INK)
            c.setLineWidth(0.6)
            c.line(xx, base - 1.2, xx + w, base - 1.2)
        c.setFillColor(INK)
        return w

    def hline(self, x1, x2, ytop, width=0.8, color=None):
        self.c.setStrokeColor(color or INK)
        self.c.setLineWidth(width)
        self.c.line(x1 * mm, self.y(ytop), x2 * mm, self.y(ytop))
        self.c.setStrokeColor(INK)

    def rect(self, x, ytop, w, h, fill=None, stroke=None, width=0.6, radius=0):
        c = self.c
        c.saveState()
        if fill is not None:
            c.setFillColor(fill)
        if stroke is not None:
            c.setStrokeColor(stroke)
            c.setLineWidth(width)
        if radius:
            c.roundRect(x * mm, self.y(ytop + h), w * mm, h * mm, radius * mm, stroke=1 if stroke is not None else 0, fill=1 if fill is not None else 0)
        else:
            c.rect(x * mm, self.y(ytop + h), w * mm, h * mm, stroke=1 if stroke is not None else 0, fill=1 if fill is not None else 0)
        c.restoreState()

    # ---- page parts
    def topbar(self):
        self.rect(0, 0, 210, 5, fill=self.accent)
        if self.label:
            self.text(LM, 0.9, self.label, "Helvetica-Bold", 7, "l", color=colors.white)

    def header(self, title, number="", date="", qr=None):
        """Coloured top bar, logo + company on the left, title / number / date and the QR code on the right."""
        s, c = self.s, self.c
        from . import tfpdf
        if tfpdf.on(s):                       # the Three Flowers letterhead on the summary pages too
            tfpdf.draw_head(c, s, title, LM, RM, images=self.imgs)
            for n, ln in enumerate(v for v in (self.label, f"Date: {date}" if date else "") if v):
                self.text(LM + 42, 24 + n * 4.5, ln, "Inter-Bold", 8)
            return
        self.topbar()
        x0 = LM
        logo = self.imgs.get("logo")
        if logo and os.path.exists(logo):
            try:
                iw, ih = ImageReader(logo).getSize()
                w, h = 24 * mm, 24 * mm * ih / iw
                if h > 22 * mm:
                    w, h = 22 * mm * iw / ih, 22 * mm
                c.drawImage(logo, LM * mm, self.y(9) - h, w, h, mask="auto", preserveAspectRatio=True)
                x0 = LM + 28
            except Exception:  # noqa: BLE001
                pass
        name = (s.get("company_name") or "").upper()
        size = 18
        while size > 11 and c.stringWidth(name, "Times-Bold", size) > 92 * mm:
            size -= 1
        self.text(x0, 9, name, "Times-Bold", size, color=INK)
        ay = 17.5
        for ln in simpleSplit(s.get("company_address") or "", "Helvetica-Bold", 7, 92 * mm)[:2]:
            self.text(x0, ay, ln, "Helvetica-Bold", 7, color=SOFT)
            ay += 3.4
        ids = "   ".join(v for v in (f"N.T.N. {s['company_tax_no']}" if s.get("company_tax_no") else "", f"G.S.T.# {s['company_gst_no']}" if s.get("company_gst_no") else "") if v)
        if ids:
            self.text(x0, ay + 0.6, ids, "Helvetica-Bold", 6.8, color=self.accent)
            ay += 3.8
        contacts = "  ·  ".join(v for v in (s.get("company_phone"), s.get("company_email"), s.get("company_website")) if v)
        if contacts:
            self.text(x0, ay + 0.6, contacts, "Helvetica", 6.8, color=SOFT)
        right = RM
        if qr:
            self.qr(RM - 25, 8, 25, qr)
            right = RM - 28
        # the title never runs into the company name: it shrinks to the room that is left (the delivery memo is also smaller by choice)
        tsize = 14 if "MEMO" in title.upper() else 19
        room = right - (x0 + c.stringWidth(name, "Times-Bold", size) / mm + 8)
        while tsize > 9 and c.stringWidth(title, "Helvetica-Bold", tsize) / mm > room:
            tsize -= 0.5
        self.text(right, 9.5, title, "Helvetica-Bold", tsize, "r", color=self.accent)
        if date:                              # the date goes on the left, in bold, above the line (not next to the QR code)
            self.text(LM, 34.2, "Date:", "Helvetica", 9, color=SOFT)
            self.text(LM + 9, 33.8, date, "Helvetica-Bold", 10.5)
        self.hline(LM, RM, 39, 1.2, self.accent)

    def qr(self, xmm, ytop, size_mm, url, caption=""):
        """A QR code (what phase is this invoice in?) with the invoice number under it."""
        try:
            self.rect(xmm - 1.2, ytop - 1.2, size_mm + 2.4, size_mm + 2.4, fill=colors.white, stroke=self.accent, width=0.6, radius=1.2)
            w = QrCodeWidget(url, barLevel="M", barBorder=0)
            b = w.getBounds()
            d = Drawing(size_mm * mm, size_mm * mm, transform=[size_mm * mm / (b[2] - b[0]), 0, 0, size_mm * mm / (b[3] - b[1]), 0, 0])
            d.add(w)
            renderPDF.draw(d, self.c, xmm * mm, self.y(ytop + size_mm))
        except Exception:  # noqa: BLE001 - a missing QR must never stop a bill from printing
            return
        if caption:
            self.text(xmm + size_mm / 2, ytop + size_mm + 1.8, caption, "Helvetica-Bold", 6.5, "c", color=self.accent)

    def party(self, ytop, label, name, addr, phone="", person="", width=112, height=None, draw=True):
        """Light coloured box: who it is for, the complete address, contact number and the person's name. Returns its height
        (height= makes it that tall, draw=False only measures)."""
        lines = simpleSplit(addr or "", "Helvetica-Bold", 8.6, (width - 8) * mm)[:3]
        h = 5.5 + 5.6 + len(lines) * 4.1 + (4.3 if person else 0) + (4.3 if phone else 0) + 2.2
        if not draw:
            return h
        h = max(h, height or 0)
        self.rect(LM, ytop, width, h, fill=self.tint2, stroke=self.accent, width=0.6, radius=1.8)
        self.text(LM + 3.5, ytop + 2, label, "Helvetica-Bold", 6.5, color=self.accent)
        y = ytop + 5.6
        self.text(LM + 3.5, y, name, "Helvetica-Bold", 11)
        y += 5.4
        for ln in lines:
            self.text(LM + 3.5, y, ln, "Helvetica-Bold", 8.6)
            y += 4.1
        if person:
            self.text(LM + 3.5, y, "Contact person:", "Helvetica", 8, color=SOFT)
            self.text(LM + 26, y, str(person).upper(), "Helvetica-Bold", 8.8)
            y += 4.3
        if phone:
            self.text(LM + 3.5, y, "Contact no:", "Helvetica", 8, color=SOFT)
            self.text(LM + 26, y, str(phone), "Helvetica-Bold", 8.8)
        return h

    def keybox(self, ytop, rows, x=None, width=None, bold_first=False, height=None):
        """The key box (INVOICE #, DC #, PO # ...): coloured labels, bold values, cell lines. Returns its height (height= stretches the rows)."""
        x = (LM + 116) if x is None else x
        width = (RM - x) if width is None else width
        h = max(5.3 * len(rows), height or 0)
        rh = h / len(rows)
        self.rect(x, ytop, width, h, fill=colors.white, stroke=self.accent, width=0.8, radius=1.2)
        for n, (k, v) in enumerate(rows):
            yy = ytop + n * rh
            if n % 2 == 0:
                self.rect(x + 0.4, yy + 0.4, width - 0.8, rh - 0.8, fill=self.tint2)
            self.text(x + 2.5, yy + 1.35, k, "Helvetica-Bold", 7, color=self.accent)
            self.text(x + width - 2.5, yy + 1.0, v, "Helvetica-Bold", 10.5 if (bold_first and n == 0) else 9, "r")
            if n:
                self.hline(x, x + width, yy, 0.3, _mix(self.accent, 0.6))
        return h

    def footer(self, n, total):
        self.hline(LM, RM, 283, 0.8, self.accent)
        co = "  ·  ".join(v for v in ((self.s.get("company_name") or ""), self.s.get("company_phone") or "") if v)
        self.text(LM, 284.5, co, "Helvetica", 6.8, color=SOFT)
        self.text(RM, 284.5, f"Page {n} of {total}", "Helvetica-Bold", 7.5, "r", color=self.accent)

    def table(self, ytop, widths_pct, head, rows, aligns, fonts=(7.5, 8), bold_cols=(), total_row=None, bold_rows=()):
        """Coloured header, light zebra rows and Excel-like cell lines. Returns the next y (mm)."""
        cw = [(RM - LM) * mm * p / sum(widths_pct) for p in widths_pct]
        hs = ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=fonts[0], leading=fonts[0] * 1.15, alignment=1, textColor=colors.white)
        data = [[Paragraph(escape(h).replace("\n", "<br/>"), hs) for h in head]]
        for ri, r in enumerate(rows):
            row = []
            for i, v in enumerate(r):
                st = ParagraphStyle("b", fontName="Helvetica-Bold" if (i in bold_cols or ri in bold_rows) else "Helvetica", fontSize=fonts[1], leading=fonts[1] * 1.15,
                                    alignment={"l": 0, "c": 1, "r": 2}[aligns[i]], textColor=INK)
                row.append(Paragraph(escape(str(v)).replace("\n", "<br/>"), st))
            data.append(row)
        t = Table(data, colWidths=cw, repeatRows=1)
        t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#7b8494")), ("BACKGROUND", (0, 0), (-1, 0), self.accent)] + [("BACKGROUND", (0, k + 1), (-1, k + 1), self.tint) for k in bold_rows] + [
                               ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, self.tint2]), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                               ("TOPPADDING", (0, 0), (-1, -1), 2.2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2),
                               ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3)]))
        tw, th = t.wrapOn(self.c, (RM - LM) * mm, 400 * mm)
        t.drawOn(self.c, LM * mm, self.y(ytop) - th)
        return ytop + th / mm

    def box5(self, ytop, taxable, nontax, ex, gst, net, width_pct=55):
        """The totals box at the end of the page; the NET AMOUNT row is filled with the company colour."""
        w = (RM - LM) * width_pct / 100
        x0 = RM - w
        rows = [("SUB TOTAL (TAX ITEMS)", fmt(taxable)), ("SUB TOTAL (NON TAX ITEMS)", fmt(nontax) if nontax else "-"),
                ("TOTAL VALUE (EXCLUDING TAX)", fmt(ex)), ("ADD: ( TOTAL TAX AMOUNT )", fmt(gst))]
        rh = 4.6
        h = rh * 4 + 7.2
        self.rect(x0, ytop, w, h, fill=colors.white, stroke=self.accent, width=1.1, radius=1.5)
        y = ytop + 0.9
        for n, (k, v) in enumerate(rows):
            if n % 2 == 1:
                self.rect(x0 + 0.3, y - 0.6, w - 0.6, rh, fill=self.tint2)
            self.text(x0 + 2.5, y, k, "Helvetica-Bold", 8)
            self.text(RM - 2.5, y, v, "Helvetica-Bold", 8.4, "r")
            y += rh
        self.rect(x0, ytop + h - 7.2 + 0.4, w, 6.8, fill=self.accent)
        self.text(x0 + 2.5, ytop + h - 5.6, "NET AMOUNT (TOTAL INCL. TAX)", "Helvetica-Bold", 8.8, color=colors.white)
        self.text(RM - 2.5, ytop + h - 5.8, fmt(net), "Helvetica-Bold", 10.5, "r", color=colors.white)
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
def _po_for_bill(doc, d):
    """The non-GST firm keeps the PO number off its bills (it is printed on the delivery challan only)."""
    return d["po"] if doc.s.get("company_gst") == "1" else ""


def _after_info(doc, ytop, left_h, right_h):
    return ytop + max(left_h, right_h) + 4


def _layout_for(doc, company_id, kind):
    """The company's own HBL pack header (designed in Admin > Print designer), or None for the built-in look."""
    cache = doc.__dict__.setdefault("_lay", {})
    key = (company_id, kind)
    if key not in cache:
        lay = None
        row = q("SELECT layout FROM print_layouts WHERE doc = ? AND active = 1 AND (company_id = ? OR company_id IS NULL) ORDER BY company_id IS NULL, id DESC LIMIT 1", (kind, company_id), one=True)
        if row:
            try:
                lay = json.loads(row["layout"])
            except ValueError:
                lay = None
            if not (isinstance(lay, dict) and lay.get("engine") == "pack" and lay.get("elements")):
                lay = None
        cache[key] = lay
    return cache[key]


def _custom_head(doc, kind, d, pn, title, shown_no, qrval):
    """Draws the company's designed header; returns where the items table starts, or None when the built-in header is used."""
    inv = d["inv"]
    lay = _layout_for(doc, inv["company_id"], kind)
    if not lay:
        return None
    from .docdata import _co_fields, pack_fields
    from .layout_pdf import Renderer
    logo = doc.imgs.get("logo")
    f = {**_co_fields(doc.s), "title": title, "number": str(shown_no), "date": _dmy(inv["date"]),
         **pack_fields("invoice" if kind == "invoice" else "dc", doc.s, cname=inv["cname"], addr=d["addr"], person=d["person"], phone=d["phone"], dc_no=d["dc"],
                       inv_no=inv["number"], po=(_po_for_bill(doc, d) if kind == "invoice" else d["po"]), req=d["req"], cc=d["cc"], qr=qrval, has_logo=bool(logo and os.path.exists(logo)))}
    r = Renderer.over(doc.c, (doc.pw, doc.ph), {"images": doc.imgs, "accent": doc.s.get("company_color") or "#1d4ed8"}, f)
    for e in sorted((e for e in lay["elements"] if not e.get("hidden")), key=lambda e: int(e.get("z") or 0)):
        if pn > 1 and float(e.get("y") or 0) + float(e.get("h") or 0) > 42:         # continuation pages repeat only the top strip, the party and key boxes are on page 1
            continue
        r.draw_el(e)
    return float(lay.get("body_top") or 76) if pn == 1 else 44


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
    top = 76
    pages = _pack(rh, 232 - top - hh, 280 - 44 - hh, 8)
    url = qr_value(inv["company_id"], inv["number"], inv["number"])
    for pn, idx in enumerate(pages, 1):
        ystart = _custom_head(doc, "invoice", d, pn, "INVOICE", inv["number"], url)
        if ystart is None:
            doc.header("INVOICE", inv["number"], _dmy(inv["date"]), url)
            keys = [("INVOICE #", inv["number"]), ("DC #", d["dc"]), ("PO #", _po_for_bill(doc, d)), ("REQ #", d["req"]), ("BR. CODE #", d["cc"])]
            hh_ = max(doc.party(43, "", inv["cname"], d["addr"], d["phone"], d["person"], draw=False), 5.3 * len(keys))      # both boxes the same height
            lh = doc.party(43, "BILL TO  (M/S)", inv["cname"], d["addr"], d["phone"], d["person"], height=hh_)
            rh_ = doc.keybox(43, keys, height=hh_)
            ystart = _after_info(doc, 43, lh, rh_) if pn == 1 else 44
        y = doc.table(ystart, widths, head, [rows[i] for i in idx], ["c", "l", "c", "c", "c", "c", "c", "c"], bold_cols=(0,))
        if pn == len(pages):
            ex, gst, net = inv["subtotal"], inv["tax"], inv["total"]
            cx = centers(widths)
            doc.text(cx[4], y + 1.5, money(ex), "Helvetica-Bold", 8, "c")
            doc.text(cx[6], y + 1.5, money(gst), "Helvetica-Bold", 8, "c")
            doc.text(cx[7], y + 1.5, money(net), "Helvetica-Bold", 8, "c")
            doc.box5(max(y + 8, 240), d["taxable"], d["nontax"], ex, gst, net)          # the totals box sits at the end of the page
        doc.footer(pn, len(pages))
        doc.c.showPage()
        doc.pages += 1


def quote_pages(doc, qt, lines):
    """A quotation in the same look as the invoice: header, customer box + key box, the same item table and the totals box."""
    rate = (qt["tax_rate"] or 0) if qt["tax"] else 0
    rows = []
    for l in lines:
        am = l["amount"] or 0
        t = rnd(am * rate / 100) if rate else 0
        rows.append(["" if l["qty"] is None else f"{l['qty']:g}", (l["description"] or l["code"] or ""), l["unit"] or "",
                     f"{l['rate'] / 100:.2f}" if l["rate"] else "", money(am), f"{rate:g}%", money(t), money(am + t)])
    widths = [9, 42, 7, 9, 12, 7, 10, 13]
    head = ["DENO", "NAME OF ITEMS", "UNIT", "PRICE", "AMOUNT\nEXCL S.Tax", "TAX %", "TAX VALUE", "TOTAL AMOUNT\nINCLS TAX"]
    hh, rh = _row_heights(doc, widths, head, rows, ["c"] * 8)
    # terms and notes go under the table on the last page, so that page keeps room for them
    extra = []
    for label, txt in (("TERMS & CONDITIONS", qt["terms"]), ("NOTES", qt["notes"])):
        if (txt or "").strip():
            extra.append((label, [ln for part in str(txt).splitlines() for ln in (simpleSplit(part, "Helvetica", 8, (RM - LM - 4) * mm) or [""])][:12]))
    extra_h = sum(5 + 3.6 * len(ls) for _, ls in extra)
    subject = (qt["subject"] or "").strip()
    top = 76 + (7 if subject else 0)
    pages = _pack(rh, 232 - top - hh - extra_h, 280 - 44 - hh, 8 + extra_h)
    party = qt["party"] or ""
    for pn, idx in enumerate(pages, 1):
        doc.header("QUOTATION", qt["number"], _dmy(qt["date"]))
        if pn == 1:
            keys = [("QUOTATION #", qt["number"]), ("VALID UNTIL", _dmy(qt["valid_until"]) if qt["valid_until"] else "")]
            hh_ = max(doc.party(43, "", party, qt["addr"], qt["phone"], draw=False), 5.3 * len(keys))
            lh = doc.party(43, "QUOTATION FOR  (M/S)", party, qt["addr"], qt["phone"], height=hh_)
            rh_ = doc.keybox(43, keys, height=hh_, bold_first=True)
            ystart = _after_info(doc, 43, lh, rh_)
            if subject:
                doc.text(LM, ystart, "Subject:", "Helvetica", 9, color=SOFT)
                doc.text(LM + 14, ystart - 0.2, subject[:110], "Helvetica-Bold", 9.5)
                ystart += 7
        else:
            ystart = 44
        y = doc.table(ystart, widths, head, [rows[i] for i in idx], ["c", "l", "c", "c", "c", "c", "c", "c"], bold_cols=(0,))
        if pn == len(pages):
            ex, gst, net = qt["subtotal"], qt["tax"], qt["total"]
            cx = centers(widths)
            doc.text(cx[4], y + 1.5, money(ex), "Helvetica-Bold", 8, "c")
            doc.text(cx[6], y + 1.5, money(gst), "Helvetica-Bold", 8, "c")
            doc.text(cx[7], y + 1.5, money(net), "Helvetica-Bold", 8, "c")
            ty = y + 8
            for label, ls in extra:
                doc.text(LM, ty, label, "Helvetica-Bold", 7.5, color=doc.accent)
                ty += 4.2
                for ln in ls:
                    doc.text(LM + 1, ty, ln, "Helvetica", 8)
                    ty += 3.6
                ty += 0.8
            taxable, nontax = (ex, 0) if gst else (0, ex)
            by = doc.box5(max(ty + 2, 240), taxable, nontax, ex, gst, net)
            doc.text(LM, min(by + 2, 279), "This is a quotation, not an invoice. Prices are valid until the date shown.", "Helvetica", 7, color=SOFT)
        doc.footer(pn, len(pages))
        doc.c.showPage()
        doc.pages += 1


def build_quote(qt, lines, s, imgs):
    """The quotation PDF (bytes) in the invoice look."""
    buf = io.BytesIO()
    doc = Doc(buf, s, imgs)
    quote_pages(doc, qt, lines)
    doc.c.save()
    return buf.getvalue()


def dc_pages(doc, d):
    inv = d["inv"]
    rows = [[f"{l['qty']:g}" if l["qty"] is not None else "", l["unit"] or "", (l["dcname"] or l["description"] or ""), l["hcode"] or ""] for l in d["lines"] if l["percent"] is None]       # the DC name typed for the item (Items > DC name) wins
    widths, head = [9, 9, 60, 22], ["DENO", "UNIT", "NAME OF ITEMS", "EXP CODE"]
    hh, rh = _row_heights(doc, widths, head, rows, ["c"] * 4)
    top = 76
    pages = _pack(rh, 262 - top - hh, 262 - 44 - hh, 0)
    url = qr_value(inv["company_id"], inv["number"], d["dc"])
    for pn, idx in enumerate(pages, 1):
        ystart = _custom_head(doc, "dc", d, pn, "DELIVERY MEMO", d["dc"], url)
        if ystart is None:
            doc.header("DELIVERY MEMO", d["dc"], _dmy(inv["date"]), url)
            keys = [("DC #", d["dc"]), ("INVOICE #", inv["number"]), ("PO NO", d["po"]), ("PR NO", d["req"]), ("BRANCH / COST CODE", d["cc"])]
            hh_ = max(doc.party(43, "", inv["cname"], d["addr"], d["phone"], d["person"], draw=False), 5.3 * len(keys))
            lh = doc.party(43, "DELIVER TO  (M/S)", inv["cname"], d["addr"], d["phone"], d["person"], height=hh_)
            rh_ = doc.keybox(43, keys, height=hh_)
            ystart = _after_info(doc, 48, lh, rh_) if pn == 1 else 44
        doc.table(ystart, widths, head, [rows[i] for i in idx], ["c", "c", "l", "l"], bold_cols=(0, 2, 3))
        for lab, x0, wline in (("COURIER ID", LM, 40), ("Parcel Count", 82, 24), ("Dispatch Date", 148, 36)):
            doc.text(x0, 268, lab, "Helvetica-Bold", 7.5, color=doc.accent)
            doc.hline(x0 + doc.c.stringWidth(lab, "Helvetica-Bold", 7.5) / mm + 1.5, x0 + doc.c.stringWidth(lab, "Helvetica-Bold", 7.5) / mm + 1.5 + wline, 271.5, 0.6)
        doc.footer(pn, len(pages))
        doc.c.showPage()
        doc.pages += 1


def _names(items):
    return sorted({d["inv"]["cname"] for d in items})


def _doc_date(items, no=""):
    """The date printed on a summary: the date saved on that summary (editable on the Summaries page), else the first invoice's date."""
    try:
        if str(no).strip().isdigit() and items:
            r = q("SELECT date FROM bill_summaries WHERE company_id = ? AND number = ?", (items[0]["inv"]["company_id"], int(no)), one=True)
            if r and r["date"]:
                return _dmy(r["date"])
    except Exception:  # noqa: BLE001
        pass
    return _dmy(items[0]["inv"]["date"])


def summary_rows(items):
    """The table of the Summary page, one row per invoice: [sr, cost code, dc, invoice, req, po, branch, exempt, excl, gst, net] as numbers/text (paisa as money())."""
    return [[n, d["cc"], d["dc"], d["inv"]["number"], d["req"], d["po"], d["loc"] or d["inv"]["cname"], d["nontax"], d["inv"]["subtotal"], d["inv"]["tax"], d["inv"]["total"]]
            for n, d in enumerate(items, 1)]


def merged_items(items):
    """The Item Summary page's lines: every item added up over the invoices (same item, unit and price together)."""
    merged = OrderedDict()
    for d in items:
        rate = d["tax_rate"] if d["inv"]["tax"] else 0
        for l in d["lines"]:
            if l["percent"] is not None:
                key = ("", "Discount", "", 0, rate)
            else:
                key = (l["hcode"] or "", l["description"] or "", l["unit"] or "", l["rate"], rate)
            m = merged.setdefault(key, {"code": key[0], "name": key[1], "unit": key[2], "price": key[3], "rate": key[4], "qty": 0.0, "amt": 0})
            m["qty"] += l["qty"] or 0
            m["amt"] += l["amount"]
    return sorted(merged.values(), key=lambda a: (a["name"] == "Discount", a["code"], a["name"]))


def summary_pages(doc, items, title_no=""):
    rows = [[n, d["cc"], d["dc"], d["inv"]["number"], d["req"], d["po"], d["loc"] or d["inv"]["cname"], money(d["nontax"]), money(d["inv"]["subtotal"]), money(d["inv"]["tax"]), money(d["inv"]["total"])]
            for n, d in enumerate(items, 1)]
    bold = set()
    g = [sum(d["inv"]["subtotal"] for d in items), sum(d["inv"]["tax"] for d in items), sum(d["inv"]["total"] for d in items), sum(d["nontax"] for d in items)]
    widths = [4, 6, 6.5, 8, 7, 10, 24, 9, 9, 8.5, 9.5]
    if all(len(str(r[5])) <= 7 for r in rows):        # short PO numbers: their spare room goes to the branch name, fewer names need two lines
        widths[5], widths[6] = 6.5, 27.5
    head = ["SR.\nNO.", "BR. /\nCOST\nCODE", "DC NO.", "INVOICE\nNO.", "RQ. NO.", "P.O NO.", "BRANCH NAME / DEPARTMENT", "EXEMPTED\nAMOUNT", "AMOUNT\nWITHOUT\nGST", "GST\nAMOUNT", "NET\nAMOUNT"]
    aligns = ["c", "c", "c", "c", "c", "c", "l", "c", "c", "c", "c"]
    hh, rh = _row_heights(doc, widths, head, rows, ["c"] * len(widths), fonts=(6.5, 8))
    pages = _pack(rh, 280 - 72 - hh, 280 - 44 - hh, 10)
    names = _names(items)
    kinds = sorted({d.get("btype") for d in items if d.get("btype")})
    pos = ", ".join(sorted({d["po"] for d in items if d["po"]}))
    for pn, idx in enumerate(pages, 1):
        doc.header("SUMMARY", title_no, _doc_date(items, title_no))
        doc.rect(LM, 43, 112, 16, fill=doc.tint2, stroke=doc.accent, width=0.6, radius=1.8)
        doc.text(LM + 3.5, 45, "SUMMARY FOR  (M/S)", "Helvetica-Bold", 6.5, color=doc.accent)
        doc.text(LM + 3.5, 49.5, names[0] if len(names) == 1 else "ALL CUSTOMERS", "Helvetica-Bold", 11)
        doc.keybox(43, [("SUMMARY NO", title_no)] + ([("TYPE", kinds[0].upper() if len(kinds) == 1 else "MIXED")] if kinds else []) + [("INVOICES", len(items))], width=70, height=16)
        y = doc.table(63 if pn == 1 else 44, widths, head, [rows[i] for i in idx], aligns, fonts=(6.5, 8), bold_rows={k for k, i in enumerate(idx) if i in bold})
        if pn == len(pages):
            cx = centers(widths)
            doc.rect(LM, y + 1.5, RM - LM, 6.5, fill=doc.tint, stroke=doc.accent, width=0.6)
            doc.text(cx[7] - (RM - LM) * widths[7] / sum(widths) / 2 - 2, y + 3.0, "GRAND TOTAL", "Helvetica-Bold", 8.5, "r", color=doc.accent)
            for k, v in ((7, g[3]), (8, g[0]), (9, g[1]), (10, g[2])):
                doc.text(cx[k], y + 3.0, money(v), "Helvetica-Bold", 8.5, "c")
        doc.footer(pn, len(pages))
        doc.c.showPage()
        doc.pages += 1


def receiving_pages(doc, items, no):
    """The receiving page: a list of the bills handed over, to be signed and stamped. Every bill on it is separate, with its own undertaking."""
    rows = [[n, d["cc"], d["dc"], d["inv"]["number"], d["req"], d["po"], d["loc"] or d["inv"]["cname"], money(d["inv"]["subtotal"]), money(d["inv"]["tax"]), money(d["inv"]["total"])]
            for n, d in enumerate(items, 1)]
    widths = [4, 6, 7.5, 8, 9, 10, 29, 10, 9, 10.5]
    head = ["SR.\nNO.", "BR.\nCODE", "DC NO.", "INVOICE\nNO.", "RQ. NO.", "P.O NO.", "BRANCH NAME / DEPARTMENT", "AMOUNT\nWITHOUT\nGST", "GST\nAMOUNT", "NET\nAMOUNT"]
    hh, rh = _row_heights(doc, widths, head, rows, ["c"] * len(widths), fonts=(6.5, 8))
    pages = _pack(rh, 280 - 72 - hh, 280 - 44 - hh, 62)
    names = _names(items)
    for pn, idx in enumerate(pages, 1):
        doc.header("BILLS RECEIVING", no, _doc_date(items, no))
        doc.rect(LM, 43, 112, 16, fill=doc.tint2, stroke=doc.accent, width=0.6, radius=1.8)
        doc.text(LM + 3.5, 45, "BILLS HANDED OVER TO  (M/S)", "Helvetica-Bold", 6.5, color=doc.accent)
        doc.text(LM + 3.5, 49.5, names[0] if len(names) == 1 else "ALL CUSTOMERS", "Helvetica-Bold", 11)
        doc.keybox(43, [("RECEIVING NO", no), ("BILLS", len(items))], width=70, height=16)
        y = doc.table(63 if pn == 1 else 44, widths, head, [rows[i] for i in idx], ["c"] * 6 + ["l"] + ["c"] * 3, fonts=(6.5, 8))
        if pn == len(pages):
            cx = centers(widths)
            doc.rect(LM, y + 1.5, RM - LM, 6.5, fill=doc.tint, stroke=doc.accent, width=0.6)
            doc.text(cx[6], y + 3.0, f"TOTAL OF {len(items)} BILLS", "Helvetica-Bold", 8.5, "c", color=doc.accent)
            for k, v in ((7, "subtotal"), (8, "tax"), (9, "total")):
                doc.text(cx[k], y + 3.0, money(sum(d["inv"][v] for d in items)), "Helvetica-Bold", 8.5, "c")
            y += 13
            doc.text(LM, y, "This page is only for receiving. Every bill is separate and has its own undertaking.", "Helvetica-Bold", 8.5)
            doc.text(LM, y + 4.6, "Please pay each bill by its own invoice number.", "Helvetica", 8.5)
            y += 12
            doc.rect(LM, y, RM - LM, 34, stroke=doc.accent, width=0.8, radius=1.8)
            doc.text(LM + 3.5, y + 2.5, "RECEIVED BY", "Helvetica-Bold", 8, color=doc.accent)
            for k, lab in enumerate(("Name", "Signature", "Date")):
                doc.text(LM + 3.5, y + 10.5 + k * 8, lab, "Helvetica", 9)
                doc.hline(LM + 24, LM + 95, y + 14 + k * 8, 0.5, doc.accent)
            doc.text(RM - 40, y + 2.5, "STAMP", "Helvetica-Bold", 8, "c", color=doc.accent)
        doc.footer(pn, len(pages))
        doc.c.showPage()
        doc.pages += 1


def item_pages(doc, items, ref=""):
    its = merged_items(items)
    rows = []
    tx, nt, gs = sum(d["taxable"] for d in items), sum(d["nontax"] for d in items), sum(d["inv"]["tax"] for d in items)       # exactly the invoices' own totals
    for a in its:
        t = rnd(a["amt"] * a["rate"] / 100)
        rows.append([f"{a['qty']:g}" if a["qty"] else "", a["name"] + (f"\n{a['code']}" if a["code"] else ""), a["unit"], f"{a['price'] / 100:.2f}" if a["price"] else "",
                     money(a["amt"]), f"{a['rate']:g}%", money(t), money(a["amt"] + t)])
    widths = [7, 50, 8, 10, 12, 8, 11, 14]
    head = ["DENO", "NAME OF ITEMS", "UNIT", "PRICE", "AMOUNT\nEXCL S.Tax", "TAX %", "TAX VALUE", "TOTAL\nAMOUNT INCLS\nTAX"]
    hh, rh = _row_heights(doc, widths, head, rows, ["c"] * 8)
    pages = _pack(rh, 232 - 68 - hh, 280 - 44 - hh, 8)
    names = _names(items)
    for pn, idx in enumerate(pages, 1):
        doc.header("ITEM SUMMARY", ref, _doc_date(items, ref))
        doc.rect(LM, 43, 112, 16, fill=doc.tint2, stroke=doc.accent, width=0.6, radius=1.8)
        doc.text(LM + 3.5, 45, "ITEM SUMMARY FOR  (M/S)", "Helvetica-Bold", 6.5, color=doc.accent)
        doc.text(LM + 3.5, 50, names[0] if len(names) == 1 else "ALL CUSTOMERS", "Helvetica-Bold", 11)
        pos = {d["po"] for d in items}                                        # one PO shared by every invoice shows that PO; different POs show MULTIPLE
        doc.keybox(43, [("ITEM SUMMARY #", ref)] + ([("PO #", next(iter(pos)) if len(pos) == 1 else "MULTIPLE")] if len(pos) > 1 or next(iter(pos), "") else []) + [("INVOICES", len(items))], width=70, height=16)   # a PO number only when the summary has one PO
        y = doc.table(63 if pn == 1 else 44, widths, head, [rows[i] for i in idx], ["c", "l", "c", "c", "c", "c", "c", "c"], bold_cols=(0,))
        if pn == len(pages):
            cx = centers(widths)
            doc.text(cx[3], y + 1.5, "TOTAL", "Helvetica-Bold", 8.5, "c", color=doc.accent)
            doc.text(cx[4], y + 1.5, money(tx + nt), "Helvetica-Bold", 8.5, "c")
            doc.text(cx[6], y + 1.5, money(gs), "Helvetica-Bold", 8.5, "c")
            doc.text(cx[7], y + 1.5, money(tx + nt + gs), "Helvetica-Bold", 8.5, "c")
            doc.box5(max(y + 8, 240), tx, nt, tx + nt, gs, tx + nt + gs, 55)
        doc.footer(pn, len(pages))
        doc.c.showPage()
        doc.pages += 1


def undertaking_page(doc, items, summary_no, gst_label, to=("Habib Bank Limited,", "Pakistan."), po="", date_no=None):
    """The undertaking letter (no withholding tax: the tax was collected at import), for HBL's summary or for one bill of another customer."""
    total = sum(d["inv"]["total"] for d in items)
    s = doc.s
    doc.header("UNDERTAKING", "", _doc_date(items, date_no or summary_no))
    y = 46
    for ln in ("To,", "Finance Department", *to):
        doc.text(LM, y, ln, "Helvetica-Bold", 10)
        y += 4.8
    y += 5
    doc.text(105, y, "UNDERTAKING", "Helvetica-Bold", 12, "c", True, color=doc.accent)
    y += 10
    for ln in (f"Invoice No. {summary_no}", f"GST Inv No. {gst_label}" if gst_label else "", f"P.O. No. {po}" if po else "", f"Dated: {_dmy(items[0]['inv']['date'])}", f"Amount: {fmt(total)}"):
        if ln:
            doc.text(LM, y, ln, "Helvetica-Bold", 10, under=True)
            y += 5.2
    y += 5
    body = ["Dear Sir,",
            "This is to confirm that the supplies made to you against your Purchase Order were imported by us as \u201cCommercial Importer\u201d and income tax has already been collected by the Government of Pakistan at import stage under section 148 of Income Tax Ordinance 2001. In accordance with the exemption available vide SRO No.97 (1)/2002 dated 12 February 2002, and under clause 47A part 4 2nd schedule of Income Tax Ordinance 2001, no further tax under Section 153 of Income Tax Ordinance 2001 should be deducted from the payment made to us against these supplies.",
            "Accordingly, we request you not to deduct withholding tax from payment made by you against the supplies made by us.",
            "In case of any objection or demand by the tax authorities resulting from your compliance with our above request, we hereby undertake to pay you the withholding tax plus incidental liabilities that you may holding liable to pay to the Government.",
            "Check FBR Link: http://www.fbr.gov.pk/new dt/sros/2002sro97it.htm"]
    for para in body:
        for ln in simpleSplit(para, "Helvetica", 10, (RM - LM) * mm):
            doc.text(LM, y, ln, "Helvetica", 10)
            y += 4.9
        y += 3
    y = max(y + 12, 225)
    for ln in ("Thanking You,", "With Best Regards,", "", "", f"For {s.get('company_name', '')}"):
        doc.text(LM, y, ln, "Helvetica", 10)
        y += 5
    doc.footer(1, 1)
    doc.c.showPage()
    doc.pages += 1


def slip_box_files(d):
    """How many box files the bill has, for the Bank Alfalah address slip (0 = nothing is printed; other customers never)."""
    if "alfalah" not in re.sub(r"[^a-z]", "", (d["inv"]["cname"] or "").lower()):
        return 0
    return sum(l["qty"] or 0 for l in d["lines"] if re.search(r"\bbox\s*-?\s*files?\b", l["description"] or "", re.I))


def slip_page(doc, d):
    """Address slip, A5 landscape: the 'original' slip of the HBL pack, in the company colour."""
    c, s, inv = doc.c, doc.s, d["inv"]
    x0, y0, bw, bh = 9, 7, 192, 134
    doc.rect(x0, y0, bw, bh, stroke=doc.accent, width=2.2)
    addr = d["addr"]
    name_branch = d["loc"] or ""
    doc.rect(x0, y0, bw, 14, fill=doc.accent)
    doc.text(105, y0 + 2.6, f"M/S {inv['cname']}".upper(), "Helvetica-BoldOblique", 22, "c", color=colors.white)
    y = y0 + 14

    def row(label, val, size, y, h):
        doc.text(x0 + 3, y + 1.8, label, "Helvetica-Bold", 11, color=doc.accent)
        lines = simpleSplit(val or "", "Helvetica-Bold", size, 128 * mm)[:4] or [""]
        ly = y + (h - len(lines) * size * 0.4) / 2
        for ln in lines:
            doc.text(x0 + 52 + 64, ly, ln, "Helvetica-Bold", size, "c", True)
            ly += size * 0.43
        doc.hline(x0, x0 + bw, y + h, 1.0, doc.accent)
        return y + h
    size = 18 if len(addr) <= 70 else 15 if len(addr) <= 110 else 13 if len(addr) <= 160 else 11
    y = row("ADDRESS:", addr, size, y, 30)
    y = row("BRANCH / NAME:", name_branch or inv["cname"], 12, y, 10)
    y = row("BRANCH NO:", d["cc"], 12, y, 8)
    y = row("REGION / CITY:", " / ".join(v for v in (inv["bregion"], inv["bcity"]) if v), 14, y, 9)
    left_w = bw * 0.6
    doc.text(x0 + 4, y + 3, "NAME / DEPARTMENT:", "Helvetica-Bold", 12, color=doc.accent)
    doc.text(x0 + 12, y + 10, d["person"], "Helvetica-Bold", 13, "l", True)
    doc.text(x0 + 4, y + 20, "CONTACT:", "Helvetica-Bold", 12, color=doc.accent)
    box = slip_box_files(d)
    size = 13
    while box and size > 7 and stringWidth(str(d["phone"]), "Helvetica-Bold", size) > (left_w - 54) * mm:      # a long number must not run into the box
        size -= 0.5
    doc.text(x0 + 12, y + 27, d["phone"], "Helvetica-Bold", size, "l", True)
    if box:
        bx, by = x0 + left_w - 38, y + 27
        doc.rect(bx, by, 34, 24, fill=doc.tint, stroke=doc.accent, width=1.6, radius=2)
        doc.text(bx + 17, by + 2.5, "BOX FILE", "Helvetica-Bold", 11, "c", color=doc.accent)
        doc.text(bx + 17, by + 9, f"{box:g}", "Helvetica-Bold", 28 if box < 10000 else 20, "c")
    c.setStrokeColor(doc.accent)
    c.setLineWidth(1.0)
    c.line((x0 + left_w) * mm, doc.y(y), (x0 + left_w) * mm, doc.y(y0 + bh - 9))
    cx = x0 + left_w + (bw - left_w) / 2
    mid = y + (y0 + bh - 9 - y) / 2
    doc.hline(x0 + left_w, x0 + bw, mid, 1.0, doc.accent)
    doc.text(cx, y + 2.5, "Branch Code", "Helvetica-Bold", 11, "c", color=doc.accent)
    doc.text(cx, y + 8.5, str(d["cc"]), "Helvetica-Bold", 22, "c")
    # DC number on the left of its box, the QR code beside it on the right
    qs = min(21.0, (y0 + bh - 9) - mid - 3)
    dcx = x0 + left_w + (bw - left_w - qs - 4) / 2
    doc.text(dcx, mid + 2.5, "DC NO.", "Helvetica-Bold", 11, "c", color=doc.accent)
    doc.text(dcx, mid + 8.5, str(d["dc"]), "Helvetica-Bold", 22, "c")
    doc.qr(x0 + bw - qs - 3, mid + 2, qs, qr_value(inv["company_id"], inv["number"], d["dc"]))
    doc.hline(x0, x0 + bw, y0 + bh - 9, 1.0, doc.accent)
    frm = f"FROM: {(s.get('company_name') or '').upper()}, {s.get('company_address') or ''}   {s.get('company_phone') or ''}"
    doc.text(105, y0 + bh - 6.6, frm[:150], "Helvetica-Bold", 7.5, "c")
    c.showPage()
    doc.pages += 1


# ---- entry points -----------------------------------------------------------------------------------------------
def build(items, what, s, imgs, summary_no="", item_ref="", label="", layout=None):
    """what: 'invoices' | 'dcs' | 'slips' | 'summary' | 'items'. Returns the PDF bytes. layout = a pack header to try (designer preview) instead of the saved one."""
    if what in ("invoices", "dcs") and not layout:
        cos = {d["inv"]["company_id"] for d in items}
        if len(cos) > 1:                      # bills of two companies ticked together: every bill on its own company's paper
            from .companies import co_images, co_settings
            return merge([build([d], what, co_settings(d["inv"]["company_id"]), co_images(d["inv"]["company_id"])) for d in items])
        if docdata.design_of("invoice" if what == "invoices" else "dc", next(iter(cos), None)) == "flowers":
            from .tfpdf import build_many
            return build_many(items, what, s, imgs)
    buf = io.BytesIO()
    if what == "slips":
        doc = Doc(buf, s, imgs, page=(210 * mm, 148 * mm))
        for d in items:
            slip_page(doc, d)
    else:
        doc = Doc(buf, s, imgs, label=label)
        if layout:
            doc._lay = {(d["inv"]["company_id"], "invoice" if what == "invoices" else "dc"): layout for d in items}
        if what == "summary":
            summary_pages(doc, items, summary_no)
        elif what == "items":
            item_pages(doc, items, item_ref or summary_no)
        elif what == "invoices":
            for d in items:
                bill_pages(doc, d)
        elif what == "dcs":
            for d in items:
                dc_pages(doc, d)
        elif what == "undertaking":
            undertaking_page(doc, items, summary_no, item_ref)
    doc.c.save()
    return buf.getvalue()


def merge(parts):
    """Joins several PDFs (bytes) into one."""
    from pypdf import PdfReader, PdfWriter
    w = PdfWriter()
    for b in parts:
        for p in PdfReader(io.BytesIO(b)).pages:
            w.add_page(p)
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


def build_billpack(items, s, imgs, summary_no):
    """Branch summary + item summary + one invoice and one DC per bill (the invoice, then its DC)."""
    parts = [build(items, "summary", s, imgs, summary_no, label="CUSTOMER COPY"), build(items, "items", s, imgs, summary_no)]
    return merge(parts + [build_invdc(items, s, imgs)])


def build_separate(items, s, imgs, no):
    """One receiving page (customer + office copy), then every bill on its own: the bill, then its undertaking."""
    def one(label, draw):
        buf = io.BytesIO()
        doc = Doc(buf, s, imgs, label=label)
        draw(doc)
        doc.c.save()
        return buf.getvalue()
    parts = [one(lab, lambda doc: receiving_pages(doc, items, no)) for lab in ("CUSTOMER COPY", "OFFICE COPY (return signed)")]
    for d in items:
        i = d["inv"]
        parts.append(build([d], "invoices", s, imgs))
        parts.append(one("", lambda doc: undertaking_page(doc, [d], i["number"], "", (f"{i['cname']},", "Pakistan."), d["po"], no)))
    return merge(parts)


def build_invdc(items, s, imgs):
    """Every ticked bill: its invoice followed by its DC (no summary pages, no summary number)."""
    parts = []
    for d in items:
        parts.append(build([d], "invoices", s, imgs))
        parts.append(build([d], "dcs", s, imgs))
    return merge(parts)


def build_pack(items, s, imgs, summary_no, sales_tax_pdfs=(), undertaking=False, gst_label=""):
    """The whole bill pack: summary (customer + office copy), sales tax invoice (both copies), the HBL undertaking, item summary, then every bill."""
    parts = []
    for lab in ("CUSTOMER COPY", "OFFICE COPY (return signed)"):
        parts.append(build(items, "summary", s, imgs, summary_no, label=lab))
    parts += list(sales_tax_pdfs)
    if undertaking:
        parts.append(build(items, "undertaking", s, imgs, summary_no, item_ref=gst_label))
    parts.append(build(items, "items", s, imgs, summary_no))
    parts.append(build(items, "invoices", s, imgs))
    return merge(parts)
