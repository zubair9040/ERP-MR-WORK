"""Warehouse module: stock kept separately from invoices, moved only by warehouse documents."""
import json
import os
import re
import secrets
from collections import defaultdict
from datetime import date

from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, send_file, url_for

from . import stock as st
from .auth import roles, sees_cost
from .db import commit, fmt, nice_date, now, parse_date, plain, q, settings, to_paisa, today, x
from .export import table_response as _table_response
from .lines import parse_qty

bp = Blueprint("wh", __name__, url_prefix="/warehouse")
VIEW = ("admin", "accounts", "store", "rep")
WORK = ("admin", "accounts", "store")
MANAGE = ("admin", "accounts")


def qty_fmt(v):
    return "" if v is None else f"{v:.12g}"


def paper_company():
    """Whose letterhead the warehouse papers have: the firm the warehouse belongs to (Three Flowers), whatever company the top bar shows."""
    own = st.firms()
    return own[0]["id"] if len(own) == 1 else None


def table_response(*a, **kw):
    return _table_response(*a, company=paper_company(), **kw)


def wh_map():
    return {w["id"]: w for w in st.warehouses(active_only=False)}


def wh_items(doc_id=None):
    """The items of the warehouse (only the Three Flowers items when that firm has its own list), plus whatever is already on the document being edited."""
    extra = " OR id IN (SELECT item_id FROM wh_lines WHERE doc_id = :doc)" if doc_id else ""
    return q(f"""SELECT * FROM items WHERE kind = 'item' AND track_stock = 1 AND ((active = 1 {st.scope()}){extra})
                 ORDER BY code COLLATE NOCASE, name COLLATE NOCASE""", {"doc": doc_id} if doc_id else {})


def item_rows(lv=None, doc_id=None):
    lv = lv if lv is not None else st.levels()
    return [(i, lv.get(i["id"])) for i in wh_items(doc_id) if i["id"] in lv]


def grid_items(exclude_doc=None):
    """Item list for the entry grid: code, barcode, description, unit, cost and stock per warehouse."""
    out = []
    show = sees_cost()
    rows = item_rows(st.levels(exclude_doc=exclude_doc), exclude_doc)
    alts = st.code_finder([i for i, _ in rows])[1]
    sizes = {}                                           # {item: {warehouse: {quantity in a carton: cartons}}}
    for (iid, wh_), p in st.packing_by_wh(exclude_doc).items():
        full = {f"{k:.12g}": v for k, v in sorted(p.items()) if k and v > 0}
        if full:
            sizes.setdefault(iid, {})[str(wh_)] = full
    known = {}                                           # every carton size this item ever came in, so it can be picked again
    for r in q("SELECT DISTINCT l.item_id, l.ppc FROM wh_lines l JOIN wh_docs d ON d.id = l.doc_id WHERE d.void = 0 AND l.ctn != 0 AND l.ppc > 0"):
        known.setdefault(r["item_id"], set()).add(r["ppc"])
    for i, s in rows:
        out.append({"id": i["id"], "code": (i["code"] or i["name"]).upper(), "barcode": (i["barcode"] or "").strip(), "alt": alts.get(i["id"], []), "sizes": sizes.get(i["id"], {}), "known": [f"{k:.12g}" for k in sorted(known.get(i["id"], set()) | ({i["pcs_per_ctn"]} if (i["pcs_per_ctn"] or 0) > 1 else set()))],
                    "desc": i["description"] or i["name"], "unit": i["unit"] or "", "loc": i["location"] or "", "ppc": st.ppc(i),
                    "cost": plain(s["avg_cost"]) if show else "", "price": plain(i["price"] or 0) if show else "", "wh": {str(k): v for k, v in s["by_wh"].items()}})
    return out


# ---- stock levels (warehouse home) -----------------------------------------------------------
def _packing_label(item, packs):
    """'1 CTN = 48 DOZ', from the cartons that are in stock (two sizes: '1 CTN = 6 / 12 PCS'), else the item's usual carton."""
    sizes = sorted({k for p in packs for k, v in p.items() if k and v}) or ([st.ppc(item)] if st.ppc(item) > 1 else [])
    return f"1 CTN = {' / '.join(f'{k:,.10g}' for k in sizes)} {item['unit'] or 'PCS'}" if sizes else (item["unit"] or "PCS")


def _parts(p):
    """(cartons, loose) of one packing."""
    return round(sum(v for k, v in p.items() if k), 3), p.get(0, 0)


def parts_text(pt, unit):
    ctn, loose = pt
    return " + ".join(([f"{ctn:,.10g}"] if ctn else []) + ([f"{loose:,.10g} {unit or 'PCS'}"] if loose else []))


@bp.route("/")
@roles(*VIEW)
def home():
    whs = st.warehouses()
    wid = request.args.get("w", type=int)
    lv = st.levels(warehouse_id=wid)
    s_ = " ".join(request.args.get("q", "").split()).lower()
    rows = []
    pk = st.packing_by_wh()
    every = item_rows(lv)
    for i, s in every:
        if s_ and not any(s_ in (i[k] or "").lower() for k in ("code", "name", "description", "barcode", "location", "retail_code", "stock_code")):
            continue
        low = bool(i["reorder_level"]) and s["on_hand"] <= i["reorder_level"]
        if request.args.get("low") and not low:
            continue
        if request.args.get("instock") and s["on_hand"] <= 0:
            continue
        by = {w["id"]: _parts(pk.get((i["id"], w["id"]), {})) for w in whs}
        shown = [v for w, v in by.items() if not wid or w == wid]
        packs = {w["id"]: pk.get((i["id"], w["id"]), {}) for w in whs if not wid or w["id"] == wid}
        sizes = sorted({k for p in packs.values() for k, v in p.items() if k and v})
        rows.append({"i": i, "s": s, "low": low, "by": by, "ctn": round(sum(v[0] for v in shown), 3), "loose": round(sum(v[1] for v in shown), 3),
                     "sizes": sizes if len(sizes) > 1 else [], "packs": packs, "packing": _packing_label(i, [pk.get((i["id"], w["id"]), {}) for w in whs])})
    show_cost = sees_cost()
    if request.args.get("export") in ("xlsx", "pdf"):
        cols = [w for w in whs if not wid or w["id"] == wid]
        heads = ["Item code", "Item", "Packing"] + [w["name"] for w in cols] + ["Cartons", "Total qty", "U/M"] + \
                (["Price", "Sale value"] if show_cost else [])
        data = []
        for r in rows:
            line = [r["i"]["code"], r["i"]["description"] or r["i"]["name"], r["packing"]]
            for w in cols:
                ctn, loose = r["by"][w["id"]]
                if r["sizes"]:                           # two carton sizes: 21 x 6 + 4 x 12
                    p = r["packs"][w["id"]]
                    line.append(" + ".join([f"{p[k]:,.10g} × {k:,.10g}" for k in r["sizes"] if p.get(k)] + ([f"{loose:,.10g} {r['i']['unit'] or 'PCS'}"] if loose else [])))
                else:
                    line.append(parts_text((ctn, loose), r["i"]["unit"]) if loose else (ctn or ""))
            line += [r["ctn"] or "", r["s"]["on_hand"], r["i"]["unit"]]
            if show_cost:
                line += [int(round(r["i"]["price"] or 0)), r["s"]["sale_value"]]
            data.append(line)
        n = len(heads)
        totals = ["Total"] + [""] * (n - 1)
        totals[3 + len(cols)] = f"{sum(r['ctn'] for r in rows):,.10g}"
        if show_cost:
            totals[-1] = sum(r["s"]["sale_value"] for r in rows)
        wname = next((w["name"] for w in whs if w["id"] == wid), "All warehouses")
        return table_response(request.args["export"], f"Stock levels - {wname}", heads, data, {n - 2, n - 1} if show_cost else set(), totals,
                              f"{wname} · as of {nice_date(today())}")
    recent = q("""SELECT d.*, w.code AS wh_code, w.name AS wh_name, t.name AS to_name, (SELECT COUNT(*) FROM wh_lines l WHERE l.doc_id = d.id) AS n
                  FROM wh_docs d JOIN warehouses w ON w.id = d.warehouse_id LEFT JOIN warehouses t ON t.id = d.to_warehouse_id
                  ORDER BY d.date DESC, d.id DESC LIMIT 8""")
    return render_template("wh/home.html", rows=rows, whs=whs, wid=wid, show_cost=show_cost, recent=recent,
                           types=st.DOC_TYPES, doc_no=st.doc_no, parts_text=parts_text, firms=" + ".join(c["name"] for c in st.firms()),
                           total_ctn=sum(r["ctn"] for r in rows), total_loose=sum(r["loose"] for r in rows),
                           total_value=sum(r["s"]["value"] for r in rows), total_sale=sum(r["s"]["sale_value"] for r in rows),
                           low_count=sum(1 for i, s in every if i["reorder_level"] and s["on_hand"] <= i["reorder_level"]),
                           out_count=sum(1 for i, s in every if s["on_hand"] <= 0), empty=not recent, no_items=not every)


@bp.route("/value")
@roles(*VIEW)
def value():
    """What is left in the warehouse: quantity, cost and selling price of every item, with totals. The only warehouse report with amounts."""
    if not sees_cost():
        abort(403)
    whs, wid = st.warehouses(), request.args.get("w", type=int)
    lv, pk, rows = st.levels(), st.packing_by_wh(), []
    s_ = " ".join(request.args.get("q", "").split()).lower()
    for i, s in item_rows(lv):
        left = s["by_wh"].get(wid, 0) if wid else s["on_hand"]
        if left <= 0 or (s_ and not any(s_ in (i[k] or "").lower() for k in ("code", "name", "description", "retail_code", "stock_code"))):
            continue
        parts = [_parts(p) for (iid, w), p in pk.items() if iid == i["id"] and (not wid or w == wid)]
        cost, price = s["avg_cost"] or 0, i["price"] or 0                 # the average cost of the item, the same in every warehouse
        rows.append({"i": i, "ctn": round(sum(p[0] for p in parts), 3), "left": left, "cost": cost, "price": price,
                     "cost_v": int(round(left * cost)), "sale_v": int(round(left * price)),
                     "profit": int(round(left * price)) - int(round(left * cost)) if cost and price else None,
                     "pct": round((price - cost) * 100 / cost, 1) if cost and price else None})          # selling price of 1 against the cost of 1
    tot = {k: sum(r[k] or 0 for r in rows) for k in ("ctn", "cost_v", "sale_v", "profit")}
    both = sum(r["cost_v"] for r in rows if r["profit"] is not None)                     # the total % counts only the items with a cost and a rate
    tot["pct"] = round(tot["profit"] * 100 / both, 1) if both else None
    no_cost, no_rate = sum(1 for r in rows if not r["cost"]), sum(1 for r in rows if not r["price"])
    wname = next((w["name"] for w in whs if w["id"] == wid), "All warehouses")
    if request.args.get("export") in ("xlsx", "pdf"):
        n = lambda v: int(v) if float(v).is_integer() else v
        data = [[r["i"]["code"], r["i"]["description"] or r["i"]["name"], n(r["ctn"]) or "", n(r["left"]), r["i"]["unit"] or "PCS", int(round(r["cost"])) or "no cost",
                 r["cost_v"] or "", int(round(r["price"])) or "no rate", r["sale_v"] or "", "" if r["profit"] is None else r["profit"], "" if r["pct"] is None else r["pct"]] for r in rows]
        note = "".join(f" · {k} items have no {t}" for k, t in ((no_cost, "cost"), (no_rate, "rate")) if k)
        return table_response(request.args["export"], f"Stock value report - {wname}", ["Item code", "Item", "Cartons", "Qty left", "U/M", "Cost for 1", "Total cost", "Selling price", "Total selling", "Difference", "% on cost"],
                              data, {5, 6, 7, 8, 9}, ["Total", f"{len(rows)} items", n(tot["ctn"]), "", "", "", tot["cost_v"], "", tot["sale_v"], tot["profit"], "" if tot["pct"] is None else tot["pct"]],
                              f"{wname} · as of {nice_date(today())}{note}", widths_pct=[13, 26, 7, 7, 5, 8.5, 11, 10.5, 11, 10.5, 7.5],
                              mark={5: "#FFF1C2", 7: "#D9F2DF"}, pct_cols={10})
    return render_template("wh/value.html", rows=rows, whs=whs, wid=wid, tot=tot, no_cost=no_cost, no_rate=no_rate)


@bp.route("/api/stock")
@roles(*VIEW)
def api_stock():
    wid = request.args.get("w", type=int)
    return jsonify({str(k): v["on_hand"] for k, v in st.levels(warehouse_id=wid).items()})


# ---- documents list ----------------------------------------------------------------------------
@bp.route("/documents")
@roles(*WORK)
def docs():
    a = request.args
    where, args = "", {}
    if a.get("type") in st.DOC_TYPES:
        where += " AND d.type = :t"
        args["t"] = a["type"]
    if a.get("w", type=int):
        where += " AND (d.warehouse_id = :w OR d.to_warehouse_id = :w)"
        args["w"] = a.get("w", type=int)
    if parse_date(a.get("from")):
        where += " AND d.date >= :f"
        args["f"] = a["from"]
    if parse_date(a.get("to")):
        where += " AND d.date <= :to"
        args["to"] = a["to"]
    if a.get("q"):
        where += " AND (d.party LIKE :s OR d.ref LIKE :s OR d.notes LIKE :s OR CAST(d.number AS TEXT) = :n)"
        args.update(s=f"%{a['q'].strip()}%", n=a["q"].strip().split("-")[-1].lstrip("0") or "0")
    rows = q(f"""SELECT d.*, w.code AS wh_code, t.code AS to_code,
                        (SELECT COUNT(*) FROM wh_lines l WHERE l.doc_id = d.id) AS n,
                        (SELECT COALESCE(SUM(ABS(l.qty)), 0) FROM wh_lines l WHERE l.doc_id = d.id) AS units
                 FROM wh_docs d JOIN warehouses w ON w.id = d.warehouse_id LEFT JOIN warehouses t ON t.id = d.to_warehouse_id
                 WHERE 1 = 1 {where} ORDER BY d.date DESC, d.id DESC LIMIT 1000""", args)
    if a.get("export") in ("xlsx", "pdf"):
        data = [[st.doc_no(r["type"], r["number"]), nice_date(r["date"]), st.DOC_TYPES[r["type"]]["name"],
                 r["wh_code"] + (f" → {r['to_code']}" if r["to_code"] else ""), r["party"], r["ref"], r["n"], qty_fmt(r["units"]),
                 "VOID" if r["void"] else ""] for r in rows]
        return table_response(a["export"], "Warehouse documents", ["Doc no.", "Date", "Type", "Warehouse", "Party", "Reference",
                              "Lines", "Units", ""], data, set())
    return render_template("wh/docs.html", rows=rows, types=st.DOC_TYPES, whs=st.warehouses(), doc_no=st.doc_no)


# ---- document entry ------------------------------------------------------------------------------
def _read_lines(f, dtype, doc_id=None):
    """Grid rows: item code (any of its codes), cartons, quantity in a carton, loose (total = cartons x quantity in a carton + loose)."""
    find = st.code_finder(wh_items(doc_id))[0]
    cols = [f.getlist(k) for k in ("code", "ctn", "ppc", "loose", "cost", "note")]
    lines = []
    for n, (code, ctn, ppc_, loose, cost, note) in enumerate(zip(*cols), start=1):
        if not (code.strip() or ctn.strip() or loose.strip()):
            continue
        if dtype == "CNT" and not (ctn.strip() or loose.strip()):
            continue  # not counted yet
        it = find.get(st._key(code))
        if not it:
            raise ValueError(f"Line {n}: item code '{code}' not found in the warehouse items.")
        try:
            cv = parse_qty(ctn) or 0
            lv = parse_qty(loose) or 0
            pv = parse_qty(ppc_) or st.ppc(it)
        except ValueError as e:
            raise ValueError(f"Line {n}: {e}")
        if pv <= 0:
            raise ValueError(f"Line {n}: the quantity in 1 carton must be more than zero.")
        qv = st.line_pcs(cv, pv, lv)
        if dtype not in ("ADJ", "CNT") and (cv < 0 or lv < 0 or qv <= 0):
            raise ValueError(f"Line {n}: enter the cartons and/or the loose quantity for {it['code']}.")
        if dtype == "CNT" and qv < 0:
            raise ValueError(f"Line {n}: counted quantity can't be negative.")
        if dtype == "ADJ" and qv == 0:
            raise ValueError(f"Line {n}: an adjustment of 0 does nothing.")
        try:
            c = to_paisa(cost) if cost and dtype in ("GRN", "OPN") else 0
        except ValueError:
            raise ValueError(f"Line {n}: cost '{cost}' is not a number.")
        lines.append({"item": it, "item_id": it["id"], "qty": qv, "ctn": cv, "ppc": pv, "loose": lv, "cost": c,
                      "note": note.strip(), "sort": n})
    if not lines:
        raise ValueError("Add at least one item.")
    return lines


def _form_rows(f):
    keys = ("code", "ctn", "ppc", "loose", "cost", "note")
    cols = [f.getlist(k) for k in keys]
    return [dict(zip(keys, r)) for r in zip(*cols) if r[0].strip() or r[1].strip() or r[3].strip()]


def _prefill(dtype):
    """Rows copied from a purchase bill (for a goods receipt), split into cartons + loose pieces."""
    head, rows = {}, []
    inv_id, pur_id = request.args.get("invoice", type=int), request.args.get("purchase", type=int)
    if dtype == "GRN" and pur_id:  # goods issue notes are not linked to invoices; receipts can copy a purchase bill
        p = q("""SELECT p.*, s.name AS supplier FROM purchases p JOIN suppliers s ON s.id = p.supplier_id WHERE p.id = ?""",
              (pur_id,), one=True) or abort(404)
        done = defaultdict(float)
        for r in q("""SELECT l.item_id, SUM(l.qty) AS qty FROM wh_lines l JOIN wh_docs d ON d.id = l.doc_id
                      WHERE d.purchase_id = ? AND d.type = 'GRN' AND d.void = 0 GROUP BY l.item_id""", (pur_id,)):
            done[r["item_id"]] = r["qty"]
        for l in q(f"""SELECT l.item_id, SUM(COALESCE(l.qty, 0)) AS qty, MAX(l.rate) AS rate, it.code, it.pcs_per_ctn FROM purchase_lines l
                      JOIN items it ON it.id = l.item_id WHERE l.purchase_id = ? AND it.kind = 'item' AND it.track_stock = 1 {st.scope("it.company_id")}
                      GROUP BY l.item_id ORDER BY MIN(l.sort)""", (pur_id,)):
            left = round(l["qty"] - done[l["item_id"]], 3)
            if left > 0:  # the bill is in pieces: split into full cartons + loose pieces
                k = st.ppc(l)
                full = int(left // k) if k > 1 else 0
                rows.append({"code": l["code"], "ctn": qty_fmt(full) if full else "", "ppc": qty_fmt(k),
                             "loose": qty_fmt(round(left - full * k, 3)) if left - full * k else "",
                             "cost": plain(l["rate"]) if sees_cost() else "", "note": ""})
        head = {"party": p["supplier"], "ref": f"Bill {p['bill_no'] or p['number']}", "purchase_id": pur_id}
    return head, rows


def _render_form(dtype, doc, f, rows):
    whs = st.warehouses()
    parties = []
    if dtype == "GRN":
        parties = [r["name"] for r in q("SELECT name FROM suppliers WHERE active = 1 ORDER BY name")]
    elif dtype == "DC":
        parties = [r["name"] for r in q("SELECT name FROM customers WHERE active = 1 ORDER BY name")]
    next_no = (q("SELECT MAX(number) AS m FROM wh_docs WHERE type = ?", (dtype,), one=True)["m"] or 0) + 1
    return render_template("wh/doc_form.html", dtype=dtype, T=st.DOC_TYPES[dtype], doc=doc, f=f, rows=rows, whs=whs,
                           items=grid_items(doc["id"] if doc else None), parties=parties, show_cost=sees_cost(),
                           doc_no=st.doc_no(dtype, doc["number"] if doc else next_no),
                           default_wh=(st.default_warehouse() or {"id": ""})["id"])


def _save(dtype, doc=None):
    f = request.form
    whs = {w["id"]: w for w in st.warehouses()}
    try:
        wid = int(f.get("warehouse_id") or 0)
        if wid not in whs:
            raise ValueError("Choose a warehouse.")
        to_wid = None
        if dtype == "TRF":
            to_wid = int(f.get("to_warehouse_id") or 0)
            if to_wid not in whs:
                raise ValueError("Choose the warehouse the goods are going to.")
            if to_wid == wid:
                raise ValueError("A transfer needs two different warehouses.")
        d = parse_date(f.get("date")) or today()
        lines = _read_lines(f, dtype, doc["id"] if doc else None)
    except ValueError as e:
        flash(str(e), "err")
        return None, _render_form(dtype, doc, f, _form_rows(f))
    did = doc["id"] if doc else None
    lv = st.levels(warehouse_id=wid, exclude_doc=did)
    # stock count: turn counted quantities into differences
    if dtype == "CNT":  # an item may be counted on several lines (different carton sizes): the difference goes on its first line
        lv_date = st.levels(as_of=d, warehouse_id=wid, exclude_doc=did)
        total = defaultdict(float)
        for l in lines:
            total[l["item_id"]] += l["qty"]
        seen = set()
        for l in lines:
            l["counted"] = l["qty"]
            if l["item_id"] in seen:
                l["system"], l["qty"] = None, 0
                continue
            seen.add(l["item_id"])
            l["system"] = lv_date[l["item_id"]]["on_hand"]
            l["qty"] = round(total[l["item_id"]] - l["system"], 3)
    # don't let stock go below zero unless allowed in settings
    if settings().get("allow_negative_stock") != "1" and dtype in ("DC", "TRF", "ADJ"):
        need = defaultdict(float)
        for l in lines:
            if dtype != "ADJ" or l["qty"] < 0:
                need[l["item_id"]] += abs(l["qty"])
        short = [f"{l['item']['code']} (need {qty_fmt(need[l['item_id']])}, have {qty_fmt(lv[l['item_id']]['on_hand'])})"
                 for l in {l["item_id"]: l for l in lines}.values() if need[l["item_id"]] > lv[l["item_id"]]["on_hand"] + 1e-9]
        if short:
            flash(f"Not enough stock in {whs[wid]['name']}: " + ", ".join(short) +
                  ". Receive the goods first, or allow negative stock in Settings.", "err")
            return None, _render_form(dtype, doc, f, _form_rows(f))
    # keep costs a storekeeper can't see when they edit a receipt
    if doc and not sees_cost() and dtype in ("GRN", "OPN"):
        old = {r["item_id"]: r["unit_cost"] for r in q("SELECT item_id, unit_cost FROM wh_lines WHERE doc_id = ?", (did,))}
        for l in lines:
            l["cost"] = old.get(l["item_id"], 0)
    vals = dict(date=d, warehouse_id=wid, to_warehouse_id=to_wid, party=f.get("party", "").strip(), ref=f.get("ref", "").strip(),
                vehicle=f.get("vehicle", "").strip(), notes=f.get("notes", "").strip(),
                invoice_id=None,
                purchase_id=f.get("purchase_id", type=int) if dtype == "GRN" else None)
    if doc:
        x(f"UPDATE wh_docs SET {', '.join(k + ' = :' + k for k in vals)}, updated_at = :t WHERE id = :id", {**vals, "t": now(), "id": did})
        x("DELETE FROM wh_lines WHERE doc_id = ?", (did,))
    else:
        num = (q("SELECT MAX(number) AS m FROM wh_docs WHERE type = ?", (dtype,), one=True)["m"] or 0) + 1
        did = x(f"""INSERT INTO wh_docs (type, number, {', '.join(vals)}, created_by, created_at)
                    VALUES (:type, :number, {', '.join(':' + k for k in vals)}, :uid, :t)""",
                {**vals, "type": dtype, "number": num, "uid": g.user["id"], "t": now()})
    for l in lines:
        x("""INSERT INTO wh_lines (doc_id, item_id, qty, counted, system_qty, unit_cost, note, sort, ctn, ppc, loose)
             VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (did, l["item_id"], l["qty"], l.get("counted"), l.get("system"), l["cost"], l["note"], l["sort"],
                                                l["ctn"], l["ppc"], l["loose"]))
    commit()
    number = q("SELECT number FROM wh_docs WHERE id = ?", (did,), one=True)["number"]
    flash(f"{st.DOC_TYPES[dtype]['name']} {st.doc_no(dtype, number)} saved ({len(lines)} line{'s' if len(lines) != 1 else ''}).", "ok")
    if f.get("action") == "save_new":
        return did, redirect(url_for("wh.doc_new", dtype=dtype))
    return did, redirect(url_for("wh.doc_view", did=did))


@bp.route("/new/<dtype>", methods=["GET", "POST"])
@roles(*WORK)
def doc_new(dtype):
    if dtype not in st.DOC_TYPES:
        abort(404)
    if request.method == "POST":
        return _save(dtype)[1]
    head, rows = _prefill(dtype)
    f = {"warehouse_id": request.args.get("w", "") or "", **head}
    return _render_form(dtype, None, f, rows)


@bp.route("/doc/<int:did>/edit", methods=["GET", "POST"])
@roles(*WORK)
def doc_edit(did):
    doc = q("SELECT * FROM wh_docs WHERE id = ?", (did,), one=True) or abort(404)
    if doc["void"]:
        abort(400, "A void document can't be edited.")
    if request.method == "POST":
        return _save(doc["type"], doc)[1]
    rows = []
    for r in q("""SELECT l.*, it.code, it.pcs_per_ctn FROM wh_lines l JOIN items it ON it.id = l.item_id WHERE l.doc_id = ? ORDER BY l.sort""", (did,)):
        if r["ctn"] is None and r["loose"] is None:  # older line: plain pieces
            pcs = r["counted"] if doc["type"] == "CNT" else r["qty"]
            row = {"ctn": "", "ppc": qty_fmt(st.ppc(r)), "loose": qty_fmt(pcs)}
        else:
            row = {"ctn": qty_fmt(r["ctn"]) if r["ctn"] else "", "ppc": qty_fmt(r["ppc"] or st.ppc(r)), "loose": qty_fmt(r["loose"]) if r["loose"] else ""}
        rows.append({"code": r["code"], **row, "cost": plain(r["unit_cost"]) if r["unit_cost"] and sees_cost() else "", "note": r["note"]})
    return _render_form(doc["type"], doc, dict(doc), rows)


def _doc_values(doc, lines):
    """Total cost value (receipt cost, or average cost for issues) and total sale value (sale price per piece)."""
    lv = st.levels()
    cost = sum(abs(l["qty"]) * ((l["unit_cost"] if doc["type"] in ("GRN", "OPN") and l["unit_cost"] else
                                  lv.get(l["item_id"], {}).get("avg_cost", 0)) or 0) for l in lines)
    sale = sum(abs(l["qty"]) * (l["price"] or 0) for l in lines)
    return int(round(cost)), int(round(sale))


def _get_doc(did):
    doc = q("""SELECT d.*, w.name AS wh_name, w.code AS wh_code, t.name AS to_name, t.code AS to_code, u.name AS by_name
               FROM wh_docs d JOIN warehouses w ON w.id = d.warehouse_id LEFT JOIN warehouses t ON t.id = d.to_warehouse_id
               LEFT JOIN users u ON u.id = d.created_by WHERE d.id = ?""", (did,), one=True)
    if not doc:
        abort(404)
    lines = q("""SELECT l.*, it.code, it.description, it.name, it.unit, it.location, it.pcs_per_ctn, it.price FROM wh_lines l JOIN items it ON it.id = l.item_id
                 WHERE l.doc_id = ? ORDER BY l.sort""", (did,))
    return doc, lines


@bp.route("/doc/<int:did>")
@roles(*WORK)
def doc_view(did):
    doc, lines = _get_doc(did)
    inv = q("SELECT id, number FROM invoices WHERE id = ?", (doc["invoice_id"],), one=True) if doc["invoice_id"] else None
    pur = q("SELECT id, number, bill_no FROM purchases WHERE id = ?", (doc["purchase_id"],), one=True) if doc["purchase_id"] else None
    cost_value, sale_value = _doc_values(doc, lines)
    return render_template("wh/doc_view.html", doc=doc, lines=lines, cost_value=int(round(cost_value)), sale_value=int(round(sale_value)),
                           total_ctn=sum(abs(l["ctn"] or 0) for l in lines), total_pcs=sum(abs(l["qty"]) for l in lines), T=st.DOC_TYPES[doc["type"]], doc_no=st.doc_no(doc["type"], doc["number"]),
                           show_cost=sees_cost(), inv=inv, pur=pur, qty_fmt=qty_fmt,
                           pack=lambda l: st.packing_text({**({float(l["ppc"] or 1): l["ctn"]} if l["ctn"] else {}), **({0: l["loose"]} if l["loose"] else {})}),
                           total_value=sum(int(round(l["qty"] * (l["unit_cost"] or 0))) for l in lines))


@bp.route("/doc/<int:did>.pdf")
@roles(*WORK)
def doc_pdf(did):
    """The print of a warehouse document: items and quantities only, never a price, cost or value."""
    from .notify import _pdf_path
    from .pdfs import wh_document
    doc, lines = _get_doc(did)
    name = st.doc_no(doc["type"], doc["number"])
    from .companies import pdf_settings
    path = wh_document(_pdf_path(f"{name}.pdf"), pdf_settings(paper_company()), doc, lines, st.DOC_TYPES[doc["type"]], name)
    return send_file(path, mimetype="application/pdf")


@bp.route("/doc/<int:did>/void", methods=["POST"])
@roles(*MANAGE)
def doc_void(did):
    doc = q("SELECT * FROM wh_docs WHERE id = ?", (did,), one=True) or abort(404)
    note = (doc["notes"] + "\n" if doc["notes"] else "") + f"VOIDED {now()} by {g.user['name']}: {request.form.get('reason', '')}"
    x("UPDATE wh_docs SET void = 1, notes = ? WHERE id = ?", (note, did))
    commit()
    flash(f"{st.doc_no(doc['type'], doc['number'])} voided. Stock has been put back as it was.", "ok")
    return redirect(url_for("wh.doc_view", did=did))


# ---- stock card ---------------------------------------------------------------------------------
@bp.route("/item/<int:item_id>")
@roles(*VIEW)
def card(item_id):
    wid = request.args.get("w", type=int)
    it, moves = st.card(item_id, wid)
    if not it or it["kind"] != "item":
        abort(404)
    lv = st.levels().get(item_id)
    whs = st.warehouses()
    if request.args.get("export") in ("xlsx", "pdf"):
        data = [[nice_date(m["date"]), st.doc_no(m["type"], m["number"]), st.DOC_TYPES[m["type"]]["short"],
                 m["wh_code"] + (f" → {m['other_code']}" if m.get("moved") else ""), m["party"] or m["note"] or "",
                 qty_fmt(m["qty"]) if m["qty"] > 0 else "", qty_fmt(-m["qty"]) if m["qty"] < 0 else "", qty_fmt(m["balance"])]
                for m in moves]
        return table_response(request.args["export"], f"Stock card {it['code']}", ["Date", "Doc", "Type", "Warehouse", "Party / note",
                              "In", "Out", "Balance"], data, set(), None, it["description"] or it["name"])
    return render_template("wh/card.html", it=it, moves=list(reversed(moves)), lv=lv, whs=whs, wid=wid, show_cost=sees_cost(),
                           pk=st.packing_text(st.packing(wid).get(item_id)),
                           doc_no=st.doc_no, types=st.DOC_TYPES, qty_fmt=qty_fmt)


# ---- movements report -------------------------------------------------------------------------------
@bp.route("/movements")
@roles(*WORK)
def movements():
    t = date.today()
    start = parse_date(request.args.get("from")) or t.replace(day=1).isoformat()
    end = parse_date(request.args.get("to")) or t.isoformat()
    wid = request.args.get("w", type=int)
    from datetime import timedelta
    before = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
    open_lv = st.levels(as_of=before, warehouse_id=wid)
    close_lv = st.levels(as_of=end, warehouse_id=wid)
    args = {"a": start, "b": end}
    wf = ""
    if wid:
        wf = " AND m.wh = :w"
        args["w"] = wid
    moved = defaultdict(lambda: {"in": 0.0, "out": 0.0})
    for m in q(f"SELECT m.* FROM ({st.MOVES}) m WHERE m.date BETWEEN :a AND :b {wf}", args):
        if not wid and m["type"] == "TRF":
            continue
        k = "in" if m["qty"] > 0 else "out"
        moved[m["item_id"]][k] += abs(m["qty"])
    rows = []
    for i, _ in item_rows():
        o, c = open_lv[i["id"]]["on_hand"], close_lv[i["id"]]["on_hand"]
        mv = moved.get(i["id"], {"in": 0, "out": 0})
        if not (o or c or mv["in"] or mv["out"]):
            continue
        rows.append([i["code"], i["description"] or i["name"], i["unit"], qty_fmt(o), qty_fmt(mv["in"]), qty_fmt(mv["out"]), qty_fmt(c)])
    whs = st.warehouses()
    wname = next((w["name"] for w in whs if w["id"] == wid), "All warehouses")
    title = "Stock movements"
    heads = ["Item code", "Description", "U/M", "Opening", "In", "Out", "Closing"]
    if request.args.get("export") in ("xlsx", "pdf"):
        return table_response(request.args["export"], title, heads, rows, set(), None,
                              f"{wname} · {nice_date(start)} to {nice_date(end)}")
    return render_template("report.html", title=title, headers=heads, rows=rows, money_cols=set(), totals=None,
                           filters=["dates", "wh"], whs=whs,
                           note=f"{wname}. Opening = stock on {nice_date(before)}. Transfers between warehouses are not counted "
                                "as in/out when all warehouses are shown.")


# ---- warehouses admin ------------------------------------------------------------------------------
@bp.route("/warehouses", methods=["GET", "POST"])
@roles(*MANAGE)
def warehouses():
    if request.method == "POST":
        f = request.form
        code, name = f.get("code", "").strip().upper()[:10], f.get("name", "").strip()
        if not code or not name:
            flash("Code and name are required.", "err")
            return redirect(url_for("wh.warehouses"))
        wid = f.get("id", type=int)
        dup = q("SELECT id FROM warehouses WHERE code = ? AND id != ?", (code, wid or -1), one=True)
        if dup:
            flash(f"Code {code} is already used.", "err")
            return redirect(url_for("wh.warehouses"))
        vals = (code, name, f.get("address", "").strip(), 1 if f.get("active") else 0)
        if wid:
            x("UPDATE warehouses SET code=?, name=?, address=?, active=? WHERE id=?", vals + (wid,))
        else:
            wid = x("INSERT INTO warehouses (code, name, address, active) VALUES (?,?,?,?)", vals)
        if f.get("is_default"):
            x("UPDATE warehouses SET is_default = CASE WHEN id = ? THEN 1 ELSE 0 END", (wid,))
        commit()
        flash("Warehouse saved.", "ok")
        return redirect(url_for("wh.warehouses"))
    lv, pk = dict((i["id"], v) for i, v in item_rows()), st.packing_by_wh()
    rows = []
    for w in st.warehouses(active_only=False):
        units = sum(_parts(p)[0] for (i, wh_), p in pk.items() if wh_ == w["id"] and i in lv)
        value = sum(int(round(max(v["by_wh"].get(w["id"], 0), 0) * v["price"])) for v in lv.values()) if sees_cost() else None
        items = sum(1 for v in lv.values() if v["by_wh"].get(w["id"], 0) > 0)
        rows.append({"w": w, "units": units, "value": value, "items": items})
    return render_template("wh/warehouses.html", rows=rows, edit=request.args.get("edit", type=int))


# ---- opening stock from an Excel file ----------------------------------------------------------------
def _norm(s):
    return re.sub(r"[^A-Z0-9]+", "", str(s or "").upper())


def _new_code(name, used):
    """A short code for a new warehouse: P.E.C.H.S -> PECHS, Hakeem Uddin Building -> HUB."""
    words = re.sub(r"[^A-Z0-9 ]+", "", name.upper()).split()
    base = ("".join(w[0] for w in words) if len(words) > 1 else "".join(words))[:8] or "WH"
    code, n = base, 2
    while code in used:
        code, n = f"{base}{n}", n + 1
    return code


def parse_stock_file(tables, default_wh=""):
    """(lines, problems) of a stock sheet: Item code, Warehouse, Cartons, In 1 carton, Loose, Cost, Note. Any code of the item is accepted; empty rows are skipped."""
    from .importer import cell, col, norm
    for rows in tables:
        hdr = next(((n, [norm(c) for c in r]) for n, r in enumerate(rows[:30]) if any(norm(c) == "item code" for c in r) and any(norm(c).startswith(("carton", "ctn")) for c in r)), None)
        if hdr:
            break
    else:
        raise ValueError("The headings 'Item code' and 'Cartons' were not found. Use the stock sheet that you download here.")
    h, cells = hdr
    at = {"code": col(cells, "item code"), "wh": col(cells, "warehouse"), "ctn": col(cells, "carton", "ctn"), "ppc": col(cells, "in 1 carton", "pcs per carton", "pieces per carton"),
          "loose": col(cells, "loose"), "cost": col(cells, "cost"), "note": col(cells, "note")}
    find = st.code_finder(wh_items())[0]
    lines, bad = [], []
    for n, row in enumerate(rows[h + 1:], start=h + 2):
        v = {k: cell(row, c) for k, c in at.items()}
        if v["ctn"] in ("", None) and v["loose"] in ("", None):
            continue
        code = v["code"]
        code = str(int(code)) if isinstance(code, float) and code == int(code) else str(code or "")
        if not code.strip():
            continue                                    # a total row
        it = find.get(st._key(code))
        wh = " ".join(str(v["wh"] or default_wh or "").split())
        try:
            if not it:
                raise ValueError("this code is not in the warehouse items")
            if not wh:
                raise ValueError("no warehouse is written")
            num = {}
            for k in ("ctn", "ppc", "loose", "cost"):
                raw = str(v[k] if v[k] is not None else "").replace(",", "").strip()
                try:
                    num[k] = float(raw) if raw else 0
                except ValueError:
                    raise ValueError(f"'{v[k]}' is not a number")
                if num[k] < 0 or num[k] != num[k] or num[k] == float("inf"):
                    raise ValueError(f"'{v[k]}' can't be used as a quantity")
            if not num["ctn"] and not num["loose"]:
                continue
            known = num["ppc"] or (it["pcs_per_ctn"] or 0)
        except ValueError as e:
            bad.append({"row": n, "code": code, "why": str(e)})
            continue
        lines.append({"item_id": it["id"], "code": it["code"], "name": it["description"] or it["name"], "unit": it["unit"] or "PCS", "price": it["price"] or 0, "wh": wh,
                      "ctn": num["ctn"], "ppc": known or 1, "loose": num["loose"], "unknown": bool(num["ctn"]) and not known,
                      "cost": to_paisa(f"{num['cost']:.2f}") if num["cost"] else 0, "note": " ".join(str(v["note"] or "").split())})
    return lines, bad


def _load_groups(lines):
    """The lines per warehouse, with the warehouse they go to (None = it will be made) and the opening stock that is already there."""
    whs = st.warehouses(active_only=False)
    groups = {}
    for l in lines:
        g_ = groups.get(_norm(l["wh"]))
        if not g_:
            w = next((w for w in whs if _norm(l["wh"]) in (_norm(w["name"]), _norm(w["code"]))), None)
            old = q("SELECT id, number, date FROM wh_docs WHERE type = 'OPN' AND void = 0 AND warehouse_id = ? ORDER BY id", (w["id"],)) if w else []
            g_ = groups[_norm(l["wh"])] = {"name": w["name"] if w else l["wh"], "id": w["id"] if w else None, "old": old, "lines": []}
        g_["lines"].append(l)
    for g_ in groups.values():
        g_["ctn"], g_["loose"] = sum(l["ctn"] for l in g_["lines"]), sum(l["loose"] for l in g_["lines"])
        g_["value"] = sum(int(round(st.line_pcs(l["ctn"], l["ppc"], l["loose"]) * l["price"])) for l in g_["lines"])
    return list(groups.values())


@bp.route("/load", methods=["GET", "POST"])
@roles(*MANAGE)
def load():
    """Opening stock of every warehouse from one Excel file. The file is checked and shown first; nothing is saved before 'Load'."""
    from .importer import _stash_path, read_tables
    f = request.form
    if request.method == "POST" and f.get("step") == "confirm":
        path = _stash_path(f.get("token", ""))
        if not os.path.exists(path):
            flash("That upload has expired. Please choose the file again.", "err")
            return redirect(url_for("wh.load"))
        with open(path) as fh:
            data = json.load(fh)
        ok = {i["id"] for i in wh_items()}
        groups = _load_groups([l for l in data["lines"] if l["item_id"] in ok])
        if any(g_["old"] for g_ in groups) and not f.get("replace"):
            flash("Opening stock is already loaded for a warehouse in this file. Tick 'Replace the old opening stock' first, so nothing is counted twice.", "err")
            return _load_page(data, f["token"])
        os.remove(path)
        used = {w["code"].upper() for w in st.warehouses(active_only=False)}
        made = []
        for g_ in groups:
            if not g_["id"]:
                code = _new_code(g_["name"], used)
                used.add(code)
                g_["id"] = x("INSERT INTO warehouses (code, name, address, active) VALUES (?,?,'',1)", (code, g_["name"]))
            x("UPDATE warehouses SET active = 1 WHERE id = ?", (g_["id"],))
            for o in g_["old"]:
                x("UPDATE wh_docs SET void = 1, notes = TRIM(COALESCE(notes, '') || ? ) WHERE id = ?", (f"\nVOIDED {now()} by {g.user['name']}: replaced by the opening stock from {data['name']}", o["id"]))
            num = (q("SELECT MAX(number) AS m FROM wh_docs WHERE type = 'OPN'", one=True)["m"] or 0) + 1
            did = x("""INSERT INTO wh_docs (type, number, date, warehouse_id, party, ref, vehicle, notes, created_by, created_at) VALUES ('OPN',?,?,?,'',?,'','',?,?)""",
                    (num, data["date"], g_["id"], data["name"][:80], g.user["id"], now()))
            for n, l in enumerate(g_["lines"], 1):
                x("INSERT INTO wh_lines (doc_id, item_id, qty, unit_cost, note, sort, ctn, ppc, loose) VALUES (?,?,?,?,?,?,?,?,?)",
                  (did, l["item_id"], st.line_pcs(l["ctn"], l["ppc"], l["loose"]), l["cost"], l["note"], n, l["ctn"], l["ppc"], l["loose"]))
            made.append(f"{g_['name']} {g_['ctn'] + g_['loose']:,.10g}")
        commit()
        flash(f"Opening stock loaded: {', '.join(made)}.", "ok")
        return redirect(url_for("wh.home", instock=1))
    if request.method == "POST":
        up = request.files.get("file")
        if not up or not up.filename:
            flash("Choose the Excel file first.", "err")
            return redirect(url_for("wh.load"))
        try:
            wid = f.get("warehouse_id", type=int)
            default = next((w["name"] for w in st.warehouses() if w["id"] == wid), "")
            lines, bad = parse_stock_file(read_tables(up), default)
            if not lines and not bad:
                raise ValueError("No quantities were found in this file.")
        except ValueError as e:
            flash(str(e), "err")
            return redirect(url_for("wh.load"))
        except Exception as e:
            flash(f"Couldn't read that file ({e}). Save it again as Excel (.xlsx).", "err")
            return redirect(url_for("wh.load"))
        data = {"lines": lines, "bad": bad, "date": parse_date(f.get("date")) or today(), "name": os.path.basename(up.filename)}
        token = secrets.token_hex(8)
        with open(_stash_path(token), "w") as fh:
            json.dump(data, fh)
        return _load_page(data, token)
    return render_template("wh/load.html", data=None, whs=st.warehouses(), n_items=len(wh_items()), firms=" + ".join(c["name"] for c in st.firms()))


def _load_page(data, token):
    groups = _load_groups(data["lines"])
    return render_template("wh/load.html", data=data, token=token, groups=groups, old=any(g_["old"] for g_ in groups), show_cost=sees_cost(), doc_no=st.doc_no)


@bp.route("/stock-sheet.<ext>")
@roles(*WORK)
def stock_sheet(ext):
    """The empty stock sheet with every warehouse item on it: Excel to fill and load, or PDF to print and write by hand."""
    if ext not in ("xlsx", "pdf"):
        abort(404)
    firm = " + ".join(c["name"] for c in st.firms()) or settings().get("company_name", "")
    items = wh_items()
    if ext == "pdf":
        rows = [[i["code"], i["description"] or i["name"], i["unit"], _packing_label(i, []) if st.ppc(i) > 1 else "", "", "", ""] for i in items]
        return table_response("pdf", "Stock entry sheet", ["Item code", "Item", "U/M", "Packing", "Warehouse", "Cartons", "Loose"], rows, set(), None,
                              f"{firm} · Warehouse: ____________ · Date: ____________ · Counted by: ____________ · Checked by: ____________")
    import io

    import openpyxl
    from openpyxl.styles import Border, Font, PatternFill, Side
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "STOCK"
    thin = Side(style="thin", color="BBBBBB")
    heads = ["Item code", "Item", "U/M", "Warehouse", "Cartons", "In 1 carton", "Loose", "Cost for 1", "Note"]
    ws.append([firm])
    ws.append(["Stock entry sheet. Fill the yellow columns, then load it in Warehouse > Opening stock > Load from Excel."])
    ws.append([])
    ws.append(heads)
    ws["A1"].font, ws["A2"].font = Font(name="Arial", size=14, bold=True), Font(name="Arial", size=10, color="555555")
    for c in ws[4]:
        c.font, c.fill = Font(name="Arial", size=10, bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E79")
    for i in items:
        ws.append([i["code"], i["description"] or i["name"], i["unit"], None, None, i["pcs_per_ctn"] or None])
    for row in ws.iter_rows(min_row=5, max_col=9):
        for c in row:
            c.font, c.border = Font(name="Arial", size=10), Border(thin, thin, thin, thin)
            if isinstance(c.value, str):
                c.data_type = "s"
            if c.column in (4, 5, 6, 7):
                c.fill = PatternFill("solid", fgColor="FFFFCC")
    for c_, w in zip("ABCDEFGHI", (24, 52, 8, 24, 10, 12, 10, 12, 24)):
        ws.column_dimensions[c_].width = w
    ws.freeze_panes, ws.auto_filter.ref = "A5", f"A4:I{max(ws.max_row, 5)}"
    how = wb.create_sheet("HOW TO FILL")
    for t in (("Column", "What to write", "Example"), ("Item code", "Do not change it. Your retail code or old stock code also works.", "TF9222"), ("Warehouse", "The name of the warehouse. A new name makes a new warehouse.", "Ameen Hayat"),
              ("Cartons", "How many full cartons.", 80), ("In 1 carton", "How many pieces (or KG, DOZ, PKT: see U/M) are in 1 carton.", 48), ("Loose", "What is not in a full carton.", 5),
              ("Cost for 1", "Optional. What 1 piece / KG / DOZ cost you.", ""), ("Same item in two warehouses", "Copy the row and write the other warehouse.", ""),
              ("Two carton sizes", "Copy the row and write the other size in 'In 1 carton'.", ""), ("Item not in stock", "Leave Cartons and Loose empty. The row is skipped.", "")):
        how.append(t)
    for c in how[1]:
        c.font, c.fill = Font(name="Arial", bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E79")
    for c_, w in zip("ABC", (30, 70, 18)):
        how.column_dimensions[c_].width = w
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True, download_name="stock entry sheet.xlsx")
