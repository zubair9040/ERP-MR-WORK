"""Reads a Habib Bank (HBL) purchase order PDF for Upload PO, the same way the old HBL drop page did.

One REQ number = one branch = one invoice / DC. Prices come from the company's HBL rate list and are never billed above the PO rate;
then the prices are trimmed so the totals never go above the PO's own totals (same rule as the HBL pack)."""
import math
import re

MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def branch_code_of(loc):
    """The branch code in the PO's location text: the part before the first dash ('0627-HBL Gulberg'). When that part still has words in front
    ('XX Block DHA Lahore 2337-HBL ...') the code is the number at its end ('2337')."""
    import re
    seg = str(loc or "").split("-")[0].strip()
    m = re.search(r"(?<!\d)(\d{3,5})$", seg)
    return m.group(1) if m else seg


def _cl(s):
    return " ".join(str(s or "").split())


def _num(s):
    try:
        return float(str(s).replace(",", ""))
    except ValueError:
        return None


def _r2(v):
    return math.floor(v * 100 + 0.5 + 1e-9) / 100


def looks_like_hbl(data):
    """True when this PDF is an HBL purchase order."""
    import pymupdf
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
        t = doc[0].get_text() if len(doc) else ""
    except Exception:  # noqa: BLE001
        return False
    return "Habib Bank Limited" in t and "PURCHASE ORDER" in t.upper() and "Req" in t and "Serial" in t


def parse(data):
    """-> {po, date (YYYY-MM-DD), header: {excl, tax, incl}, rows: [{line, loc, person, phone, item, desc, uom, qty, price, tax, net, req}]}"""
    import pymupdf
    doc = pymupdf.open(stream=data, filetype="pdf")
    po, status, date, totals = "", "", "", None
    rows = []
    for pi, page in enumerate(doc):
        words = [(w[0], w[1], w[4]) for w in page.get_text("words")]            # x, top, text
        if pi == 0:
            for x_, y_, t in words:
                if not po and re.fullmatch(r"\d{5}-\d{3}", t):
                    po = t
                if not status and re.fullmatch(r"(?i)APPROVED|OPEN|CLOSED|CANCELLED|CANCELED", t):
                    status = t.upper()
            dm = next(((x_, y_, t) for x_, y_, t in words if re.fullmatch(r"\d{1,2}-[A-Z]{3}-", t)), None)
            if dm:
                yr = next((t for x_, y_, t in words if re.fullmatch(r"\d{4}", t) and 0 < y_ - dm[1] < 30 and abs(x_ - dm[0]) < 40), "")
                m = re.fullmatch(r"(\d{1,2})-([A-Z]{3})-", dm[2])
                if yr and m and m.group(2) in MONTHS:
                    date = f"{yr}-{MONTHS[m.group(2)]:02d}-{int(m.group(1)):02d}"
        comments = [y_ for x_, y_, t in words if t.startswith("Comments") and x_ < 100]
        c_y = min(comments) if comments else None
        lo = 250 if pi == 0 else 206
        hi = (c_y - 4) if c_y is not None else 740
        body = [(x_, y_, t) for x_, y_, t in words if lo <= y_ < hi]
        if c_y is not None:
            amts = sorted([(y_, t) for x_, y_, t in words if y_ >= c_y and x_ > 700 and re.fullmatch(r"[\d,]+\.\d\d", t)])
            if len(amts) >= 4:
                totals = {"excl": _num(amts[0][1]), "tax": _num(amts[1][1]), "incl": _num(amts[3][1])}
        anchors = sorted([(y_, t) for x_, y_, t in body if x_ > 900 and re.fullmatch(r"\d{6}", t)])
        if not anchors:
            continue
        cur = [[] for _ in anchors]
        for x_, y_, t in body:
            idx = -1
            for k, (ay, _t) in enumerate(anchors):
                if ay <= y_ + 1.5:
                    idx = k
            if idx < 0:
                if rows and 70 < x_ < 250:                    # a wrapped branch name continued from the previous page
                    rows[-1]["w"].append((x_, y_, t))
                continue
            cur[idx].append((x_, y_, t))
        rows += [{"w": w} for w in cur]

    def col(ws, lo_, hi_):
        return " ".join(t for x_, y_, t in sorted((w for w in ws if lo_ <= w[0] < hi_), key=lambda w: (round(w[1]), w[0])))

    out = []
    for r in rows:
        ws = r["w"]
        d = {"line": "".join(t for x_, y_, t in sorted((w for w in ws if w[0] < 70), key=lambda w: w[1])),
             "loc": col(ws, 70, 188), "person": col(ws, 188, 245), "phone": col(ws, 245, 309), "item": col(ws, 309, 372), "desc": col(ws, 372, 477),
             "uom": col(ws, 556, 595), "qty": col(ws, 595, 660), "price": col(ws, 660, 720), "tax": col(ws, 720, 790), "net": col(ws, 790, 900),
             "req": col(ws, 900, 5000)}
        d["person"] = d["person"].replace("MUHAMMA D", "MUHAMMAD").replace("MOHAMMA D", "MOHAMMAD")
        out.append({k: _cl(v) for k, v in d.items()})
    return {"po": po, "status": status, "date": date, "header": totals or {}, "rows": out}


def _totals(dcs):
    exu = gsu = exr = gsr = nr = 0.0
    for d in dcs:
        ls = [l for l in d["lines"] if l["qty"] > 0]
        ex = sum(l["qty"] * l["price"] for l in ls)
        gst = sum(l["qty"] * l["price"] * l["tax"] for l in ls)
        exu += ex
        gsu += gst
        exr += _r2(ex)
        gsr += _r2(gst)
        nr += _r2(ex + gst)
    return {"ex": max(_r2(exu), _r2(exr)), "gs": max(_r2(gsu), _r2(gsr)), "net": max(_r2(exu + gsu), _r2(nr))}


def build(parsed, rates, cap=True):
    """Branch requests with their lines priced from the HBL rate list. rates = {code: (name, unit, price)}.
    -> {dcs, warnings, missing, rate_rows, ours: {ex, gs, net}, po: {excl, tax, incl}}"""
    order, by = [], {}
    for r in parsed["rows"]:
        if r["req"] not in by:
            by[r["req"]] = {"req": r["req"], "loc": r["loc"], "cc": branch_code_of(r["loc"]), "person": r["person"], "phone": r["phone"], "lines": []}
            order.append(r["req"])
    missing, rate_rows, warnings = set(), {}, []
    for r in parsed["rows"]:
        code = r["item"]
        qty = _num(r["qty"])
        bp = _num(r["price"])
        if qty is None or bp is None:
            warnings.append(f"Line {r['line']}: could not read the quantity or price.")
            continue
        qty = int(round(qty))
        pr = rates.get(code)
        if pr and pr[2] and pr[2] > 0:
            name, unit, price = pr[0], pr[1], float(pr[2])
            mr = price
            if cap and bp > 0 and mr > bp:
                price = bp
        else:
            missing.add(code)
            name, unit, price = r["desc"], r["uom"], bp
        m = re.search(r"(\d+)\s*%", r["tax"] or "")
        tax = int(m.group(1)) / 100 if m else 0.18
        by[r["req"]]["lines"].append({"code": code, "name": name, "unit": unit, "qty": qty, "origQty": qty, "price": price, "tax": tax, "po_price": bp})
    dcs = [by[k] for k in order]
    for d in dcs:
        d["lines"].sort(key=lambda l: l["code"])
    T = parsed.get("header") or {}
    cuts = []
    if cap and T.get("excl") is not None:                 # never go above the PO's own totals: trim the biggest taxed line a little
        lines = [(d, l) for d in dcs for l in d["lines"]]
        for _ in range(30):
            t = _totals(dcs)
            oe = t["ex"] - T["excl"]
            og = (t["gs"] - T["tax"]) / 0.18 if T.get("tax") is not None else 0
            oi = (t["net"] - T["incl"]) / 1.18 if T.get("incl") is not None else 0
            worst = max(oe, og, oi)
            if worst <= 0.0049:
                break
            r_ = worst + 0.004
            best = None
            for d, l in lines:
                if l["tax"] > 0 and l["qty"] > 0:
                    a = l["qty"] * l["price"]
                    if not best or a > best[2]:
                        best = (d, l, a)
            if not best:
                break
            best[1]["price"] = max(0, best[1]["price"] - r_ / best[1]["qty"])
            cuts.append(r_)
    ours = _totals(dcs)
    agg = {}
    for d in dcs:                                           # PO price against what we bill, per item (after any trimming)
        for l in d["lines"]:
            e = agg.setdefault((l["code"], l["po_price"]), {"code": l["code"], "name": l["name"], "po_price": l["po_price"], "qty": 0, "amt": 0.0,
                                                           "mr": (rates.get(l["code"]) or (0, 0, 0))[2] or None})
            e["qty"] += l["qty"]
            e["amt"] += l["qty"] * l["price"]
    rate_rows = {}
    for k, e in agg.items():
        e["our_price"] = e["amt"] / e["qty"] if e["qty"] else 0
        e["diff"] = round(e["po_price"] * e["qty"] - e["amt"], 2)       # how much the PO pays more than we bill on this item
        rate_rows[k] = e
    for d in dcs:
        d["ex"] = _r2(sum(l["qty"] * l["price"] for l in d["lines"]))
    if missing:
        ms = sorted(missing)
        warnings.append(f"No HBL rate (or rate 0) for {len(ms)} item(s): " + ", ".join(ms[:8]) + (f" and {len(ms) - 8} more" if len(ms) > 8 else "") + ". The bank's own price was used for these. Set the rates in HBL item rates.")
    if T.get("excl") is not None:
        s = sum((_num(r["net"]) or 0) for r in parsed["rows"])
        if abs(s - T["excl"]) > 0.011:
            warnings.append(f"The lines of the PDF add up to {s:,.2f} but the PDF says {T['excl']:,.2f}. Check that every line was read.")
    if not parsed["rows"]:
        warnings.append("No PO lines were found in this PDF.")
    return {"dcs": dcs, "warnings": warnings, "missing": sorted(missing), "rate_rows": sorted(rate_rows.values(), key=lambda e: (e["code"], e["po_price"])),
            "ours": ours, "po": T, "trimmed": bool(cuts)}
