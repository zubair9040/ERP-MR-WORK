"""Upload a customer's purchase order (PDF or Excel) and let the ERP make the invoice(s) from it.

A PDF can carry several request (REQ) numbers: every REQ number becomes its own invoice (own branch, own REQ no.), all with the same PO no.
An Excel order sheet has no PO / REQ number inside, so those are typed on the preview screen. Nothing is saved until the preview is confirmed."""
import difflib
import io
import re

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from .auth import rep_filter
from .companies import customer_company, get_company
from .db import commit, q, settings, to_rate, x
from .wording import offered, overlay, own_prices, text as own_text

bp = Blueprint("poread", __name__, url_prefix="/po-read")


def _guard(cid):
    """Same customer rules as everywhere else: a sales rep reaches only their own customers, a company-locked login only its company's."""
    from .sales import get_customer
    return get_customer(cid)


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
def read_pdf_islami(data):
    """BankIslami-style purchase order PDF. Returns {po_no, date, note, incl_tax, rows:[{desc, unit, req, branch, location, ship_to, qty, price}]}."""
    import pymupdf
    doc = pymupdf.open(stream=data, filetype="pdf")
    out = {"po_no": "", "date": "", "note": "", "incl_tax": False, "rows": []}
    saved = None                                    # table columns of the last page that had a header (later pages continue the table without one)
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
        cont = len(head) < 3
        if cont:
            if not saved:
                continue
            order, cols, edges, sn_edge, hy = saved
            top = max([w[3] for w in words if w[4] == "OPEN" and w[1] < 400] or [hy - 20])
            hy = top - 18                           # body starts just under the page's address block
        else:
            hy = head["desc"][1]
        cols = {} if not cont else cols                                   # column name -> centre x of its header words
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
        if not cont:
            order = [k for k in ("sn", "desc", "unit", "prep", "req", "branch", "loc", "ship", "qty", "price", "total") if k in cols]
            if not {"desc", "qty", "price", "req"} <= set(order):
                continue
            no_w = next((w for w in words if w[4] == "No" and abs(w[1] - hy) < 40 and w[0] < 60), None)
            sn_edge = (no_w[2] + 6) if no_w else cols["desc"] - 40
            edges = [(cols[a] + cols[b]) / 2 for a, b in zip(order, order[1:])]
            saved = (order, cols, edges, sn_edge, hy)

        def col_of(w):
            if "sn" in order and w[0] < sn_edge:
                return "sn"
            xc = (w[0] + w[2]) / 2
            k = 1 if "sn" in order else 0
            while k < len(order) - 1 and (w[0] if order[k] == "desc" else xc) > edges[k]:       # description text is left-aligned: judge it by where a word starts
                k += 1
            return order[k]
        foot = [w[1] for w in words if w[4] == "Note" and w[0] < 60 and w[1] > page.rect.height * 0.8]      # the "Note: system generated document / Page x of y" footer
        bottom = min([w[1] for w in words if w[4] == "Total:" and w[1] > hy] + foot + [page.rect.height])
        body = [w for w in words if hy + (0 if cont else 20) < w[1] < bottom - 3]
        anchors = sorted([w for w in body if col_of(w) == "sn" and w[4].isdigit()], key=lambda w: w[1])
        if not anchors:
            continue
        ys = [(a[1] + a[3]) / 2 for a in anchors]
        if cont and out["rows"]:                    # lines at the top that belong to the item cut by the page break, e.g. "(Bata)"
            tail = [w for w in body if (w[1] + w[3]) / 2 < ys[0] - 8]
            if tail:
                tl = " ".join(w[4] for w in sorted(tail, key=lambda w: (round(w[1] / 4), w[0])) if col_of(w) == "desc")
                out["rows"][-1]["desc"] = (out["rows"][-1]["desc"] + " " + tl).strip()
            body = [w for w in body if (w[1] + w[3]) / 2 >= ys[0] - 8]
        cuts = [hy + (0 if cont else 20)] + [(ys[i] + ys[i + 1]) / 2 for i in range(len(ys) - 1)] + [bottom]
        for i in range(len(anchors)):
            cell = {k: [] for k in order}
            for w in body:
                yc = (w[1] + w[3]) / 2
                if cuts[i] <= yc < cuts[i + 1]:
                    cell["desc" if col_of(w) == "unit" and w[4] in ("x", "X", "\u00d7", "*") else col_of(w)].append(w)     # the "x" in "Size 100 x 18mm" is part of the description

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
                out["rows"].append({"desc": txt("desc"), "unit": txt("unit").lstrip("- "), "req": txt("req"), "branch": txt("branch"), "location": txt("loc"),
                                    "ship_to": txt("ship"), "qty": qty, "price": price or 0})
    # an item cut by the page break has its Req.# / branch split over two pages ("PR-BI-" + "03628"): it belongs to the same request as the item above, never a new invoice
    prev = None
    for r in out["rows"]:
        if prev and not re.search(r"\d{3,}\s*$", r["req"] or ""):
            r["req"], r["branch"], r["location"], r["ship_to"] = prev["req"], prev["branch"], prev["location"] or r["location"], prev["ship_to"]
        prev = r
    return out


def _js_note(text):
    """JS Bank 'Note to Supplier' block: branch heading, address, then names and phone numbers. Returns (address, person, phone)."""
    m = re.search(r"Note to Supplier:?(.*?)(?:Please arrange|Amount in Words|TERMS)", text, re.S)
    if not m:
        return "", "", ""
    lines = [ln.strip() for ln in m.group(1).splitlines() if ln.strip()][1:]          # the first line is the branch heading
    addr = lines[0] if lines and not re.match(r"^[\d\s\-+()]+$", lines[0]) else ""
    person = ""
    for ln in lines[1:]:
        if re.fullmatch(r"(Mr\.?\s+|Ms\.?\s+|Mrs\.?\s+)?[A-Za-z][A-Za-z .]{2,40}", ln) and not re.search(r"manager|officer|head|operations|branch|phone|mobile|cell|contact|direct", ln, re.I):
            person = ln
            break
    mob = re.search(r"(?:\+?92[\s\-]?|0)3\d{2}[\s\-]?\d{7}", m.group(1))
    phone = re.sub(r"[\s]", "", mob.group(0)) if mob else ""
    if phone.startswith("+92") or phone.startswith("92"):
        phone = "0" + re.sub(r"^\+?92-?", "", phone)
    return re.sub(r",?\s*(Karachi|Lahore)?\s*0\d{2}[\d\-\s]{6,}$", lambda k: (", " + k.group(1)) if k.group(1) else "", addr).strip(" ,"), person, phone


def read_pdf_js(data):
    """JS Bank purchase order (Oracle layout, wide page): S. No / Description / Unit / Req Prepared By / Req Number / Department Name /
    Location Code / Ship To Location / Quantity / Price (Incl. Tax) / Total (Incl. Tax). One PO = one branch; every Req Number is its own invoice.
    Item names wrap above and below the S. No; the item list can run on to the next pages (one, two or four pages)."""
    import pymupdf
    doc = pymupdf.open(stream=data, filetype="pdf")
    text = "".join(p.get_text() for p in doc)
    out = {"po_no": "", "date": "", "note": "", "incl_tax": bool(re.search(r"Incl\.?\s*Tax", text)), "rows": [], "person": "", "phone": "", "branch_code": ""}
    m = re.search(r"Order\s*No\s*:?\s*(PO-[A-Z]+-\d+|[A-Z0-9][A-Z0-9\-/]+)", text)
    out["po_no"] = m.group(1).strip() if m else ""
    m = re.search(r"Dated\s*:?\s*(\d{2}-\d{2}-\d{4})", text)
    out["date"] = m.group(1) if m else ""
    m = re.search(r"Description:\s*(.+)", text)
    out["note"] = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    m = re.search(r"\((\d{3,5})\)", out["note"]) or re.search(r"(\d{3,5})\s*$", out["note"])
    if not m:
        m = re.search(r"Note to Supplier:[^\n]*?\(?(\d{3,5})\)?\s*\n", text)
    out["branch_code"] = m.group(1) if m else ""
    addr, out["person"], out["phone"] = _js_note(text)
    deliver = ""
    w1 = doc[0].get_text("words")                    # 'To Be Delivered At:' address: the words right of the label, left of 'Bill To:', down to 'PO Status'
    tb = next((w for w in w1 if w[4] == "To" and w[0] < 80 and any(v[4] == "Be" and abs(v[1] - w[1]) < 3 for v in w1)), None)
    if tb:
        bt = min([w[0] for w in w1 if w[4] == "Bill" and abs(w[1] - tb[1]) < 6] or [doc[0].rect.width * 0.6])
        st_ = min([w[1] for w in w1 if w[4] == "PO" and w[0] < 80 and w[1] > tb[1]] or [tb[1] + 40])
        ws_ = sorted([w for w in w1 if tb[1] - 12 < w[1] < st_ - 2 and 140 < w[0] < bt - 10], key=lambda w: (round(w[1] / 4), w[0]))
        deliver = re.sub(r"\s+", " ", " ".join(w[4] for w in ws_)).strip(" ,")
    out["deliver"] = re.sub(r",?\s*PK$", "", deliver).strip(" ,") or addr
    cols, ended = None, False
    for page in doc:
        if ended:                        # the item list is over (its Total: was printed): the rest is terms and conditions
            break
        words = page.get_text("words")
        qw = next((w for w in words if w[4] == "Quantity"), None)
        hdr = [w for w in words if qw and abs(w[1] - qw[1]) < 4] if qw else []
        if hdr and any(w[4] == "Description" for w in hdr):
            hdr.sort(key=lambda w: w[0])
            labels, cur = [], [hdr[0]]
            for w in hdr[1:]:
                if w[0] - cur[-1][2] > 9:
                    labels.append(cur)
                    cur = [w]
                else:
                    cur.append(w)
            labels.append(cur)
            names = [" ".join(w[4] for w in lb) for lb in labels]
            keys = []
            for nm in names:
                low = nm.lower()
                keys.append("sn" if low.startswith("s.") else "desc" if low.startswith("description") else "unit" if low == "unit" else
                            "prep" if "prepared" in low else "req" if "number" in low else "dept" if "department" in low else
                            "loc" if low.startswith("location") else "ship" if low.startswith("ship") else "qty" if low.startswith("quantity") else
                            "price" if low.startswith("price") else "total" if low.startswith("total") else low)
            spans = [(lb[0][0], lb[-1][2]) for lb in labels]
            edges = [(spans[i][1] + spans[i + 1][0]) / 2 for i in range(len(spans) - 1)]
            if keys[0] == "sn":
                edges[0] = spans[0][1] + 8                   # item names start just right of the S. No column
            if "desc" in keys and keys.index("desc") < len(edges):
                edges[keys.index("desc")] = spans[keys.index("desc") + 1][0] - 5      # a long item name runs up to the Unit column
            cols = (keys, edges)
            top = max(w[3] for w in hdr) + 1
        elif cols:
            ow = [w for w in words if w[4] == "OPEN" and w[1] < page.rect.height * 0.5]
            top = (max(w[3] for w in ow) + 2) if ow else 60
        else:
            continue
        keys, edges = cols
        def nxt(w):                      # the word right after w on the same line
            return next((v[4] for v in sorted(words, key=lambda v: v[0]) if abs(v[1] - w[1]) < 3 and 0 < v[0] - w[2] < 15), "")
        stops = [w[1] for w in words if w[1] > top and (w[4] in ("Total:", "TERMS") or (w[4] in ("Note", "Amount") and w[0] < 100 and nxt(w) in ("to", "in")))]
        foot = [w[1] for w in words if w[4] == "Note" and w[1] > page.rect.height * 0.85]          # 'Note : This is a system generated report' + page number
        ended = bool(stops)
        bottom = min(stops + foot + [page.rect.height])
        body = [w for w in words if top < w[1] and w[3] < bottom + 1]

        def col_of(w):
            xc = (w[0] + w[2]) / 2
            k = 0
            while k < len(edges) and (w[0] if keys[k] == "desc" else xc) > edges[k]:
                k += 1
            return keys[k]
        anchors = sorted([w for w in body if col_of(w) == "sn" and w[4].isdigit()], key=lambda w: w[1])
        ys = [(a[1] + a[3]) / 2 for a in anchors]
        if out["rows"]:            # lines at the top of a page that finish the item cut by the page break
            tail = [w for w in body if not ys or (w[1] + w[3]) / 2 < ys[0] - 7]
            if tail and (not ys or min((w[1] + w[3]) / 2 for w in tail) < ys[0] - 7):
                tl = " ".join(w[4] for w in sorted(tail, key=lambda w: (round(w[1] / 4), w[0])) if col_of(w) == "desc")
                out["rows"][-1]["desc"] = (out["rows"][-1]["desc"] + " " + tl).strip()
                body = [w for w in body if ys and (w[1] + w[3]) / 2 >= ys[0] - 7]
        if not anchors:
            continue
        cuts = [top] + [(ys[i] + ys[i + 1]) / 2 for i in range(len(ys) - 1)] + [bottom]
        for i in range(len(anchors)):
            cell = {}
            for w in body:
                yc = (w[1] + w[3]) / 2
                if cuts[i] <= yc < cuts[i + 1]:
                    cell.setdefault(col_of(w), []).append(w)

            def txt(k):
                lines = {}
                for w in sorted(cell.get(k, []), key=lambda w: (round(w[1]), w[0])):
                    lines.setdefault(round(w[1] / 4), []).append(w[4])
                return " ".join(" ".join(v) for _, v in sorted(lines.items())).strip()
            qty, price = _num(txt("qty")), _num(txt("price"))
            if txt("desc") and qty is not None:
                out["rows"].append({"desc": txt("desc"), "unit": txt("unit"), "req": txt("req"), "branch": txt("ship"), "location": txt("loc"),
                                    "ship_to": txt("ship"), "qty": qty, "price": price or 0})
    prev = None
    for r in out["rows"]:               # a Req Number cut by the page break: the item belongs to the request above it
        if prev and not re.search(r"\d{3,}\s*$", r["req"] or ""):
            r["req"] = prev["req"]
        prev = r
    return out


def read_pdf(data):
    """Reads a purchase-order PDF: Bank Alfalah's layout is recognised by its 'Operating Unit' line, otherwise the BankIslami layout is used."""
    import pymupdf
    doc = pymupdf.open(stream=data, filetype="pdf")
    text = "".join(p.get_text() for p in doc)
    if "Operating Unit" in text and "Ship To" in text:
        return read_pdf_alfalah(doc, text)
    if "JS BANK" in text.upper() and re.search(r"Order\s*No\s*:?\s*PO-JS-", text):
        return read_pdf_js(data)
    return read_pdf_islami(data)


def read_pdf_alfalah(doc, text):
    """Bank Alfalah PO: one block per item (description, unit, qty, price, amount, ship-to branch, then 'Req.#' and 'Need By Date').
    The 'Operating Unit' says Conventional or Islamic. Prices are exclusive of GST."""
    out = {"po_no": "", "date": "", "note": "", "incl_tax": "inclusive of gst" in text.lower() and "exclusive of gst" not in text.lower(), "rows": [], "bank_type": ""}
    m = re.search(r"Order\s*#\s*:?\s*\n?\s*(\d+)", text)
    out["po_no"] = m.group(1) if m else ""
    m = re.search(r"Order Date\s*:?\s*\n?\s*(\d{2}-[A-Z]{3}-\d{2})", text)
    out["date"] = m.group(1) if m else ""
    m = re.search(r"Operating Unit\s*:?\s*\n?\s*(.+)", text)
    ou = m.group(1) if m else ""
    out["bank_type"] = "Islamic" if "islamic" in ou.lower() else ("Conventional" if "conventional" in ou.lower() else "")
    stream = []                                  # every body word with a y that keeps counting across pages
    last_y = None
    trailer = {"Serial", "(From", "-", "To)"}
    for pn, page in enumerate(doc):
        words = page.get_text("words")
        hdr = next((w for w in words if w[4] == "Sr." and w[0] < 40), None)
        top = (hdr[3] + 3) if hdr else 60        # page 1: below the column headings; later pages: below the 'Purchase Order' title
        stop = min([w[1] for w in words if w[4] == "Grand" and w[1] > top] or [page.rect.height])
        body = [w for w in words if top < w[1] < stop - 2]
        if pn and last_y is not None:
            # an item cut by the page break: the end of its Serial / Req.# / Need By lines is printed at the top of this page, above the next
            # item. Those words go back to the end of the page before, so the cut item keeps its own Req.# (and the next item its own qty).
            first = min([w[1] for w in body if 40 <= w[0] < 165 and w[4] not in trailer] or [stop])
            carried = [w for w in body if w[3] <= first + 1 and (w[0] < 430 or re.fullmatch(r"Need|By|Date:|\d{2}-[A-Z]{3}-\d{2}", w[4]))]
            if carried:
                y0 = min(w[1] for w in carried)
                for w in carried:
                    stream.append((last_y + 0.5 + (w[1] - y0) / 100, w))
                body = [w for w in body if w not in carried]
        for w in body:
            stream.append((pn * 2000 + w[1], w))
        if body:
            last_y = max(pn * 2000 + w[1] for w in body)
    stream.sort(key=lambda t: (t[0], t[1][0]))
    marks = [y for y, w in stream if w[4] == "Date:"]                # the 'Need By Date:' word ends every item block
    start = -1
    for end in marks:
        blk = [(y, w) for y, w in stream if start < y <= end + 16]
        start = end + 16
        ser = min([y for y, w in blk if w[4] in ("Serial", "Req.#:", "Need") or w[4].startswith("BY:")] or [end])      # the Serial / Req.# / Need By line closes the item
        main = [(y, w) for y, w in blk if y < ser - 1]

        def col(lo, hi):
            return [(y, w) for y, w in main if lo <= w[0] < hi]

        def join(ws):
            lines = {}
            for y, w in sorted(ws, key=lambda t: (round(t[0] / 4), t[1][0])):
                lines.setdefault(round(y / 4), []).append(w[4])
            return " ".join(" ".join(v) for _, v in sorted(lines.items())).strip()
        sn = join([(y, w) for y, w in main if w[0] < 40])
        desc, unit = join(col(40, 165)), join(col(165, 225))
        qty, price = _num(join(col(225, 285))), _num(join(col(285, 360)))
        ship = join(col(430, 700))
        rw = next(((y, w) for y, w in blk if w[4] == "Req.#:"), None)
        req = ""
        if rw:
            req = next((w[4] for y, w in sorted(blk, key=lambda t: t[0]) if y > rw[0] and abs(w[0] - rw[1][0]) < 12 and re.fullmatch(r"\d+", w[4])), "")
        if desc and qty is not None and sn.isdigit():
            ship = re.sub(r",?\s*PK\s*$", "", ship).strip()
            out["rows"].append({"desc": desc, "unit": unit, "req": req, "branch": ship, "location": "", "ship_to": ship, "qty": qty, "price": price or 0})
    m = re.search(r"Grand\s+Total\s*\n?\s*([\d,]+(?:\.\d+)?)", text)
    out["grand_total"] = _num(m.group(1)) if m else None
    out["n_items"] = len(re.findall(r"Req\.#:", text))                # every item on the PO has one 'Req.#:' label
    last = next((r["req"] for r in out["rows"] if r["req"]), "")        # no Req.# found anywhere for an item (very rare): it belongs to the REQ above it
    for r in out["rows"]:
        if r["req"]:
            last = r["req"]
        else:
            r["req"] = last
    return out


def check_read(parsed):
    """'' when everything on the PO was read; otherwise what does not add up (items missed, or the total differs from the PO's Grand Total)."""
    rows = parsed.get("rows") or []
    msg = []
    n = parsed.get("n_items")
    if n and n != len(rows):
        msg.append(f"the PO has {n} items but {len(rows)} were read")
    gt = parsed.get("grand_total")
    got = round(sum((r["qty"] or 0) * (r["price"] or 0) for r in rows), 2)
    if gt and abs(got - gt) > 1:
        msg.append(f"the PO Grand Total is {gt:,.2f} but the items read add up to {got:,.2f}")
    return ("CHECK THIS PO against the PDF: " + "; ".join(msg) + ".") if msg else ""


def read_xlsx(data):
    """An order sheet with columns Item Description / UOM / Price / Order Quantity (rows with no quantity are skipped)."""
    out = {"po_no": "", "date": "", "note": "", "incl_tax": True, "rows": []}
    if data[:2] == b"PK" and b"mimetypeapplication/vnd.oasis.opendocument.spreadsheet" in data[:200]:        # an .ods (LibreOffice) order sheet
        from .ods import read_ods
        sheets = read_ods(data)
    else:
        import openpyxl
        sheets = [list(ws.iter_rows(values_only=True)) for ws in openpyxl.load_workbook(io.BytesIO(data), data_only=False)]
    for rows in sheets:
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
def _clean(s):
    """A PO text without the noise the banks add: '(Minimum Qty: 3)', 'Min Order QTY 10', '(1 Pkt = 12 Pcs)', quotes."""
    s = (s or "").lower().replace("\xa0", " ")
    s = re.sub(r"\(\s*(min(imum)?\.?\s*(order\s*)?(qty|quantity)[^)]*|\d+\s*(pkt|pcs|pc|packet)[^)]*)\)", " ", s)
    s = re.sub(r"min(imum)?\.?\s*order\s*(qty|quantity)\s*:?\s*\d+", " ", s)
    s = re.sub(r"min(imum)?\.?\s*(qty|quantity)\s*:?\s*\d+", " ", s)
    return _norm(s)


def _mine(customer_id):
    """Items this customer has its own price for: they win over the same-named item of another list (e.g. the HBL item list)."""
    return {r["item_id"] for r in q("SELECT item_id FROM customer_prices WHERE customer_id = ? AND COALESCE(hidden, 0) = 0", (customer_id,))} if customer_id else set()


def match_items(descs, company_id, customer_id=None):
    """{desc: (item dict, 'exact' | 'close')} using the item name, description, DC name or code. Active items of this company come first; an inactive item
    or one of another company is still found (marked with item['flag']) so a price is never lost just because of that."""
    items = overlay(q("SELECT id, code, name, description, dc_name, unit, price, active, company_id FROM items WHERE kind IN ('item','service')"), customer_id)
    mine = _mine(customer_id)
    if mine:                         # this customer has its own item list: only those items are used (another customer's / company's items never show)
        items = [it for it in items if it["id"] in mine]
    else:
        from .companies import price_mode
        lists = {c["id"] for c in q("SELECT * FROM companies") if price_mode(c) != "customer"}                    # firms with one price list of their own: their items stay with them
        show = offered(customer_id) if company_id in lists else None
        items = [it for it in items if (it["id"] in show if show is not None else it["company_id"] == company_id or it["company_id"] not in lists)]
    ranked = sorted(items, key=lambda it: (0 if it["id"] in mine else 1, 0 if it["active"] else 1, 0 if (it["company_id"] is None or it["company_id"] == company_id) else 1))
    by = {}
    for it in ranked:
        d = dict(it)
        d["flag"] = ("inactive item" if not it["active"] else "") or ("item of another company" if it["company_id"] not in (None, company_id) else "")
        for key in (it["name"], it["dc_name"], it["code"], it["description"]):
            if key:
                by.setdefault(_norm(key), d)
                by.setdefault(_clean(key), d)
    out = {}
    learnt = {}
    if customer_id:                  # what you chose for this customer's PO text before is remembered
        for r in q("SELECT text_key, item_id FROM po_aliases WHERE customer_id = ?", (customer_id,)):
            learnt[r["text_key"]] = r["item_id"]
    by_id = {}
    for d in by.values():
        by_id.setdefault(d["id"], d)
    for desc in descs:
        iid = learnt.get(_clean(desc))
        if iid and iid in by_id:
            d = dict(by_id[iid])
            d["flag"] = d["flag"] or ""
            out[desc] = (d, "exact")
            continue
        for n in (_norm(desc), _clean(desc)):
            if n and n in by:
                out[desc] = (by[n], "exact")
                break
        else:
            n = _clean(desc)
            nums = re.findall(r"\d+", n)
            best = [k for k in (difflib.get_close_matches(n, list(by), n=5, cutoff=0.86) if n else []) if re.findall(r"\d+", k) == nums]     # 25MM is never 19MM
            if best:
                out[desc] = (by[best[0]], "close")
    return out


_COLOURS = r"blue|red|black|green|yellow|pink|orange|white|purple|brown|grey|gray|silver|golden"
_FILL = {"of", "with", "the", "and", "for", "pcs", "pc", "pack", "packet", "each", "my", "per"}


def _words(s):
    s = (s or "").lower()
    s = re.sub(r"\(\s*(min(imum)?\.?\s*(order\s*)?(qty|quantity)[^)]*|\d+\s*(pkt|pcs|pc|packet)[^)]*)\)", " ", s)
    s = re.sub(r"\(\s*pack\s*of\s*\d+\s*(pcs|pc|pieces|sheets)?\s*\)", " ", s)          # JS Bank: '(Pack of 10 Pcs)' is the pack, not a size
    s = re.sub(rf"\b({_COLOURS})\s*[:\-]?\s*\d+\b", r"\1", s)                          # 'Blue 26 Red 5 Black 5': how many of each colour, not a size
    s = re.sub(r"min(imum)?\.?\s*(order\s*)?(qty|quantity)\s*:?\s*\d+", " ", s)
    s = re.sub(r"(\d)([a-z])", r"\1 \2", s)                      # 40mm -> 40 mm
    out = set()
    for w in re.findall(r"[a-z0-9]+", s):
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]                                           # rolls -> roll
        if (len(w) > 1 or w.isdigit()) and w not in _FILL:
            out.add(w)
    return out


def _nums(words):
    return {w for w in words if w.isdigit() and 2 <= len(w) <= 3}          # sizes (25, 40, 150); 4-digit model numbers (3311, 5871) are the bank's own


def suggest(desc, items, n=3, scored_out=False, mine=()):
    """The items of the list that look most like this PO text (shared words first), best first. An item whose numbers differ
    (25MM against 19MM) is left out: it would be the wrong product."""
    dw = _words(desc)
    if not dw:
        return []
    dn = _nums(dw)
    scored = []
    for it in items:
        words = set()
        for key in (it["name"], it["description"], it["dc_name"]):
            words |= _words(key)
        if not words:
            continue
        inum = _nums(words)
        if inum and not inum <= dn:              # the item has a size the PO does not (25 MM against 19 MM): a different product
            continue
        common = dw & words
        sc = 0.5 * len(common) / len(dw | words) + 0.5 * len(common) / len(words)       # shared words, and how much of the item's own name the PO covers
        if inum != dn:
            sc -= 0.08
        if sc >= 0.25:
            scored.append((sc + (0.05 if it["active"] else 0) + (0.1 if it["id"] in mine else 0), it))
    scored.sort(key=lambda t: -t[0])
    return scored[:n] if scored_out else [it for _, it in scored[:n]]


def erp_price(customer_id, co, item):
    """The price saved in the ERP: this customer's own price (where the company prices per customer), else the company's price, else the item's price. In rupees."""
    from .companies import price_mode
    if price_mode(co) == "customer":
        r = q("SELECT price FROM customer_prices WHERE customer_id = ? AND item_id = ?", (customer_id, item["id"]), one=True)
        if r and r["price"]:
            return r["price"] / 100
        if q("SELECT 1 FROM customer_prices WHERE item_id = ? LIMIT 1", (item["id"],)):      # the customer's price is not set, or the item is another customer's: no price is borrowed
            return 0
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


def _existing(cid, po, req):
    """Live invoices already made for this customer's PO (and REQ, when given)."""
    po = (po or "").strip()
    if not po:
        return []
    # same PO number (any capitals / spaces) under this customer or another customer record with the same name
    sql = """SELECT id, number, date, ref_no FROM invoices WHERE void = 0 AND UPPER(REPLACE(TRIM(po_no), ' ', '')) = ?
             AND customer_id IN (SELECT id FROM customers WHERE id = ? OR LOWER(TRIM(name)) = (SELECT LOWER(TRIM(name)) FROM customers WHERE id = ?))"""
    args = [po.upper().replace(" ", ""), cid, cid]
    if req is not None:
        sql += " AND UPPER(REPLACE(TRIM(ref_no), ' ', '')) = ?"
        args.append((req or "").strip().upper().replace(" ", ""))
    return [dict(r) for r in q(sql + " ORDER BY id", args)][:8]


def build(parsed, customer_id, incl_tax):
    """The prices always come from the ERP's saved lists, never from the PO."""
    co = get_company(customer_company(customer_id))
    descs = {r["desc"] for r in parsed["rows"]}
    m = match_items(descs, co["id"] if co else None, customer_id)
    every = overlay(q("SELECT id, code, name, description, dc_name, unit, price, active FROM items WHERE kind IN ('item','service')"), customer_id)
    mine_ = _mine(customer_id)
    all_items = [it for it in every if it["id"] in mine_] if mine_ else every
    others = [it for it in every if it["id"] not in mine_] if mine_ else []
    if mine_ and descs - set(m):                 # not in this customer's own list: look in the whole item list too
        for d_, (it_, how_) in match_items(descs - set(m), co["id"] if co else None, None).items():
            m[d_] = ({**it_, "flag": it_.get("flag") or "not in this customer's price list"}, how_)
    tax_rate = float(co["default_tax_rate"] or 0) / 100 if co and co["gst_registered"] else 0.0
    groups = {}
    for r in parsed["rows"]:
        key = r["req"] or ""
        g_ = groups.setdefault(key, {"req": key, "branch": r["branch"], "location": r["location"], "ship_to": r["ship_to"], "lines": [],
                                     "po_no": parsed.get("po_no", ""), "date": parsed.get("date", ""), "src": parsed.get("src", ""), "incl": bool(parsed.get("incl_tax")),
                                     "bank_type": parsed.get("bank_type", "")})
        it, how = m.get(r["desc"], (None, ""))
        sc, seen_ = [], {}
        for sc_, s_ in suggest(r["desc"], all_items, n=12, scored_out=True, mine=mine_):      # the same name twice in the list counts once (the one with a price wins)
            k_ = _norm(s_["name"])
            if k_ in seen_:
                if not seen_[k_][2] and erp_price(customer_id, co, s_):
                    sc[seen_[k_][1]] = (sc_, s_)
                    seen_[k_] = (sc_, seen_[k_][1], True)
                continue
            seen_[k_] = (sc_, len(sc), bool(erp_price(customer_id, co, s_)))
            sc.append((sc_, s_))
        if others and (not sc or sc[0][0] < 0.5):       # nothing good in the customer's own list: the rest of the item list
            known = {_norm(x_["name"]) for _, x_ in sc}
            sc += [(a_, b_) for a_, b_ in suggest(r["desc"], others, n=6, scored_out=True) if _norm(b_["name"]) not in known]
            sc.sort(key=lambda t: -t[0])
        sc = sc[:3]
        shared = len(_words(r["desc"]) & (_words(sc[0][1]["name"]) | _words(sc[0][1]["description"]))) if sc else 0
        if not it and sc and sc[0][0] >= 0.6 and shared >= 2 and (len(sc) == 1 or sc[0][0] - sc[1][0] >= 0.12):      # a one-word item ('POINTER') is only offered
            it, how = {**dict(sc[0][1]), "flag": "not in this customer's price list" if mine_ and sc[0][1]["id"] not in mine_ else ""}, "close"            # one clearly best item: used, but marked 'check match'
        price_ex = erp_price(customer_id, co, it) if it else 0
        sugg = []
        if not it or not price_ex:                                     # nothing found, or found without a price: offer the closest items of the list
            for _sc, s_ in sc:
                sugg.append({"code": s_["code"], "name": s_["name"], "unit": s_["unit"] or "", "price": round(erp_price(customer_id, co, s_), 4)})
        po_ex = round(r["price"] / (1 + tax_rate), 4) if (g_["incl"] and r["price"]) else (r["price"] or 0)        # the PO price before tax (JS Bank prints prices with tax)
        from_po = not price_ex and bool(po_ex)
        g_["lines"].append({**r, "code": it["code"] if it else "", "how": how, "item_name": it["name"] if it else "", "unit_out": (it["unit"] if it and it["unit"] else r["unit"]), "flag": (it["flag"] if it else ""),
                            "price_ex": round(price_ex or po_ex, 4), "po_price": r["price"], "po_ex": po_ex, "from_po": from_po, "sugg": sugg})
    tax = float(co["default_tax_rate"] or 0) / 100 if co and co["gst_registered"] else 0.0
    for g_ in groups.values():
        g_["po_total"] = round(sum(l["qty"] * l["po_price"] for l in g_["lines"]), 2)             # as printed on the PO (prices include tax)
        g_["tax"] = tax if g_["incl"] else 0.0                        # a PO that already includes tax is compared with the invoice total with GST; an exclusive PO with the amount before GST
        g_["erp_total"] = round(sum(l["qty"] * l["price_ex"] for l in g_["lines"]) * (1 + g_["tax"]), 2)
        mb = re.match(r"\s*(\d+)", g_["branch"] or "")
        g_["branch_code"] = _branch_code(customer_id, parsed.get("branch_code") or (mb.group(1) if mb else ""))
        g_["deliver_to"] = (g_["ship_to"] + (f" ({g_['location']})" if g_["location"] else "")).strip()
        if parsed.get("deliver"):                   # JS Bank: the branch name and its full delivery address
            g_["deliver_to"] = (g_["ship_to"] + " - " + parsed["deliver"]).strip(" -")
        g_["person"], g_["phone"] = parsed.get("person", ""), parsed.get("phone", "")
        g_["dups"] = _existing(customer_id, g_["po_no"], g_["req"])
        g_["same_po"] = [] if g_["dups"] else _existing(customer_id, g_["po_no"], None)
        g_["batches"] = [dict(b) for b in q("SELECT id, po_no, date FROM po_batches WHERE void = 0 AND customer_id = ? AND UPPER(REPLACE(TRIM(po_no), ' ', '')) = ?",
                                            (customer_id, (g_["po_no"] or "").strip().upper().replace(" ", "")))] if (g_["po_no"] or "").strip() else []
    return list(groups.values())


# ---- routes -----------------------------------------------------------------------------------------------------
def _item_pick(cid, co):
    """The items of this customer with your ERP price for this customer (before tax), for typing a code or a name on the PO check screen."""
    cp, show = own_prices(cid), offered(cid)
    kp = {r["item_id"]: r["price"] for r in q("SELECT item_id, price FROM item_company_prices WHERE company_id = ?", (co["id"],))} if co else {}
    out = []
    for it in overlay(q("SELECT id, code, name, description, unit, price FROM items WHERE active = 1 AND kind IN ('item','service') AND code != '' ORDER BY code"), cid):
        if show is not None and it["id"] not in show:
            continue
        pr = cp[it["id"]] if it["id"] in cp else (kp.get(it["id"]) or it["price"] or 0)
        out.append({"code": it["code"], "name": (it["description"] or it["name"] or "")[:90], "unit": it["unit"] or "", "price": round(pr / 100, 4) if pr else 0})
    return out


def _unzip(blobs):
    """A .zip from the bank (e.g. JS Bank's PO_PO-JS-72370_0.zip) is opened: its PDF / Excel files are read as if uploaded one by one."""
    import zipfile
    out = []
    for name, data in blobs:
        if name.lower().endswith(".zip") or data[:4] == b"PK\x03\x04" and not name.lower().endswith((".xlsx", ".xlsm", ".ods")):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    for info in z.infolist():
                        inner = info.filename.rsplit("/", 1)[-1]
                        if info.is_dir() or inner.startswith((".", "__")) or not inner.lower().endswith((".pdf", ".xlsx", ".xlsm", ".ods")) or info.file_size > 30_000_000:
                            continue
                        out.append((inner, z.read(info)))
            except zipfile.BadZipFile:
                out.append((name, data))
            continue
        out.append((name, data))
    return out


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
        _guard(cid)
        blobs = _unzip([(f.filename, f.read()) for f in files])
        from . import poread_hbl
        hbl_files = [(n, d) for n, d in blobs if n.lower().endswith(".pdf") and poread_hbl.looks_like_hbl(d)]
        if hbl_files:
            if len(hbl_files) != len(blobs):
                flash("HBL purchase orders go in on their own: upload the HBL PO file(s) separately from the other banks' POs.", "err")
                return render_template("poread/index.html", custs=custs, cid=cid)
            return _hbl_preview(hbl_files, cid)
        groups, problems = [], []
        import io as _io

        class _F:                      # the file bytes were read once above
            def __init__(self, n, d):
                self.filename, self._d = n, d

            def read(self):
                return self._d
        for f in [_F(n, d) for n, d in blobs]:
            try:
                parsed = read_pdf(f.read()) if f.filename.lower().endswith(".pdf") else read_xlsx(f.read())
            except Exception as e:  # noqa: BLE001 - tell which file is bad, keep the others
                problems.append(f"{f.filename}: could not be read ({e})")
                continue
            parsed["src"] = f.filename
            if not parsed["rows"]:
                problems.append(f"{f.filename}: no items with a quantity were found")
                continue
            chk = check_read(parsed)
            if chk:
                problems.append(f"{f.filename}: {chk}")
            if not parsed["po_no"]:
                parsed["po_no"] = re.sub(r"\.[A-Za-z]+$", "", f.filename)         # an Excel order sheet has no PO number inside: its file name is offered, change it if needed
            groups += build(parsed, cid, bool(parsed["incl_tax"]))
        for pr in problems:
            flash(pr, "err")
        if not groups:
            return render_template("poread/index.html", custs=custs, cid=cid)
        co = get_company(customer_company(cid))
        return render_template("poread/preview.html", groups=groups, nfiles=len(files), cid=cid, item_pick=_item_pick(cid, co), cname=next((c["name"] for c in custs if c["id"] == cid), ""),
                               gst=bool(co and co["gst_registered"]), cur=settings().get("currency", "Rs"))
    return render_template("poread/index.html", custs=custs, cid=request.args.get("customer_id", type=int))


def _hbl_preview(files, cid):
    """HBL purchase orders: one invoice / DC per branch request, HBL rates, never above the PO."""
    import json
    from . import hbl, poread_hbl
    comp, hcust = hbl.co(), hbl.customer()
    if not comp or not hcust or hcust["id"] != cid:
        flash("This is an HBL purchase order. Choose the company that has HBL switched on in the company bar, and the HBL head-office customer (see 'HBL setup & old record').", "err")
        return redirect(url_for("poread.index", customer_id=cid))
    hbl.ensure_items()
    rates = {r["code"]: (r["name"], r["unit"], r["price"]) for r in q("SELECT * FROM hbl_company_items WHERE company_id = ? AND active = 1", (comp["id"],))}
    pos = []
    for name, data in files:
        try:
            parsed = poread_hbl.parse(data)
        except Exception as e:  # noqa: BLE001
            flash(f"{name}: could not be read ({e})", "err")
            continue
        if not parsed["po"] or not parsed["rows"]:
            flash(f"{name}: no HBL PO number or lines were found.", "err")
            continue
        b = poread_hbl.build(parsed, rates)
        have = q("SELECT COUNT(*) AS n FROM hbl_dcs d JOIN po_batches p ON p.id = d.batch_id WHERE p.customer_id = ? AND p.po_no = ? AND p.void = 0", (cid, parsed["po"]), one=True)["n"]
        pos.append({"po": parsed["po"], "date": parsed["date"], "src": name, "have": have,
                    "have_url": url_for("sales.invoices", po=parsed["po"]), "note": hbl.history_note(parsed["po"], comp["id"]), "po_hdr": b["po"], **{k: v for k, v in b.items() if k != "po"}})
    if not pos:
        return redirect(url_for("poread.index", customer_id=cid))
    for p in pos:
        p["payload"] = {"po": p["po"], "date": p["date"], "header": p["po_hdr"], "dcs": p["dcs"]}
    payload = json.dumps([p["payload"] for p in pos])
    return render_template("poread/hbl_preview.html", pos=pos, payload=payload, cid=cid, cname=hcust["name"], cur=settings().get("currency", "Rs"))


@bp.route("/hbl-make", methods=["POST"])
def hbl_make():
    """Creates the invoices / DCs of the checked HBL POs (the same as the old HBL drop page did)."""
    import json
    from . import hbl
    cid = request.form.get("customer_id", type=int)
    _guard(cid)
    hcust = hbl.customer()
    if not hbl.co() or not hcust or hcust["id"] != cid:
        flash("Choose the company that has HBL switched on, and the HBL head-office customer.", "err")
        return redirect(url_for("poread.index", customer_id=cid))
    try:
        data = json.loads(request.form.get("payload") or "[]")
    except ValueError:
        data = []
    made, skipped, last = 0, 0, ""
    f = request.form
    for pi, p in enumerate(data):
        if not f.get("on_" + str(p.get("po"))):
            continue
        date = f.get("date_" + str(p.get("po"))) or p.get("date")
        dcs = []
        for di, d in enumerate(p.get("dcs") or []):
            if not f.get(f"d_{pi}_{di}"):                       # a request that was unticked is not made
                continue
            lines = []
            for li, l in enumerate(d["lines"]):
                if not f.get(f"x_{pi}_{di}_{li}"):
                    continue
                try:
                    qty = float(f.get(f"q_{pi}_{di}_{li}") or 0)
                    price = float(f.get(f"p_{pi}_{di}_{li}") or 0)
                except ValueError:
                    continue
                if f.get("usepo_" + str(p.get("po"))) and l.get("po_price") and l["po_price"] > price and float(l["price"]) == price:
                    price = l["po_price"]                      # bill the item at the PO price (only where it was not edited by hand)
                if qty <= 0:
                    continue
                lines.append({**l, "qty": qty, "price": price, "origQty": l.get("origQty", qty)})
            if lines:
                dcs.append({**d, "lines": lines})
        if not dcs:
            continue
        created, sk, b, note = hbl.import_dcs(hcust, str(p["po"]), date, p.get("header"), dcs)
        made += len(created)
        skipped += sk
        last = str(p["po"])
        if note:
            flash(note, "err")
    if not made:
        flash("Nothing was created" + (" (those requests already exist in the ERP)." if skipped else "."), "err")
        return redirect(url_for("poread.index", customer_id=cid))
    flash(f"{made} invoices / DCs were made from the HBL PO." + (f" {skipped} request(s) were already in the ERP and kept." if skipped else "")
          + " Now tick the delivered DCs on the Invoices screen and press Make bill pack.", "ok")
    return redirect(url_for("sales.invoices", po=last))


def _add_item(cid, text, unit, rate):
    """Adds a new item (named as the PO says) to this customer's company, with the price typed on the preview as this customer's own price."""
    from .companies import price_mode
    co = get_company(customer_company(cid))
    name = re.sub(r"\s+", " ", re.sub(r"\(\s*(min(imum)?\.?\s*(order\s*)?(qty|quantity)[^)]*)\)|min(imum)?\.?\s*order\s*(qty|quantity)\s*:?\s*\d+", " ", text, flags=re.I)).strip() or text
    base = name.upper()[:60]
    code, n = base, 1
    while q("SELECT 1 FROM items WHERE code = ? COLLATE NOCASE", (code,)):
        n += 1
        code = f"{base[:55]}-{n}"
    custom = price_mode(co) == "customer"
    iid = x("INSERT INTO items (code, name, description, unit, price, kind, active, company_id, dc_name) VALUES (?,?,?,?,?,'item',1,?,?)",
            (code, name, text, unit or "Each", 0 if custom else rate, co["id"] if co else None, name))
    if custom:           # always part of this customer's own list (even with no price yet), so it shows in this customer's item list
        x("INSERT OR REPLACE INTO customer_prices (customer_id, item_id, price, updated_at) VALUES (?,?,?,datetime('now'))", (cid, iid, rate or 0))
    return q("SELECT * FROM items WHERE id = ?", (iid,), one=True)


@bp.route("/make", methods=["POST"])
def make():
    from .orders import make_invoice
    f = request.form
    cid = f.get("customer_id", type=int)
    _guard(cid)
    made, skipped = [], []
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
            if not it and f.get(f"new_{gi}_{li}") and f.get(f"desc_{gi}_{li}", "").strip():
                it = _add_item(cid, f.get(f"desc_{gi}_{li}", "").strip(), f.get(f"unit_{gi}_{li}", "").strip(), rate)       # ticked "add to my item list"
                code = it["code"]
            dsc = f.get(f"desc_{gi}_{li}", "").strip()
            if it and dsc and _clean(dsc):                            # remember: this customer's PO text = this item
                x("INSERT INTO po_aliases (customer_id, text_key, item_id, updated_at) VALUES (?,?,?,datetime('now')) "
                  "ON CONFLICT(customer_id, text_key) DO UPDATE SET item_id = excluded.item_id, updated_at = excluded.updated_at", (cid, _clean(dsc), it["id"]))
            lines.append({"item_id": it["id"] if it else None, "code": code if it else "", "description": (own_text(it, cid) if it else f.get(f"desc_{gi}_{li}", "").strip()),
                          "unit": f.get(f"unit_{gi}_{li}", "").strip(), "qty": qty, "rate": rate, "amount": round(qty * rate), "ctn_qty": ""})
        if not lines:
            continue
        dup = _existing(cid, f.get("po_no_%d" % gi, ""), f.get("req_%d" % gi, ""))
        if dup and not f.get("dupok_%d" % gi):
            skipped.append(f"{f.get('po_no_%d' % gi, '')} / REQ {f.get('req_%d' % gi, '')} (already invoice {', '.join('#' + str(d['number']) for d in dup)})")
            continue
        po_amt = f.get("pototal_%d" % gi, "").strip()
        btype = f.get("btype_%d" % gi, "").strip()
        iid = make_invoice(cid, None, f"From PO {f.get('po_no_%d' % gi, '')}" + (f" ({btype} branch)" if btype else "") + (f". Amount on the PO: {po_amt}" if po_amt else ""), lines)
        x("UPDATE invoices SET po_no = ?, ref_no = ?, branch_code = ?, deliver_to = ? WHERE id = ?",
          (f.get("po_no_%d" % gi, "").strip(), f.get("req_%d" % gi, "").strip(), f.get("bc_%d" % gi, "").strip(), f.get("to_%d" % gi, "").strip(), iid))
        if f.get("cp_%d" % gi, "").strip() or f.get("cph_%d" % gi, "").strip():
            x("UPDATE invoices SET contact_person = ?, contact_phone = ? WHERE id = ?", (f.get("cp_%d" % gi, "").strip(), f.get("cph_%d" % gi, "").strip(), iid))
        if btype in ("Conventional", "Islamic"):
            x("UPDATE invoices SET branch_type = ? WHERE id = ?", (btype, iid))
            bc = f.get("bc_%d" % gi, "").strip().lstrip("0")
            if bc:            # teach the branch its type, so later bills of that branch (typed by hand) are filtered the same way
                x("UPDATE customer_branches SET branch_type = ? WHERE customer_id = ? AND LTRIM(code, '0') = ? AND COALESCE(branch_type, '') = ''", (btype, cid, bc))
        made.append(iid)
    commit()
    if skipped:
        flash("Not made again, already in the ERP: " + "; ".join(skipped) + ". Tick \"Make it again\" on that PO to make it once more.", "err")
    if not made:
        if not skipped:
            flash("Nothing was ticked, so no invoice was made.", "err")
        return redirect(url_for("poread.index", customer_id=cid))
    nums = [r["number"] for r in q(f"SELECT number FROM invoices WHERE id IN ({','.join('?' * len(made))}) ORDER BY id", made)]
    flash(f"{len(made)} invoice(s) made from the PO: {', '.join(str(n) for n in nums)}.", "ok")
    return redirect(url_for("sales.invoices", q=request.form.get("po_no_0", "")) if len(made) > 1 else url_for("sales.invoice_view", iid=made[0]))
