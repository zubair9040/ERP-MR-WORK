"""The Three Flowers paper: one letterhead and one look for every document of a company that uses the 'flowers' design.

Page 1 of the design the owner picked: logo on the left, big title and address on the right, the blue and red bar, the customer block with a small
key grid, the Urdu notice, the bilti strip, a framed items table, the totals box and the pale petals at the foot. Money is written the Pakistani way
(1,62,200.00). Warehouse papers use the same page but hold quantities only.
"""
import io
import os
import re

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Flowable

from .db import nice_date, q, rate_str

HERE = os.path.dirname(__file__)
BRAND = os.path.join(HERE, "static", "brand")
H = colors.HexColor
NAVY, RED, INK, BODY, GREY, LINE, SOFT, PINK, DOTS = (H(v) for v in ("#26356b", "#8c1d2b", "#16191f", "#1d2433", "#5f6677", "#c9cdd8", "#f3f4f8", "#fbf4f5", "#c3c7d3"))
L, R = 13.0, 197.0            # left and right edge of the page, in mm
BOTTOM = 282.0                # nothing is printed below this line except the footer
ACCENT = "#26356b"


# ---- small helpers ------------------------------------------------------------------------------------------
def fonts():
    for n in ("Inter-Regular", "Inter-Medium", "Inter-Bold", "Poppins-Bold"):
        if n not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(n, os.path.join(HERE, "static", "fonts", n + ".ttf")))


def on(s):
    """True when the papers of this company are printed in the Three Flowers design."""
    return bool(s) and s.get("company_design") == "flowers"


def is_tf(s):
    """The logo, the petals and the Urdu notice belong to Three Flowers; another company that picks the design gets its own logo."""
    return "threeflower" in re.sub(r"[^a-z]", "", (s.get("company_name") or "").lower())


def lakh(paisa, blank_zero=False):
    """16220000 -> '1,62,200.00'."""
    if not paisa:
        return "" if blank_zero else "0.00"
    return _group(f"{abs(paisa) / 100:.2f}", paisa < 0)


def _group(text, neg=False):
    whole, _, frac = text.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while head:
            parts.insert(0, head[-2:])
            head = head[:-2]
        whole = ",".join(parts + [tail])
    return ("-" if neg else "") + whole + ("." + frac if frac else "")


def lakh_rate(paisa):
    return _group(rate_str(abs(paisa)), paisa < 0) if paisa else ""


def num(v):
    return "" if v is None else f"{v:.12g}"


def words(paisa):
    from .pdfs import _words
    t = (_words(abs(paisa) // 100) or "Zero") + " Rupees"
    return t + (f" and {abs(paisa) % 100:02d} Paisa" if paisa % 100 else "") + " Only"


def _cur(s):
    c = s.get("currency", "Rs")
    return "PKR" if c.strip(". ").lower() in ("", "rs", "pkr") else c


def _get(row, key):
    try:
        return row[key] or ""
    except (IndexError, KeyError):
        return ""


def _images(s, images=None):
    logo = (images or {}).get("logo") or s.get("_logo")
    if logo and is_tf(s) and "logo_c" not in os.path.basename(logo):
        logo = None                  # the common logo is the other firms' logo
    if not (logo and os.path.exists(logo)):
        logo = os.path.join(BRAND, "three_flowers_logo.png") if is_tf(s) else None
    return logo


def customer_id(c):
    code = str(_get(c, "code") or "").strip()
    return code or (f"C-{int(c['id']):04d}" if _get(c, "id") else "")


def terms_text(c):
    d = _get(c, "terms_days")
    return f"Credit {int(d)} days" if d else "Cash"


def fit(text, font, size, width_mm, low=5.5):
    while size > low and pdfmetrics.stringWidth(text, font, size) > width_mm * mm:
        size -= 0.25
    return size


def wrap(text, font, size, width_mm):
    out = []
    for ln in str(text or "").split("\n"):
        out += simpleSplit(ln, font, size, width_mm * mm) or [""]
    return out


# ---- the letterhead (every paper, every page) ------------------------------------------------------------------
def draw_head(c, s, title, x0=L, x1=R, top=0.0, page_h=297.0, images=None, k=1.0):
    """Logo, title, address and the two-colour bar. Returns where the bar ends (mm from the top). k = size (A5 is smaller)."""
    fonts()
    Y = lambda v: (page_h - top - v * k) * mm
    logo = _images(s, images)
    lw = 0
    if logo:
        try:
            im = ImageReader(logo)
            iw, ih = im.getSize()
            sc = min(37.0 / iw, 22.0 / ih) * k
            lw = iw * sc
            c.drawImage(im, x0 * mm, Y(9) - ih * sc * mm, lw * mm, ih * sc * mm, mask="auto")
        except Exception:  # noqa: BLE001 - a broken logo file must never stop a bill
            lw = 0
    if not lw:
        name = s.get("company_name") or ""
        c.setFillColor(INK)
        c.setFont("Poppins-Bold", fit(name, "Poppins-Bold", 17 * k, (x1 - x0) * 0.5))
        c.drawString(x0 * mm, Y(18), name)
        lw = (x1 - x0) * 0.5
    room = x1 - x0 - lw - 6 * k
    sp = 1.1 * k
    size = 21 * k
    while size > 8 * k and pdfmetrics.stringWidth(title, "Poppins-Bold", size) + sp * (len(title) - 1) > room * mm:
        size -= 0.5
    w = pdfmetrics.stringWidth(title, "Poppins-Bold", size) + sp * (len(title) - 1)
    t = c.beginText(x1 * mm - w, Y(15.1))
    t.setFont("Poppins-Bold", size)
    t.setFillColor(NAVY)
    t.setCharSpace(sp)
    t.textOut(title)
    t.setCharSpace(0)
    c.drawText(t)
    lines = []
    for ln in (s.get("company_address") or "").splitlines():
        lines += simpleSplit(ln.strip(), "Inter-Regular", 8.2 * k, 82 * k * mm) if ln.strip() else []
    tail = " · ".join(v for v in (s.get("company_phone"), re.sub(r"^https?://", "", s.get("company_website") or "").rstrip("/"),
                                  f"NTN {s['company_tax_no']}" if s.get("company_tax_no") else "") if v)
    lines = lines[:2] + ([tail] if tail else [])
    c.setFillColor(GREY)
    for n, ln in enumerate(lines):
        c.setFont("Inter-Regular", fit(ln, "Inter-Regular", 8.2 * k, room))
        c.drawRightString(x1 * mm, Y(21.2 + 4.3 * n), ln)
    cut = x0 + (x1 - x0) * 0.62
    c.setFillColor(NAVY)
    c.rect(x0 * mm, Y(36.25), (cut - x0) * mm, 1.35 * k * mm, stroke=0, fill=1)
    c.setFillColor(RED)
    c.rect(cut * mm, Y(36.25), (x1 - cut) * mm, 1.35 * k * mm, stroke=0, fill=1)
    return top + 36.25 * k


def draw_foot(c, s, right, x0=L, x1=R, petals=True, k=1.0):
    fonts()
    if petals and is_tf(s):
        try:
            c.drawImage(os.path.join(BRAND, "three_flowers_petals.png"), -4 * k * mm, 12 * k * mm, 66 * k * mm, 47.4 * k * mm, mask="auto")
        except Exception:  # noqa: BLE001
            pass
    c.setFillColor(GREY)
    c.setFont("Inter-Regular", 7.6 * max(k, 0.85))
    c.drawString(x0 * mm, 8.1 * k * mm, "Three Flowers · The Stationery Expert" if is_tf(s) else (s.get("company_name") or ""))
    c.drawRightString(x1 * mm, 8.1 * k * mm, right)


class Head(Flowable):
    """The same letterhead for the papers and reports that are built from flowing tables (salary slip, supplier papers, lists)."""
    def __init__(self, s, title, info=(), subtitle=""):
        super().__init__()
        self.s, self.title, self.info, self.subtitle = s, title, [(str(a), str(b)) for a, b in info], subtitle
        self.hAlign = "LEFT"

    def wrap(self, aw, ah):
        self.width = aw
        self.k = 1.0 if aw > 150 * mm else 0.78
        self.height = (29.5 * self.k + (11 * self.k if self.info else 0) + (5 if self.subtitle else 0)) * mm
        return aw, self.height

    def draw(self):
        c, k = self.canv, self.k
        w = self.width / mm
        # the letterhead starts 9 mm down on the page; here it starts at the top of the frame
        draw_head(c, self.s, self.title, -2.1, w + 2.1, -9 * k, self.height / mm, k=k)          # 2.1 mm = the frame's own margin: in line with the tables
        y = self.height / mm - 29.5 * k
        if self.info:
            step = w / max(len(self.info), 4)
            for n, (a, b) in enumerate(self.info):
                c.setFillColor(GREY)
                c.setFont("Inter-Regular", 6.8 * k)
                c.drawString((n * step - 2.1) * mm, (y - 1.5 * k) * mm, a.upper())
                c.setFillColor(INK)
                c.setFont("Inter-Bold", fit(b, "Inter-Bold", 9.5 * k, step - 2))
                c.drawString((n * step - 2.1) * mm, (y - 6 * k) * mm, b)
        if self.subtitle:
            c.setFillColor(GREY)
            c.setFont("Inter-Regular", fit(self.subtitle, "Inter-Regular", 8, w))
            c.drawString(-2.1 * mm, 1.2 * mm, self.subtitle)


# ---- a document page -------------------------------------------------------------------------------------------
def col(head, w, align="l", font="Inter-Medium", size=9.6):
    return {"head": head, "w": w, "align": align, "font": font, "size": size}


class Sheet:
    """Draws one document: letterhead, customer block + key grid, notice, strip, table over as many pages as needed, and the closing part."""
    def __init__(self, c, s, images=None):
        fonts()
        self.c, self.s, self.images, self.pages = c, s, images, 0

    def y(self, v):
        return (297.0 - v) * mm

    def text(self, x, base, t, font="Inter-Regular", size=9.4, color=BODY, align="l", space=0):
        c = self.c
        t = str(t if t is not None else "")
        w = pdfmetrics.stringWidth(t, font, size) + space * max(len(t) - 1, 0)
        xx = x * mm if align == "l" else (x * mm - w / 2 if align == "c" else x * mm - w)
        o = c.beginText(xx, self.y(base))
        o.setFont(font, size)
        o.setFillColor(color)
        if space:
            o.setCharSpace(space)
        o.textOut(t)
        if space:
            o.setCharSpace(0)
        c.drawText(o)

    def box(self, x, top, w, h, fill):
        self.c.setFillColor(fill)
        self.c.rect(x * mm, self.y(top + h), w * mm, h * mm, stroke=0, fill=1)

    def line(self, x1, y1, x2, y2, width=0.26, color=LINE, dash=None):
        c = self.c
        c.saveState()
        c.setStrokeColor(color)
        c.setLineWidth(width * mm)
        if dash:
            c.setDash(*dash)
        c.line(x1 * mm, self.y(y1), x2 * mm, self.y(y2))
        c.restoreState()

    # ---- the parts above the table
    def party(self, label, name, lines, top=44.0):
        self.text(L, top + 2.6, label.upper(), "Inter-Bold", 7.2, RED, space=0.75)
        y = top + 8.9
        for ln in wrap(name, "Poppins-Bold", 12.5, 108)[:2]:
            self.text(L, y, ln, "Poppins-Bold", 12.5, INK)
            y += 5.3
        for ln in [v for t in lines if t for v in wrap(t, "Inter-Regular", 9.4, 108)][:5]:
            self.text(L, y, ln, "Inter-Regular", 9.4, BODY)
            y += 4.65
        return y - 2.5

    def keys(self, rows, top=44.0):
        rows = [r for r in rows if r]
        self.line(127, top + 0.2, R, top + 0.2, 0.53, INK)
        y = top + 0.5
        for n in range(0, len(rows), 2):
            for (lab, val), x in zip(rows[n:n + 2], (127.0, 162.0)):
                self.text(x, y + 5.0, lab.upper(), "Inter-Regular", 7.2, GREY, space=0.6)
                val = str(val or "—")
                self.text(x, y + 9.7, val, "Inter-Bold", fit(val, "Inter-Bold", 11, 33.5), INK)
            y += 13.5
            self.line(127, y, R, y)
        return y

    def notice(self, top):
        """The Urdu notice about shortages and imported goods (a picture, so the joined letters always print right)."""
        self.box(L, top, R - L, 18, PINK)
        self.box(R - 1.6, top, 1.6, 18, RED)
        self.c.drawImage(os.path.join(BRAND, "three_flowers_note_ur.png"), 49.57 * mm, self.y(top + 14.0), 141.8 * mm, 9.9 * mm, mask="auto")
        return top + 18

    def strip(self, cells, top):
        """cells: (label, value, width share, big). One row of boxes under a dark line."""
        self.line(L, top + 0.2, R, top + 0.2, 0.53, INK)
        tot = sum(x[2] for x in cells)
        x = L
        for n, (lab, val, share, big) in enumerate(cells):
            w = (R - L) * share / tot
            tx = x if n == 0 else x + 3.3
            if n:
                self.line(x, top + 0.5, x, top + 15.5)
            room = x + w - tx - 2
            self.text(tx, top + 5.5, lab.upper(), "Inter-Regular", 7.2, GREY, space=0.6)
            val = str(val or "—")
            if big:
                self.text(tx, top + 12.2, val, "Inter-Bold", fit(val, "Inter-Bold", 17, room), RED)
            else:
                self.text(tx, top + 10.5, val, "Inter-Bold", fit(val, "Inter-Bold", 10, room), INK)
            x += w
        self.line(L, top + 15.5, R, top + 15.5)
        return top + 15.5

    # ---- the table
    def _cell_lines(self, cl, v, kind):
        size = cl["size"] - (2.2 if kind == "sub" else 0)
        font = "Inter-Bold" if kind in ("total", "bold") else ("Inter-Regular" if kind == "sub" else cl["font"])
        color = GREY if kind == "sub" else BODY
        if isinstance(v, tuple):
            v, color = v
        v = "" if v is None else str(v)
        room = cl["mm"] - 4.0
        if cl["align"] == "l":
            ls = wrap(v, font, size, room)
            over = max((pdfmetrics.stringWidth(x, font, size) for x in ls), default=0)
            if over > room * mm:                       # one long word (a code without spaces)
                size = max(5.5, size * room * mm / over)
        else:
            size, ls = fit(v, font, size, room), [v]
        return ls, font, size, color

    def _heights(self, cols, rows, pitch):
        out = []
        for r in rows:
            n = 1
            for cl, v in zip(cols, r["cells"]):
                n = max(n, len(self._cell_lines(cl, v, r.get("kind"))[0]))
            base = min(pitch, 5.0) if r.get("kind") == "sub" else pitch
            out.append(max(base, n * 4.1 + min(pitch - 4.1, 3.2)))
        return out

    def _table(self, cols, rows, hs, top):
        xs = [L]
        for cl in cols:
            xs.append(xs[-1] + cl["mm"])
        hh = 10.1
        self.box(L, top, R - L, hh, SOFT)
        for cl, x in zip(cols, xs):
            big = cl["head"] == "QTY"
            size = fit(cl["head"], "Inter-Bold", 10.5 if big else 7.6, cl["mm"] - 2.6)
            tx = x + 2.1 if cl["align"] == "l" else (x + cl["mm"] / 2 if cl["align"] == "c" else x + cl["mm"] - 2.2)
            self.text(tx, top + 6.4, cl["head"], "Inter-Bold", size, INK, cl["align"], 0.3)
        y = top + hh
        for n, (r, h) in enumerate(zip(rows, hs)):
            if r.get("kind") == "total":
                self.box(L, y, R - L, h, SOFT)
                self.line(L, y, R, y, 0.26, INK)
            for cl, x, v in zip(cols, xs, r["cells"]):
                ls, font, size, color = self._cell_lines(cl, v, r.get("kind"))
                tx = x + 2.1 if cl["align"] == "l" else (x + cl["mm"] / 2 if cl["align"] == "c" else x + cl["mm"] - 2.2)
                b = y + (h - (len(ls) - 1) * 4.1) / 2 + size * 0.125
                for ln in ls:
                    self.text(tx, b, ln, font, size, color, cl["align"])
                    b += 4.1
            y += h
            if n < len(rows) - 1 and rows[n + 1].get("kind") not in ("total", "sub"):
                self.line(L, y, R, y, 0.2, DOTS, (0.6, 1.6))
        for x in xs[1:-1]:
            self.line(x, top, x, y)
        self.line(L, top + hh, R, top + hh, 0.26, INK)
        c = self.c
        c.setStrokeColor(INK)
        c.setLineWidth(0.3 * mm)
        c.rect(L * mm, self.y(y), (R - L) * mm, (y - top) * mm, stroke=1, fill=0)
        return y

    # ---- the closing part
    KIND_H = {"n": 8.2, "big": 11.6, "due": 13.8}

    def _left_h(self, left, width):
        h = 0
        for t, font, size, _c, gap in left:
            h += gap + len(wrap(t, font, size, width)) * size * 0.47
        return h

    def _tail_h(self, D):
        h = 0
        if D.get("aging"):
            h += 20.5
        tot = sum(self.KIND_H[k] for _l, _v, k in D.get("totals") or [])
        h += max(tot + 5 if tot else 0, self._left_h(D.get("left") or [], 108 if tot else 184) + 5)
        return h + (24 if D.get("sign") else 0)

    def _tail(self, D, y):
        if D.get("aging"):
            y = self.strip([(a, b, 1, False) for a, b in D["aging"]], y + 5)
        tots = D.get("totals") or []
        ly = y + 5
        for t, font, size, color, gap in D.get("left") or []:
            ly += gap
            for ln in wrap(t, font, size, 108 if tots else 184):
                ly += size * 0.47
                self.text(L, ly - size * 0.1, ln, font, size, color)
        ty = y + 5
        if tots:
            x0, top = 125.0, ty
            for lab, val, kind in tots:
                h = self.KIND_H[kind]
                if kind != "n":
                    self.box(x0, ty, R - x0, h, NAVY if kind == "due" else SOFT)
                mid = ty + h / 2
                if kind == "due":
                    ls = wrap(lab, "Inter-Bold", 8, 26)
                    vs = fit(val, "Inter-Bold", 12, R - x0 - 32)
                    for n, ln in enumerate(ls):
                        self.text(x0 + 2.8, mid + 1.0 + (n - (len(ls) - 1) / 2) * 3.9, ln, "Inter-Bold", 8, colors.white, space=0.35)
                    self.text(R - 2.8, mid + 1.5, val, "Inter-Bold", vs, colors.white, "r")
                elif kind == "big":
                    self.text(x0 + 2.8, mid + 1.3, lab, "Inter-Bold", 10, INK)
                    self.text(R - 2.8, mid + 1.6, val, "Inter-Bold", fit(val, "Inter-Bold", 13.5, 42), INK, "r")
                else:
                    self.text(x0 + 2.8, mid + 1.15, lab, "Inter-Regular", 9.4, GREY)
                    self.text(R - 2.8, mid + 1.15, val, "Inter-Medium", 9.4, BODY, "r")
                ty += h
                if kind != "due":
                    self.line(x0, ty, R, ty)
            c = self.c
            c.setStrokeColor(INK)
            c.setLineWidth(0.3 * mm)
            c.rect(x0 * mm, self.y(ty), (R - x0) * mm, (ty - top) * mm, stroke=1, fill=0)
        y = max(ly, ty)
        if D.get("sign"):
            sy = max(y + 17, 268)
            n = len(D["sign"])
            w = (R - L + 8) / n
            for i, lab in enumerate(D["sign"]):
                self.line(L + i * w, sy, L + i * w + w - 8, sy, 0.26, INK)
                self.text(L + i * w + (w - 8) / 2, sy + 4.2, lab, "Inter-Regular", 8, GREY, "c")

    # ---- the whole document
    def draw(self, D):
        c = self.c
        cols = D["cols"]
        tw = sum(cl["w"] for cl in cols)
        for cl in cols:
            cl["mm"] = (R - L) * cl["w"] / tw
        rows = D["rows"] or [{"cells": [""] * len(cols)}]
        lab, name, plines = D["party"]
        # measure the top part first: the same sums as the drawing below
        keys = [r for r in D["keys"] if r]
        py = 44 + 8.9 + 5.3 * len(wrap(name, "Poppins-Bold", 12.5, 108)[:2]) + 4.65 * len([v for t in plines if t for v in wrap(t, "Inter-Regular", 9.4, 108)][:5]) - 2.5
        y = max(py, 44.5 + 13.5 * ((len(keys) + 1) // 2)) + 5
        if D.get("notice"):
            y += 23
        if D.get("strip"):
            y += 20.5
        first, other, head = y, 42.0, 10.1
        tail = self._tail_h(D)
        low = D.get("low", 6.6)
        for pitch in (10.05, 9.2, 8.4, 7.6, 7.0, low):              # many lines: the rows come closer so the bill stays on one page
            hs = self._heights(cols, rows, pitch)
            if first + head + sum(hs) + tail <= BOTTOM:
                break
        pages, cur, used, room = [], [], 0.0, BOTTOM - first - head
        for n, h in enumerate(hs):
            if cur and used + h > room:
                pages.append(cur)
                cur, used, room = [], 0.0, BOTTOM - other - head
            cur.append(n)
            used += h
        pages.append(cur)
        last_room = (BOTTOM - (first if len(pages) == 1 else other) - head) - tail
        if sum(hs[n] for n in pages[-1]) > last_room:               # the closing part goes to a new page, with at least one line above it
            move = []
            while len(pages[-1]) > 1 and (not move or len(move) < 2):
                move.insert(0, pages[-1].pop())
            if move:
                pages.append(move)
            else:
                pages.append([])
        for pn, idx in enumerate(pages, 1):
            foot = D["foot"] + (f" · Page {pn} of {len(pages)}" if len(pages) > 1 else "")
            draw_foot(c, self.s, foot)
            draw_head(c, self.s, D["title"], images=self.images)
            if D.get("void"):
                c.saveState()
                c.translate(105 * mm, 150 * mm)
                c.rotate(35)
                c.setFillColor(colors.Color(0.86, 0.15, 0.15, alpha=0.16))
                c.setFont("Poppins-Bold", 130)
                c.drawCentredString(0, -40, "VOID")
                c.restoreState()
            top = other
            if pn == 1:
                self.party(lab, name, plines)
                ky = self.keys(keys)
                top = max(py, ky) + 5
                if D.get("notice"):
                    top = self.notice(top) + 5
                if D.get("strip"):
                    top = self.strip(D["strip"], top) + 5
            y = self._table(cols, [rows[n] for n in idx], [hs[n] for n in idx], top) if idx else top - 5
            if pn == len(pages):
                self._tail(D, y)
            c.showPage()
            self.pages += 1


def _save(path, s, images, docs, title):
    c = canvas.Canvas(path, pagesize=A4)
    c.setTitle(title)
    sh = Sheet(c, s, images)
    for d in docs:
        sh.draw(d)
    c.save()
    return path


def _note(s):
    return re.sub(r"^\s*note\s*[:\-]\s*", "", s.get("invoice_note") or "", flags=re.I).strip()


def _small(t, gap=2.5):
    return (t, "Inter-Regular", 8.4, GREY, gap)


def _bold(t, gap=1.2):
    return (t, "Inter-Bold", 9.8, INK, gap)


def _red(t, gap=4.0):
    return (t, "Inter-Bold", 8.4, RED, gap)


# ---- invoice and delivery memo ------------------------------------------------------------------------------------
def previous_balance(inv):
    """What the customer owed just before this bill: the same figure whenever the bill is printed again."""
    from .ledger import balance
    later = q("""SELECT COALESCE(SUM(total), 0) AS t FROM invoices WHERE customer_id = ? AND date = ? AND void = 0 AND id != ?
                 AND (CAST(number AS INTEGER) > CAST(? AS INTEGER) OR (CAST(number AS INTEGER) = CAST(? AS INTEGER) AND id > ?))""",
              (inv["customer_id"], inv["date"], inv["id"], inv["number"], inv["number"], inv["id"]), one=True)["t"]
    return balance(inv["customer_id"], inv["date"]) - later - (0 if inv["void"] else inv["total"])


def _contact(c):
    phones = []
    for k in ("whatsapp", "phone"):
        v = str(_get(c, k)).strip()
        if v and v not in phones:
            phones.append(v)
    return (("WhatsApp " if _get(c, "whatsapp") else "Ph ") + ", ".join(phones)) if phones else ""


def _ship_strip(inv):
    return [("Bilti no.", _get(inv, "bilti_no"), 55.6, False), ("Via", _get(inv, "via"), 42.9, False),
            ("Ref no.", _get(inv, "ref_no"), 55.5, False), ("No. of ctn", _get(inv, "ctn_count"), 30, True)]


def invoice_doc(s, inv, lines, c, prev=None):
    from .lines import qty_text
    rows, n, qty, disc = [], 0, 0.0, 0
    for l in lines:
        kind = l["kind"]
        if kind == "subtotal":
            rows.append({"kind": "total", "cells": ["", "", "", "", l["description"] or "Sub total", "", lakh(l["amount"])]})
            continue
        if l["percent"] is not None:
            disc += l["amount"]
            rows.append({"cells": ["", "", "", l["code"] or "", l["description"] or "Discount", f"{l['percent']:g}%", lakh(l["amount"])]})
            continue
        if l["qty"] is not None or l["amount"]:
            n += 1
            qty += l["qty"] or 0
        rows.append({"cells": [qty_text(l), l["unit"] or "", l["ctn_qty"] or "", l["code"] or "", l["description"] or "", lakh_rate(l["rate"]), lakh(l["amount"], True)]})
    sub = (inv["subtotal"] if inv["subtotal"] else inv["total"] - inv["tax"]) - disc
    cur = _cur(s)
    totals = [("Sub total", lakh(sub), "n"), ("Discount", lakh(-disc + (inv["discount"] or 0)), "n")]
    if inv["tax"]:
        totals.append((f"Sales tax {inv['tax_rate']:g}%", lakh(inv["tax"]), "n"))
    totals.append(("BILL TOTAL", lakh(inv["total"]), "big"))
    if not inv["void"]:
        prev = previous_balance(inv) if prev is None else prev
        totals += [("Previous balance", lakh(prev), "n"), ("TOTAL OUTSTANDING", f"{cur} {lakh(prev + inv['total'])}", "due")]
    left = [_small(f"{n} item{'s' if n != 1 else ''} · qty {num(qty)} · amount in words", 0.6), _bold(words(inv["total"]))]
    if _note(s):
        left.append(_red(_note(s)))
    if _get(inv, "customer_message"):
        left.append(_small(inv["customer_message"]))
    no = str(inv["number"])
    return {"title": "INVOICE", "void": inv["void"], "party": ("Customer name", c["name"], [_get(c, "address"), _contact(c)]),
            "keys": [("Invoice no.", no), ("Date", nice_date(inv["date"])), ("Customer ID", customer_id(c)), ("Terms", terms_text(c))],
            "notice": is_tf(s), "strip": _ship_strip(inv),
            "cols": [col("QTY", 14.1, "c", size=10.5), col("U/M", 11.9, "c"), col("CTN", 11.1, "c"), col("ITEM CODE", 24.9), col("DESCRIPTION", 72.8),
                     col("PRICE EACH", 22.1, "r"), col("AMOUNT", 27.1, "r")],
            "rows": rows, "totals": totals, "left": left, "foot": f"Invoice {no} · {nice_date(inv['date'])}"}


def memo_doc(s, inv, lines, c):
    """Delivery memo: the same page without a price, with the delivery address and the signatures."""
    from .docdata import dc_names, dc_text
    from .lines import qty_text
    names = dc_names(lines, c["id"] if _get(c, "id") else None)
    rows, qty = [], 0.0
    for l in lines:
        if l["kind"] not in ("item", None) or l["percent"] is not None or not (l["code"] or l["description"]):
            continue
        qty += l["qty"] or 0
        rows.append({"cells": [qty_text(l), l["unit"] or "", l["ctn_qty"] or "", l["code"] or "", dc_text(names, l)]})
    no = str(_get(inv, "old_dc") or inv["number"])
    addr = str(_get(inv, "deliver_to")).strip() or _get(c, "address")
    person = _get(inv, "contact_person")
    phone = _get(inv, "contact_phone")
    keys = [("DC no.", no), ("Date", nice_date(inv["date"])), ("Invoice no.", inv["number"]), ("Customer ID", customer_id(c))]
    if _get(inv, "po_no"):
        keys += [("PO no.", inv["po_no"]), None]
    return {"title": "DELIVERY MEMO", "void": inv["void"],
            "party": ("Deliver to", c["name"], [addr, f"Attn {person}" if person else "", f"Ph {phone}" if phone else _contact(c)]),
            "keys": keys, "notice": is_tf(s), "strip": _ship_strip(inv),
            "cols": [col("QTY", 16, "c", size=10.5), col("U/M", 14, "c"), col("CTN", 14, "c"), col("ITEM CODE", 32), col("DESCRIPTION", 108)],
            "rows": rows, "left": [_small(f"{len(rows)} item{'s' if len(rows) != 1 else ''} · qty {num(qty)}", 0.6), _small("Received the above goods in good condition.", 1.5)],
            "sign": ["Prepared by", "Checked / packed by", "Driver", "Received by (sign & stamp)"], "foot": f"Delivery memo {no} · {nice_date(inv['date'])}"}


def invoice(path, s, inv, lines, c, images=None):
    return _save(path, s, images, [invoice_doc(s, inv, lines, c)], f"Invoice {inv['number']}")


def delivery_memo(path, s, inv, lines, c, images=None):
    return _save(path, s, images, [memo_doc(s, inv, lines, c)], f"Delivery memo {inv['number']}")


def build_many(items, what, s, images):
    """The ticked bills in one PDF (the same call as batchpdf.build). Returns the bytes."""
    from .notify import deliver_to
    buf = io.BytesIO()
    docs = []
    for d in items:
        inv = d["inv"]
        c = q("SELECT * FROM customers WHERE id = ?", (inv["customer_id"],), one=True)
        lines = q("SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY sort", (inv["id"],))
        docs.append(invoice_doc(s, inv, lines, c) if what == "invoices" else memo_doc(s, inv, lines, deliver_to(c, inv)))
    _save(buf, s, images, docs, "Invoices" if what == "invoices" else "Delivery memos")
    return buf.getvalue()


# ---- receipt, quotation, credit note, statement ----------------------------------------------------------------------
def receipt(path, s, p, c, balance_after, applied=None, images=None, balance_before=None):
    cur = _cur(s)
    rows = [{"cells": [a["label"], nice_date(a["date"]) if a["date"] else "", lakh(a["total"]) if a["total"] is not None else "", lakh(a["amount"]),
                       lakh(a["left"]) if a["left"] is not None else ""]} for a in applied or []]
    if not rows:
        rows = [{"cells": ["Received on account", nice_date(p["date"]), "", lakh(p["amount"]), ""]}]
    totals = []
    if balance_before is not None:
        totals.append(("Balance before", lakh(balance_before), "n"))
    if p["wht"]:
        totals += [("Cash received", lakh(p["amount"] - p["wht"]), "n"), ("Withholding tax", lakh(p["wht"]), "n")]
    totals += [("RECEIVED", lakh(p["amount"]), "big"),
               ("BALANCE NOW" if balance_after >= 0 else "ADVANCE WITH US", f"{cur} {lakh(abs(balance_after))}", "due")]
    left = [_small("Amount in words", 0.6), _bold(words(p["amount"]))] + ([_small(p["notes"])] if p["notes"] else []) + [
        _small("This is a computer generated receipt. Cheques are subject to realisation.", 4)]
    D = {"title": "PAYMENT RECEIPT", "void": p["void"], "party": ("Received with thanks from", c["name"], [_get(c, "address"), _contact(c)]),
         "keys": [("Receipt no.", p["number"]), ("Date", nice_date(p["date"])), ("Customer ID", customer_id(c)), ("Paid by", p["method"])],
         "strip": [("Reference / cheque no.", p["reference"], 104, False), (f"Amount received ({cur})", lakh(p["amount"]), 80, True)],
         "cols": [col("BILL PAID", 52), col("BILL DATE", 30), col("BILL AMOUNT", 34, "r"), col("PAID NOW", 34, "r"), col("STILL DUE", 34, "r")],
         "rows": rows, "totals": totals, "left": left, "sign": ["Customer", "Cashier / Accounts", "Authorised signature"],
         "foot": f"Receipt {p['number']} · {nice_date(p['date'])}"}
    return _save(path, s, images, [D], f"Receipt {p['number']}")


def _price_cols():
    return [col("QTY", 16, "c", size=10.5), col("U/M", 14, "c"), col("ITEM CODE", 30), col("DESCRIPTION", 74), col("PRICE EACH", 23, "r"), col("AMOUNT", 27, "r")]


def _price_rows(lines):
    from .lines import qty_text
    return [{"cells": [qty_text(l), l["unit"] or "", l["code"] or "", l["description"] or "", lakh_rate(l["rate"]), lakh(l["amount"])]} for l in lines]


def _sum_totals(doc, label, cur):
    out = []
    if doc["tax"]:
        out += [("Sub total", lakh(doc["total"] - doc["tax"]), "n"), (f"Sales tax {doc['tax_rate']:g}%", lakh(doc["tax"]), "n")]
    return out + [(label, f"{cur} {lakh(doc['total'])}", "due")]


def quotation(path, s, qt, lines, images=None):
    left = [_small("Amount in words", 0.6), _bold(words(qt["total"]))]
    if qt["terms"]:
        left += [_red("TERMS"), _small(qt["terms"], 1)]
    if qt["notes"]:
        left.append(_small(qt["notes"]))
    left.append(_small("This is a quotation, not an invoice. Prices are valid until the date shown.", 4))
    phone = _get(qt, "phone")
    D = {"title": "QUOTATION", "party": ("Quotation for", qt["party"] or "", [_get(qt, "addr"), f"Ph {phone}" if phone else ""]),
         "keys": [("Quotation no.", qt["number"]), ("Date", nice_date(qt["date"])), ("Valid until", nice_date(qt["valid_until"]) if qt["valid_until"] else ""), ("Items", len(lines))],
         "strip": [("Subject", qt["subject"], 1, False)] if qt["subject"] else None, "cols": _price_cols(), "rows": _price_rows(lines),
         "totals": _sum_totals(qt, "TOTAL", _cur(s)), "left": left, "foot": f"Quotation {qt['number']} · {nice_date(qt['date'])}"}
    return _save(path, s, images, [D], f"Quotation {qt['number']}")


def credit_note(path, s, doc, lines, c, images=None):
    left = [_small("Amount in words", 0.6), _bold(words(doc["total"])), _small("This amount has been credited to your account.", 3)]
    if doc["notes"]:
        left.append(_small(doc["notes"]))
    D = {"title": "CREDIT NOTE", "void": doc["void"], "party": ("Customer name", c["name"], [_get(c, "address"), _contact(c)]),
         "keys": [("Credit note no.", doc["number"]), ("Date", nice_date(doc["date"])), ("Customer ID", customer_id(c)), ("Against invoice", doc["invoice_ref"])],
         "cols": _price_cols(), "rows": _price_rows(lines), "totals": _sum_totals(doc, "CREDIT", _cur(s)), "left": left,
         "foot": f"Credit note {doc['number']} · {nice_date(doc['date'])}"}
    return _save(path, s, images, [D], f"Credit note {doc['number']}")


def statement(path, s, c, st, aging=None, details=None, images=None):
    from .lines import price_text, qty_text
    from .pdfs import _tx_text
    cur, opened = _cur(s), st.get("open_mode")
    pon, prq = bool(st.get("paid_on")), bool(st.get("po_req"))
    extra = lambda a, b, d: ([a, b] if prq else []) + d
    cols = [col("DATE", 23, size=8.4), col("TRANSACTION", 60, size=8.4)] + ([col("PO NO.", 20, size=7.6), col("REQ NO.", 20, size=7.6)] if prq else []) + [
        col("INVOICED", 25, "r", size=8.4), col("PAID", 24, "r", size=8.4), col("BALANCE", 27, "r", size=8.4)] + ([col("PAID ON", 25, size=7.6)] if pon else [])
    pad = [""] if pon else []
    rows = []
    if not opened:
        rows.append({"cells": [nice_date(st["start"]), "Balance brought forward"] + extra("", "", ["", "", lakh(st["brought_forward"])]) + pad})
    for l in st["lines"]:
        label = _tx_text(l)
        if opened and l.get("total") and l["total"] != l["debit"]:
            label += f" (bill {lakh(l['total'])}, part paid)"
        po = l.get("paid_on") or ""
        full = po.startswith("✓")
        po = po.replace("✓ ", "Paid ").replace("✓", "Paid")
        rows.append({"cells": [nice_date(l["date"]), label] + extra(l.get("po") or "", l.get("req") or "", [lakh(l["debit"], True), lakh(l["credit"], True), lakh(l["balance"])]) +
                     ([(po, H("#047857") if full else H("#b45309"))] if pon else [])})
        if details and l["type"] == "Invoice" and l.get("id") in details:
            for d in details[l["id"]]:
                txt = " ".join(v for v in [qty_text(d), d["unit"] or "", d["code"] or "", "-", d["description"] or ""] if v)
                pr = price_text(d)
                txt += (f" @ {pr}" if pr and d["kind"] != "subtotal" else "") + f" = {lakh(d['amount'])}"
                rows.append({"kind": "sub", "cells": ["", txt] + extra("", "", ["", "", ""]) + pad})
    rows.append({"kind": "total", "cells": ["", "Closing balance"] + extra("", "", [lakh(st.get("invoiced", 0)), lakh(st.get("paid", 0)), lakh(st["closing"])]) + pad})
    boxes = None
    if aging is not None:
        names = [f"{k} days" if k != "180+" else "Over 180 days" for k in aging] if "0-30" in aging else ["Current", "1-30 days", "31-60 days", "61-90 days", "Over 90 days"]
        boxes = [(a, lakh(aging[k])) for a, k in zip(names, aging)]
    period = "All unpaid bills" if opened else f"{nice_date(st['start'])} to {nice_date(st['end'])}"
    D = {"title": "STATEMENT", "party": ("Statement for", c["name"], [_get(c, "address"), _contact(c)]),
         "keys": [("Date", nice_date(st["end"])), ("Customer ID", customer_id(c)), ("Period from" if not opened else "Shows", nice_date(st["start"]) if not opened else "Unpaid bills"),
                  ("Period to", nice_date(st["end"])) if not opened else ("Terms", terms_text(c))],
         "cols": cols, "rows": rows, "low": 5.6, "aging": boxes, "totals": [("AMOUNT DUE", f"{cur} {lakh(st['closing'])}", "due")],
         "left": [_small(period, 0.6), _small("Please contact us if anything on this statement does not match your records. Thank you for your business.", 1.5)],
         "foot": f"Statement · {nice_date(st['end'])}"}
    return _save(path, s, images, [D], f"Statement {c['name']}")


# ---- warehouse papers: quantities only, never a price, cost or value -------------------------------------------------------
WH_NO = {"GRN": "GRN no.", "DC": "GIN no.", "TRF": "Transfer no."}


def warehouse(path, s, doc, lines, T, number, images=None):
    dtype = doc["type"]
    rows = []
    if dtype == "CNT":
        cols = [col("#", 9, "c"), col("ITEM CODE", 32), col("DESCRIPTION", 70), col("U/M", 15, "c"), col("SYSTEM", 19, "r"), col("COUNTED", 19, "r"), col("DIFF.", 20, "r")]
        for n, l in enumerate(lines, 1):
            rows.append({"cells": [n, l["code"], l["description"] or l["name"], l["unit"], num(l["system_qty"]), num(l["counted"]), ("+" if l["qty"] > 0 else "") + num(l["qty"])]})
        ctn = 0
    else:
        cols = [col("#", 9, "c"), col("ITEM CODE", 32), col("DESCRIPTION", 69), col("CTN", 15, "c", "Inter-Bold"), col("IN 1 CTN", 18, "c"), col("LOOSE", 17, "c"), col("TOTAL", 24, "r")]
        for n, l in enumerate(lines, 1):
            ks = l.keys()
            c_, lo = (l["ctn"] if "ctn" in ks else None), (l["loose"] if "loose" in ks else None)
            ppc = l["ppc"] if c_ else None
            if c_ is None and lo is None:
                lo = l["qty"]
            sign = "+" if dtype == "ADJ" and l["qty"] > 0 else ""
            rows.append({"cells": [n, l["code"], (l["description"] or l["name"]) + (f"  ({l['note']})" if l["note"] else ""), num(c_) if c_ else "", num(ppc) if c_ else "",
                                   num(lo) if lo else "", f"{sign}{num(l['qty'])} {l['unit'] or ''}".strip()]})
        ctn = sum(abs(l["ctn"] or 0) for l in lines if "ctn" in l.keys())
        rows.append({"kind": "total", "cells": ["", "", "Total", num(ctn) if ctn else "", "", "", num(sum(abs(l["qty"]) for l in lines))]})
        if dtype == "DC":                   # issue notes don't show item codes
            del cols[1]
            for r in rows:
                del r["cells"][1]
    if dtype == "TRF":
        party = ("Transfer to", doc["to_name"] or "", [])
        strip = [("From warehouse", doc["wh_name"], 50, False), ("To warehouse", doc["to_name"], 50, False), ("Vehicle / transport", doc["vehicle"], 54, False), ("No. of ctn", num(ctn), 30, True)]
    else:
        party = (T["party"], doc["party"], []) if T["party"] and doc["party"] else ("Warehouse", doc["wh_name"], [])
        strip = [("Warehouse", doc["wh_name"], 60, False), ("Vehicle / transport", doc["vehicle"], 94, False)] + ([("No. of ctn", num(ctn), 30, True)] if dtype != "CNT" else [])
    D = {"title": T["pdf"], "void": doc["void"], "party": party,
         "keys": [(WH_NO.get(dtype, "Doc no."), number), ("Date", nice_date(doc["date"])), ("Reference", doc["ref"]), ("Items", len(lines))],
         "strip": strip, "cols": cols, "rows": rows, "low": 6.2, "left": [_small(doc["notes"], 0.6)] if doc["notes"] else [],
         "sign": {"GRN": ["Received by (store)", "Delivered by (supplier)", "Checked by"], "DC": ["Issued by (store)", "Received by", "Approved by"],
                  "TRF": ["Issued by", "Received by", "Approved by"]}.get(dtype, ["Prepared by", "Checked by", "Approved by"]),
         "foot": f"{number} · {nice_date(doc['date'])}"}
    return _save(path, s, images, [D], number)


# ---- a sample page (Print templates) ---------------------------------------------------------------------------------------
def sample(path, s, kind, images=None):
    c = {"id": 218, "code": "C-0218", "name": "SAMPLE TRADERS", "address": "Shop 01 China Market,\nMurree Road, Rawalpindi.", "whatsapp": "0300-0000000", "phone": "", "terms_days": 30}
    L_ = [(500, "PCS", "", "DVD 8.5 GB", "DVD 8.5 GB (Dual Layer)", 21000), (24, "PCS", "1", "TF 0306", "Standard Desktop Stapler, black & blue", 65000),
          (100, "BOX", "2", "TF 0326", "Staple Pins 24/6, 1000 pcs per box", 9500), (60, "PKT", "1", "GC-30", "Gem Clip Red 30 mm", 8500),
          (36, "DSP", "1", "TF-P40", "Push Pin Coloured, 40 pcs per pack", 12000), (12, "PCS", "", "TF 0211", "Heavy Duty Two Hole Punch", 145000), (48, "PCS", "1", "TF 7893", "Glue Stick 36 g", 11000)]
    lines = [{"kind": "item", "percent": None, "item_id": None, "qty": a, "unit": b, "ctn_qty": n, "code": d, "description": e, "rate": r, "amount": a * r} for a, b, n, d, e, r in L_]
    total = sum(l["amount"] for l in lines)
    inv = {"number": 1001, "date": "2026-12-11", "void": 0, "subtotal": total, "total": total, "tax": 0, "tax_rate": 0, "discount": 0, "bilti_no": "12345", "via": "Daewoo Cargo",
           "ref_no": "", "ctn_count": "6", "customer_message": "", "deliver_to": "", "po_no": ""}
    if kind == "receipt":
        p = {"number": 501, "date": "2026-12-20", "amount": total, "wht": 0, "method": "Cheque", "reference": "000123", "notes": "", "void": 0}
        return receipt(path, s, p, c, 4825000, [{"label": "Invoice #1001", "date": inv["date"], "total": total, "amount": total, "left": 0}], images, total + 4825000)
    return _save(path, s, images, [invoice_doc(s, inv, lines, c, prev=4825000) if kind != "dc" else memo_doc(s, inv, lines, c)], "Sample")
