"""The Three Flowers letterhead: the default of that company on every paper, no price on the warehouse papers, the other firms keep their own look."""
import json

import pytest

from erp.db import commit, init_db, q, x
from tests.test_orders_quotes import _client


def _text(data):
    import pymupdf
    return "\n".join(p.get_text() for p in pymupdf.open(stream=data, filetype="pdf"))


@pytest.fixture()
def three(app):
    with app.app_context():
        mr = x("INSERT INTO companies (code, name, gst_registered, active, sort) VALUES ('MR9', 'M.R Test', 1, 1, 8)")
        co = x("INSERT INTO companies (code, name, gst_registered, active, sort, address, phone, invoice_note) VALUES ('TFX', 'Three FLowers', 0, 1, 9, 'karachi Pakistan', '000', 'NOTE: NO RETURN')")
        x("INSERT INTO print_layouts (company_id, doc, layout, active) VALUES (?, 'invoice', ?, 1)", (co, json.dumps({"elements": []})))
        cu = x("INSERT INTO customers (name, company_id, terms_days, opening_balance, opening_date, active) VALUES ('Shah Traders', ?, 30, 4825000, '2026-01-01', 1)", (co,))
        cm = x("INSERT INTO customers (name, company_id, active) VALUES ('Bank X', ?, 1)", (mr,))
        ids = []
        for c, k, n, d in ((cu, co, 701, "2026-12-11"), (cu, co, 702, "2026-12-11"), (cm, mr, 703, "2026-12-11")):
            i = x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total, bilti_no, ctn_count) VALUES (?,?,?,?,10500000,10500000,'BL-77','6')", (n, d, c, k))
            x("INSERT INTO invoice_lines (invoice_id, description, qty, unit, code, rate, amount, kind, sort) VALUES (?, 'DVD Dual Layer', 500, 'PCS', 'DVD85', 21000, 10500000, 'item', 0)", (i,))
            ids.append(i)
        x("DELETE FROM settings WHERE key = 'flowers_paper_v1'")
        commit()
    init_db(app.config["DB_PATH"] if "DB_PATH" in app.config else app.config["DATABASE"])
    return {"co": co, "mr": mr, "cu": cu, "ids": ids}


def test_it_is_the_default_of_that_firm_only_and_the_old_layout_is_kept(app, three):
    with app.app_context():
        from erp.docdata import design_of
        assert [design_of(d, three["co"]) for d in ("invoice", "dc", "receipt")] == ["flowers"] * 3
        assert [design_of(d, three["mr"]) for d in ("invoice", "dc", "receipt")] != ["flowers"] * 3
        assert q("SELECT COUNT(*) AS n FROM print_layouts WHERE company_id = ? AND active = 0", (three["co"],), one=True)["n"] == 1
        c = q("SELECT * FROM companies WHERE id = ?", (three["co"],), one=True)
        assert "78/B1" in c["address"] and c["phone"] == "021-34555883"
        x("UPDATE print_layouts SET active = 0 WHERE company_id = ?", (three["co"],))         # the owner picks something else: an update must not undo it
        x("UPDATE companies SET address = 'New shop', phone = '1' WHERE id = ?", (three["co"],))
        commit()
    init_db(app.config["DB_PATH"] if "DB_PATH" in app.config else app.config["DATABASE"])
    with app.app_context():
        assert design_of("invoice", three["co"]) == ""
        assert q("SELECT phone FROM companies WHERE id = ?", (three["co"],), one=True)["phone"] == "1"


def test_bill_memo_and_batch(app, three):
    with app.test_request_context():
        from erp import batchpdf, notify
        from erp.companies import co_images, co_settings
        a, b, m = three["ids"]
        t = _text(open(notify.invoice_pdf(a), "rb").read())
        for v in ("INVOICE", "1,05,000.00", "48,250.00", "PKR 1,53,250.00", "One Lakh Five Thousand Rupees Only", "NO RETURN", "BL-77", "Credit 30 days", "Three Flowers · The Stationery Expert"):
            assert v in t, v
        assert "NOTE" not in t
        t = _text(open(notify.invoice_pdf(b), "rb").read())                    # the second bill of the same day carries the first one
        assert "1,53,250.00" in t and "PKR 2,58,250.00" in t
        t = _text(open(notify.dc_pdf(a), "rb").read())
        assert "DELIVERY MEMO" in t and "DVD Dual Layer" in t and "AMOUNT" not in t and "210.00" not in t and "1,05,000" not in t
        co = three["co"]
        pages = batchpdf.build(batchpdf.collect([a, b, m]), "invoices", co_settings(co), co_images(co))
        import pymupdf
        d = pymupdf.open(stream=pages, filetype="pdf")
        assert [("Stationery Expert" in p.get_text()) for p in d] == [True, True, False]          # a bill of another firm stays on its own paper


def test_long_bill_goes_over_pages_and_loses_no_line(app, three):
    with app.test_request_context():
        from erp import notify
        i = three["ids"][0]
        for n in range(1, 70):
            x("INSERT INTO invoice_lines (invoice_id, description, qty, unit, code, rate, amount, kind, sort) VALUES (?,?,1,'PCS',?,0,0,'item',?)", (i, f"Item number {n}", f"K{n}-", n))
        commit()
        import pymupdf
        d = pymupdf.open(notify.invoice_pdf(i))
        t = "\n".join(p.get_text() for p in d)
        assert len(d) > 1 and all(f"K{n}-\n" in t for n in range(1, 70)) and t.count("TOTAL") and t.count("BILL TOTAL") == 1
        assert f"Page 2 of {len(d)}" in t


def test_warehouse_papers_have_the_letterhead_and_no_price(app, three):
    from erp import stock as st
    from erp.pdfs import wh_document
    with app.test_request_context():
        from erp.companies import pdf_settings
        s = pdf_settings(three["co"])
        ln = [{"code": "TF0306", "description": "STAPLER", "name": "", "unit": "PCS", "note": "", "qty": 240.0, "ctn": 10, "ppc": 24, "loose": 0, "price": 65000, "unit_cost": 43210, "system_qty": 1, "counted": 2}]
        for ty, title in (("GRN", "GOODS RECEIPT NOTE"), ("DC", "GOODS ISSUE NOTE"), ("TRF", "STOCK TRANSFER NOTE"), ("ADJ", "STOCK ADJUSTMENT"), ("CNT", "STOCK COUNT SHEET"), ("OPN", "OPENING STOCK")):
            doc = {"type": ty, "date": "2026-12-30", "ref": "", "void": 0, "wh_name": "Store A", "to_name": "Shop B", "party": "Ali", "vehicle": "", "notes": ""}
            t = _text(open(wh_document(app.config["PDF_DIR"] + f"/t_{ty}.pdf", s, doc, [dict(r) for r in ln], st.DOC_TYPES[ty], ty + "-1"), "rb").read())
            assert title in t and "Stationery Expert" in t and "STAPLER" in t, ty
            for bad in ("650", "432.1", "PRICE", "AMOUNT", "COST", "PKR"):
                assert bad not in t, (ty, bad)


def test_templates_page_and_designer_open(app, three):
    c = _client(app, "admin", "admin12345")
    assert "Three Flowers" in c.get("/print-designer/templates").get_data(as_text=True)
    for doc in ("invoice", "dc", "receipt"):
        r = c.get(f"/print-designer/templates/flowers.pdf?doc={doc}&co={three['co']}")
        assert r.mimetype == "application/pdf" and "SAMPLE TRADERS" in _text(r.data)
    assert "ready made" in c.get(f"/print-designer/?doc=invoice&co={three['co']}").get_data(as_text=True)
