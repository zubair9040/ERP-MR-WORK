"""Import customers, items and open invoices from QuickBooks Excel / CSV exports."""
import csv
import io
import json
import os
import re
import secrets
from datetime import date, datetime, timedelta

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, url_for

from .auth import roles
from .db import commit, next_number, now, q, to_paisa, today, x

bp = Blueprint("importer", __name__, url_prefix="/import")

KINDS = {
    "customers": "Customers (QuickBooks: Reports > List > Customer Contact List)",
    "items": "Items (an Excel price list, or QuickBooks: Reports > List > Item Price List). A column 'Rates GST exclusive' is used as the price",
    "open_invoices": "Open invoices / bill-wise balances (QuickBooks: Reports > Customers & Receivables > Open Invoices)",
    "bipl_bills": "Bank Islami working sheet: the UNPAID bills of the tab COMBINE BILLING (bill date = its DC date from the tab FROM DC, address from the tab Address)",
    "bipl_year": "Bank Islami yearly sales sheet (tab BILLS, one row per item, or the checked file with the tab ITEMS (every line)): every bill is made and marked PAID, unless its 'Will be' column says Unpaid. A number already used by another customer's bill gets a letter (A, B...); a Bank Islami bill already in the ERP is skipped",
    "old_bills": "Old bills with their items (the Excel working sheet, tab BILLS: one row per item, with INVO# and DC no). Each invoice number becomes an invoice; you choose which stay unpaid",
}


# ---- reading files ----------------------------------------------------------------------------
def read_table(file_storage):
    return read_tables(file_storage)[0]


def _sheet_rows(ws, max_blank=300):
    """The rows of a sheet up to its last filled row: a working sheet whose 'used range' runs to the millionth row is cut after a long run of empty rows."""
    rows, blank = [], 0
    for row in ws.iter_rows(values_only=True):
        r = ["" if v is None else v for v in row]
        if any(v != "" for v in r):
            rows.append(r)
            blank = 0
        else:
            blank += 1
            if blank > max_blank:
                break
            rows.append(r)
    while rows and not any(v != "" for v in rows[-1]):
        rows.pop()
    return rows


def read_named_tables(file_storage):
    """[(sheet name, rows)] of an Excel file: used by the imports that need more than one tab (e.g. the Bank Islami working sheet)."""
    name = (file_storage.filename or "").lower()
    raw = file_storage.read()
    if name.endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        named = [(ws.title, _sheet_rows(ws)) for ws in wb.worksheets]
        from . import cocheck
        cocheck.check(wb.properties.title, named[0][1] if named else [])
        return named
    if name.endswith(".ods"):
        from .ods import read_ods
        return [(f"Sheet{n + 1}", t) for n, t in enumerate(read_ods(raw))]
    raise ValueError("This import needs the Excel working sheet (.xlsx) with all its tabs.")


def read_tables(file_storage):
    """Every sheet of an Excel file (or the one table of a CSV), each as a list of rows: the importer uses the first sheet that has the right headings."""
    name = (file_storage.filename or "").lower()
    raw = file_storage.read()
    if name.endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        tables = [_sheet_rows(ws) for ws in wb.worksheets]
        from . import cocheck
        cocheck.check(wb.properties.title, tables[0] if tables else [])
        return tables
    if name.endswith(".ods"):
        from .ods import read_ods
        tables = read_ods(raw)
        from . import cocheck
        cocheck.check("", tables[0] if tables else [])
        return tables
    if name.endswith(".xls"):
        raise ValueError("Old .xls files aren't supported. In Excel choose File > Save As > Excel Workbook (.xlsx), "
                         "or export from QuickBooks as CSV.")
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    tbl = [row for row in csv.reader(io.StringIO(text))]
    from . import cocheck
    cocheck.check("", tbl)
    return [tbl]


def norm(h):
    return re.sub(r"[^a-z0-9/]+", " ", str(h or "").lower()).strip()


def find_header(rows, must_any):
    for n, row in enumerate(rows[:30]):
        cells = [norm(c) for c in row]
        if any(any(m == c or c.startswith(m) for c in cells) for m in must_any):
            return n, cells
    raise ValueError("Couldn't find the column headings in this file. Make sure you picked the right import type.")


def col(cells, *names, exact=False):
    for nm in names:
        for k, c in enumerate(cells):
            if (c == nm) if exact else (c == nm or c.startswith(nm)):
                return k
    return None


def cell(row, k):
    if k is None or k >= len(row):
        return ""
    v = row[k]
    return v.strip() if isinstance(v, str) else v


def money(v):
    if v in ("", None):
        return 0
    if isinstance(v, (int, float)):
        return to_paisa(repr(v))
    s = str(v).strip().replace(",", "").replace("PKR", "").replace("Rs", "").strip()
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        p = to_paisa(s)
    except ValueError:
        return 0
    return -p if neg else p


def to_date(v):
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (int, float)) and 20000 < v < 80000:  # Excel serial date
        return (date(1899, 12, 30) + timedelta(days=int(v))).isoformat()
    s = str(v or "").strip()
    for f in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d-%b-%Y", "%d-%b-%y", "%d.%m.%Y", "%d-%m-%y", "%d/%m/%y"):
        try:
            return datetime.strptime(s, f).date().isoformat()
        except ValueError:
            pass
    return None


def terms_days(v):
    m = re.search(r"(\d+)", str(v or ""))
    return int(m.group(1)) if m else None


# ---- parsers --------------------------------------------------------------------------------
def parse_customers(rows):
    h, cells = find_header(rows, ["customer", "name"])
    c_name = col(cells, "customer", "name", "full name")
    addr_cols = [k for k, c in enumerate(cells) if c.startswith("bill to") or c.startswith("billing address")
                 or c in ("address", "street", "street1", "street2", "city")]
    out = []
    for row in rows[h + 1:]:
        name = str(cell(row, c_name) or "").strip()
        if not name or name.lower().startswith("total"):
            continue
        addr = [str(cell(row, k)).strip() for k in addr_cols if str(cell(row, k)).strip()]
        if addr and addr[0].lower() == name.lower():
            addr = addr[1:]
        out.append({
            "name": name,
            "contact": str(cell(row, col(cells, "primary contact", "contact")) or ""),
            "phone": str(cell(row, col(cells, "main phone", "phone")) or ""),
            "whatsapp": str(cell(row, col(cells, "mobile", "whatsapp", "cell", "alt phone")) or ""),
            "email": str(cell(row, col(cells, "main email", "email")) or ""),
            "address": "\n".join(addr),
            "rep": str(cell(row, col(cells, "rep", "sales rep")) or ""),
            "terms": terms_days(cell(row, col(cells, "terms"))),
            "balance": money(cell(row, col(cells, "balance total", "balance", "open balance"))),
        })
    return out


def _more_codes(cells, row):
    """The warehouse columns of an item list: 'Retail code', 'Stock software code' and 'In 1 carton'. Only the columns that are in the file come back."""
    def txt(v):
        return " ".join((str(int(v)) if isinstance(v, float) and v == int(v) else str(v or "")).split()).upper()
    out = {}
    for key, names in (("retail_code", ("retail code",)), ("stock_code", ("stock software code", "stock code"))):
        k = col(cells, *names)
        if k is not None:
            out[key] = txt(cell(row, k))
    k = col(cells, "in 1 carton", "pcs per carton", "pieces per carton")
    if k is not None:
        v = cell(row, k)
        out["pcs_per_ctn"] = float(v) if isinstance(v, (int, float)) and v > 0 else 0
    return out


def parse_items_excl(rows):
    """A price list with a column 'Rates GST exclusive' (the sample file, an export of the Items page, or a bank's working sheet).
    The price is the GST-exclusive rate, because the 18% is added on the bill. Every other column is optional: Description (printed on invoices),
    Brand (for your record only, never printed), Cost code, Category, Group, Unit and one 'Price - <company>' column per company."""
    from .db import to_rate
    hdr = None
    for n, row in enumerate(rows[:40]):
        cells = [norm(c) for c in row]
        if any(c.startswith("rates gst exclusive") or c.startswith("rate gst exclusive") for c in cells):
            hdr = (n, cells)
            break
    if not hdr:
        return None
    h, cells = hdr
    c_price = next(k for k, c in enumerate(cells) if c.startswith("rate") and "exclusive" in c)
    c_code = col(cells, "mr working codes", "working code", "item code", "code")
    c_item = col(cells, "item", "item name", "name", exact=True)
    if c_item is None:
        c_item = next((k for k, c in enumerate(cells) if (c.startswith("item") or c.startswith("name")) and not c.startswith("item code")), None)
    c_desc = col(cells, "description")
    c_brand = col(cells, "brand")
    c_cost = col(cells, "cost code", "exp code", "hbl code", "expense code")
    c_unit = col(cells, "unit", "u/m")
    c_cat = col(cells, "category")
    c_grp = col(cells, "group")
    c_dc = col(cells, "dc name", "dc print name", "name printed on the dc")
    c_cust = col(cells, "customer")
    c_show = col(cells, "show on new invoices")
    comp_cols = {}
    for co_ in q("SELECT id, name, code FROM companies"):
        for k, c in enumerate(cells):
            if c.startswith("price") and (norm(co_["name"]) in c or (co_["code"] and norm(co_["code"]) == c.replace("price", "").strip())):
                comp_cols[co_["id"]] = k
    from .sales import ITEM_CATEGORIES
    cats = {c.lower(): c for c in ITEM_CATEGORIES}
    cats.update({"stationery": "Stationery item", "hygiene": "Hygiene product", "cleaning": "Hygiene product", "shrink wraping": "Shrink wrapping", "shrink roll": "Shrink wrapping"})
    out, seen = [], {}
    for row in rows[h + 1:]:
        name = " ".join(str(cell(row, c_item) or "").split())
        code = cell(row, c_code)
        if not name or code in ("", None):
            continue
        code = (str(int(code)) if isinstance(code, float) and code == int(code) else str(code)).strip().upper()
        code = " ".join(code.split())
        cust = str(cell(row, c_cust) or "").strip() if c_cust is not None else ""
        v = cell(row, c_price)
        cc = str(cell(row, c_cost) or "").strip().upper() if c_cost is not None else ""
        first = seen.get((code, cust.upper()))
        if first and cust and cc and cc != (first["cost_code"] or ""):       # the same code twice for one customer with another cost code is another article (HBL: BALL PEN RED at 3 rates): it gets its own item code
            code = f"{code} / {cc}"
            first = seen.get((code, cust.upper()))
        if first:                                     # still the same: one row per item and customer can be kept, so the others are reported, not lost silently
            if cc != (first["cost_code"] or "") or (isinstance(v, (int, float)) and to_rate(f"{float(v):.4f}") != first["price"]):
                first.setdefault("twice", []).append(f"{cc or 'no cost code'} at {v}")
            continue
        item = {"code": code, "name": name, "kind": "item", "percent": 0, "price": to_rate(f"{float(v):.4f}") if isinstance(v, (int, float)) else 0,
                "description": None, "brand": None, "cost_code": None, "category": None, "grp": None, "unit": "", "company_prices": {}, "customer": cust}
        if c_desc is not None:
            item["description"] = str(cell(row, c_desc) or "").strip()
        if c_brand is not None:
            item["brand"] = str(cell(row, c_brand) or "").strip()
        if c_cost is not None:
            item["cost_code"] = str(cell(row, c_cost) or "").strip().upper()
        if c_cat is not None:
            item["category"] = cats.get(str(cell(row, c_cat) or "").strip().lower(), "")
        if c_grp is not None:
            item["grp"] = str(cell(row, c_grp) or "").strip()
        if c_dc is not None:
            item["dc_name"] = " ".join(str(cell(row, c_dc) or "").split())
        if c_unit is not None:
            item["unit"] = str(cell(row, c_unit) or "").strip()
        item.update(_more_codes(cells, row))
        if c_show is not None and str(cell(row, c_show) or "").strip():       # "No" = an old item: it stays on the old bills but is not offered on a new invoice
            item["hidden"] = 1 if str(cell(row, c_show)).strip().lower() in ("no", "n", "0", "hide", "old") else 0
        item["price_set"] = isinstance(v, (int, float))          # a typed 0 means "no price"; an empty cell leaves the saved price as it is
        for cid_, k in comp_cols.items():
            pv = cell(row, k)
            if isinstance(pv, (int, float)) and pv:
                item["company_prices"][cid_] = to_rate(f"{float(pv):.4f}")
        seen[(code, cust.upper())] = item
        out.append(item)
    return out


def parse_items(rows):
    special = parse_items_excl(rows)
    if special is not None:
        return special
    h, cells = find_header(rows, ["item", "name"])
    c_item = col(cells, "item", "name")
    c_type = col(cells, "type", exact=True)
    c_price = col(cells, "price", "sales price", "rate", "cost")
    out = []
    for row in rows[h + 1:]:
        code = str(cell(row, c_item) or "").strip()
        if not code or code.lower().startswith("total"):
            continue
        typ = str(cell(row, c_type) or "").lower()
        price_raw = cell(row, c_price)
        kind, pct = "item", 0
        if "subtotal" in typ or code.upper().replace(" ", "") == "SUBTOTAL":
            kind = "subtotal"
        elif "discount" in typ or str(price_raw).strip().endswith("%"):
            kind = "discount"
            m = re.search(r"-?\d+(\.\d+)?", str(price_raw))
            pct = -abs(float(m.group(0))) if m else 0
        elif "service" in typ or "other charge" in typ:
            kind = "service"
        unit = " ".join(str(cell(row, col(cells, "u/m", "unit", "u m")) or "").split())
        if re.fullmatch(r"\d+(\.\d+)?", unit):         # a bank's list sometimes has a quantity under UNIT: that is not a unit of measure
            unit = ""
        nm = " ".join(code.split())
        out.append({"code": " ".join(nm.split(":")[-1].strip().upper().split()), "name": nm, "kind": kind, "percent": pct,
                    "description": str(cell(row, col(cells, "description", "sales description")) or ""),
                    "brand": str(cell(row, col(cells, "brand", "brand name")) or "").strip() or None,
                    "unit": unit,
                    "price": 0 if kind in ("subtotal", "discount") else money(price_raw), **_more_codes(cells, row)})
    return out


def parse_open_invoices(rows):
    h, cells = find_header(rows, ["type"])
    c_type = col(cells, "type", exact=True)
    c_date = col(cells, "date", exact=True)
    c_num = col(cells, "num", "number", "no", exact=True)
    c_due = col(cells, "due date")
    c_open = col(cells, "open balance", "amount due", "balance")
    c_amt = col(cells, "amount", exact=True)
    c_name = col(cells, "name", "customer", exact=True)
    c_memo = col(cells, "memo", exact=True)
    out, customer = [], None
    for row in rows[h + 1:]:
        typ = str(cell(row, c_type) or "").strip()
        if not typ:
            text = next((str(v).strip() for v in row[:max(c_type or 1, 1)] if str(v).strip()), "")
            if text and not text.lower().startswith("total"):
                customer = text
            continue
        name = str(cell(row, c_name) or "").strip() if c_name is not None else ""
        cust = name or customer
        if not cust:
            continue
        amt = money(cell(row, c_open))
        if not amt:
            continue
        out.append({"customer": cust, "type": typ, "date": to_date(cell(row, c_date)), "num": str(cell(row, c_num) or "").strip(),
                    "due": to_date(cell(row, c_due)), "open": amt, "total": money(cell(row, c_amt)) if c_amt is not None else amt,
                    "memo": str(cell(row, c_memo) or "").strip() if c_memo is not None else ""})
    return out


def parse_old_bills(rows):
    """The BILLS tab of a working sheet: one row per item (DENO = quantity, NAME OF ITEMS, UNIT, PRICE INCLUSIVE TAX, ..., DC/NO, INVO#, ...).
    Returns one dict per invoice number with its lines."""
    hdr = None
    for n, row in enumerate(rows[:60]):
        cells = [norm(c) for c in row]
        if "deno" in cells and any(c.startswith("invo") for c in cells) and any("price inclusive" in c for c in cells):
            hdr = (n, cells)
            break
    if not hdr:
        raise ValueError("No bills found: this file needs a tab with the columns DENO, NAME OF ITEMS, PRICE INCLUSIVE TAX and INVO#.")
    h, cells = hdr
    c_qty, c_item, c_unit = col(cells, "deno"), col(cells, "name of items"), col(cells, "unit")
    c_incl = next(k for k, c in enumerate(cells) if "price inclusive" in c)
    c_dc, c_inv = col(cells, "dc"), next(k for k, c in enumerate(cells) if c.startswith("invo"))
    c_req, c_po, c_loc, c_cc, c_date = col(cells, "requisition"), col(cells, "pono"), col(cells, "deliver"), col(cells, "cost code"), col(cells, "date")
    customer = ""
    for row in rows[:h]:
        for v in row:
            if isinstance(v, str) and v.strip().upper().startswith("M/S "):
                customer = v.strip()[4:].strip()
    out = {}
    for row in rows[h + 1:]:
        qty, incl, inv = cell(row, c_qty), cell(row, c_incl), cell(row, c_inv)
        name = str(cell(row, c_item) or "").strip()
        if not isinstance(qty, (int, float)) or not isinstance(incl, (int, float)) or not isinstance(inv, (int, float)) or not name or not qty or int(inv) < 1:
            continue
        d = out.setdefault(int(inv), {"number": int(inv), "dc": "", "date": "", "req": "", "po": "", "loc": "", "cc": "", "customer": customer, "lines": []})
        dcv = cell(row, c_dc)
        if isinstance(dcv, (int, float)) and dcv:
            d["dc"] = str(int(dcv))
        dt = cell(row, c_date)
        if dt and not d["date"]:
            d["date"] = to_date(dt) or ""
        for key, c_ in (("req", c_req), ("po", c_po), ("loc", c_loc), ("cc", c_cc)):
            v = cell(row, c_)
            if v not in ("", None, "-", 0) and not d[key]:
                d[key] = str(v).strip()
        d["lines"].append({"desc": name, "unit": str(cell(row, c_unit) or "").strip(), "qty": float(qty), "incl": float(incl)})
    for d in out.values():
        d["total_incl"] = round(sum(l["qty"] * l["incl"] for l in d["lines"]), 2)
    return sorted(out.values(), key=lambda d: d["number"])


def parse_bipl_combine(named):
    """The Bank Islami working sheet. Tab COMBINE BILLING: one row per item (DENO = quantity, NAME OF ITEMS, UNIT, PRICE without tax, COST CODE = our item code, DC NO#,
    INVOICE#, Requisition, PONO, Deliver-To, branch COST CODE, person, contact). The date of each bill is the date of its DC (tab FROM DC) and the branch address comes from
    the tab Address (by branch code). Returns one dict per invoice number, in the shape of parse_old_bills."""
    comb = next((rows for n, rows in named if n.strip().upper() == "COMBINE BILLING"), None)
    if comb is None:
        raise ValueError("The tab COMBINE BILLING was not found in this file.")
    hdr = None
    for n, row in enumerate(comb[:80]):
        cells = [norm(c) for c in row]
        if "deno" in cells and any(c.startswith("invoice") for c in cells) and "name of items" in cells:
            hdr = (n, cells)
            break
    if not hdr:
        raise ValueError("The tab COMBINE BILLING needs the columns DENO, NAME OF ITEMS, PRICE and INVOICE#.")
    h, cells = hdr
    c_qty, c_item, c_unit = cells.index("deno"), cells.index("name of items"), col(cells, "unit")
    c_price = next(k for k, c in enumerate(cells) if c == "price")
    c_dc = next((k for k, c in enumerate(cells) if c.startswith("dc")), None)
    c_inv = next(k for k, c in enumerate(cells) if c.startswith("invoice"))
    c_req, c_po, c_loc = col(cells, "requisition"), col(cells, "pono"), col(cells, "deliver")
    cc_cols = [k for k, c in enumerate(cells) if c == "cost code"]
    c_code, c_bcode = (cc_cols[0], cc_cols[1]) if len(cc_cols) > 1 else (None, cc_cols[0] if cc_cols else None)
    c_person, c_phone = (c_bcode + 1, c_bcode + 2) if c_bcode is not None else (None, None)
    customer = ""
    for row in comb[:h]:
        for v in row:
            if isinstance(v, str) and v.strip().upper().startswith("M/S "):
                customer = v.strip()[4:].strip()
    # the date of every DC (tab FROM DC): the latest date on its lines
    dc_date = {}
    fd = next((rows for n, rows in named if n.strip().upper() == "FROM DC"), [])
    fh = next((n for n, row in enumerate(fd[:80]) if "deno" in [norm(c) for c in row] and any(norm(c).startswith("dc no") for c in row)), None)
    if fh is not None:
        fc = [norm(c) for c in fd[fh]]
        k_dc, k_date = next(k for k, c in enumerate(fc) if c.startswith("dc no")), col(fc, "date")
        for row in fd[fh + 1:]:
            no, dt = cell(row, k_dc), to_date(cell(row, k_date)) if k_date is not None else None
            if isinstance(no, (int, float)) and no and dt:
                dc_date[int(no)] = max(dc_date.get(int(no), ""), dt)
    # branch addresses (tab Address): by branch code
    addr = {}
    ad = next((rows for n, rows in named if n.strip().upper() == "ADDRESS"), [])
    ah = next((n for n, row in enumerate(ad[:20]) if any(norm(c) == "branch code" for c in row)), None)
    if ah is not None:
        ac = [norm(c) for c in ad[ah]]
        k_code, k_name, k_addr = col(ac, "branch code"), col(ac, "branch name"), col(ac, "branch address")
        for row in ad[ah + 1:]:
            code = str(cell(row, k_code) if cell(row, k_code) not in (None, "") else "").strip()
            code = code[:-2] if code.endswith(".0") else code
            if code:
                addr[code.lstrip("0")] = (str(cell(row, k_name) or "").strip(), " ".join(str(cell(row, k_addr) or "").split()))
    out = {}
    for row in comb[h + 1:]:
        qty, price, inv = cell(row, c_qty), cell(row, c_price), cell(row, c_inv)
        name = " ".join(str(cell(row, c_item) or "").split())
        if not isinstance(qty, (int, float)) or not isinstance(price, (int, float)) or not isinstance(inv, (int, float)) or not name or not qty or int(inv) < 1:
            continue
        d = out.setdefault(int(inv), {"number": int(inv), "dc": "", "date": "", "req": "", "po": "", "loc": "", "cc": "", "customer": customer, "lines": [], "person": "", "phone": "",
                                      "branch": "", "address": "", "date_from_dc": False})
        dcv = cell(row, c_dc) if c_dc is not None else None
        if isinstance(dcv, (int, float)) and dcv and not d["dc"]:
            d["dc"] = str(int(dcv))
        for key, c_ in (("req", c_req), ("po", c_po), ("loc", c_loc), ("cc", c_bcode), ("person", c_person), ("phone", c_phone)):
            v = cell(row, c_) if c_ is not None else None
            v = str(int(v)) if isinstance(v, float) and v == int(v) else v
            if v not in ("", None, "-", 0, "0") and not d[key]:
                d[key] = " ".join(str(v).split())
        code = cell(row, c_code) if c_code is not None else ""
        d["lines"].append({"desc": name, "unit": str(cell(row, c_unit) or "").strip(), "qty": float(qty), "excl": float(price), "incl": round(float(price) * 1.18, 6),
                           "code": " ".join(str(code or "").upper().split())})
    for d in out.values():
        d["total_incl"] = round(sum(l["qty"] * l["excl"] for l in d["lines"]) * 1.18, 2)
        if d["dc"].isdigit() and int(d["dc"]) in dc_date:
            d["date"], d["date_from_dc"] = dc_date[int(d["dc"])], True
        nm, ad_ = addr.get(d["cc"].lstrip("0"), ("", ""))
        d["branch"], d["address"] = nm or d["loc"], ad_
        d["deliver_to"] = "\n".join(p for p in (d["branch"], ad_) if p)
    return sorted(out.values(), key=lambda d: d["number"])


def _txt(v):
    return "" if v in (None, "", 0, "0") else " ".join((str(int(v)) if isinstance(v, float) and v == int(v) else str(v)).split())


def _parse_bipl_items_tab(rows, inv_rows=None):
    """The tab 'ITEMS (every line)' of BIPL_2025_invoices_with_items.xlsx: Invoice no (file), DC, Date in ERP, Branch code, Branch, Item code, Item, Unit, Qty,
    Price (excl GST), Amount excl GST, GST 18%, Amount with GST. The dates are already final (1 January moved to 31 December).
    The 2026 file also has PO no, REQ no and 'Will be' (Paid / Unpaid); its tab INVOICES gives the contact person and number of each bill.
    No 'Will be' column: every bill is paid."""
    cells = [norm(c) for c in rows[0]]
    k_po, k_req, k_will = (cells.index(n) if n in cells else None for n in ("po no", "req no", "will be"))
    k = {name: cells.index(name) for name in ("invoice no file", "dc", "date in erp", "branch code", "branch", "item code", "item", "unit", "qty")}
    k_price = next(i for i, c in enumerate(cells) if c.startswith("price"))
    k_tot = next((i for i, c in enumerate(cells) if c.startswith("amount with gst")), None)
    out, order = {}, []
    for row in rows[1:]:
        inv, qty, price = cell(row, k["invoice no file"]), cell(row, k["qty"]), cell(row, k_price)
        if isinstance(inv, float) and inv == int(inv):
            inv = int(inv)
        if inv in ("", None) or not isinstance(qty, (int, float)) or not isinstance(price, (int, float)) or not qty:
            continue
        key = str(inv).strip()
        d = out.get(key)
        if d is None:
            dcv, cc = cell(row, k["dc"]), cell(row, k["branch code"])
            loc = " ".join(str(cell(row, k["branch"]) or "").split())
            d = out[key] = {"number": key, "dc": str(int(dcv)) if isinstance(dcv, float) and dcv == int(dcv) else str(dcv or "").strip(),
                            "date": to_date(cell(row, k["date in erp"])) or "", "req": "", "po": "", "loc": loc, "branch": loc, "deliver_to": loc,
                            "cc": str(int(cc)) if isinstance(cc, float) and cc == int(cc) else str(cc or "").strip(), "customer": "", "lines": [], "person": "", "phone": "",
                            "address": "", "date_from_dc": True, "total_incl": 0.0}
            order.append(key)
        code = cell(row, k["item code"])
        code = str(int(code)) if isinstance(code, float) and code == int(code) else code
        for key_, c_ in (("po", k_po), ("req", k_req)):
            if c_ is not None and not d[key_]:
                d[key_] = _txt(cell(row, c_))
        if k_will is not None and str(cell(row, k_will) or "").strip().lower() == "unpaid":
            d["paid"] = False
        d["lines"].append({"desc": " ".join(str(cell(row, k["item"]) or "").split()), "unit": str(cell(row, k["unit"]) or "").strip(), "qty": float(qty), "excl": float(price),
                           "incl": round(float(price) * 1.18, 6), "code": " ".join(str(code or "").upper().split())})
        t_ = cell(row, k_tot) if k_tot is not None else None
        d["total_incl"] += float(t_) if isinstance(t_, (int, float)) else float(qty) * float(price) * 1.18
    if inv_rows:                                            # tab INVOICES: contact person / number, PO, REQ and Paid / Unpaid of each bill
        ic = [norm(c) for c in inv_rows[0]]
        if "invoice no file" in ic:
            ki = {n: (ic.index(n) if n in ic else None) for n in ("invoice no file", "po no", "req no", "contact person", "contact no", "will be", "total with gst")}
            for row in inv_rows[1:]:
                d = out.get(_txt(cell(row, ki["invoice no file"])))
                if not d:
                    continue
                for key_, n in (("po", "po no"), ("req", "req no"), ("person", "contact person"), ("phone", "contact no")):
                    if ki[n] is not None and not d[key_]:
                        d[key_] = _txt(cell(row, ki[n]))
                if ki["will be"] is not None and str(cell(row, ki["will be"]) or "").strip().lower() == "unpaid":
                    d["paid"] = False
                tot = cell(row, ki["total with gst"]) if ki["total with gst"] is not None else None
                if isinstance(tot, (int, float)) and abs(tot - d["total_incl"]) < 2:
                    d["_bill_total"] = float(tot)             # the bill's own total, not the sum of rounded line amounts
    for d in out.values():
        d["total_incl"] = round(d.pop("_bill_total", d["total_incl"]), 2)
        d.setdefault("paid", True)
    return [out[k_] for k_ in order]


def parse_bipl_year(named):
    """The Bank Islami yearly sales sheet. Tab BILLS: DENO (qty), NAME OF ITEMS, UNIT, PRICE (without tax), ..., COST CODE (our item code), DC/ NO, INVOICE NO., Requisition, PONO,
    Deliver-To, COST CODE (branch), person, phone, DATE. One dict per invoice number (a number like 45294A is kept as text). A bill dated 1 January is moved to 31 December of the
    year before, so the sales are counted in December. A bill with several DCs / dates / branches is one invoice with the first of each."""
    items_tab = next((rows for n, rows in named if n.strip().upper().startswith("ITEMS")), None)
    if items_tab and any(norm(c) == "invoice no file" for c in items_tab[0]):
        return _parse_bipl_items_tab(items_tab, next((rows for n, rows in named if n.strip().upper() == "INVOICES"), None))                 # the checked list made from the yearly sheet (tab ITEMS (every line))
    tab = next((rows for n, rows in named if n.strip().upper() == "BILLS"), None) or (named[0][1] if named else None)
    if not tab:
        raise ValueError("The tab BILLS was not found in this file.")
    hdr = None
    for n, row in enumerate(tab[:40]):
        cells = [norm(c) for c in row]
        if "deno" in cells and any(c.startswith("invoice") for c in cells) and "name of items" in cells:
            hdr = (n, cells)
            break
    if not hdr:
        raise ValueError("The tab BILLS needs the columns DENO, NAME OF ITEMS, PRICE, INVOICE NO. and DATE.")
    h, cells = hdr
    c_qty, c_item, c_unit = cells.index("deno"), cells.index("name of items"), col(cells, "unit")
    c_price = next(k for k, c in enumerate(cells) if c == "price")
    c_tot = next((k for k, c in enumerate(cells) if c.startswith("total amount")), None)
    c_dc = next((k for k, c in enumerate(cells) if c.startswith("dc")), None)
    c_inv = next(k for k, c in enumerate(cells) if c.startswith("invoice"))
    c_req, c_po, c_loc, c_date = col(cells, "requisition"), col(cells, "pono"), col(cells, "deliver"), col(cells, "date", exact=True)
    cc_cols = [k for k, c in enumerate(cells) if c == "cost code"]
    c_code, c_bcode = (cc_cols[0], cc_cols[1]) if len(cc_cols) > 1 else (None, cc_cols[0] if cc_cols else None)
    c_person, c_phone = (c_bcode + 1, c_bcode + 2) if c_bcode is not None else (None, None)
    out, order = {}, []
    for row in tab[h + 1:]:
        inv, price = cell(row, c_inv), cell(row, c_price)
        qty = cell(row, c_qty)
        if isinstance(qty, str):
            try:
                qty = float(qty.replace(",", ""))
            except ValueError:
                qty = None
        name = " ".join(str(cell(row, c_item) or "").split())
        if isinstance(inv, float) and inv == int(inv):
            inv = int(inv)
        if inv in ("", None) or not isinstance(qty, (int, float)) or not isinstance(price, (int, float)) or not name or not qty:
            continue
        key = str(inv).strip()
        d = out.get(key)
        if d is None:
            d = out[key] = {"number": key, "dc": "", "date": "", "req": "", "po": "", "loc": "", "cc": "", "customer": "", "lines": [], "person": "", "phone": "", "branch": "",
                            "address": "", "date_from_dc": True, "_tot": 0.0}
            order.append(key)
        dcv = cell(row, c_dc) if c_dc is not None else None
        if dcv not in ("", None) and not d["dc"]:
            d["dc"] = str(int(dcv)) if isinstance(dcv, float) and dcv == int(dcv) else str(dcv).strip()
        dt = to_date(cell(row, c_date)) if c_date is not None else ""
        if dt and (not d["date"] or dt < d["date"]) and not d.get("_dt_set"):
            d["date"], d["_dt_set"] = dt, True              # the first row's date: the bill's date
        for key_, c_ in (("req", c_req), ("po", c_po), ("loc", c_loc), ("cc", c_bcode), ("person", c_person), ("phone", c_phone)):
            v = cell(row, c_) if c_ is not None else None
            v = str(int(v)) if isinstance(v, float) and v == int(v) else v
            if v not in ("", None, "-", 0, "0") and not d[key_]:
                d[key_] = " ".join(str(v).split())
        code = cell(row, c_code) if c_code is not None else ""
        code = str(int(code)) if isinstance(code, float) and code == int(code) else code
        d["lines"].append({"desc": name, "unit": str(cell(row, c_unit) or "").strip(), "qty": float(qty), "excl": float(price), "incl": round(float(price) * 1.18, 6),
                           "code": " ".join(str(code or "").upper().split())})
        t_ = cell(row, c_tot) if c_tot is not None else None
        d["_tot"] += float(t_) if isinstance(t_, (int, float)) else float(qty) * float(price) * 1.18
    res = []
    for k in order:
        d = out[k]
        d.pop("_dt_set", None)
        d["total_incl"] = round(d.pop("_tot"), 2)
        if d["date"] == "2026-01-01" or (d["date"].endswith("-01-01") and d["date"] > "2025-12-31"):
            d["date"] = (date.fromisoformat(d["date"]) - timedelta(days=1)).isoformat()         # 1 January counts in December
        d["branch"] = d["loc"]
        d["deliver_to"] = d["loc"]
        d["paid"] = True
        res.append(d)
    return res


def _unpaid_set(text):
    """'1141-1146, 1150' -> {1141, ..., 1146, 1150}"""
    s = set()
    for part in re.split(r"[,;\s]+", str(text or "").strip()):
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            s.update(range(int(m.group(1)), int(m.group(2)) + 1))
        elif part.isdigit():
            s.add(int(part))
    return s


PARSERS = {"customers": parse_customers, "items": parse_items, "open_invoices": parse_open_invoices, "old_bills": parse_old_bills}
NAMED_PARSERS = {"bipl_bills": parse_bipl_combine, "bipl_year": lambda named: parse_bipl_year(named)}          # imports that read several tabs of the file


# ---- importing ------------------------------------------------------------------------------
def _customer_id(name, create=True):
    r = q("SELECT id FROM customers WHERE name = ? COLLATE NOCASE", (name,), one=True)
    if r:
        return r["id"], False
    if not create:
        return None, False
    from .companies import default_company_id
    return x("INSERT INTO customers (name, company_id, created_at) VALUES (?, ?, ?)", (name, default_company_id(), now())), True


def _fill_codes(item_id, r, force):
    """Retail code, stock software code and the quantity in a carton: an empty cell never clears what is there."""
    for k in ("retail_code", "stock_code", "pcs_per_ctn"):
        if r.get(k):
            x(f"UPDATE items SET {k} = ? WHERE id = ?" + ("" if force else f" AND COALESCE({k}, '') IN ('', 0)"), (r[k], item_id))


def _fill_item(item_id, r, force, shared=True):
    """An item that already exists gets the texts of the file: the DC name always (it is only a print text), the others when empty or when 'update' is ticked."""
    x("UPDATE items SET active = 1 WHERE id = ? AND active = 0", (item_id,))           # an item that is in the file is in use again (deleting a used item only made it inactive)
    if r.get("dc_name"):
        x("UPDATE items SET dc_name = ? WHERE id = ?", (r["dc_name"], item_id))
    for col_, key in (("description", "description"), ("brand", "brand"), ("hbl_code", "cost_code"), ("category", "category"), ("grp", "grp")):
        if key == "cost_code" and not shared:
            continue
        if r.get(key):
            x(f"UPDATE items SET {col_} = ? WHERE id = ?" + ("" if force else f" AND COALESCE({col_}, '') = ''"), (r[key], item_id))
    _fill_codes(item_id, r, force)


def do_import(kind, rows, opts):
    stats = {"added": 0, "updated": 0, "skipped": 0, "customers_created": 0, "notes": []}
    if kind == "customers":
        reps = {r["code"].upper(): r["id"] for r in q("SELECT id, code FROM reps")}
        for r in rows:
            existing = q("SELECT id FROM customers WHERE name = ? COLLATE NOCASE", (r["name"],), one=True)
            rep_id = reps.get(r["rep"].upper()) if r["rep"] else None
            if r["rep"] and not rep_id:
                rep_id = x("INSERT INTO reps (code, name) VALUES (?, ?)", (r["rep"].upper()[:10], r["rep"]))
                reps[r["rep"].upper()] = rep_id
            ob = r["balance"] if opts.get("use_balance") else 0
            vals = dict(contact=r["contact"], phone=r["phone"], whatsapp=r["whatsapp"] or "", email=r["email"],
                        address=r["address"], rep_id=rep_id, terms_days=r["terms"] if r["terms"] is not None else 30)
            if existing:
                if opts.get("update"):
                    x("""UPDATE customers SET contact=:contact, phone=:phone, whatsapp=CASE WHEN :whatsapp != '' THEN :whatsapp
                         ELSE whatsapp END, email=:email, address=:address, rep_id=COALESCE(:rep_id, rep_id),
                         terms_days=:terms_days WHERE id=:id""", {**vals, "id": existing["id"]})
                    stats["updated"] += 1
                else:
                    stats["skipped"] += 1
                continue
            from .companies import default_company_id
            x("""INSERT INTO customers (name, contact, phone, whatsapp, email, address, rep_id, terms_days, opening_balance,
                 opening_date, company_id, created_at) VALUES (:name, :contact, :phone, :whatsapp, :email, :address, :rep_id,
                 :terms_days, :ob, :od, :co, :ca)""", {**vals, "name": r["name"], "ob": ob, "od": opts.get("cutover") if ob else None,
                                                       "co": default_company_id(), "ca": now()})
            stats["added"] += 1
    elif kind == "items":
        co_id, cu_id = opts.get("company_id"), opts.get("price_customer")
        from .companies import get_company, price_mode
        one_list = bool(co_id) and not cu_id and price_mode(get_company(co_id)) != "customer"       # a firm with one price for everybody: the price of its own items is the item's own price
        twice = []
        for r in rows:
            existing = q("SELECT id, company_id FROM items WHERE code = ?", (r["code"],), one=True)
            own_item = one_list and (not existing or existing["company_id"] == co_id)
            if r.get("twice"):
                twice.append(f"{r['code']}" + (f" / {r['customer']}" if r.get("customer") else "") + f" (also {', '.join(r['twice'])})")
            if r.get("customer") or (cu_id and r["kind"] in ("item", "service")):      # a row with a customer name (or a list loaded for one customer) = THIS customer's own wording and price; nothing shared is touched
                cu = q("SELECT id FROM customers WHERE id = ?", (cu_id,), one=True) if not r.get("customer") else q("SELECT id FROM customers WHERE name = ? COLLATE NOCASE ORDER BY active DESC LIMIT 1", (r["customer"],), one=True)
                if not cu:
                    stats["skipped"] += 1
                    if len(stats["notes"]) < 6:
                        stats["notes"].append(f"Customer '{r['customer']}' (item {r['code']}) is not in the system: that row was skipped.")
                    continue
                item_id = existing["id"] if existing else x("""INSERT INTO items (code, name, description, unit, price, kind, percent, grp, category, brand, hbl_code) VALUES (?,?,?,?,0,?,?,?,?,?,'')""",
                                                          (r["code"], r["name"], r.get("description") or "", r["unit"], r["kind"], r["percent"], r.get("grp") or "", r.get("category") or "",
                                                           r.get("brand") or ""))
                if not existing:
                    stats["added"] += 1
                    if r.get("dc_name"):
                        x("UPDATE items SET dc_name = ? WHERE id = ?", (r["dc_name"], item_id))
                else:
                    # the DC name / description / brand of a customer's row belong to THAT customer (another bank can have other wording for the same code)
                    _fill_item(item_id, {k: v for k, v in r.items() if k not in ("dc_name", "description", "brand")}, bool(opts.get("update")), shared=False)
                # the sheet's Item column is what prints on this customer's invoice, its DC name column what prints on the DC (empty = the Item name), exactly as in the file
                desc = (r.get("description") or "").strip() or r["name"]          # an empty Description cell = the Item text of this row, never the text of another customer
                dc = " ".join((r.get("dc_name") or "").split()) or (desc if r.get("dc_name") is not None else "")
                x("""INSERT INTO customer_prices (customer_id, item_id, price, updated_at, cost_code, dc_name, description, brand, unit, checked) VALUES (?,?,?,?,?,?,?,?,?,1)
                     ON CONFLICT(customer_id, item_id) DO UPDATE SET price = CASE WHEN excluded.price != 0 OR ? THEN excluded.price ELSE customer_prices.price END,
                       updated_at = excluded.updated_at, cost_code = CASE WHEN excluded.cost_code != '' THEN excluded.cost_code ELSE customer_prices.cost_code END,
                       dc_name = CASE WHEN excluded.dc_name != '' THEN excluded.dc_name ELSE customer_prices.dc_name END,
                       description = CASE WHEN excluded.description != '' THEN excluded.description ELSE customer_prices.description END,
                       brand = CASE WHEN excluded.brand != '' THEN excluded.brand ELSE customer_prices.brand END,
                       unit = CASE WHEN excluded.unit != '' THEN excluded.unit ELSE customer_prices.unit END,
                       checked = CASE WHEN excluded.dc_name != '' AND excluded.description != '' THEN 1 ELSE customer_prices.checked END""",
                  (cu["id"], item_id, r["price"] or 0, now(), r.get("cost_code") or "", dc, desc, (r.get("brand") or "").strip(), r["unit"] or "", 1 if r.get("price_set") else 0))
                if r.get("hidden") is not None:
                    x("UPDATE customer_prices SET hidden = ? WHERE customer_id = ? AND item_id = ?", (r["hidden"], cu["id"], item_id))
                stats["updated"] += 1 if existing else 0
                continue
            if r["kind"] == "subtotal" and q("SELECT 1 FROM items WHERE kind = 'subtotal'"):
                stats["skipped"] += 1
                continue
            item_id = existing["id"] if existing else None
            if existing:
                # with a company / customer chosen, the prices go to THAT price list and the item's own (catalogue) price is left alone
                if opts.get("update") and not (co_id or cu_id):
                    sets, vals = ["name = ?", "unit = ?", "price = ?", "kind = ?", "percent = ?"], [r["name"], r["unit"], r["price"], r["kind"], r["percent"]]
                    for col_, key in (("description", "description"), ("brand", "brand"), ("hbl_code", "cost_code"), ("category", "category"), ("grp", "grp"), ("dc_name", "dc_name")):
                        if r.get(key) is not None:                      # only the columns that are in the file are changed
                            sets.append(f"{col_} = ?")
                            vals.append(r[key])
                    x(f"UPDATE items SET {', '.join(sets)} WHERE id = ?", vals + [existing["id"]])
                    _fill_codes(existing["id"], r, True)
                    stats["updated"] += 1
                elif not (co_id or cu_id):
                    stats["skipped"] += 1
                else:
                    _fill_item(existing["id"], r, bool(opts.get("update")))
            else:
                item_id = x("""INSERT INTO items (code, name, description, unit, price, kind, percent, grp, category, brand, hbl_code) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                            (r["code"], r["name"], r.get("description") or "", r["unit"], 0 if (cu_id or co_id) and not own_item else r["price"], r["kind"], r["percent"], r.get("grp") or "", r.get("category") or "",
                             r.get("brand") or "", r.get("cost_code") or ""))
                x("UPDATE items SET company_id = ?, dc_name = ? WHERE id = ?", (co_id or None, r.get("dc_name") or "", item_id))      # an item imported for one company stays in that company
                _fill_codes(item_id, r, True)
                stats["added"] += 1
            for cid_, pr in (r.get("company_prices") or {}).items():          # a 'Price - company' column of the file
                if item_id and pr:
                    x("""INSERT INTO item_company_prices (item_id, company_id, price, updated_at) VALUES (?,?,?,?)
                         ON CONFLICT(item_id, company_id) DO UPDATE SET price = excluded.price, updated_at = excluded.updated_at""", (item_id, cid_, pr, now()))
            if own_item and existing and r["kind"] == "item":           # the firm's own list loaded again: the new rates are taken, the names only with 'update'
                if r["price"] or r.get("price_set"):
                    x("UPDATE items SET price = ? WHERE id = ?", (r["price"], item_id))
                if opts.get("update"):
                    x("UPDATE items SET name = ?, unit = ? WHERE id = ?", (r["name"], r["unit"], item_id))
                x("DELETE FROM item_company_prices WHERE item_id = ? AND company_id = ?", (item_id, co_id))
                stats["updated"] += 1
            elif item_id and r["kind"] == "item" and r["price"] and not own_item:
                if co_id:
                    x("""INSERT INTO item_company_prices (item_id, company_id, price, updated_at) VALUES (?,?,?,?)
                         ON CONFLICT(item_id, company_id) DO UPDATE SET price = excluded.price, updated_at = excluded.updated_at""", (item_id, co_id, r["price"], now()))
                    stats["updated"] += 1 if existing else 0
        if twice:
            stats["notes"].append(f"{len(twice)} item code(s) are in the file more than once for the same customer with another cost code or price; only the first row was used: "
                                  + "; ".join(twice[:20]) + (" ..." if len(twice) > 20 else "") + ". Give each one its own item code to keep them all.")
    elif kind in ("old_bills", "bipl_bills"):
        bipl = kind == "bipl_bills"                    # the Bank Islami working sheet: every bill is unpaid, not yet billed; the summary is made in the ERP afterwards
        from .companies import customer_company, next_invoice_number
        from .db import pct_rnd, to_rate
        from .lines import compute
        cust = opts.get("force_customer")
        if not cust:
            name = rows[0].get("customer") or "MEEZAN BANK LIMITED"
            found = q("SELECT id FROM customers WHERE name LIKE ? COLLATE NOCASE ORDER BY active DESC, id LIMIT 2", (f"%{name.split()[0]}%",))
            if bipl and len(found) != 1:
                found = q("SELECT id FROM customers WHERE UPPER(name) LIKE '%ISLAMI%' ORDER BY active DESC, id LIMIT 2")
            if len(found) == 1:
                cust = found[0]["id"]
            else:
                cust, created = _customer_id(name)
                stats["customers_created"] += created
        co = customer_company(cust)
        rate_c = q("SELECT rep_id, terms_days FROM customers WHERE id = ?", (cust,), one=True)
        unpaid = {r["number"] for r in rows} if bipl else _unpaid_set(opts.get("unpaid"))
        d_paid, d_unpaid = opts.get("bill_date") or "2026-10-31", opts.get("unpaid_date") or opts.get("bill_date") or "2026-11-03"
        paid_ids = []
        if opts.get("resync"):              # an earlier import of these bills is thrown away and loaded again, so paid / unpaid is exactly as in this file
            PAYREF = "Old bills (paid before the ERP)"
            kept = 0
            for o in q("SELECT id, number FROM invoices WHERE customer_id = ? AND company_id = ? AND notes LIKE 'Old bill from the Excel working sheet%'", (cust, co)):
                other = q("""SELECT 1 FROM payment_allocations a JOIN payments p ON p.id = a.payment_id WHERE a.invoice_id = ? AND COALESCE(p.reference, '') != ? LIMIT 1""", (o["id"], PAYREF))
                if other:                   # somebody applied a real payment to it since: leave it as it is
                    kept += 1
                    stats["notes"].append(f"Invoice {o['number']} has a payment applied since the first import: left as it is.")
                    continue
                x("DELETE FROM payment_allocations WHERE invoice_id = ?", (o["id"],))
                x("DELETE FROM invoice_lines WHERE invoice_id = ?", (o["id"],))
                x("DELETE FROM invoices WHERE id = ?", (o["id"],))
                stats["removed"] = stats.get("removed", 0) + 1
            for pm in q("SELECT id FROM payments WHERE customer_id = ? AND company_id = ? AND reference = ?", (cust, co, PAYREF)):
                if not q("SELECT 1 FROM payment_allocations WHERE payment_id = ? LIMIT 1", (pm["id"],)):
                    x("DELETE FROM payments WHERE id = ?", (pm["id"],))
            if stats.get("removed"):
                stats["notes"].insert(0, f"Replaced {stats['removed']} bills of the earlier import.")
        in_file = {r["number"] for r in rows}
        gone = _unpaid_set(opts.get("remove")) - in_file          # bills you deleted from the file: if they are already in the ERP they go too
        if opts.get("remove_extra") and in_file:                  # ...or every bill of this customer inside the file's number range that the file no longer has
            gone |= {o["number"] for o in q("SELECT number FROM invoices WHERE customer_id = ? AND company_id = ? AND number BETWEEN ? AND ?",
                                            (cust, co, min(in_file), max(in_file))) if o["number"] not in in_file}
        removed = []
        for no in sorted(gone):
            old = q("SELECT id FROM invoices WHERE company_id = ? AND number = ? AND customer_id = ?", (co, no, cust), one=True)
            if not old:
                continue
            x("DELETE FROM payment_allocations WHERE invoice_id = ?", (old["id"],))
            for t_ in ("hbl_dcs", "hbl_lines", "bill_summary_invoices", "gst_invoice_links"):
                x(f"DELETE FROM {t_} WHERE invoice_id = ?", (old["id"],))
            x("UPDATE wh_docs SET invoice_id = NULL WHERE invoice_id = ?", (old["id"],))
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (old["id"],))
            x("DELETE FROM invoices WHERE id = ?", (old["id"],))
            removed.append(no)
        if removed:
            stats["notes"].append(f"Removed {len(removed)} old bills that are not in the file: {', '.join(map(str, removed))}.")
        for r in rows:
            if q("SELECT 1 FROM invoices WHERE company_id = ? AND number = ?", (co, r["number"])):
                stats["skipped"] += 1
                if len(stats["notes"]) < 8:
                    stats["notes"].append(f"Invoice {r['number']} already exists: skipped.")
                continue
            lines = []
            for n, l in enumerate(r["lines"], start=1):
                it_ = None
                if bipl and l.get("code"):                   # our item code (COST CODE column): the line is linked to the ERP item, so the DC name / reports find it
                    it_ = q("SELECT id, code FROM items WHERE UPPER(TRIM(code)) = ? ORDER BY active DESC, id LIMIT 1", (l["code"],), one=True)
                    if not it_:
                        stats["notes"].append(f"Invoice {r['number']}: item code {l['code']} is not in the item list (line kept as typed in the file).") if len(stats["notes"]) < 12 else None
                lines.append({"description": l["desc"], "unit": l["unit"], "ctn_qty": "", "code": it_["code"] if it_ else "", "item_id": it_["id"] if it_ else None, "qty": l["qty"],
                              "rate": to_rate(f"{l['excl']:.4f}") if bipl else to_rate(f"{l['incl'] / 1.18:.4f}"), "percent": None, "kind": "item", "sort": n})
            subtotal = compute(lines)
            tax = pct_rnd(subtotal, 18.0)
            target = int(round(r["total_incl"] * 100))
            if abs(subtotal + tax - target) <= 200:          # the file's own total (qty x price with tax): the few paisas of rounding are kept in the tax
                tax = target - subtotal
            total = subtotal + tax
            is_unpaid = r["number"] in unpaid
            day = r["date"] or ((opts.get("bill_date") or today()) if bipl else (d_unpaid if is_unpaid else d_paid))
            iid = x("""INSERT INTO invoices (number, date, due_date, customer_id, rep_id, notes, tax_rate, subtotal, discount, tax, total, ref_no, po_no, deliver_to, contact_person,
                       created_by, created_at, company_id, delivered_on, delivered_by, billed_on, billed_by, submitted_on, submitted_by)
                       VALUES (?,?,?,?,?,?,18,?,0,?,?,?,?,?,'',?,?,?,?,?,?,?,?,?)""",
                    (r["number"], day, day, cust, rate_c["rep_id"], f"Old bill from the Excel working sheet (DC {r['dc']})" if r["dc"] else "Old bill from the Excel working sheet",
                     subtotal, tax, total, r["req"], r["po"], r["loc"], g.user["id"], now(), co, day, "Imported", day, "Imported", day, "Imported"))
            for l in lines:
                x("""INSERT INTO invoice_lines (invoice_id, item_id, code, description, unit, ctn_qty, qty, rate, percent, amount, kind, sort)
                     VALUES (?,?,?,?,?,'',?,?,NULL,?,'item',?)""", (iid, l["item_id"], l["code"], l["description"], l["unit"], l["qty"], l["rate"], l["amount"], l["sort"]))
            if bipl:
                br = q("SELECT id FROM customer_branches WHERE customer_id = ? AND LTRIM(code, '0') = ? ORDER BY id LIMIT 1", (cust, r["cc"].lstrip("0")), one=True) if r["cc"] else None
                deliv = opts.get("delivered", True)
                x("""UPDATE invoices SET branch_code = ?, branch_id = ?, deliver_to = ?, contact_person = ?, contact_phone = ?, due_date = ?,
                     delivered_on = ?, delivered_by = ?, billed_on = '', billed_by = '', submitted_on = '', submitted_by = '' WHERE id = ?""",
                  (r["cc"], br["id"] if br else None, r.get("deliver_to") or r["loc"], r.get("person") or "", r.get("phone") or "",
                   (date.fromisoformat(day) + timedelta(days=rate_c["terms_days"] or 0)).isoformat() if day else day,
                   day if deliv else "", "Imported" if deliv else "", iid))
            stats["added"] += 1
            if not is_unpaid:
                paid_ids.append((iid, total))
        if paid_ids:                       # every bill except the unpaid ones was paid before the ERP: one payment covers them, bill by bill
            amount = sum(t for _, t in paid_ids)
            pid = x("""INSERT INTO payments (number, date, customer_id, amount, method, reference, notes, apply_mode, created_by, created_at, company_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (next_number("payments", "next_payment_number"), opts.get("pay_date") or d_paid, cust, amount, "Other", "Old bills (paid before the ERP)",
                     f"Marks {len(paid_ids)} old bills as paid. Invoices still unpaid: {opts.get('unpaid') or 'none'}.", "manual", g.user["id"], now(), co))
            for iid, t in paid_ids:
                x("INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)", (pid, iid, t))
            stats["notes"].append(f"{len(paid_ids)} bills marked paid with one payment of {amount / 100:,.2f}.")
    elif kind == "bipl_year":
        from .companies import customer_company
        from .db import pct_rnd, to_rate
        from .lines import compute
        cust = opts.get("force_customer")
        if not cust:
            found = q("SELECT id FROM customers WHERE UPPER(name) LIKE '%ISLAMI%' ORDER BY active DESC, id LIMIT 2")
            cust = found[0]["id"] if len(found) == 1 else _customer_id("Bank Islami Pakistan Limited")[0]
        co = customer_company(cust)
        rate_c = q("SELECT rep_id, terms_days FROM customers WHERE id = ?", (cust,), one=True)
        MARK = "BIPL yearly sheet"
        by_date = {}                                         # bill date -> [(invoice id, total)]: one payment per date
        renamed, in_erp, unpaid = [], [], []
        for r in rows:
            orig = r["number"]
            if q("SELECT 1 FROM invoices WHERE company_id = ? AND customer_id = ? AND notes LIKE ?", (co, cust, f"{MARK}, file no {orig} %")):
                stats["skipped"] += 1                        # this file was loaded before
                continue
            if q("SELECT 1 FROM invoices WHERE company_id = ? AND customer_id = ? AND number = ?", (co, cust, int(orig) if str(orig).isdigit() else orig)):
                stats["skipped"] += 1                        # this Bank Islami bill was already made in the ERP
                in_erp.append(str(orig))
                continue

            def taken(n):
                return q("SELECT 1 FROM invoices WHERE company_id = ? AND number = ?", (co, int(n) if str(n).isdigit() else n))
            number = int(orig) if str(orig).isdigit() else orig
            if taken(number):
                for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                    if not taken(f"{orig}{letter}"):
                        number = f"{orig}{letter}"
                        break
                else:
                    stats["skipped"] += 1
                    stats["notes"].append(f"Invoice {orig}: every letter A-Z is used, skipped.")
                    continue
                renamed.append(f"{orig} -> {number}")
            lines = []
            for n, l in enumerate(r["lines"], start=1):
                it_ = q("SELECT id, code FROM items WHERE UPPER(TRIM(code)) = ? ORDER BY active DESC, id LIMIT 1", (l["code"],), one=True) if l.get("code") else None
                lines.append({"description": l["desc"], "unit": l["unit"], "ctn_qty": "", "code": it_["code"] if it_ else (l.get("code") or ""), "item_id": it_["id"] if it_ else None, "qty": l["qty"],
                              "rate": to_rate(f"{l['excl']:.4f}"), "percent": None, "kind": "item", "sort": n})
            subtotal = compute(lines)
            tax = pct_rnd(subtotal, 18.0)
            target = int(round(r["total_incl"] * 100))
            if abs(subtotal + tax - target) <= 200:
                tax = target - subtotal
            total = subtotal + tax
            day = r["date"] or opts.get("bill_date") or today()
            br = q("SELECT id FROM customer_branches WHERE customer_id = ? AND LTRIM(code, '0') = ? ORDER BY id LIMIT 1", (cust, r["cc"].lstrip("0")), one=True) if r["cc"] else None
            paid = r.get("paid", True)
            due = day if paid else (date.fromisoformat(day) + timedelta(days=rate_c["terms_days"] or 0)).isoformat()
            iid = x("""INSERT INTO invoices (number, date, due_date, customer_id, rep_id, notes, tax_rate, subtotal, discount, tax, total, ref_no, po_no, deliver_to, contact_person, contact_phone,
                       branch_code, branch_id, created_by, created_at, company_id, delivered_on, delivered_by, billed_on, billed_by, submitted_on, submitted_by)
                       VALUES (?,?,?,?,?,?,18,?,0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (number, day, due, cust, rate_c["rep_id"], f"{MARK}, file no {orig} (DC {r['dc']})" if r["dc"] else f"{MARK}, file no {orig} ",
                     subtotal, tax, total, r["req"], r["po"], r.get("deliver_to") or r["loc"], r.get("person") or "", r.get("phone") or "", r["cc"], br["id"] if br else None,
                     g.user["id"], now(), co, day, "Imported", day, "Imported", day, "Imported"))
            for l in lines:
                x("""INSERT INTO invoice_lines (invoice_id, item_id, code, description, unit, ctn_qty, qty, rate, percent, amount, kind, sort)
                     VALUES (?,?,?,?,?,'',?,?,NULL,?,'item',?)""", (iid, l["item_id"], l["code"], l["description"], l["unit"], l["qty"], l["rate"], l["amount"], l["sort"]))
            stats["added"] += 1
            if paid:
                by_date.setdefault(day, []).append((iid, total))
            else:
                unpaid.append((str(number), total))
        for day, lst in sorted(by_date.items()):             # every bill was paid before the ERP: one payment for each bill date, applied bill by bill
            pid = x("""INSERT INTO payments (number, date, customer_id, amount, method, reference, notes, apply_mode, created_by, created_at, company_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (next_number("payments", "next_payment_number"), day, cust, sum(t for _, t in lst), "Other", "BIPL yearly sheet (paid before the ERP)",
                     f"Marks {len(lst)} old bills as paid", "manual", g.user["id"], now(), co))
            for iid, t in lst:
                x("INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)", (pid, iid, t))
        if by_date:
            stats["notes"].append(f"{sum(len(v) for v in by_date.values())} bills added and marked paid ({len(by_date)} payments, one per bill date).")
        if unpaid:
            stats["notes"].append(f"{len(unpaid)} bills added and left UNPAID ({sum(t for _, t in unpaid) / 100:,.2f}): " + ", ".join(n for n, _ in unpaid))
        if in_erp:
            stats["notes"].append(f"{len(in_erp)} bills were already in the ERP for Bank Islami and were skipped: " + ", ".join(in_erp))
        if renamed:
            stats["notes"].append(f"{len(renamed)} numbers were already used in this company and got a letter: " + ", ".join(renamed))
    elif kind == "open_invoices":
        pay_no = next_number("payments", "next_payment_number")
        for r in rows:
            if opts.get("force_customer") and q("SELECT 1 FROM customers WHERE id = ?", (opts["force_customer"],)):
                cid, created = opts["force_customer"], False
            else:
                cid, created = _customer_id(r["customer"])
            stats["customers_created"] += created
            c = q("SELECT terms_days, rep_id FROM customers WHERE id = ?", (cid,), one=True)
            d = r["date"] or opts.get("cutover") or date.today().isoformat()
            if r["open"] < 0 or r["type"].lower() in ("payment", "credit memo"):
                ref = f"QB {r['type']} {r['num']}".strip()
                if q("SELECT 1 FROM payments WHERE customer_id = ? AND reference = ? AND amount = ?", (cid, ref, abs(r["open"]))):
                    stats["skipped"] += 1
                    continue
                x("""INSERT INTO payments (number, date, customer_id, amount, method, reference, notes, apply_mode, created_by,
                     created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                  (pay_no, d, cid, abs(r["open"]), "Other", ref, "Unapplied credit imported from QuickBooks", "manual",
                   g.user["id"], now()))
                pay_no += 1
                stats["added"] += 1
                continue
            from .companies import customer_company, next_invoice_number
            co = customer_company(cid)
            num = int(r["num"]) if r["num"].isdigit() else None
            if num and q("SELECT 1 FROM invoices WHERE number = ? AND company_id = ?", (num, co)):
                stats["skipped"] += 1
                continue
            number = num or next_invoice_number(co)
            due = r["due"] or (date.fromisoformat(d) + timedelta(days=c["terms_days"] or 0)).isoformat()
            label = r.get("memo") or f"Balance brought forward from QuickBooks {r['type'].lower()} #{r['num']}".strip()
            if r["total"] and r["total"] != r["open"]:
                label += f" (original amount {r['total'] / 100:,.2f})"
            iid = x("""INSERT INTO invoices (number, date, due_date, customer_id, rep_id, notes, subtotal, total, ref_no,
                       created_by, created_at, company_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (number, d, due, cid, c["rep_id"], "Imported (balance brought forward)" if r.get("memo") else "Imported from QuickBooks", r["open"], r["open"],
                     "" if num else r["num"], g.user["id"], now(), co))
            x("""INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort)
                 VALUES (?, '', ?, NULL, ?, ?, 'item', 1)""", (iid, label, r["open"], r["open"]))
            stats["added"] += 1
        if stats["customers_created"]:
            stats["notes"].append(f"{stats['customers_created']} customers weren't in the system yet and were created. "
                                  "Import the Customer Contact List to fill in their phone numbers and addresses.")
    commit()
    return stats


def _taken_numbers(kind, rows, opts):
    """{file number: number it will get} for the Bank Islami yearly sheet: a number that another bill of the company already uses gets a letter."""
    if kind != "bipl_year":
        return {}
    from .companies import customer_company
    cust = opts.get("force_customer") or (next(iter(q("SELECT id FROM customers WHERE UPPER(name) LIKE '%ISLAMI%' ORDER BY active DESC, id LIMIT 1")), None) or {"id": None})["id"]
    co = customer_company(cust) if cust else None
    out = {}
    if co is None:
        return out
    rows_ = q("SELECT number, customer_id FROM invoices WHERE company_id = ?", (co,))
    have = {str(r["number"]) for r in rows_}
    own = {str(r["number"]) for r in rows_ if r["customer_id"] == cust}
    mine = {r["notes"] for r in q("SELECT notes FROM invoices WHERE company_id = ? AND customer_id = ? AND notes LIKE 'BIPL yearly sheet, file no %'", (co, cust))}
    for r in rows:
        n = r["number"]
        if any(m.startswith(f"BIPL yearly sheet, file no {n} ") for m in mine):
            out[n] = "already loaded"
        elif n in own:
            out[n] = "in the ERP"
        elif n in have:
            out[n] = next((f"{n}{c}" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if f"{n}{c}" not in have), "?")
    return out


def _stash_path(token):
    d = os.path.join(current_app.config["DATA_DIR"], "imports")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, re.sub(r"[^A-Za-z0-9_-]", "", token) + ".json")


@bp.route("/", methods=["GET", "POST"])
@roles("admin")
def index():
    from .auth import can
    KINDS_ = KINDS if can("admin.import") else {"items": KINDS["items"]}      # people who may edit items can import the item list; the other imports stay admin-only
    if request.method == "POST" and request.form.get("step") == "confirm":
        path = _stash_path(request.form.get("token", ""))
        if not os.path.exists(path):
            flash("That upload has expired. Please upload the file again.", "err")
            return redirect(url_for("importer.index"))
        data = json.load(open(path))
        os.remove(path)
        stats = do_import(data["kind"], data["rows"], data["opts"])
        msg = f"Import finished: {stats['added']} added"
        if stats["updated"]:
            msg += f", {stats['updated']} updated"
        if stats["skipped"]:
            msg += f", {stats['skipped']} skipped (already in the system)"
        flash(msg + ".", "ok")
        for n in stats["notes"]:
            flash(n, "info")
        return redirect(url_for("importer.index"))

    if request.method == "POST":
        kind = request.form.get("kind")
        f = request.files.get("file")
        if kind not in KINDS_ or not f or not f.filename:
            flash("Choose what you're importing and pick a file.", "err")
            return redirect(url_for("importer.index"))
        try:
            rows, err = [], None
            if kind in NAMED_PARSERS:
                rows = NAMED_PARSERS[kind](read_named_tables(f))
            for table in ([] if kind in NAMED_PARSERS else read_tables(f)):                         # the first sheet that has the right headings (the price list is often not the first tab)
                try:
                    rows = PARSERS[kind](table)
                except ValueError as e:
                    err = err or e
                    continue
                if rows:
                    break
            if not rows and err:
                raise err
        except ValueError as e:
            flash(str(e), "err")
            return redirect(url_for("importer.index"))
        except Exception as e:
            flash(f"Couldn't read that file ({e}). Please export it again as Excel (.xlsx) or CSV.", "err")
            return redirect(url_for("importer.index"))
        if not rows:
            flash("No rows found in that file. Check you picked the right import type.", "err")
            return redirect(url_for("importer.index"))
        opts = {"update": bool(request.form.get("update")), "use_balance": bool(request.form.get("use_balance")),
                "cutover": request.form.get("cutover") or date.today().isoformat(),
                "force_customer": request.form.get("force_customer", type=int) or None,
                "company_id": request.form.get("company_id", type=int) or None, "price_customer": request.form.get("price_customer", type=int) or None,
                "delivered": bool(request.form.get("delivered")) if kind == "bipl_bills" else True,
                "unpaid": request.form.get("unpaid", ""), "bill_date": request.form.get("bill_date") or "", "unpaid_date": request.form.get("unpaid_date") or "",
                "pay_date": request.form.get("pay_date") or "",
                "remove": request.form.get("remove", ""), "remove_extra": bool(request.form.get("remove_extra")), "resync": bool(request.form.get("resync"))}
        token = secrets.token_hex(8)
        json.dump({"kind": kind, "rows": rows, "opts": opts}, open(_stash_path(token), "w"))
        total = sum(r.get("open", r.get("balance", 0)) or 0 for r in rows)
        return render_template("import.html", kinds=KINDS_, preview=rows if kind == "bipl_year" else rows[:400], count=len(rows), kind=kind, token=token,
                               total=total, opts=opts, unpaid_ids=({r["number"] for r in rows} if kind == "bipl_bills" else _unpaid_set(opts.get("unpaid"))) if kind in ("old_bills", "bipl_bills") else set(), rows_all=rows, taken=_taken_numbers(kind, rows, opts))
    counts = {k: q(f"SELECT COUNT(*) AS n FROM {t}", one=True)["n"] for k, t in
              (("customers", "customers"), ("items", "items"), ("invoices", "invoices"))}
    from .auth import current_company
    from .companies import get_company, price_mode
    here = current_company()
    list_co = here if here and price_mode(get_company(here)) != "customer" else None          # working in a firm with its own price list: its list is chosen already
    return render_template("import.html", kinds=KINDS_, preview=None, counts=counts, pre=request.args.get("kind", ""), list_co=list_co, comps=q("SELECT id, name, code FROM companies WHERE active = 1 ORDER BY sort, id"),
                           custs=q("SELECT id, name FROM customers WHERE active = 1 ORDER BY name COLLATE NOCASE"))


# ---- old bills of one customer (checked file), checked and loaded in the background --------------------------------
def _bills_worker(app, kind, job, token, cust_id, user_id):
    from . import billload
    from .hbl import _job_file, _job_set
    with app.app_context():
        jpath, xpath = _job_file(job), _job_file(token, "xlsx")
        try:
            bills = billload.read_file(xpath)
            _job_set(jpath, step="Checking against the ERP...")
            billload.plan(cust_id, bills)
            if kind == "preview":
                _job_set(jpath, state="done", plan=billload.overview(cust_id, bills))
                return
            from .backup import make_backup
            _job_set(jpath, step="Taking a backup...")
            make_backup(app.config["DATABASE"], os.path.join(app.config["DATA_DIR"], "backups"))          # a failed backup stops the load
            msg = billload.load(cust_id, bills, user_id, progress=lambda n, t: _job_set(jpath, step=f"Loading... {n:,} of {t:,} bills"))
            os.remove(xpath)
            _job_set(jpath, state="done", message=msg)
        except Exception as e:                       # shown on the page; a load is saved only at its end, so an error leaves the ERP as it was
            _job_set(jpath, state="error", message=str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}")


@bp.route("/bills", methods=["GET", "POST"])
def bills():
    """Load the old bills of one customer from the checked Excel file: check first (nothing is saved), then load."""
    import threading

    from .hbl import _job_file, _job_set
    app = current_app._get_current_object()

    def start(kind, token, cust_id):
        job = secrets.token_hex(8)
        _job_set(_job_file(job), state="running", kind=kind, token=token, cust=cust_id, step="Reading the file... (about a minute)")
        threading.Thread(target=_bills_worker, args=(app, kind, job, token, cust_id, g.user["id"]), daemon=True).start()
        return redirect(url_for("importer.bills", job=job))
    if request.method == "POST":
        cust_id = request.form.get("customer_id", type=int)
        if not cust_id or not q("SELECT 1 FROM customers WHERE id = ?", (cust_id,), one=True):
            flash("Choose the customer of these bills.", "err")
            return redirect(url_for("importer.bills"))
        if request.form.get("step") == "apply":
            token = re.sub(r"[^A-Za-z0-9]", "", request.form.get("token", ""))
            src = _job_file(token, "xlsx")
            if not os.path.exists(src):
                flash("That upload has expired or is already loaded. Please upload the file again.", "err")
                return redirect(url_for("importer.bills"))
            fresh = secrets.token_hex(8)
            os.replace(src, _job_file(fresh, "xlsx"))          # taken once: a second click cannot load the same file twice
            return start("apply", fresh, cust_id)
        f = request.files.get("file")
        if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
            flash("Choose the .xlsx file of the old bills.", "err")
            return redirect(url_for("importer.bills"))
        token = secrets.token_hex(8)
        f.save(_job_file(token, "xlsx"))
        return start("preview", token, cust_id)
    job = re.sub(r"[^A-Za-z0-9]", "", request.args.get("job", ""))
    st = json.load(open(_job_file(job))) if job and os.path.exists(_job_file(job)) else None
    custs = q("""SELECT c.id, c.name, c.bill_mode, co.name AS company FROM customers c LEFT JOIN companies co ON co.id = c.company_id WHERE c.active = 1 ORDER BY c.name COLLATE NOCASE""")
    one = [c["id"] for c in custs if c["bill_mode"] == "single"]
    return render_template("import_bills.html", job=job, st=st, p=(st or {}).get("plan"), custs=custs, pre=one[0] if len(one) == 1 else None)


@bp.route("/bills/status/<job>")
def bills_status(job):
    from .hbl import _job_file
    path = _job_file(re.sub(r"[^A-Za-z0-9]", "", job))
    if not os.path.exists(path):
        return {"state": "gone"}
    st = json.load(open(path))
    return {k: st.get(k) for k in ("state", "step", "message")}
