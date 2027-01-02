"""The warehouse: only the items of the firm with its own price list, any of an item's codes, and opening stock from an Excel file."""
import io
import re

import openpyxl
import pytest

from erp.db import commit, q, x
from tests.test_orders_quotes import _client, _tok


def _book(rows, head=("Item code", "Item", "U/M", "Warehouse", "Cartons", "In 1 carton", "Loose", "Cost for 1", "Note")):
    wb = openpyxl.Workbook()
    wb.active.append(["Some title"])
    wb.active.append(list(head))
    for r in rows:
        wb.active.append(list(r))
    b = io.BytesIO()
    wb.save(b)
    b.seek(0)
    return b


@pytest.fixture()
def tf(app):
    with app.app_context():
        co = x("INSERT INTO companies (name, code, active, gst_registered, price_mode, sort) VALUES ('WHT Flowers', 'WHT', 1, 0, '', 99)")

        def it(code, name, unit, price, ppc, retail="", stock="", co_=co):
            return x("INSERT INTO items (code, name, unit, price, kind, company_id, pcs_per_ctn, retail_code, stock_code) VALUES (?,?,?,?,'item',?,?,?,?)",
                     (code, name, unit, price, co_, ppc, retail, stock))
        ids = {"pen": it("WHT9222", "Correction pen", "DOZ", 43000, 48, "9222WHT CORR", "WHT 9222"), "clip": it("WHTCLIP (TF)", "Clip kg", "KG", 74300, 25, "", "CLIP RED, CLIP BLUE"),
               "tray": it("WHTTRAY", "Tray", "PCS", 59000, 0, "SAMEWHT"), "none": it("WHTNONE", "No rate", "PCS", 0, 0, "SAMEWHT"), "bank": it("WHTBANK", "Bank item", "PCS", 100, 0, "", "", None)}
        commit()
    yield {"co": co, **ids}
    with app.app_context():
        mine = list(ids.values())
        docs = [r["doc_id"] for r in q(f"SELECT DISTINCT doc_id FROM wh_lines WHERE item_id IN ({','.join(map(str, mine))})")]
        for d in docs:
            x("DELETE FROM wh_lines WHERE doc_id = ?", (d,))
            x("DELETE FROM wh_docs WHERE id = ?", (d,))
        x("DELETE FROM warehouses WHERE name LIKE 'WHT%'")
        x(f"DELETE FROM items WHERE id IN ({','.join(map(str, mine))})")
        x("DELETE FROM companies WHERE id = ?", (co,))
        commit()


def _load(c, rows, **more):
    r = c.post("/warehouse/load", data={"_csrf": _tok(c, "/warehouse/load"), "date": "2026-12-30", "file": (_book(rows), "stock.xlsx"), **more}, content_type="multipart/form-data")
    t = r.get_data(as_text=True)
    m = re.search(r'name="token" value="(\w+)"', t)
    return t, (m.group(1) if m else None)


def _row(html, code):
    return next((" ".join(re.sub(r"<[^>]+>", " ", r).split()) for r in re.findall(r"<tr>.*?</tr>", html, re.S) if f"<b>{code}</b>" in r), None)


def test_only_the_items_of_the_firm_with_its_own_list_and_every_code_finds_them(app, tf):
    c = _client(app, "admin", "admin12345")
    page = c.get("/warehouse/").get_data(as_text=True)
    assert "WHT9222" in page and "WHTBANK" not in page and "WHT Flowers only" in page and "no rate" in _row(page, "WHTNONE")
    for s in ("9222wht corr", "WHT 9222", "correction"):
        t = c.get("/warehouse/", query_string={"q": s}).get_data(as_text=True)
        assert "9222WHT" not in _row(t, "WHT9222")                              # found by an old code, but only the one code is shown
    book = openpyxl.load_workbook(io.BytesIO(c.get("/warehouse/?q=WHT9222&export=xlsx").data)).active
    cells = [[v for v in r] for r in book.iter_rows(values_only=True)]
    assert next(r for r in cells if r[0] == "Item code")[:3] == ["Item code", "Item", "Packing"] and "9222WHT CORR" not in str(cells)
    with app.app_context():
        x("UPDATE items SET active = 0 WHERE company_id = ?", (tf["co"],))
        commit()
        try:
            from erp import stock, wh
            assert str(tf["co"]) in stock.scope() and not wh.wh_items()          # its list is empty: the banks' items do not come in its place
            t = c.get("/warehouse/").get_data(as_text=True)
            assert "WHTBANK" not in t and "Import the items first" in t
            x("UPDATE companies SET price_mode = 'catalogue'")
            assert stock.scope() == ""                                # no firm with a price per customer: every item, as before
        finally:
            x("UPDATE companies SET price_mode = ''")
            x("UPDATE items SET active = 1 WHERE company_id = ?", (tf["co"],))
            commit()


def test_any_code_can_be_typed_on_a_warehouse_document(app, tf):
    from erp import stock, wh
    with app.app_context():
        find = stock.code_finder(wh.wh_items())[0]
        assert {find[k]["id"] for k in ("WHT9222", "9222WHT CORR", "WHT 9222")} == {tf["pen"]}
        assert {find[k]["id"] for k in ("CLIP RED", "CLIP BLUE", "WHTCLIP")} == {tf["clip"]}
        assert "SAMEWHT" not in find and "WHTBANK" not in find             # two items share the retail code: neither is guessed
        w = q("SELECT id FROM warehouses WHERE is_default = 1", one=True)["id"]
    c = _client(app, "admin", "admin12345")
    form = {"_csrf": _tok(c, "/warehouse/new/GRN"), "warehouse_id": w, "date": "2026-12-30", "code": ["9222wht  corr"], "ctn": ["2"], "ppc": [""], "loose": ["5"], "cost": [""], "note": [""]}
    assert c.post("/warehouse/new/GRN", data=form).status_code == 302
    with app.app_context():
        assert stock.levels()[tf["pen"]]["on_hand"] == 101
        inv = q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"]
    r = _row(c.get("/warehouse/?q=WHT9222").get_data(as_text=True), "WHT9222")
    assert "1 CTN = 48 DOZ" in r and "2 + 5 DOZ" in r and "101 DOZ" in r and "430.00" in r
    form["code"] = ["WHTBANK"]
    assert "not found in the warehouse items" in c.post("/warehouse/new/GRN", data=form).get_data(as_text=True)
    with app.app_context():
        x("UPDATE items SET price = 45000 WHERE id = ?", (tf["pen"],))          # the price of the item is the price in the warehouse
        commit()
        assert q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"] == inv
    assert "450.00" in _row(c.get("/warehouse/?q=WHT9222").get_data(as_text=True), "WHT9222")


def test_opening_stock_from_excel_is_checked_first_and_never_counted_twice(app, tf):
    from erp import stock
    c = _client(app, "admin", "admin12345")
    rows = [["WHT9222", "", "", "WHT P.E.C.H.S", 80, 48], ["CLIP RED", "", "", "WHT P.E.C.H.S", 21, 6], ["WHTCLIP (TF)", "", "", "WHT P.E.C.H.S", 4, 12], ["WHTTRAY", "", "", "WHT Uddin Building", None, None, 133],
            ["WHTTRAY", "", "", "WHT P.E.C.H.S", 2], ["WHTBANK", "", "", "WHT P.E.C.H.S", 5], ["WHT9222", "", "", "WHT P.E.C.H.S", "abc"], ["WHT9222", "", "", "", 1], ["WHTNONE", "", "", "WHT P.E.C.H.S"], [None, "TOTAL", "", "", 107]]
    t, token = _load(c, rows)
    assert "new warehouse will be made" in t and "3 rows can&#39;t be loaded" in t.replace("can't", "can&#39;t")
    assert "Quantity in 1 carton is not known for:" in t and "Load 5 lines" in t
    with app.app_context():
        assert not q("SELECT 1 FROM warehouses WHERE name LIKE 'WHT%'") and stock.levels()[tf["pen"]]["on_hand"] == 0          # nothing saved by the check
    ok = {"_csrf": _tok(c, "/warehouse/load"), "step": "confirm", "token": token}
    assert c.post("/warehouse/load", data=ok).status_code == 302
    assert "expired" in c.post("/warehouse/load", data=ok, follow_redirects=True).get_data(as_text=True)          # pressing Load again does nothing
    with app.app_context():
        lv = stock.levels()
        assert [lv[tf[k]]["on_hand"] for k in ("pen", "clip", "tray")] == [3840, 174, 135]
        assert {r["name"]: r["code"] for r in q("SELECT * FROM warehouses WHERE name LIKE 'WHT%'")} == {"WHT P.E.C.H.S": "WP", "WHT Uddin Building": "WUB"}
    page = c.get("/warehouse/").get_data(as_text=True)
    assert "1 CTN = 6 KG 1 CTN = 12 KG" in _row(page, "WHTCLIP (TF)") and "133 PCS" in _row(page, "WHTTRAY")
    t, token = _load(c, [["WHT9222", "", "", "wht pechs", 10, 48]])                       # the same warehouse again
    assert "already has OPN-" in t
    ok["token"] = token
    assert "Replace the old opening stock" in c.post("/warehouse/load", data=ok).get_data(as_text=True)
    with app.app_context():
        assert stock.levels()[tf["pen"]]["on_hand"] == 3840
    assert c.post("/warehouse/load", data={**ok, "replace": "1"}).status_code == 302
    with app.app_context():
        lv = stock.levels()
        assert [lv[tf[k]]["on_hand"] for k in ("pen", "clip", "tray")] == [480, 0, 133]
        d = q("SELECT id FROM wh_docs WHERE void = 0 AND type = 'OPN' ORDER BY id DESC LIMIT 1", one=True)["id"]
    for u in (f"/warehouse/doc/{d}", f"/warehouse/doc/{d}.pdf", f"/warehouse/doc/{d}/edit", f"/warehouse/item/{tf['pen']}", "/warehouse/movements", "/warehouse/warehouses", "/warehouse/documents",
              "/warehouse/?export=xlsx", "/warehouse/?export=pdf", "/warehouse/stock-sheet.pdf"):
        assert c.get(u).status_code == 200, u


def test_the_downloaded_sheet_can_be_filled_and_loaded(app, tf):
    c = _client(app, "admin", "admin12345")
    wb = openpyxl.load_workbook(io.BytesIO(c.get("/warehouse/stock-sheet.xlsx").data))
    ws = wb["STOCK"]
    rows = {r[0].value: r for r in ws.iter_rows(min_row=5)}
    assert ws["A1"].value == "WHT Flowers" and set(rows) == {"WHT9222", "WHTCLIP (TF)", "WHTTRAY", "WHTNONE"} and "HOW TO FILL" in wb.sheetnames
    rows["WHT9222"][3].value, rows["WHT9222"][4].value = "WHT Godown", 3
    b = io.BytesIO()
    wb.save(b)
    b.seek(0)
    r = c.post("/warehouse/load", data={"_csrf": _tok(c, "/warehouse/load"), "file": (b, "s.xlsx")}, content_type="multipart/form-data").get_data(as_text=True)
    assert "Load 1 line<" in r and "144" in r


def test_item_list_import_takes_the_other_codes_and_the_carton(app, tf):
    from erp import importer
    head = ["Item code", "Item", "Unit", "Rates GST exclusive", "Retail code", "Stock software code", "In 1 carton"]
    with app.app_context():
        rows = importer.parse_items([head, ["WHTTRAY", "Tray", "PCS", 600, "TR 1", "TRAY OLD", 12], ["WHTNEW", "New", "KG", 10, 7506.0, "", 25], ["WHT9222", "Pen", "DOZ", 440, "", "", None]])
        got = importer.do_import("items", rows, {"company_id": tf["co"]})
        assert (got["added"], got["updated"]) == (1, 2)
        r = {i["code"]: i for i in q("SELECT * FROM items WHERE company_id = ?", (tf["co"],))}
        assert (r["WHTNEW"]["retail_code"], r["WHTNEW"]["pcs_per_ctn"]) == ("7506", 25)
        assert (r["WHTTRAY"]["retail_code"], r["WHTTRAY"]["stock_code"], r["WHTTRAY"]["pcs_per_ctn"]) == ("SAMEWHT", "TRAY OLD", 12)     # only what was empty is filled
        assert (r["WHT9222"]["retail_code"], r["WHT9222"]["pcs_per_ctn"], r["WHT9222"]["price"]) == ("9222WHT CORR", 48, 44000)              # an empty cell clears nothing
        importer.do_import("items", rows, {"company_id": tf["co"], "update": True})
        assert q("SELECT retail_code FROM items WHERE id = ?", (tf["tray"],), one=True)["retail_code"] == "TR 1"
        x("DELETE FROM items WHERE code = 'WHTNEW'")
        commit()


def test_one_item_code_can_come_in_more_than_one_carton_size(app, tf):
    from erp import wh
    c = _client(app, "admin", "admin12345")
    _, token = _load(c, [["WHTTRAY", "", "", "WHT Size", 21, 6], ["WHTTRAY", "", "", "WHT Size", 4, 12]])
    c.post("/warehouse/load", data={"_csrf": _tok(c, "/warehouse/load"), "step": "confirm", "token": token})
    with app.app_context():
        w = q("SELECT id FROM warehouses WHERE name = 'WHT Size'", one=True)["id"]

    def doc(kind, ctn, ppc):
        r = c.post(f"/warehouse/new/{kind}", data={"_csrf": _tok(c, f"/warehouse/new/{kind}"), "warehouse_id": w, "date": "2026-12-31", "code": ["WHTTRAY"], "ctn": [ctn], "ppc": [ppc],
                                                    "loose": [""], "cost": [""], "note": [""]})
        assert r.status_code == 302
        return int(r.location.rstrip("/").split("/")[-1])

    def grid(skip=None):
        with app.test_request_context():
            from flask import g
            g.user = q("SELECT * FROM users WHERE username = 'admin'", one=True)
            return next(i for i in wh.grid_items(skip) if i["code"] == "WHTTRAY")
    r = _row(c.get(f"/warehouse/?w={w}").get_data(as_text=True), "WHTTRAY")
    assert "1 CTN = 6 PCS 1 CTN = 12 PCS" in r and " 25 " in r and "174 PCS" in r
    r = _row(c.get("/warehouse/").get_data(as_text=True), "WHTTRAY")
    assert "21 × 6" in r and "4 × 12" in r
    out = doc("DC", "4", "12")                                   # the 12 size is finished: only the 6 size is left, and the 6 size is not touched
    assert grid()["sizes"] == {str(w): {"6": 21}} and grid(out)["sizes"] == {str(w): {"6": 21, "12": 4}}
    doc("GRN", "5", "48")                                        # a size it never came in before: just typed, the code stays the same
    assert grid()["sizes"] == {str(w): {"6": 21, "48": 5}} and grid()["known"] == ["6", "12", "48"]
    book = openpyxl.load_workbook(io.BytesIO(c.get("/warehouse/?q=WHTTRAY&export=xlsx").data)).active
    assert "21 × 6 + 5 × 48" in str([r for r in book.iter_rows(values_only=True)])
    assert c.get("/warehouse/?q=WHTTRAY&export=pdf").status_code == 200


def test_warehouse_prints_never_show_an_amount(app, tf):
    from pypdf import PdfReader
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        w = q("SELECT id FROM warehouses WHERE active = 1 ORDER BY id LIMIT 1", one=True)["id"]
    for kind in ("GRN", "DC"):
        r = c.post(f"/warehouse/new/{kind}", data={"_csrf": _tok(c, f"/warehouse/new/{kind}"), "warehouse_id": w, "date": "2026-12-31", "code": ["WHTTRAY"], "ctn": ["2"], "ppc": ["6"],
                                                    "loose": [""], "cost": ["77.25" if kind == "GRN" else ""], "note": [""]})
        assert r.status_code == 302
        assert "Print with values" not in c.get(r.location).get_data(as_text=True)
        for extra in ("", "?cost=1"):
            t = " ".join(p.extract_text() for p in PdfReader(io.BytesIO(c.get(r.location.rstrip("/") + ".pdf" + extra).data)).pages)
            assert "12" in t and "TOTAL" in t.upper()
            assert not any(v in t for v in ("77.25", "927.00", "COST", "VALUE", "Rs", "sale value"))


def test_stock_value_report_shows_what_is_left_with_cost_and_selling_price(app, tf):
    c = _client(app, "admin", "admin12345")
    _, token = _load(c, [["WHTTRAY", "", "", "WHT Value", 3, 10], ["WHT9222", "", "", "WHT Value", 2, 48]])
    c.post("/warehouse/load", data={"_csrf": _tok(c, "/warehouse/load"), "step": "confirm", "token": token})
    with app.app_context():
        w = q("SELECT id FROM warehouses WHERE name = 'WHT Value'", one=True)["id"]
        price = q("SELECT price FROM items WHERE code = 'WHT9222'", one=True)["price"]
        x("UPDATE items SET opening_cost = 1000 WHERE code = 'WHT9222'")
        commit()
    def rows(url):
        book = openpyxl.load_workbook(io.BytesIO(c.get(url).data)).active
        return {r[0]: r for r in book.iter_rows(values_only=True) if r[0]}
    r = rows(f"/warehouse/value?w={w}&export=xlsx")
    a = r["WHT9222"]
    assert a[2:5] == (2, 96, a[4]) and a[5:] == (10, 960, price / 100, 96 * price / 100, 96 * price / 100 - 960, pytest.approx((price - 1000) / 1000, abs=0.0006))
    assert set(r) & {"WHT9222", "WHTTRAY"} == {"WHT9222", "WHTTRAY"}
    assert r["Total"][6] == sum(v[6] or 0 for k, v in r.items() if k.startswith("WHT")) and r["Total"][8] == sum(v[8] or 0 for k, v in r.items() if k.startswith("WHT"))
    assert "Stock value report" in c.get("/warehouse/value").get_data(as_text=True)
    assert c.get("/warehouse/value?export=pdf").status_code == 200
    out = c.post("/warehouse/new/DC", data={"_csrf": _tok(c, "/warehouse/new/DC"), "warehouse_id": w, "date": "2026-12-31", "code": ["WHT9222"], "ctn": ["2"], "ppc": ["48"], "loose": [""], "cost": [""], "note": [""]})
    assert out.status_code == 302 and "WHT9222" not in rows(f"/warehouse/value?w={w}&export=xlsx")      # nothing left: not on the report


def test_the_value_totals_are_hidden_behind_the_eye(app, tf):
    c = _client(app, "admin", "admin12345")
    t = c.get("/warehouse/").get_data(as_text=True)
    tiles = t[t.index("Total cost value"):t.index("At or below minimum")]
    assert tiles.count('class="eye"') == 2 and tiles.count('class="sv"') >= 2
    assert not re.search(r"\d[\d,]*\.\d\d", re.sub(r"<[^>]+>", "", tiles))          # no amount is written on the page itself


def test_a_new_selling_price_shows_on_the_bill_and_in_the_warehouse(app, tf):
    """One price for the firm's own item: changed in Items (also in the box of the firm itself), the warehouse and the next bill show it."""
    c = _client(app, "admin", "admin12345")
    url = f"/items/{tf['pen']}/edit"

    def save(**more):
        form = {"_csrf": _tok(c, url), "code": "WHT9222", "name": "Correction pen", "unit": "DOZ", "kind": "item", "price": "430", "active": "1", "pcs_per_ctn": "48", "item_company": str(tf["co"]),
                "company_id": str(tf["co"]), **more}
        assert c.post(url, data=form).status_code == 302

    def seen():
        with app.app_context():
            it = q("SELECT price, company_id FROM items WHERE id = ?", (tf["pen"],), one=True)
            own = q("SELECT price FROM item_company_prices WHERE item_id = ? AND company_id = ?", (tf["pen"], tf["co"]), one=True)
            assert it["company_id"] == tf["co"]
            from erp import stock as st
            return it["price"], st.levels()[tf["pen"]]["price"], own and own["price"]
    save(price="455")
    assert seen() == (45500, 45500, None)
    save(price="455", **{f"cp_{tf['co']}": "470"})
    assert seen() == (47000, 47000, None)


def test_costs_and_values_are_behind_the_eye_on_every_warehouse_page(app, tf):
    """Cost, total value, difference and % are not written as open text; selling price and quantities stay open."""
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        w = q("SELECT id FROM warehouses WHERE active = 1 ORDER BY id LIMIT 1", one=True)["id"]
    r = c.post("/warehouse/new/GRN", data={"_csrf": _tok(c, "/warehouse/new/GRN"), "warehouse_id": str(w), "date": "2030-02-01", "action": "save", "code": ["WHT9222"], "ctn": ["2"],
                                           "ppc": ["48"], "loose": [""], "cost": ["311.45"], "note": [""]})
    assert r.status_code == 302, r.get_data(as_text=True)[:400]
    doc = r.headers["Location"]
    for url in ("/warehouse/value", f"/warehouse/item/{tf['pen']}", doc, "/warehouse/warehouses", "/warehouse/"):
        t = c.get(url).get_data(as_text=True)
        assert "data-eye" in t and 'class="sv"' in t, url
        body = re.sub(r"<(script|style).*?</\1>", "", t[t.index('class="sv"') - 200:], flags=re.S)
        seen = re.sub(r"<[^>]+>", " ", body)
        assert "311.45" not in seen and "29,899" not in seen, url
    assert 'class="r hide-amt"' in c.get("/warehouse/new/GRN").get_data(as_text=True)
    assert "hide-amt" in c.get(f"/items/{tf['pen']}/edit").get_data(as_text=True)


def test_tf_number_to_the_end_is_shown_first_and_only_the_ticked_are_saved(app, tf):
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        x("UPDATE items SET name = 'TF90091 Correction pen' WHERE id = ?", (tf["pen"],))
        x("UPDATE items SET name = 'TF90092 Clip kg' WHERE id = ?", (tf["clip"],))
        x("UPDATE items SET name = 'TF90093 Bank item' WHERE id = ?", (tf["bank"],))          # a shared bank item is never touched
        commit()

    def names():
        with app.app_context():
            return [q("SELECT name, price FROM items WHERE id = ?", (tf[k],), one=True)["name"] for k in ("pen", "clip", "bank")]
    t = c.get("/items/number-last").get_data(as_text=True)
    assert "Correction pen TF90091" in t and "Clip kg TF90092" in t and "TF90093" not in t
    assert names()[0] == "TF90091 Correction pen"          # looking changes nothing
    assert c.post("/items/number-last", data={"_csrf": _tok(c, "/items/number-last"), "pick": [f"{tf['pen']}:name", f"{tf['bank']}:name"]}).status_code == 302
    assert names() == ["Correction pen TF90091", "TF90092 Clip kg", "TF90093 Bank item"]
