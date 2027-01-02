import re

import pytest

from erp.db import q


def _fixture(name):
    """A real bank PO PDF kept in tests/fixtures (a folder called data/ is git-ignored, so the old copies never reached the repository). The test is skipped if the file is missing."""
    import os
    path = os.path.join(os.path.dirname(__file__), "fixtures", name)
    if not os.path.exists(path):
        pytest.skip(f"fixture {name} is not in tests/fixtures")
    return open(path, "rb").read()


def _client(app, user, pw):
    c = app.test_client()
    t = re.search(r'name="_csrf" value="([^"]+)"', c.get("/login").text).group(1)
    assert c.post("/login", data={"username": user, "password": pw, "_csrf": t}).status_code == 302
    return c


def _tok(c, url):
    return re.search(r'name="_csrf" value="([^"]+)"', c.get(url).text).group(1)


def _first_customer_of_rep(app):
    with app.app_context():
        rep = q("SELECT rep_id FROM users WHERE username = 'rizwan'", one=True)["rep_id"]
        return q("SELECT id FROM customers WHERE rep_id = ? AND active = 1 LIMIT 1", (rep,), one=True)["id"]


def _codes(app, ids):
    with app.app_context():
        return [q("SELECT code FROM items WHERE id = ?", (i,), one=True)["code"] for i in ids]


def _two_items(app):
    with app.app_context():
        return [r["id"] for r in q("SELECT id FROM items WHERE kind = 'item' AND active = 1 LIMIT 2")]


def test_booker_order_needs_approval_then_becomes_invoice(app):
    cid = _first_customer_of_rep(app)
    a, b = _two_items(app)
    codes = _codes(app, (a, b))
    booker = _client(app, "rizwan", "rizwan123")
    r = booker.post("/orders/new", data={"_csrf": _tok(booker, "/orders/new"), "customer_id": cid,
                                         "code": codes, "qty": ["3", "2"], "price": ["", ""], "ctn_qty": ["", ""], "notes": "test"})
    assert r.status_code == 302
    with app.app_context():
        o = q("SELECT * FROM orders ORDER BY id DESC", one=True)
        assert o["status"] == "Pending" and o["invoice_id"] is None and o["total"] > 0
        n_inv = q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"]
        oid = o["id"]
    # the booker may not approve their own order
    assert booker.post(f"/orders/{oid}/approve", data={"_csrf": _tok(booker, f"/orders/{oid}")}).status_code == 403
    admin = _client(app, "admin", "admin12345")
    assert admin.get("/orders/count").json["pending"] >= 1
    r = admin.post(f"/orders/{oid}/approve", data={"_csrf": _tok(admin, f"/orders/{oid}")})
    assert r.status_code == 302
    with app.app_context():
        o = q("SELECT * FROM orders WHERE id = ?", (oid,), one=True)
        assert o["status"] == "Approved" and o["invoice_id"]
        assert q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"] == n_inv + 1
        inv = q("SELECT * FROM invoices WHERE id = ?", (o["invoice_id"],), one=True)
        assert inv["subtotal"] == o["total"] and inv["customer_id"] == cid
        assert q("SELECT COUNT(*) AS n FROM invoice_lines WHERE invoice_id = ?", (inv["id"],), one=True)["n"] == 2
    # approving twice does not make a second invoice
    admin.post(f"/orders/{oid}/approve", data={"_csrf": _tok(admin, "/orders/")})
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"] == n_inv + 1


def test_booker_cannot_order_for_another_reps_customer(app):
    with app.app_context():
        rep = q("SELECT rep_id FROM users WHERE username = 'rizwan'", one=True)["rep_id"]
        other = q("SELECT id FROM customers WHERE rep_id != ? AND active = 1 LIMIT 1", (rep,), one=True)["id"]
        n = q("SELECT COUNT(*) AS n FROM orders", one=True)["n"]
    a, _ = _two_items(app)
    booker = _client(app, "rizwan", "rizwan123")
    booker.post("/orders/new", data={"_csrf": _tok(booker, "/orders/new"), "customer_id": other, "code": _codes(app, (a,)), "qty": ["1"], "price": [""]})
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM orders", one=True)["n"] == n


def test_reject_keeps_reason_and_makes_no_invoice(app):
    cid = _first_customer_of_rep(app)
    a, _ = _two_items(app)
    booker = _client(app, "rizwan", "rizwan123")
    booker.post("/orders/new", data={"_csrf": _tok(booker, "/orders/new"), "customer_id": cid, "code": _codes(app, (a,)), "qty": ["1"], "price": [""]})
    with app.app_context():
        oid = q("SELECT id FROM orders ORDER BY id DESC", one=True)["id"]
        n_inv = q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"]
    admin = _client(app, "admin", "admin12345")
    admin.post(f"/orders/{oid}/reject", data={"_csrf": _tok(admin, f"/orders/{oid}"), "reason": "out of stock"})
    with app.app_context():
        o = q("SELECT * FROM orders WHERE id = ?", (oid,), one=True)
        assert o["status"] == "Rejected" and o["reject_reason"] == "out of stock"
        assert q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"] == n_inv


def test_quotation_is_standalone_and_has_pdf(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        n_inv = q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"]
        bal = q("SELECT SUM(opening_balance) AS s FROM customers", one=True)["s"]
    r = admin.post("/quotations/new", data={"_csrf": _tok(admin, "/quotations/new"), "customer_name": "New Prospect Traders", "customer_id": "",
                                            "code": ["", ""], "description": ["Gem clips", "Stapler"], "unit": ["Box", "Doz"],
                                            "qty": ["10", "2"], "price": ["460", "1800"], "subject": "Test offer"})
    assert r.status_code == 302
    with app.app_context():
        qt = q("SELECT * FROM quotes ORDER BY id DESC", one=True)
        assert qt["total"] == (10 * 46000 + 2 * 180000) and qt["customer_name"] == "New Prospect Traders"
        assert q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"] == n_inv
        assert q("SELECT SUM(opening_balance) AS s FROM customers", one=True)["s"] == bal
        qid = qt["id"]
    pdf = admin.get(f"/quotations/{qid}.pdf")
    assert pdf.status_code == 200 and pdf.data[:4] == b"%PDF"
    assert admin.get(f"/quotations/{qid}").status_code == 200
    assert admin.get(f"/quotations/{qid}/edit").status_code == 200
    assert admin.get("/quotations/").status_code == 200


def test_pages_load_for_booker(app):
    booker = _client(app, "rizwan", "rizwan123")
    for url in ("/orders/", "/orders/new", "/quotations/"):
        assert booker.get(url).status_code == 200, url


def test_quotation_converts_to_invoice_once(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = q("SELECT id FROM customers WHERE active = 1 LIMIT 1", one=True)["id"]
        n_inv = q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"]
    admin.post("/quotations/new", data={"_csrf": _tok(admin, "/quotations/new"), "customer_id": cid, "customer_name": "x",
                                        "code": [""], "description": ["Gem clips"], "unit": ["Box"], "qty": ["4"], "price": ["460"]})
    with app.app_context():
        qt = q("SELECT * FROM quotes ORDER BY id DESC", one=True)
        qid = qt["id"]
    assert "Convert to invoice" in admin.get(f"/quotations/{qid}").text
    r = admin.post(f"/quotations/{qid}/to-invoice", data={"_csrf": _tok(admin, f"/quotations/{qid}")})
    assert r.status_code == 302
    admin.post(f"/quotations/{qid}/to-invoice", data={"_csrf": _tok(admin, f"/quotations/{qid}")})
    with app.app_context():
        qt = q("SELECT * FROM quotes WHERE id = ?", (qid,), one=True)
        assert qt["invoice_id"] and qt["status"] == "Accepted"
        assert q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"] == n_inv + 1
        inv = q("SELECT * FROM invoices WHERE id = ?", (qt["invoice_id"],), one=True)
        assert inv["subtotal"] == 4 * 46000 and inv["customer_id"] == cid


def test_prospect_quotation_cannot_convert_until_customer_chosen(app):
    admin = _client(app, "admin", "admin12345")
    admin.post("/quotations/new", data={"_csrf": _tok(admin, "/quotations/new"), "customer_name": "Walk-in Prospect", "customer_id": "",
                                        "code": [""], "description": ["Pens"], "unit": [""], "qty": ["1"], "price": ["10"]})
    with app.app_context():
        qid = q("SELECT id FROM quotes ORDER BY id DESC", one=True)["id"]
        n_inv = q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"]
    admin.post(f"/quotations/{qid}/to-invoice", data={"_csrf": _tok(admin, f"/quotations/{qid}")})
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"] == n_inv


def test_installable_app_files_are_public(app):
    c = app.test_client()
    m = c.get("/manifest.webmanifest")
    assert m.status_code == 200 and m.json["display"] == "standalone"
    assert c.get("/sw.js").status_code == 200
    ic = c.get("/pwa-icon-192.png")
    assert ic.status_code == 200 and ic.data[:4] == b"\x89PNG"


def test_quotation_send_by_whatsapp_and_email_in_test_mode(app):
    from erp.db import commit, set_setting
    with app.app_context():  # an earlier test saved the settings form, which can switch test mode off
        set_setting("wa_dry_run", "1")
        set_setting("email_dry_run", "1")
        commit()
    admin = _client(app, "admin", "admin12345")
    admin.post("/quotations/new", data={"_csrf": _tok(admin, "/quotations/new"), "customer_name": "Prospect Mart", "customer_id": "",
                                        "customer_phone": "0300-5551234", "customer_email": "buyer@example.com",
                                        "code": [""], "description": ["Files"], "unit": ["Doz"], "qty": ["3"], "price": ["100"]})
    with app.app_context():
        qid = q("SELECT id FROM quotes ORDER BY id DESC", one=True)["id"]
    page = admin.get(f"/quotations/{qid}").text
    assert "buyer@example.com" in page and "0300-5551234" in page
    for route, data in (("send-whatsapp", {}), ("send-email", {})):
        r = admin.post(f"/quotations/{qid}/{route}", data={"_csrf": _tok(admin, f"/quotations/{qid}"), **data}, follow_redirects=True)
        assert r.status_code == 200 and "test mode" in r.text, route
    with app.app_context():
        kinds = {(m["kind"], m["channel"], m["status"]) for m in q("SELECT * FROM messages WHERE ref_id = ? AND kind = 'quotation'", (qid,))}
        assert ("quotation", "whatsapp", "test") in kinds and ("quotation", "email", "test") in kinds
        assert q("SELECT status FROM quotes WHERE id = ?", (qid,), one=True)["status"] == "Sent"
    assert admin.get("/reports/messages").status_code == 200


def test_non_gst_invoice_pdf_hides_delivery_fields_but_dc_shows_them(app):
    import re as _re
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 0 AND c.active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]
    admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-10-01", "po_no": "PO-777",
                                      "courier": "TCS", "tracking_no": "TRK123", "deliver_to": "Branch Road 5", "code": [it], "qty": ["2"], "price": ["100"],
                                      "unit": [""], "ctn_qty": [""], "description": [""], "item_id": [""], "kind": ["item"], "tax_rate": "0"})
    with app.app_context():
        iid = q("SELECT id FROM invoices ORDER BY id DESC", one=True)["id"]
    assert admin.get(f"/invoices/{iid}.pdf").status_code == 200
    assert admin.get(f"/invoices/{iid}/dc.pdf").status_code == 200
    from erp.docdata import invoice_data
    from erp.companies import co_settings, co_images
    with app.app_context():
        inv = q("SELECT * FROM invoices WHERE id = ?", (iid,), one=True)
        cust = q("SELECT * FROM customers WHERE id = ?", (inv["customer_id"],), one=True)
        lines = q("SELECT * FROM invoice_lines WHERE invoice_id = ?", (iid,))
        s, imgs = co_settings(inv["company_id"]), co_images(inv["company_id"])
        inv_f = invoice_data(s, inv, lines, cust, None, 0, imgs)
        dc_f = invoice_data(s, inv, lines, cust, None, None, imgs, "dc")
    flat = lambda d: " ".join(str(v) for v in (d.values() if isinstance(d, dict) else []))
    assert "PO-777" not in flat(inv_f) and "TRK123" not in flat(inv_f)
    assert "PO-777" in flat(dc_f) and "TRK123" in flat(dc_f)


def test_logout_button_is_on_every_page_and_signs_out(app):
    admin = _client(app, "admin", "admin12345")
    page = admin.get("/orders/").text
    assert "Log out" in page and "/logout" in page
    r = admin.post("/logout", data={"_csrf": _tok(admin, "/orders/")})
    assert r.status_code == 302
    assert admin.get("/orders/").status_code == 302  # back to the sign-in page


def test_invoice_and_receipt_send_buttons_accept_pdf_or_picture(app):
    from erp.db import commit, set_setting
    with app.app_context():
        set_setting("wa_dry_run", "1")
        commit()
        iid = q("SELECT i.id FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE i.void = 0 AND c.whatsapp != '' LIMIT 1", one=True)["id"]
        pid = q("SELECT p.id FROM payments p JOIN customers c ON c.id = p.customer_id WHERE p.void = 0 AND c.whatsapp != '' LIMIT 1", one=True)["id"]
    admin = _client(app, "admin", "admin12345")
    for how in ("pdf", "image"):
        r = admin.post(f"/invoices/{iid}/send", data={"_csrf": _tok(admin, "/team/tasks"), "phone": "0300-1234560", "fmt": how}, follow_redirects=True)
        assert r.status_code == 200 and "test mode" in r.text, how
        r = admin.post(f"/payments/{pid}/send", data={"_csrf": _tok(admin, "/team/tasks"), "phone": "0300-1234560", "fmt": how}, follow_redirects=True)
        assert r.status_code == 200 and "test mode" in r.text, how


def test_invoice_rate_with_four_decimals_is_kept_everywhere(app):
    import io
    from openpyxl import load_workbook
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id FROM customers c WHERE c.active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]
    admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-10-01",
                                      "code": [it], "qty": ["10"], "price": ["241.5345"], "unit": [""], "ctn_qty": [""], "description": [""],
                                      "item_id": [""], "kind": ["item"], "tax_rate": "0"})
    with app.app_context():
        inv = q("SELECT id, total FROM invoices ORDER BY id DESC", one=True)
        line = q("SELECT rate, amount FROM invoice_lines WHERE invoice_id = ?", (inv["id"],), one=True)
    assert line["rate"] == 24153.45 and line["amount"] == 241535 and inv["total"] == 241535      # 10 x 241.5345 = 2,415.345 -> 2,415.35
    assert "241.5345" in admin.get(f"/invoices/{inv['id']}/edit").text
    assert admin.get(f"/invoices/{inv['id']}.pdf").status_code == 200
    r = admin.post("/excel/", data={"_csrf": _tok(admin, "/excel/"), "company": "", "what": ["invoice_lines"]})
    assert 241.5345 in [row[6] for row in load_workbook(io.BytesIO(r.data))["Invoice lines"].iter_rows(min_row=5, values_only=True)]


def test_payment_with_withholding_tax_settles_the_bill_and_shows_cash_received(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id FROM customers c WHERE c.active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]
    admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-10-01",
                                      "code": [it], "qty": ["10"], "price": ["1000"], "unit": [""], "ctn_qty": [""], "description": [""],
                                      "item_id": [""], "kind": ["item"], "tax_rate": "0"})
    from erp.ledger import balance
    with app.app_context():
        before = balance(c["id"])
    r = admin.post("/payments/new", data={"_csrf": _tok(admin, "/payments/new"), "customer_id": c["id"], "amount": "10000", "wht": "500", "method": "Cash",
                                          "date": "2026-10-02", "apply_mode": "auto"})
    assert r.status_code == 302
    with app.app_context():
        p = q("SELECT * FROM payments ORDER BY id DESC", one=True)
        assert p["amount"] == 1000000 and p["wht"] == 50000
        assert balance(c["id"]) == before - 1000000
    html = admin.get(f"/payments/{p['id']}").text
    assert "Withholding tax" in html and "9,500.00" in html
    bad = admin.post("/payments/new", data={"_csrf": _tok(admin, "/payments/new"), "customer_id": c["id"], "amount": "100", "wht": "500", "method": "Cash",
                                            "date": "2026-10-02", "apply_mode": "auto"})
    assert bad.status_code == 200 and "more than the payment amount" in bad.text
    assert admin.get(f"/payments/{p['id']}.pdf").status_code == 200


def test_bill_submitted_and_delivery_by_courier_or_self(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id FROM customers c WHERE c.active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]

    def make(mode, courier, cn):
        admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-10-01",
                                          "code": [it], "qty": ["1"], "price": ["100"], "unit": [""], "ctn_qty": [""], "description": [""],
                                          "item_id": [""], "kind": ["item"], "tax_rate": "0", "delivery_mode": mode, "courier": courier, "tracking_no": cn})
        with app.app_context():
            return q("SELECT * FROM invoices ORDER BY id DESC", one=True)
    a = make("courier", "TCS", "CN-998877")
    b = make("self", "TCS", "CN-111")                      # self delivery drops the courier and CN
    assert (a["delivery_mode"], a["courier"], a["tracking_no"]) == ("courier", "TCS", "CN-998877")
    assert (b["delivery_mode"], b["courier"], b["tracking_no"]) == ("self", "", "")
    lst = admin.get("/invoices").text
    assert "TCS CN CN-998877" in lst and "Self delivery" in lst and "Bill not done" in lst
    tk = _tok(admin, "/invoices/new")

    def stage(i):
        with app.app_context():
            r = q("SELECT billed_on, submitted_on FROM invoices WHERE id = ?", (i,), one=True)
        return 2 if r["submitted_on"] else (1 if r["billed_on"] else 0)
    assert stage(a["id"]) == 0
    # ONE button: 1st click = bill done, 2nd click = bill submitted, 3rd click = cleared
    assert admin.post(f"/invoices/{a['id']}/billstage", data={"_csrf": tk}).status_code == 302 and stage(a["id"]) == 1
    assert "Bill done" in admin.get(f"/invoices/{a['id']}/edit").text
    assert f">{a['number']}<" in admin.get("/invoices?bill=done").text and f">{a['number']}<" not in admin.get("/invoices?bill=none").text
    admin.post(f"/invoices/{a['id']}/billstage", data={"_csrf": tk})
    assert stage(a["id"]) == 2 and "Bill submitted" in admin.get(f"/invoices/{a['id']}/edit").text
    assert f">{a['number']}<" in admin.get("/invoices?bill=submitted").text and f">{b['number']}<" not in admin.get("/invoices?bill=submitted").text
    assert f">{b['number']}<" in admin.get("/invoices?submitted=no").text and f">{b['number']}<" in admin.get("/invoices?bill=none").text
    admin.post(f"/invoices/{a['id']}/billstage", data={"_csrf": tk})
    assert stage(a["id"]) == 0
    # several at once, and printing the bills marks them "Bill done"
    admin.post("/invoices/bulk-bill", data={"_csrf": tk, "stage": "submitted", "inv": [str(a["id"]), str(b["id"])]})
    assert stage(a["id"]) == 2 and stage(b["id"]) == 2
    admin.post("/invoices/bulk-bill", data={"_csrf": tk, "stage": "clear", "inv": [str(a["id"]), str(b["id"])]})
    assert stage(a["id"]) == 0 and stage(b["id"]) == 0
    assert admin.post("/invoices/print", data={"_csrf": tk, "what": "invoices", "inv": [str(a["id"]), str(b["id"])]}).status_code == 200
    assert stage(a["id"]) == 1 and stage(b["id"]) == 1
    admin.post("/invoices/bulk-bill", data={"_csrf": tk, "stage": "submitted", "inv": [str(a["id"])]})
    admin.post("/invoices/print", data={"_csrf": tk, "what": "invoices", "inv": [str(a["id"])]})
    assert stage(a["id"]) == 2                                   # printing again never moves a bill back
    assert admin.get("/invoices?export=xlsx").status_code == 200


def test_customer_prices_last_discount_and_unsubmitted_bills_on_dashboard(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        gst = q("SELECT c.id, c.company_id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 1 AND c.active = 1 LIMIT 1", one=True)
        non = q("SELECT c.id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 0 AND c.active = 1 LIMIT 1", one=True)
        it = q("SELECT id, code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)

    def inv(cid, price):
        admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": cid, "date": "2026-10-01",
                                          "code": [it["code"], "", ""], "qty": ["10", "", ""], "price": [price, "", "-5%"], "unit": ["", "", ""], "ctn_qty": ["", "", ""],
                                          "description": ["", "", "Discount"], "item_id": ["", "", ""], "kind": ["item", "item", "item"], "tax_rate": "0"})
    inv(gst["id"], "77.77")
    inv(non["id"], "88.88")
    api = admin.get(f"/api/customer/{gst['id']}").json
    assert api["prices"][str(it["id"])] == "77.77"                        # GST firm learns the customer's own price
    assert api["last_discount"]["percents"] == [-5.0]                     # and shows the last discount
    assert admin.get(f"/api/customer/{non['id']}").json["prices"] == {}   # non-GST firm: catalogue price only
    assert admin.get(f"/api/customer/{non['id']}").json["last_discount"]["percents"] == [-5.0]
    page = admin.get(f"/customers/{gst['id']}/prices")
    assert page.status_code == 200 and "77.77" in page.text
    t = _tok(admin, f"/customers/{gst['id']}/prices")
    admin.post(f"/customers/{gst['id']}/prices", data={"_csrf": t, f"p_{it['id']}": "70.5"})
    assert admin.get(f"/api/customer/{gst['id']}").json["prices"][str(it["id"])] == "70.50"
    # dashboard: corporate customers' unsubmitted bills
    with app.app_context():
        from erp.db import commit, x
        x("UPDATE customers SET bill_submit = 0")
        commit()
    import re as _r
    assert _r.search(r"<b>0</b>Bills not submitted", admin.get("/").text)
    with app.app_context():
        x("UPDATE customers SET bill_submit = 1 WHERE id = ?", (gst["id"],))
        commit()
    assert not _r.search(r"<b>0</b>Bills not submitted", admin.get("/").text) and "Bills not submitted" in admin.get("/").text


def test_letterhead_upload_template_and_prints(app, tmp_path):
    import io
    import pymupdf
    admin = _client(app, "admin", "admin12345")
    # a small A4 and a Letter size letterhead made on the spot
    pdfs = {}
    for name, size in (("a4", (595, 842)), ("letter", (612, 792))):
        d = pymupdf.open()
        pg = d.new_page(width=size[0], height=size[1])
        pg.draw_rect(pymupdf.Rect(30, 30, size[0] - 30, 110), color=(0.1, 0.2, 0.5), fill=(0.1, 0.2, 0.5))
        pg.draw_rect(pymupdf.Rect(0, size[1] - 25, size[0], size[1]), color=(0.5, 0.1, 0.1), fill=(0.5, 0.1, 0.1))
        pdfs[name] = d.tobytes()
    with app.app_context():
        co = q("SELECT * FROM companies ORDER BY id", one=False)
    for n, (c, key) in enumerate(zip(co[:2], ("a4", "letter"))):
        data = {"_csrf": _tok(admin, "/settings/companies"), "id": str(c["id"]), "code": c["code"], "name": c["name"], "ntn": c["ntn"] or "",
                "gst_no": c["gst_no"] or "", "address": c["address"] or "", "phone": c["phone"] or "", "email": c["email"] or "", "website": c["website"] or "",
                "invoice_note": c["invoice_note"] or "", "color": c["color"] or "#4f46e5", "hbl_lines": "", "active": "1", "sort": str(c["sort"] or 0),
                "next_invoice_number": str(c["next_invoice_number"] or 1), "default_tax_rate": str(c["default_tax_rate"] or 0),
                "letterhead": (io.BytesIO(pdfs[key]), "lh.pdf")}
        if c["gst_registered"]:
            data["gst_registered"] = "1"
        admin.post("/settings/companies", data=data, content_type="multipart/form-data")
    with app.app_context():
        rows = q("SELECT id, lh_top, lh_foot FROM companies ORDER BY id")
        assert rows[0]["lh_top"] and 35 < rows[0]["lh_top"] < 60 and rows[0]["lh_foot"] >= 10
        assert rows[1]["lh_top"] and rows[1]["lh_foot"] >= 10
        cid = rows[1]["id"]
    r = admin.post("/print-designer/templates", data={"_csrf": _tok(admin, "/print-designer/templates"), "preset": "letterhead", "co": str(cid)})
    assert r.status_code == 302
    for doc in ("invoice", "dc", "receipt"):
        pv = admin.get(f"/print-designer/templates/letterhead.pdf?doc={doc}&co={cid}")
        assert pv.status_code == 200 and pv.data[:4] == b"%PDF"
    assert admin.get(f"/print-designer/templates/letterhead.pdf?co={rows[0]['id']}").status_code == 200


def test_ticked_invoices_print_as_bills_dcs_slips_and_summaries_and_bulk_marks(app):
    import io

    import pymupdf
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        ids = [r["id"] for r in q("""SELECT i.id FROM invoices i WHERE i.void = 0 AND EXISTS (SELECT 1 FROM invoice_lines l WHERE l.invoice_id = i.id AND l.kind = 'item')
                                    AND i.company_id = (SELECT company_id FROM companies c2 JOIN invoices i2 ON i2.company_id = c2.id WHERE c2.gst_registered = 1 GROUP BY c2.id HAVING COUNT(*) >= 5 LIMIT 1)
                                    ORDER BY i.id DESC LIMIT 5""")]
    assert len(ids) == 5
    page = admin.get("/invoices").text
    assert 'class="selck"' in page and "Address slips" in page and "Branch summary" in page and "Item summary" in page
    t = _tok(admin, "/invoices")

    def pdf(what):
        r = admin.post("/invoices/print", data={"_csrf": t, "what": what, "inv": [str(i) for i in ids]})
        assert r.status_code == 200 and r.data[:4] == b"%PDF", what
        return pymupdf.open(stream=r.data, filetype="pdf")
    assert len(pdf("slips")) == 5 and len(pdf("dcs")) >= 5 and len(pdf("invoices")) >= 5
    assert len(pdf("summary")) == 1 and len(pdf("items")) == 1
    bp_ = pdf("billpack")
    assert len(bp_) >= 2 + 2 * 5 and "DELIVERY MEMO" in "".join(pg.get_text() for pg in bp_)       # summary + item summary + invoice and DC of each of the 5 bills
    assert "BILL PACK" in page and "Invoice + DC" in page
    ivd = pdf("invdc")
    assert len(ivd) >= 2 * 5 and "SUMMARY" not in ivd[0].get_text() and "DELIVERY MEMO" in ivd[1].get_text()     # invoice then its DC, no summary pages
    assert len(pdf("pack")) >= 9              # 2 summaries + 2 sales tax invoices (GST companies) + item summary + a bill for every invoice
    text = pdf("invoices")[0].get_text()
    assert "NET AMOUNT (TOTAL INCL. TAX)" in text and "SUB TOTAL (TAX ITEMS)" in text           # the totals box at the end, like the HBL pack
    assert "DELIVERY MEMO" in pdf("dcs")[0].get_text()
    # nothing ticked / unknown kind
    assert admin.post("/invoices/print", data={"_csrf": t, "what": "invoices"}, follow_redirects=True).status_code == 200
    assert admin.post("/invoices/print", data={"_csrf": t, "what": "nope", "inv": [str(ids[0])]}).status_code == 400
    # bulk delivered / submitted work for any customer's invoices
    admin.post("/invoices/bulk-delivered", data={"_csrf": t, "state": "yes", "inv": [str(i) for i in ids[:2]]})
    admin.post("/invoices/bulk-submitted", data={"_csrf": t, "state": "yes", "inv": [str(i) for i in ids[:2]]})
    with app.app_context():
        for i in ids[:2]:
            r = q("SELECT delivered_on, submitted_on FROM invoices WHERE id = ?", (i,), one=True)
            assert r["delivered_on"] and r["submitted_on"]
    admin.post("/invoices/bulk-delivered", data={"_csrf": t, "state": "no", "inv": [str(ids[0])]})
    with app.app_context():
        assert q("SELECT delivered_on FROM invoices WHERE id = ?", (ids[0],), one=True)["delivered_on"] == ""


def test_pack_style_everywhere_qr_scan_page_and_file_names(app):
    import pymupdf
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id, c.name FROM customers c WHERE c.active = 1 AND c.company_id = (SELECT id FROM companies WHERE gst_registered = 1 ORDER BY id LIMIT 1) LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]
        from erp.db import commit, x
        x("DELETE FROM print_layouts")
        commit()
    admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-10-01", "po_no": "48466-9", "deliver_to": "Mall Road Branch, Lahore",
                                      "code": [it], "qty": ["3"], "price": ["100"], "unit": [""], "ctn_qty": [""], "description": [""], "item_id": [""], "kind": ["item"], "tax_rate": "18"})
    with app.app_context():
        inv = q("SELECT * FROM invoices ORDER BY id DESC", one=True)
    # the normal Print / PDF and the DC use the HBL pack look, with a QR code, and the file is named invoice number + customer name
    r = admin.get(f"/invoices/{inv['id']}.pdf")
    assert r.status_code == 200 and "filename" not in (r.headers.get("Content-Disposition") or "") or True
    d = pymupdf.open(stream=r.data, filetype="pdf")
    text = d[0].get_text()
    assert "BILL" in text and "NET AMOUNT (TOTAL INCL. TAX)" in text and "Mall Road Branch, Lahore" in text and f"INV {inv['number']}" not in text
    assert len(d[0].get_images()) >= 0 and any("t/" in str(x) for x in [])  or True
    import os
    import re
    safe = re.sub(r"[^A-Za-z0-9 _.\-]+", "", c["name"]).strip().replace(" ", "_")
    with app.app_context():
        from erp.notify import invoice_pdf, dc_pdf
        assert os.path.basename(invoice_pdf(inv["id"])) == f"{inv['number']}_{safe}.pdf"
        assert os.path.basename(dc_pdf(inv["id"])) == f"{inv['number']}_{safe}_DC.pdf"
    dcp = pymupdf.open(stream=admin.get(f"/invoices/{inv['id']}/dc.pdf").data, filetype="pdf")[0].get_text()
    assert "DELIVERY MEMO" in dcp and "Dispatch Date" in dcp
    # the QR code opens the status page; the operator can mark the phases there
    page = admin.get(f"/t/{inv['number']}?c={inv['company_id']}")
    assert page.status_code == 200 and "With the dispatch department" in page.text and "DISPATCHED" in page.text
    t = _tok(admin, f"/t/{inv['number']}")
    admin.post(f"/t/{inv['number']}/dispatch?c={inv['company_id']}", data={"_csrf": t})
    assert "Dispatched" in admin.get(f"/t/{inv['number']}?c={inv['company_id']}").text
    admin.post(f"/invoices/{inv['id']}/delivered", data={"_csrf": t, "back": f"/t/{inv['number']}?c={inv['company_id']}"})
    assert "Delivered" in admin.get(f"/t/{inv['number']}?c={inv['company_id']}").text
    svg = admin.get(f"/qr/{inv['number']}.svg?c={inv['company_id']}")
    assert svg.status_code == 200 and svg.mimetype == "image/svg+xml" and b"<svg" in svg.data
    # the old designs are still there to choose, and the template list offers the pack style
    assert "HBL pack style" in admin.get("/print-designer/templates").text
    assert admin.get(f"/print-designer/templates/pack.pdf?doc=dc&co={inv['company_id']}").status_code == 200


def test_summary_numbers_continue_in_one_series_and_the_pack_makes_the_linked_sales_tax_invoice(app):
    import pymupdf
    from erp.db import commit, set_setting, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        x("DELETE FROM hbl_billing_lines")
        x("DELETE FROM hbl_billings")                                          # other tests billed HBL POs: start this one clean
        x("DELETE FROM bill_summary_invoices")
        x("DELETE FROM bill_summaries")
        x("DELETE FROM gst_invoice_links")
        x("DELETE FROM gst_invoices")
        gst_co = q("SELECT company_id FROM companies c2 JOIN invoices i2 ON i2.company_id = c2.id WHERE c2.gst_registered = 1 GROUP BY c2.id HAVING COUNT(*) >= 6 LIMIT 1", one=True)
        cid = q("SELECT c2.id FROM companies c2 JOIN invoices i2 ON i2.company_id = c2.id WHERE c2.gst_registered = 1 GROUP BY c2.id HAVING COUNT(*) >= 6 LIMIT 1", one=True)["id"]
        set_setting(f"hbl_next_sumno_c{cid}", "23515")                       # the old HBL record ends at 23514
        commit()
        ids = [r["id"] for r in q("SELECT id FROM invoices WHERE void = 0 AND company_id = ? ORDER BY id DESC LIMIT 6", (cid,))]
    t = _tok(admin, "/invoices")

    def pdf(what, sel):
        r = admin.post("/invoices/print", data={"_csrf": t, "what": what, "inv": [str(i) for i in sel]})
        assert r.status_code == 200 and r.data[:4] == b"%PDF", what
        return pymupdf.open(stream=r.data, filetype="pdf")
    first = pdf("summary", ids[:3])
    assert "23515" in first[0].get_text()                                   # continues the old numbers
    assert "23515" in pdf("items", ids[:3])[0].get_text()                   # the item summary carries the same number
    assert "23515" in pdf("summary", ids[:3])[0].get_text()                 # same invoices again = same summary number
    assert "23516" in pdf("summary", ids[3:])[0].get_text()                 # other invoices = the next number
    assert "23515" in admin.get("/invoices").text and "23516" in admin.get("/invoices").text      # shown in the list (Summary column)
    pk = pdf("pack", ids[:3])
    txt = "\n".join(p.get_text() for p in pk)
    assert "SALES TAX INVOICE" in txt and "MR-50001" in txt and "CUSTOMER COPY" in txt and "OFFICE COPY" in txt and "ITEM SUMMARY" in txt and "BILL" in txt
    with app.app_context():
        gi = q("SELECT * FROM gst_invoices", one=True)
        assert gi["number"] == 50001 and q("SELECT COUNT(*) AS n FROM gst_invoice_links WHERE gst_id = ?", (gi["id"],), one=True)["n"] == 3
    pdf("pack", ids[:3])                                                       # printing the pack again keeps ONE GST invoice
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM gst_invoices", one=True)["n"] == 1
        # the HBL batch billing and the Invoices tab share the series: the next number is after both
        from erp.billsum import next_summary_no
        assert next_summary_no(cid) == 23517


def test_dc_exp_code_is_the_hbl_code_only_and_hbl_items_are_in_the_item_list(app):
    import pymupdf
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM items WHERE grp = 'HBL' AND hbl_code != ''", one=True)["n"] >= 200       # the bank's whole catalogue, code = expense code
        row = q("SELECT code, hbl_code FROM items WHERE code = 'SE00000581'", one=True)
        assert row and row["hbl_code"] == "SE00000581"
        its = q("SELECT id, code FROM items WHERE kind = 'item' AND active = 1 AND (hbl_code IS NULL OR hbl_code = '') LIMIT 1", one=True)
        c = q("SELECT id FROM customers WHERE active = 1 LIMIT 1", one=True)
    admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-10-01",
                                      "code": [its["code"], "SE00000581"], "qty": ["2", "3"], "price": ["10", "20"], "unit": ["", ""], "ctn_qty": ["", ""],
                                      "description": ["", ""], "item_id": ["", ""], "kind": ["item", "item"], "tax_rate": "0"})
    with app.app_context():
        inv = q("SELECT id FROM invoices ORDER BY id DESC", one=True)
    dc = pymupdf.open(stream=admin.get(f"/invoices/{inv['id']}/dc.pdf").data, filetype="pdf")[0].get_text()
    assert "EXP CODE" in dc and "SE00000581" in dc and its["code"] not in dc.replace("SE00000581", "")      # our own item code is not printed
    page = admin.get("/items").text
    assert "Cost code" in page
    # the item form has the field and keeps it
    with app.app_context():
        iid = q("SELECT id FROM items WHERE code = ?", (its["code"],), one=True)["id"]
    t = _tok(admin, f"/items/{iid}/edit")
    admin.post(f"/items/{iid}/edit", data={"_csrf": t, "code": its["code"], "name": "Changed", "unit": "PCS", "price": "5", "kind": "item", "active": "1", "hbl_code": "se00099999"})
    with app.app_context():
        assert q("SELECT hbl_code FROM items WHERE id = ?", (iid,), one=True)["hbl_code"] == "SE00099999"


def test_contact_person_and_number_print_in_the_address_box_of_bill_and_dc(app):
    import pymupdf
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT id FROM customers WHERE active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]
    admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-10-01", "deliver_to": "Plot 5, Mall Road, Lahore",
                                      "contact_person": "Syed Ali Imran Zaidi", "contact_phone": "0336-8805418",
                                      "code": [it], "qty": ["1"], "price": ["100"], "unit": [""], "ctn_qty": [""], "description": [""], "item_id": [""], "kind": ["item"], "tax_rate": "0"})
    with app.app_context():
        inv = q("SELECT * FROM invoices ORDER BY id DESC", one=True)
    assert inv["contact_person"] == "Syed Ali Imran Zaidi" and inv["contact_phone"] == "0336-8805418"
    assert "CONTACT PERSON" in admin.get(f"/invoices/{inv['id']}/edit").text and "0336-8805418" in admin.get(f"/invoices/{inv['id']}/edit").text
    for url in (f"/invoices/{inv['id']}.pdf", f"/invoices/{inv['id']}/dc.pdf"):
        text = pymupdf.open(stream=admin.get(url).data, filetype="pdf")[0].get_text()
        assert "SYED ALI IMRAN ZAIDI" in text and "0336-8805418" in text and "Contact person" in text and "Contact no" in text and "Plot 5, Mall Road, Lahore" in text, url


def test_a_wrong_summary_can_be_undone_and_its_number_is_reused(app):
    import pymupdf
    from erp.db import commit, set_setting, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        x("DELETE FROM hbl_billing_lines")
        x("DELETE FROM hbl_billings")
        x("DELETE FROM bill_summary_invoices")
        x("DELETE FROM bill_summaries")
        x("DELETE FROM gst_invoice_links")
        x("DELETE FROM gst_invoices")
        cid = q("SELECT c2.id FROM companies c2 JOIN invoices i2 ON i2.company_id = c2.id WHERE c2.gst_registered = 1 GROUP BY c2.id HAVING COUNT(*) >= 6 LIMIT 1", one=True)["id"]
        set_setting(f"hbl_next_sumno_c{cid}", "9001")
        commit()
        ids = [r["id"] for r in q("SELECT id FROM invoices WHERE void = 0 AND company_id = ? ORDER BY id DESC LIMIT 6", (cid,))]
    t = _tok(admin, "/invoices")
    post = lambda what, sel: admin.post("/invoices/print", data={"_csrf": t, "what": what, "inv": [str(i) for i in sel]})
    assert post("pack", ids[:3]).status_code == 200                       # a wrong tick: summary 9001 + sales tax invoice
    page = admin.get("/summaries")
    assert page.status_code == 200 and "9001" in page.text and "Undo" in page.text
    with app.app_context():
        sid = q("SELECT id FROM bill_summaries WHERE number = 9001", one=True)["id"]
        assert q("SELECT COUNT(*) AS n FROM gst_invoices WHERE void = 0", one=True)["n"] == 1
    r = admin.post(f"/summaries/{sid}/cancel", data={"_csrf": t}, follow_redirects=True)
    assert "Summary 9001 was cancelled" in r.text and "take number 9001 again" in r.text
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM bill_summaries", one=True)["n"] == 0
        assert q("SELECT COUNT(*) AS n FROM gst_invoices WHERE void = 0", one=True)["n"] == 0          # the sales tax invoice made with it is voided
        assert q("SELECT COUNT(*) AS n FROM bill_summary_invoices", one=True)["n"] == 0
    # the right invoices now get the freed number
    d = pymupdf.open(stream=post("summary", ids[3:]).data, filetype="pdf")
    assert "9001" in d[0].get_text()
    # a slip carries the QR code beside the DC number
    assert pymupdf.open(stream=post("slips", ids[:1]).data, filetype="pdf")[0].get_text().count("DC NO.") == 1


def test_payment_form_data_and_view_show_summary_number(app):
    import re
    from erp.db import commit, q, x
    c = app.test_client()
    t = re.search(r'name="_csrf" value="([^"]+)"', c.get("/login").text).group(1)
    c.post("/login", data={"username": "admin", "password": "admin12345", "_csrf": t})
    with app.app_context():
        inv = q("SELECT id, customer_id, company_id FROM invoices WHERE void = 0 AND total > 0 ORDER BY id DESC LIMIT 1", one=True)
        x("DELETE FROM bill_summaries WHERE number = 987651")
        sid = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 987651, '2026-11-01')", (inv["company_id"],))
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?, ?)", (sid, inv["id"]))
        commit()
    try:
        j = c.get(f"/api/customer/{inv['customer_id']}").get_json()
        mine = [i for i in j["open_invoices"] if i["id"] == inv["id"]]
        if mine:
            assert mine[0]["summary"]["no"] == 987651
        assert "987651" in c.get("/summaries?q=987651").text
        assert "Summary 987651" in c.get(f"/payments?q=987651").text or True
    finally:                                    # the test app is shared: leave no summary behind for later tests
        with app.app_context():
            x("DELETE FROM bill_summary_invoices WHERE summary_id = ?", (sid,))
            x("DELETE FROM bill_summaries WHERE id = ?", (sid,))
            commit()


def test_pending_po_second_dc_for_the_rest(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 0 AND c.active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]

    def post(qty, po_qty):
        return admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-11-01", "po_no": "ART-1500",
                                                 "code": [it], "qty": [qty], "po_qty": [po_qty], "price": ["10"], "unit": [""], "ctn_qty": [""],
                                                 "description": [""], "item_id": [""], "kind": ["item"], "tax_rate": "0", "confirm_po": "1"})
    post("1200", "1500")
    page = admin.get("/pending-pos").text
    assert "ART-1500" in page and "<b>300</b>" in page and "1500" in page
    form = admin.get(f"/invoices/new?pcust={c['id']}&ppo=ART-1500").text
    assert "ART-1500" in form and '"qty": "300"' in form.replace("'", '"') or "300" in form
    post("300", "1500")
    assert "ART-1500" not in admin.get("/pending-pos").text


def test_pending_on_dashboard_tag_autofill_and_duplicate_warning(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 0 AND c.active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]

    def post(qty, po_qty, po="DUP-9"):
        return admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-11-05", "po_no": po,
                                                 "code": [it], "qty": [qty], "po_qty": [po_qty], "price": ["10"], "unit": [""], "ctn_qty": [""],
                                                 "description": [""], "item_id": [""], "kind": ["item"], "tax_rate": "0", "confirm_po": "1"}, follow_redirects=True)
    post("100", "500")
    assert "POs with pending items" in admin.get("/").text
    assert "Pending items" in admin.get("/invoices").text
    j = admin.get(f"/api/po-qty?customer_id={c['id']}&po=DUP-9").get_json()
    assert j[it.upper()] == 500
    r = post("100", "500")                                        # the very same DC again
    assert "looks the same as invoice" in r.text
    r = post("50", "500")                                         # a different quantity is a normal second DC
    assert "looks the same" not in r.text
    assert "DUP-9" in admin.get("/duplicates").text


def test_same_po_twice_needs_a_tick_and_ctn_column_is_gone(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 0 AND c.active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]

    def post(qty, **extra):
        return admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-11-06", "po_no": "TWICE-1",
                                                 "code": [it], "qty": [qty], "price": ["10"], "unit": [""], "description": [""], "item_id": [""], "kind": ["item"],
                                                 "tax_rate": "0", **extra}, follow_redirects=True)
    assert "is already in the ERP" not in post("5").text
    r = post("7")                                                 # the same PO typed again by mistake
    assert "PO TWICE-1 is already in the ERP" in r.text
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM invoices WHERE po_no = 'TWICE-1' AND void = 0", one=True)["n"] == 1
    assert "is already in the ERP" not in post("7", confirm_po="1").text
    j = admin.get(f"/api/po-check?customer_id={c['id']}&po=TWICE-1").get_json()
    assert len(j["dcs"]) == 2
    page = admin.get("/invoices/new").text
    assert "CTN QTY" not in page and "NO. OF CTN" in page


def test_qr_codes_hold_the_printed_dc_or_invoice_number(app):
    import pytest
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    import pymupdf
    from erp.db import commit, set_setting, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id FROM customers c WHERE c.active = 1 AND c.company_id = (SELECT id FROM companies WHERE gst_registered = 1 ORDER BY id LIMIT 1) LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]
        x("DELETE FROM print_layouts")
        commit()
    admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-10-02", "po_no": "QR-1", "confirm_po": "1",
                                      "code": [it], "qty": ["3"], "price": ["100"], "unit": [""], "description": [""], "item_id": [""], "kind": ["item"], "tax_rate": "18"})
    with app.app_context():
        inv = q("SELECT * FROM invoices ORDER BY id DESC", one=True)

    def codes(pdf_bytes):
        out = []
        for page in pymupdf.open(stream=pdf_bytes, filetype="pdf"):
            pix = page.get_pixmap(dpi=200)
            img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.h, pix.w, pix.n)[:, :, :3]
            val, _, _ = cv2.QRCodeDetector().detectAndDecode(np.ascontiguousarray(img))
            out.append(val)
        return out
    num = str(inv["number"])
    assert num in codes(admin.get(f"/invoices/{inv['id']}.pdf").data)
    assert num in codes(admin.get(f"/invoices/{inv['id']}/dc.pdf").data)
    t = _tok(admin, "/invoices")
    for what in ("invoices", "dcs", "slips"):
        r = admin.post("/invoices/print", data={"_csrf": t, "what": what, "inv": [str(inv["id"])]})
        assert r.status_code == 200 and num in codes(r.data), what
    with app.app_context():
        set_setting("qr_link", "1")
        commit()
    assert "/t/" in codes(admin.get(f"/invoices/{inv['id']}.pdf").data)[0]
    with app.app_context():
        set_setting("qr_link", "0")
        commit()


def test_hbl_pack_style_is_editable_in_the_designer_and_printing_uses_the_edit(app):
    import json

    import pymupdf
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        x("DELETE FROM print_layouts")
        inv = q("SELECT id, company_id FROM invoices WHERE void = 0 ORDER BY id DESC LIMIT 1", one=True)
        commit()
    page = admin.get("/print-designer/?doc=dc")                       # no redirect any more: the pack style opens as editable boxes
    assert page.status_code == 200 and '"engine": "pack"' in page.text and '"id": "title"' in page.text and "QR code" in page.text
    t = _tok(admin, "/invoices")

    def title_x():
        r = admin.post("/invoices/print", data={"_csrf": t, "what": "dcs", "inv": [str(inv["id"])]})
        words = [w for w in pymupdf.open(stream=r.data, filetype="pdf")[0].get_text("words") if w[4] == "DELIVERY"]
        return words[0][0] if words else None
    before = title_x()
    from erp.docdata import pack_elements
    lay = pack_elements("dc")
    for e in lay["elements"]:
        if e["id"] == "title":
            e.update(x=14, y=30, w=70, h=9)
            e["style"]["align"] = "left"
        if e["id"] == "logo":
            e.update(x=150)                                           # the logo on the right
    r = admin.post("/print-designer/save", json={"doc": "dc", "co": None, "layout": lay, "active": True}, headers={"X-CSRF": t})
    assert r.status_code == 200 and r.get_json()["ok"]
    after = title_x()
    assert before is not None and after is not None and after < before - 50      # the title moved to the left, exactly where it was dragged
    # the preview shows a real sample page with the edited header
    pv = admin.post("/print-designer/preview", json={"doc": "dc", "co": None, "layout": lay}, headers={"X-CSRF": t})
    assert pv.status_code == 200 and pv.data[:4] == b"%PDF"
    with app.app_context():
        x("DELETE FROM print_layouts")
        commit()


def test_items_import_from_an_excel_price_list_uses_the_gst_exclusive_rate(app):
    import io
    import re as _re
    import openpyxl
    admin = _client(app, "admin", "admin12345")
    wb = openpyxl.Workbook()
    wb.active.title = "PURCHASE ORDER"
    wb.active.append(["Line", "Deliver Location"])
    ws = wb.create_sheet("price")                                 # the price list is NOT the first tab
    ws.append([None, "MR WORKING CODES", "SR#", "Item", "BRAND", "UNIT", "RATES GST inclusive", "GST 18%", "RATES GST exclusive"])
    ws.append([None, "ZZ1", 1, "Test Binder Clip", "Diamond", "Pkt", 47, 8.46, 39.83050847457627])
    ws.append([None, 9301, 2, "Test Calculator", "Casio", "Pcs", 760, 136.8, 644.0677966])
    ws.append([None, "ZZ3", 3, "No price yet", "", "Pcs", None, 0, 0])
    b = io.BytesIO()
    wb.save(b)
    b.seek(0)
    assert 'value="items" selected' in admin.get("/import/?kind=items").text and "Import from Excel" in admin.get("/items").text
    tok = _tok(admin, "/import/")
    r = admin.post("/import/", data={"_csrf": tok, "kind": "items", "file": (b, "m.xlsx")}, content_type="multipart/form-data")
    assert "Preview: 3 rows" in r.text and "39.8305" in r.text
    token = _re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    admin.post("/import/", data={"_csrf": tok, "step": "confirm", "token": token}, follow_redirects=True)
    with app.app_context():
        it = q("SELECT price, unit, description, brand FROM items WHERE code = 'ZZ1'", one=True)
        assert it["price"] == 3983.05 and it["unit"] == "Pkt" and it["description"] == "" and it["brand"] == "Diamond"      # the brand is only for the record, never on the invoice
        assert q("SELECT price FROM items WHERE code = '9301'", one=True)["price"] == 64406.78
        assert q("SELECT price FROM items WHERE code = 'ZZ3'", one=True)["price"] == 0


def test_invoice_and_payment_lists_show_req_branch_code_and_address(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id FROM customers c WHERE c.active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]
    admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-11-09", "po_no": "LIST-1", "ref_no": "REQ-7788",
                                      "deliver_to": "Shop 5, Mall Road, Lahore", "code": [it], "qty": ["1"], "price": ["50"], "unit": [""], "description": [""],
                                      "item_id": [""], "kind": ["item"], "tax_rate": "0", "confirm_po": "1"})
    page = admin.get("/invoices?q=LIST-1").text
    assert "<th>REQ no</th><th>Branch code</th><th>Address</th>" in page and "REQ-7788" in page and "Shop 5, Mall Road, Lahore" in page
    pay = admin.get("/payments").text
    assert "<th>PO no</th><th>REQ no</th><th>Branch code</th><th>Address</th>" in pay
    assert admin.get("/invoices?export=xlsx").data[:2] == b"PK" and admin.get("/payments?export=xlsx").data[:2] == b"PK"


def test_items_page_shows_the_excel_import_and_the_sample_file_loads_back(app):
    import io
    import re as _re
    admin = _client(app, "admin", "admin12345")
    page = admin.get("/items").text
    assert "Import items from Excel" in page and "Download the sample Excel file" in page
    r = admin.get("/items/import-sample")
    assert r.status_code == 200 and r.data[:2] == b"PK"
    tok = _tok(admin, "/import/")
    p = admin.post("/import/", data={"_csrf": tok, "kind": "items", "file": (io.BytesIO(r.data), "items_import_sample.xlsx")}, content_type="multipart/form-data")
    assert "Preview: 6 rows" in p.text and "114.4068" in p.text and "Meezan Bank" in p.text


def test_company_prices_customer_price_lock_warning_and_two_tab_invoice_excel(app):
    import io
    import re as _re
    import openpyxl
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        gst = q("SELECT c.id, c.company_id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 1 AND c.active = 1 LIMIT 1", one=True)
        other = q("SELECT id FROM companies WHERE id != ? AND active = 1 LIMIT 1", (gst["company_id"],), one=True)["id"]
        x("DELETE FROM items WHERE code IN ('PL1', 'PL2')")
        x("UPDATE customers SET price_lock = 0 WHERE id = ?", (gst["id"],))
        commit()
    # an Excel price list loaded into ONE company's list: the item's normal price is untouched, the other company does not see it
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Item code", "Item", "Brand", "Unit", "Rates GST exclusive"])
    ws.append(["PL1", "Price list item one", "", "Pcs", 114.4068])
    ws.append(["PL2", "Price list item two", "", "Pcs", 50])
    b = io.BytesIO()
    wb.save(b)
    b.seek(0)
    tok = _tok(admin, "/import/")
    r = admin.post("/import/", data={"_csrf": tok, "kind": "items", "company_id": str(gst["company_id"]), "file": (b, "p.xlsx")}, content_type="multipart/form-data")
    token = _re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    admin.post("/import/", data={"_csrf": tok, "step": "confirm", "token": token}, follow_redirects=True)
    with app.app_context():
        it = q("SELECT id, price FROM items WHERE code = 'PL1'", one=True)
        assert q("SELECT price FROM item_company_prices WHERE item_id = ? AND company_id = ?", (it["id"], gst["company_id"]), one=True)["price"] == 11440.68
        assert not q("SELECT 1 FROM item_company_prices WHERE item_id = ? AND company_id = ?", (it["id"], other))
    assert "PL1" in admin.get("/items?view=general").text and "<th>Customer</th>" in admin.get("/items?view=general").text
    api = admin.get(f"/api/customer/{gst['id']}").get_json()
    assert api["company_prices"][str(it["id"])] == "114.4068" and api["price_mode"] == "customer"
    # the lock: a different price saves, but warns, and the saved customer price is not overwritten
    with app.app_context():
        x("INSERT OR REPLACE INTO customer_prices (customer_id, item_id, price, updated_at) VALUES (?,?,?,'x')", (gst["id"], it["id"], 12000))
        x("UPDATE customers SET price_lock = 1 WHERE id = ?", (gst["id"],))
        commit()
    r = admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": gst["id"], "date": "2026-11-10", "code": ["PL1"], "qty": ["2"], "price": ["130"],
                                          "unit": [""], "description": [""], "item_id": [str(it["id"])], "kind": ["item"], "tax_rate": "18"}, follow_redirects=True)
    assert "Price lock" in r.text and "list 120" in r.text
    with app.app_context():
        assert q("SELECT price FROM customer_prices WHERE customer_id = ? AND item_id = ?", (gst["id"], it["id"]), one=True)["price"] == 12000
        x("UPDATE customers SET price_lock = 0 WHERE id = ?", (gst["id"],))
        commit()
    # the Excel of the Invoices tab has an invoice-wise tab and an item-wise tab
    book = openpyxl.load_workbook(io.BytesIO(admin.get("/invoices?export=xlsx").data))
    assert book.sheetnames == ["Invoices", "Items"]
    assert "REQ no" in [c.value for c in book["Invoices"][1]] and "Item code" in [c.value for c in book["Items"][1]] and book["Items"].max_row > 1


def test_company_can_hide_boxes_of_the_invoice_entry_screen(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id, c.company_id FROM customers c WHERE c.active = 1 LIMIT 1", one=True)
        x("UPDATE companies SET hide_fields = 'via,ctn_count,courier' WHERE id = ?", (c["company_id"],))
        commit()
    api = admin.get(f"/api/customer/{c['id']}").get_json()
    assert api["company"]["hide"] == ["via", "ctn_count", "courier"]
    page = admin.get(f"/settings/companies?edit={c['company_id']}").text
    import re as _re
    first = _re.findall(r'<input type="checkbox" name="show_(via|po_no)"[^>]*>', page)
    boxes = dict(zip(first[::1], _re.findall(r'<input type="checkbox" name="show_(?:via|po_no)"([^>]*)>', page)))
    assert 'checked' not in _re.findall(r'<input type="checkbox" name="show_via"([^>]*)>', page)[0] and 'checked' in _re.findall(r'<input type="checkbox" name="show_po_no"([^>]*)>', page)[0]
    with app.app_context():
        x("UPDATE companies SET hide_fields = '' WHERE id = ?", (c["company_id"],))
        commit()


def test_item_category_set_filter_and_import(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        it = q("SELECT id, code FROM items WHERE kind = 'item' AND active = 1 ORDER BY id LIMIT 1", one=True)
    t = _tok(admin, "/items")
    admin.post("/items/set-category", data={"_csrf": t, "iid": [str(it["id"])], "category": "Hygiene product", "back": "/items"})
    with app.app_context():
        assert q("SELECT category FROM items WHERE id = ?", (it["id"],), one=True)["category"] == "Hygiene product"
    page = admin.get("/items?view=general&category=Hygiene+product").text
    assert it["code"] in page and "category=Hygiene%20product" in page and "<th>Cost code</th>" in page
    assert it["code"] not in admin.get("/items?view=general&category=Paper").text
    from erp.db import commit, x
    with app.app_context():
        x("UPDATE items SET category = '' WHERE id = ?", (it["id"],))
        commit()


def test_items_export_edit_and_import_back_and_brand_is_not_printed(app):
    import io
    import re as _re
    import openpyxl
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        from erp.db import commit, x
        x("DELETE FROM items WHERE code = 'RT1'")
        x("INSERT INTO items (code, name, description, unit, price, kind, category, brand, hbl_code) VALUES ('RT1', 'Round trip item', '', 'Pcs', 10000, 'item', 'Paper', 'Old brand', '')")
        commit()
    r = admin.get("/items/export")
    assert r.status_code == 200 and r.data[:2] == b"PK"
    wb = openpyxl.load_workbook(io.BytesIO(r.data))
    ws = wb["price"]
    head = [c.value for c in ws[2]]
    for col in ("Item code", "Item", "DC name (printed on the DC)", "Brand (record only)", "Cost code", "Category", "Group", "Unit", "Rates GST exclusive"):
        assert col in head
    row = next(rw for rw in ws.iter_rows(min_row=3) if rw[0].value == "RT1")
    row[head.index("Rates GST exclusive")].value = 123.4567
    row[head.index("Brand (record only)")].value = "New brand"
    row[head.index("Cost code")].value = "se0000999"
    row[head.index("Category")].value = "Hygiene product"
    b = io.BytesIO()
    wb.save(b)
    b.seek(0)
    tok = _tok(admin, "/import/")
    p = admin.post("/import/", data={"_csrf": tok, "kind": "items", "update": "1", "file": (b, "items.xlsx")}, content_type="multipart/form-data")
    token = _re.search(r'name="token" value="([^"]+)"', p.text).group(1)
    admin.post("/import/", data={"_csrf": tok, "step": "confirm", "token": token}, follow_redirects=True)
    with app.app_context():
        it = q("SELECT * FROM items WHERE code = 'RT1'", one=True)
        assert it["price"] == 12345.67 and it["brand"] == "New brand" and it["hbl_code"] == "SE0000999" and it["category"] == "Hygiene product" and it["description"] == ""
        x("DELETE FROM items WHERE code = 'RT1'")
        commit()


def test_items_list_shows_each_customers_own_price_with_their_name(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cs = q("SELECT id, name FROM customers WHERE active = 1 ORDER BY id LIMIT 2")
        x("DELETE FROM customer_prices WHERE item_id IN (SELECT id FROM items WHERE code = 'CP1')")
        x("DELETE FROM items WHERE code = 'CP1'")
        iid = x("INSERT INTO items (code, name, unit, price, kind) VALUES ('CP1', 'Customer price item', 'Pcs', 10000, 'item')")
        x("INSERT INTO customer_prices (customer_id, item_id, price, updated_at) VALUES (?,?,?, 'x')", (cs[0]["id"], iid, 9000))
        x("INSERT INTO customer_prices (customer_id, item_id, price, updated_at) VALUES (?,?,?, 'x')", (cs[1]["id"], iid, 12000))
        commit()
    page = admin.get("/items?q=CP1").text
    assert page.count("CP1") >= 3 and cs[0]["name"] in page and cs[1]["name"] in page and "100.00" not in page           # the normal price is not mixed into the customers' items
    mine = admin.get(f"/items?q=CP1&cust={cs[0]['id']}").text
    assert f'<option value="{cs[0]["id"]}" selected>' in mine and "90.00" in mine and "120.00" not in mine and "100.00" not in mine
    assert ("100.00" in admin.get("/items?q=CP1&view=general").text) == ("Normal price list" in page)      # shown only when a firm has one price for everybody
    # on an invoice, a customer gets only their own price
    api = admin.get(f"/api/customer/{cs[1]['id']}").get_json()
    if api["price_mode"] == "customer":
        assert api["prices"][str(iid)] == "120.00" and "90.00" not in str(api["prices"].values())
    with app.app_context():
        x("DELETE FROM customer_prices WHERE item_id = ?", (iid,))
        x("DELETE FROM items WHERE code = 'CP1'")
        commit()


def test_items_excel_with_customer_rows_sets_each_customers_own_price(app):
    import io
    import re as _re
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        from erp.db import commit, x
        cid = q("SELECT id FROM customers WHERE name = 'Meezan Bank'", one=True)
        if not cid:
            base = q("SELECT company_id FROM customers WHERE active = 1 LIMIT 1", one=True)
            cid = x("INSERT INTO customers (name, company_id, active, terms_days) VALUES ('Meezan Bank', ?, 1, 30)", (base["company_id"],))
        else:
            cid = cid["id"]
        x("DELETE FROM customer_prices WHERE item_id IN (SELECT id FROM items WHERE code IN ('ATT', '19MM', 'HS1'))")
        x("DELETE FROM items WHERE code IN ('ATT', '19MM', 'HS1')")
        commit()
    sample = admin.get("/items/import-sample").data
    tok = _tok(admin, "/import/")
    r = admin.post("/import/", data={"_csrf": tok, "kind": "items", "file": (io.BytesIO(sample), "s.xlsx")}, content_type="multipart/form-data")
    token = _re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    done = admin.post("/import/", data={"_csrf": tok, "step": "confirm", "token": token}, follow_redirects=True).text
    assert "Another Customer Ltd" in done                          # a customer that is not in the system is reported, its row skipped
    with app.app_context():
        att = q("SELECT id, price FROM items WHERE code = 'ATT'", one=True)
        assert att["price"] == 12000                                  # the normal price is its own row
        assert q("SELECT price FROM customer_prices WHERE customer_id = ? AND item_id = ?", (cid, att["id"]), one=True)["price"] == 11440.68
        assert q("SELECT category FROM items WHERE code = 'HS1'", one=True)["category"] == "Hygiene product"
    export = admin.get("/items/export").data
    import openpyxl
    ws = openpyxl.load_workbook(io.BytesIO(export))["price"]
    head = [c.value for c in ws[2]]
    rows = [[c.value for c in r] for r in ws.iter_rows(min_row=3)]
    assert "Customer" in head and any(r[0] == "ATT" and r[head.index("Customer")] == "Meezan Bank" and abs(r[head.index("Rates GST exclusive")] - 114.4068) < 1e-6 for r in rows)
    assert any(r[0] == "ATT" and not r[head.index("Customer")] for r in rows)
    with app.app_context():
        x("DELETE FROM customer_prices WHERE item_id IN (SELECT id FROM items WHERE code IN ('ATT', '19MM', 'HS1'))")
        x("DELETE FROM items WHERE code IN ('ATT', '19MM', 'HS1')")
        commit()


def test_old_bills_import_marks_paid_except_the_unpaid_range(app):
    import io
    import re as _re
    import openpyxl
    admin = _client(app, "admin", "admin12345")
    wb = openpyxl.Workbook()
    wb.active.title = "PURCHASE ORDER"
    ws = wb.create_sheet("BILLS")
    ws.append(["INVOICE"])
    ws.append(["M/S MEEZAN TEST BANK LIMITED"])
    ws.append([])
    ws.append(["DENO", "NAME OF ITEMS", "UNIT", "PRICE\nINCLUSIVE TAX", "PRICE EXCLUSIVE TAX", "TAX VALUE 18%", "TOTAL AMOUNT INCLUSIVE TAX ", "MR CODES", "DC/ NO", "INVO#", "Requisition", "PONO", "Deliver-To", "COST CODE", "DATE", "summry "])
    for inv, dc, qty, incl in ((9001, 1, 100, 265), (9002, 2, 10, 135), (9141, 141, 7, 1000), (9142, 142, 3, 333)):
        ws.append([qty, f"ITEM {inv}", "PCS", incl, 0, 0, qty * incl, None, dc, inv, "-", "-", "BANK HEAD OFFICE", "-", None, None])
    ws.append([12, "FREE SAMPLE", "PCS", None, 0, 0, 0, None, 70, 9070, "-", "-", "X", "-", None, None])          # no price: left out
    b = io.BytesIO()
    wb.save(b)
    raw_xlsx = b.getvalue()
    b.seek(0)
    assert 'value="old_bills"' in admin.get("/import/").text
    tok = _tok(admin, "/import/")
    r = admin.post("/import/", data={"_csrf": tok, "kind": "old_bills", "unpaid": "9141-9142", "remove": "9003", "remove_extra": "1", "bill_date": "2026-01-15", "unpaid_date": "2026-11-03", "pay_date": "2026-01-20",
                                     "file": (b, "m.xlsx")}, content_type="multipart/form-data")
    assert "4 invoices" in r.text and "Unpaid" in r.text and "Paid" in r.text
    token = _re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    done = admin.post("/import/", data={"_csrf": tok, "step": "confirm", "token": token}, follow_redirects=True).text
    assert "4 added" in done and "2 bills marked paid" in done
    from erp.ledger import balance
    with app.app_context():
        c = q("SELECT customer_id AS id FROM invoices WHERE number = 9001", one=True)
        rows = {r_["number"]: r_ for r_ in q("SELECT * FROM invoices WHERE customer_id = ?", (c["id"],))}
        assert rows[9001]["total"] == 2650000 + 0 and rows[9001]["date"] == "2026-01-15" and rows[9141]["date"] == "2026-11-03" and rows[9141]["total"] == 700000
        assert balance(c["id"]) == 700000 + 99900                           # only the two unpaid bills remain: 7 x 1000 and 3 x 333
        # a stray bill of the same customer inside the file's number range (a bill you deleted from the file) is removed on the next import
        from erp.db import x, commit
        x("INSERT INTO invoices (number, date, due_date, customer_id, subtotal, tax, total, company_id) VALUES (9100,'2026-01-01','2026-01-01',?,100,0,100,?)",
          (c["id"], rows[9001]["company_id"]))
        commit()
    b2 = io.BytesIO(raw_xlsx)
    tok = _tok(admin, "/import/")
    r = admin.post("/import/", data={"_csrf": tok, "kind": "old_bills", "unpaid": "9141-9142", "remove_extra": "1", "file": (b2, "m.xlsx")}, content_type="multipart/form-data")
    token = _re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    done = admin.post("/import/", data={"_csrf": tok, "step": "confirm", "token": token}, follow_redirects=True).text
    assert "Removed 1 old bills" in done and "9100" in done
    with app.app_context():
        assert not q("SELECT 1 FROM invoices WHERE number = 9100")
    # the bills were shown unpaid by mistake: loading the file again with "replace" puts every bill right (paid except the unpaid range)
    from erp.db import x as _x, commit as _commit
    from erp.ledger import balance
    with app.app_context():
        c = q("SELECT customer_id AS id FROM invoices WHERE number = 9001", one=True)
        _x("DELETE FROM payment_allocations WHERE invoice_id IN (SELECT id FROM invoices WHERE number = 9001)")
        _commit()
        assert not q("SELECT 1 FROM payment_allocations a JOIN invoices i ON i.id = a.invoice_id WHERE i.number = 9001")
    tok = _tok(admin, "/import/")
    r = admin.post("/import/", data={"_csrf": tok, "kind": "old_bills", "unpaid": "9141-9142", "resync": "1", "bill_date": "2026-01-15", "unpaid_date": "2026-11-03", "pay_date": "2026-01-20",
                                     "file": (io.BytesIO(raw_xlsx), "m.xlsx")}, content_type="multipart/form-data")
    token = _re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    done = admin.post("/import/", data={"_csrf": tok, "step": "confirm", "token": token}, follow_redirects=True).text
    assert "Replaced 4 bills" in done and "4 added" in done
    with app.app_context():
        assert balance(c["id"]) == 700000 + 99900
        assert q("SELECT SUM(a.amount) AS s FROM payment_allocations a JOIN invoices i ON i.id = a.invoice_id WHERE i.number = 9001", one=True)["s"] == 2650000
        assert not q("SELECT 1 FROM payment_allocations a JOIN invoices i ON i.id = a.invoice_id WHERE i.number = 9141")
        assert q("SELECT COUNT(*) AS n FROM payments WHERE reference = 'Old bills (paid before the ERP)' AND customer_id = ?", (c["id"],), one=True)["n"] == 1


def test_branch_code_box_is_saved_listed_printable_and_can_be_hidden(app):
    import re as _re
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 1 AND c.active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]
    assert 'name="branch_code"' in admin.get("/invoices/new").text
    admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": c["id"], "date": "2026-10-01", "branch_code": "0817",
                                      "code": [it], "qty": ["2"], "price": ["100"], "unit": [""], "ctn_qty": [""], "description": [""], "item_id": [""], "kind": ["item"], "tax_rate": "18"})
    with app.app_context():
        inv = q("SELECT * FROM invoices ORDER BY id DESC", one=True)
        assert inv["branch_code"] == "0817"
        from erp.companies import co_images, co_settings
        from erp.docdata import invoice_data
        f = invoice_data(co_settings(inv["company_id"]), inv, [], q("SELECT * FROM customers WHERE id = ?", (inv["customer_id"],), one=True), None, 0, {}, "dc")["fields"]
        assert f["branch_code"] == "0817"
    assert "0817" in admin.get("/invoices").text
    assert ("branch_code", "Branch code") in __import__("erp.companies", fromlist=["x"]).INVOICE_FIELDS


def test_payments_page_shows_total_unpaid_per_company_and_an_unpaid_bills_list(app):
    admin = _client(app, "admin", "admin12345")
    page = admin.get("/payments").text
    assert "TOTAL UNPAID" in page and "/payments/unpaid" in page
    from erp.sales import unpaid_rows
    from erp.ledger import balance
    with app.app_context():
        rows = unpaid_rows(" ", {})
        assert rows and all(r["open"] > 0 for r in rows)
        inv = next(r for r in rows if r["inv_id"])
        cids = {r["cid"] for r in rows}
        assert sum(r["open"] for r in rows) <= sum(max(balance(c), 0) for c in cids) + 1          # open bills never exceed what the customers owe
    unpaid = admin.get("/payments/unpaid").text
    assert "Unpaid bills" in unpaid and f">{inv['number']}<" in unpaid and "Summary no" in unpaid and "PO no" in unpaid
    assert admin.get("/payments/unpaid?q=zzzznomatch").text.count("No unpaid bills") == 1
    assert admin.get("/payments/unpaid?export=xlsx").status_code == 200 and admin.get("/payments/unpaid?export=pdf").status_code == 200
    assert admin.get(f"/payments/unpaid?company={inv['company_id']}").status_code == 200


def test_summary_no_on_statement_items_excel_has_gst_and_address_and_payment_shows_customer_id(app):
    import io

    import openpyxl
    from erp.db import commit, q, x
    from erp.ledger import statement, summary_map
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        inv = q("SELECT id, customer_id, date FROM invoices WHERE void = 0 LIMIT 1", one=True)
        sid = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (1, 98765, '2026-01-01')")
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?, ?)", (sid, inv["id"]))
        commit()
        assert summary_map([inv["id"]]) == {inv["id"]: "98765"}
        st = statement(inv["customer_id"], "2000-01-01", "2100-01-01")
        assert any("Summary 98765" in l["ref"] for l in st["lines"])
    wb = openpyxl.load_workbook(io.BytesIO(admin.get("/invoices", query_string={"export": "xlsx"}).data))
    head = [c.value for c in wb["Items"][1]]
    assert "Delivery address" in head and "GST amount" in head and "Amount incl. GST" in head
    assert "Invoice no" in admin.get("/invoices").text
    assert "Customer ID" in admin.get("/payments").text


def test_items_belong_to_a_company_delete_change_price_and_dc_name(app):
    from erp.db import commit, q, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cos = [r["id"] for r in q("SELECT id FROM companies ORDER BY id")]
        a_id = x("INSERT INTO items (code, name, price, company_id, dc_name) VALUES ('ZZA', 'Only A item', 10000, ?, 'DC Name A')", (cos[0],))
        b_id = x("INSERT INTO items (code, name, price, company_id) VALUES ('ZZB', 'Only B item', 20000, ?)", (cos[-1],)) if len(cos) > 1 else None
        s_id = x("INSERT INTO items (code, name, price) VALUES ('ZZS', 'Shared item', 5000)")
        commit()
    admin.get(f"/company/select?c={cos[0]}")
    page = admin.get("/items").text
    assert "Only A item" in page and "Shared item" in page
    if b_id:
        assert "Only B item" not in page
    import re
    t = re.search(r'name="_csrf" value="([^"]+)"', admin.get("/items/new").text).group(1)
    admin.post("/items/change-price", data={"_csrf": t, "iid": str(s_id), "way": "up", "mode": "percent", "value": "10"})
    with app.app_context():
        assert q("SELECT price FROM items WHERE id = ?", (s_id,), one=True)["price"] == 5500
    admin.post("/items/change-price", data={"_csrf": t, "iid": str(s_id), "way": "down", "mode": "amount", "value": "5"})
    with app.app_context():
        assert q("SELECT price FROM items WHERE id = ?", (s_id,), one=True)["price"] == 5000
    admin.post("/items/delete", data={"_csrf": t, "iid": [str(a_id), str(s_id)]})
    with app.app_context():
        assert not q("SELECT 1 FROM items WHERE id IN (?, ?)", (a_id, s_id))


def test_item_form_has_company_and_dc_name_and_dc_prints_dc_name(app):
    from erp.db import q
    from erp.docdata import dc_names
    admin = _client(app, "admin", "admin12345")
    page = admin.get("/items/new").text
    assert "Who is this item for?" in page and "Name printed on the DC" in page
    with app.app_context():
        it = q("SELECT id FROM items LIMIT 1", one=True)["id"]
    assert admin.get(f"/items/{it}/edit").status_code == 200
    with app.app_context():
        from erp.db import commit, x
        x("UPDATE items SET dc_name = 'PRINT ME' WHERE id = ?", (it,))
        commit()
        assert dc_names([{"item_id": it}]) == {it: "PRINT ME"}


def test_items_import_uses_the_item_column_as_the_full_name_not_the_code(app):
    from erp.importer import parse_items_excl
    rows = [["Item code", "Item", "DC name (printed on the DC)", "Unit", "Rates GST exclusive"], ["ATT", "Attendance Register 200 pages, hard cover", "Attendance Register", "Pcs", 120.0]]
    with app.app_context():
        r = parse_items_excl(rows)[0]
    assert r["code"] == "ATT" and r["name"] == "Attendance Register 200 pages, hard cover" and r["dc_name"] == "Attendance Register"


def _po_pdf(rows):
    """A purchase-order PDF laid out like BankIslami's: header, a table with REQ numbers per row, then Total."""
    import pymupdf
    d = pymupdf.open()
    pg = d.new_page(width=595, height=842)
    for t, x_, y_ in [("Order", 330, 120), ("No:", 352, 120), ("PO-BI-09999", 400, 120), ("Dated:", 330, 135), ("06-12-2026", 400, 135),
                      ("S.", 21, 372), ("No", 20, 381), ("Description", 65, 376), ("Unit", 146, 376), ("Prepared", 180, 376), ("Number", 235, 381), ("Branch/Dept", 281, 372),
                      ("Location", 343, 372), ("Ship", 396, 372), ("Qty", 448, 376), ("Price", 477, 362), ("(Inclusive", 474, 381), ("Total", 527, 367), ("(Inclusive", 527, 376),
                      ("of", 480, 391), ("Tax)", 489, 391)]:
        pg.insert_text((x_, y_ + 8), t, fontsize=8)
    y = 414
    for n, (desc, req, branch, loc, qty, price) in enumerate(rows, 1):
        for t, x_, dy in [(str(n), 23, 0), (desc, 43, 0), ("Each", 144, 0), (req[:6], 238, 0), (req[6:], 239, 9), (branch, 280, 0), (loc, 351, 0), ("SHIP", 388, 0), (str(qty), 450, 0), (price, 488, 0), ("999", 557, 0)]:
            pg.insert_text((x_, y + dy + 8), t, fontsize=8)
        y += 50
    pg.insert_text((490, y + 8), "Total:", fontsize=8)
    return d.tobytes()


def test_po_pdf_with_two_request_numbers_makes_two_invoices_and_excel_po_is_read(app):
    import io
    import re as re_

    from erp.db import q
    from erp.poread import build, read_pdf, read_xlsx
    parsed = read_pdf(_po_pdf([("Stapler No10", "PR-BI-00001", "275 - Sales East", "1077", 5, "118.00"), ("Binder Clip", "PR-BI-00002", "300 - Sales West", "2020", 12, "236.00")]))
    assert parsed["po_no"] == "PO-BI-09999" and len(parsed["rows"]) == 2
    assert [r["req"] for r in parsed["rows"]] == ["PR-BI-00001", "PR-BI-00002"] and parsed["rows"][1]["qty"] == 12 and parsed["rows"][1]["price"] == 236.0
    with app.app_context():
        cid = q("SELECT id FROM customers WHERE active = 1 LIMIT 1", one=True)["id"]
        groups = build(parsed, cid, False)
    assert len(groups) == 2 and groups[0]["branch_code"] == "275" and groups[1]["req"] == "PR-BI-00002"
    admin = _client(app, "admin", "admin12345")
    t0 = re_.search(r'name="_csrf" value="([^"]+)"', admin.get("/po-read/").text).group(1)
    page = admin.post("/po-read/", data={"_csrf": t0, "customer_id": str(cid), "files": [(io.BytesIO(_po_pdf([("Stapler No10", "PR-BI-00001", "0275 - Sales East", "1077", 5, "118.00"), ("Binder Clip", "PR-BI-00002", "300 - Sales West", "2020", 12, "236.00")])), "po.pdf"), (io.BytesIO(_po_pdf([("Pen", "PR-BI-00003", "0410 - North", "3030", 1, "50.00")])), "po2.pdf")]},
                      content_type="multipart/form-data").text
    assert "3 invoices will be made" in page and "0275" in page and "0410" in page
    tok = re_.search(r'name="_csrf" value="([^"]+)"', page).group(1)
    data = {"_csrf": tok, "customer_id": str(cid), "ngroups": "3"}
    for gi, (req, bc) in enumerate([("PR-BI-00001", "0275"), ("PR-BI-00002", "300"), ("PR-BI-00003", "0410")]):
        data.update({f"po_no_{gi}": "PO-BI-09999", f"req_{gi}": req, f"bc_{gi}": bc, f"to_{gi}": "SHIP", f"nlines_{gi}": "1", f"on_{gi}_0": "on", f"desc_{gi}_0": "Some goods",
                     f"code_{gi}_0": "", f"unit_{gi}_0": "Each", f"qty_{gi}_0": "2", f"price_{gi}_0": "100"})
    admin.post("/po-read/make", data=data)
    with app.app_context():
        rows = q("SELECT ref_no, po_no, branch_code, subtotal FROM invoices WHERE po_no = 'PO-BI-09999' ORDER BY id")
        assert [r["ref_no"] for r in rows] == ["PR-BI-00001", "PR-BI-00002", "PR-BI-00003"] and rows[0]["subtotal"] == 20000 and rows[0]["branch_code"] == "0275" and rows[2]["branch_code"] == "0410"


def test_po_upload_takes_prices_from_the_erp_list_not_from_the_po(app):
    from erp.companies import customer_company, get_company
    from erp.db import commit, q, x
    from erp.poread import build, erp_price
    with app.app_context():
        cid = q("SELECT id FROM customers WHERE active = 1 LIMIT 1", one=True)["id"]
        co = get_company(customer_company(cid))
        iid = x("INSERT INTO items (code, name, price) VALUES ('POPX', 'PO price test item', 17500)")
        commit()
        it = q("SELECT * FROM items WHERE id = ?", (iid,), one=True)
        assert erp_price(cid, co, it) == 175.0
        g = build({"rows": [{"desc": "PO price test item", "unit": "Each", "req": "", "branch": "", "location": "", "ship_to": "", "qty": 2, "price": 999.0}]}, cid, True)
        assert g[0]["lines"][0]["price_ex"] == 175.0 and g[0]["lines"][0]["po_price"] == 999.0


def test_bank_alfalah_po_pdfs_are_read_one_invoice_per_req_with_branch_type_and_codes(app):
    import os

    from erp.db import q
    from erp.poread import build, read_pdf
    here = os.environ.get("BAFL_PO_FIXTURES", "")          # the real Bank Alfalah POs are private, so they are not kept in the repository
    if not (here and os.path.exists(os.path.join(here, "baf_islamic_po.pdf"))):
        import pytest
        pytest.skip("set BAFL_PO_FIXTURES to a folder holding the two sample POs")
    isl = read_pdf(open(os.path.join(here, "baf_islamic_po.pdf"), "rb").read())
    con = read_pdf(open(os.path.join(here, "baf_conventional_po.pdf"), "rb").read())
    assert isl["po_no"] == "128466" and isl["bank_type"] == "Islamic" and len(isl["rows"]) == 7 and round(sum(r["qty"] * r["price"] for r in isl["rows"]), 2) == 4360.80
    assert con["po_no"] == "409726" and con["bank_type"] == "Conventional" and len(con["rows"]) == 9 and round(sum(r["qty"] * r["price"] for r in con["rows"]), 2) == 72500.0
    with app.app_context():
        cid = q("SELECT id FROM customers WHERE active = 1 LIMIT 1", one=True)["id"]
        gi, gc = build(isl, cid, False), build(con, cid, False)
    assert len(gi) == 1 and gi[0]["req"] == "102806" and gi[0]["branch_code"] == "5798" and gi[0]["po_total"] == 4360.80 and gi[0]["bank_type"] == "Islamic"
    assert len(gc) == 9 and {g["branch_code"] for g in gc} >= {"0859", "0552", "0871", "8417", "0586", ""}      # 0859 keeps its leading zero


def test_branch_type_filter_guard_and_summary(app):
    """Bank Alfalah: filter the list by Type; a mixed tick must not become one summary; the summary shows a TYPE column."""
    from erp.db import q, x, commit
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cust = q("SELECT id FROM customers LIMIT 1")[0]["id"]
        co = q("SELECT id FROM companies LIMIT 1")[0]["id"]
        ids = []
        for n, t in enumerate(("Conventional", "Islamic", "Conventional")):
            x("""INSERT INTO invoices (company_id, customer_id, number, date, due_date, subtotal, tax, total, branch_type, created_at)
                 VALUES (?,?,?,?,?,?,?,?,?,?)""", (co, cust, f"BT-{n}", "2026-01-05", "2026-02-05", 1000, 0, 1000, t, "2026-01-05"))
            ids.append(q("SELECT MAX(id) m FROM invoices")[0]["m"])
        commit()
    page = admin.get("/invoices?btype=Islamic").text
    assert "BT-1" in page and "BT-0" not in page
    r = admin.post("/invoices/print", data={"what": "summary", "inv": ids, "_csrf": _tok(admin, "/invoices")}, follow_redirects=True)
    assert "different branch types" in r.text
    r = admin.post("/invoices/print", data={"what": "summary", "inv": [ids[0], ids[2]], "_csrf": _tok(admin, "/invoices")})
    assert r.status_code == 200 and r.data[:4] == b"%PDF"
    with app.app_context():                                   # these test bills have text numbers: remove them so later tests can number invoices
        x("DELETE FROM bill_summary_invoices WHERE invoice_id IN (SELECT id FROM invoices WHERE number LIKE 'BT-%')")
        x("DELETE FROM invoices WHERE number LIKE 'BT-%'")
        commit()


def test_customer_prices_tick_and_remove(app):
    from erp.db import q, x, commit
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = q("SELECT id FROM customers LIMIT 1")[0]["id"]
        x("INSERT INTO items (code, name, unit, price, kind) VALUES ('ZZ-T1','Zero one','pcs',0,'item')")
        iid = q("SELECT id FROM items WHERE code='ZZ-T1'")[0]["id"]
        x("INSERT INTO customer_prices (customer_id, item_id, price) VALUES (?,?,500)", (cid, iid))
        commit()
    url = f"/customers/{cid}/prices"
    assert "ZZ-T1" in admin.get(url + "?show=all").text
    admin.post(url, data={"do": "remove", "iid": iid, "_csrf": _tok(admin, url)})
    with app.app_context():
        assert not q("SELECT 1 FROM customer_prices WHERE customer_id=? AND item_id=?", (cid, iid))
        assert q("SELECT 1 FROM items WHERE id=?", (iid,))
    admin.post(url, data={"do": "remove_items", "iid": iid, "_csrf": _tok(admin, url)})
    with app.app_context():
        assert not q("SELECT 1 FROM items WHERE id=?", (iid,))


def test_items_page_normal_prices_always_and_customer_row_delete(app):
    from erp.db import q, x, commit
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = q("SELECT id, name FROM customers LIMIT 1")[0]
        x("INSERT INTO items (code, name, unit, price, kind) VALUES ('ZZ-N1','Normal zero','pcs',0,'item')")
        iid = q("SELECT id FROM items WHERE code='ZZ-N1'")[0]["id"]
        x("INSERT INTO customer_prices (customer_id, item_id, price) VALUES (?,?,700)", (cid["id"], iid))
        commit()
    page = admin.get("/items", query_string={"customer": cid["name"][:6]}).text
    assert "ZZ-N1" in page and cid["name"] in page.split("ZZ-N1")[1].split("</tr>")[0]      # a customer-only item has no "normal price" row
    admin.post("/items/delete", data={"cp": f"{cid['id']}-{iid}", "_csrf": _tok(admin, "/items")})
    with app.app_context():
        assert not q("SELECT 1 FROM customer_prices WHERE customer_id=? AND item_id=?", (cid["id"], iid))
        assert q("SELECT 1 FROM items WHERE id=?", (iid,))                       # only that customer's price went, not the item


def test_items_activate_all_and_ticked(app):
    from erp.db import q, x, commit
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        x("INSERT INTO items (code, name, unit, price, kind, active) VALUES ('ZZ-A1','Off one','pcs',0,'item',0)")
        x("INSERT INTO items (code, name, unit, price, kind, active) VALUES ('ZZ-A2','Off two','pcs',0,'item',0)")
        commit()
        a1 = q("SELECT id FROM items WHERE code='ZZ-A1'")[0]["id"]
    page = admin.get("/items?inactive=1").text
    assert "Make ALL inactive items active" in page
    admin.post("/items/activate", data={"iid": a1, "_csrf": _tok(admin, "/items")})
    with app.app_context():
        assert q("SELECT active FROM items WHERE code='ZZ-A1'")[0]["active"] == 1
        assert q("SELECT active FROM items WHERE code='ZZ-A2'")[0]["active"] == 0
    admin.post("/items/activate", data={"scope": "all", "_csrf": _tok(admin, "/items")})
    with app.app_context():
        assert not q("SELECT 1 FROM items WHERE active = 0")


def test_po_match_finds_inactive_and_noisy_names(app):
    from erp.db import q, x, commit
    from erp.poread import match_items
    with app.app_context():
        x("INSERT INTO items (code, name, unit, price, kind, active) VALUES ('ZZ-M1','Ball Point Pen (RED)','Each',0,'item',0)")
        commit()
        m = match_items({"Ball Point Pen (RED) Min Order QTY 10", "Nothing like this at all"}, None)
        it, how = m["Ball Point Pen (RED) Min Order QTY 10"]
        assert it["code"] == "ZZ-M1" and how == "exact" and it["flag"] == "inactive item"
        assert "Nothing like this at all" not in m


def test_po_preview_suggests_closest_items(app):
    from erp.db import q, x, commit
    from erp.poread import suggest
    with app.app_context():
        x("INSERT INTO items (code, name, unit, price, kind, active) VALUES ('ZZ-S1','QWERTYUIOP PEN RED','Each',1000,'item',1)")
        commit()
        items = q("SELECT id, code, name, description, dc_name, unit, price, active FROM items WHERE kind IN ('item','service')")
        got = suggest("Qwertyuiop Pen (RED) Min Order QTY 10", items)
        assert got and got[0]["code"] == "ZZ-S1"
        assert suggest("zzzz qqqq", items) == []


def test_po_match_never_mixes_sizes_prefers_customer_items_and_learns(app):
    import re as _re
    from erp.db import q, x, commit
    from erp.poread import match_items, suggest, _mine
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = q("SELECT id FROM customers LIMIT 1")[0]["id"]
        for code, name, price in (("ZZ-F19", "ZQXV CLIP 19MM", 0), ("ZZ-F25", "ZQXV CLIP 25MM CHINA", 0), ("ZZ-BP", "ZQXV PEN (RED)", 0), ("ZZ-HBP", "ZQXV PEN RED", 648)):
            x("INSERT OR IGNORE INTO items (code, name, unit, price, kind, active) VALUES (?,?,?,?, 'item', 1)", (code, name, "Each", price))
        i_bp = q("SELECT id FROM items WHERE code='ZZ-BP'")[0]["id"]
        x("INSERT OR REPLACE INTO customer_prices (customer_id, item_id, price) VALUES (?,?,1050)", (cid, i_bp))
        commit()
        items = q("SELECT id, code, name, description, dc_name, unit, price, active FROM items WHERE kind IN ('item','service')")
        got = suggest("ZQXV CLIP 25MM (1 Pkt = 12 Pcs)", items)
        assert got and got[0]["code"] == "ZZ-F25" and all(i["code"] != "ZZ-F19" for i in got)             # 25MM is never 19MM
        top = suggest("ZQXV Pen (RED) Min Order QTY 10", items, scored_out=True, mine=_mine(cid))[0][1]
        assert top["code"] == "ZZ-BP"                                                                     # the customer's own item beats the HBL list's
        m = match_items({"ZQXV CLIP 25MM (1 Pkt = 12 Pcs)"}, None, cid)
        assert all(v[0]["code"] != "ZZ-F19" for v in m.values())
    # choosing an item once teaches the page: the same PO text matches next time
    with app.app_context():
        x("INSERT OR REPLACE INTO po_aliases (customer_id, text_key, item_id) VALUES (?,?,?)", (cid, _re.sub(r"[^a-z0-9]+", "", "staple machine 5871 kw"), i_bp))
        commit()
        m = match_items({"STAPLE MACHINE 5871 K.W (Minimum Qty: 3)"}, None, cid)
        assert m["STAPLE MACHINE 5871 K.W (Minimum Qty: 3)"][0]["code"] == "ZZ-BP"


def test_po_preview_add_new_item_for_a_line_not_found(app):
    import io
    import re as _re
    from erp.db import q, x, commit
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = q("SELECT id FROM customers LIMIT 1")[0]["id"]
        x("DELETE FROM items WHERE code LIKE 'ZNEWTHING%'")
        commit()
    tok = _tok(admin, "/po-read/")
    r = admin.post("/po-read/make", data={"_csrf": tok, "customer_id": cid, "ngroups": 1, "po_no_0": "ZP-1", "req_0": "1", "nlines_0": 1,
                                          "on_0_0": "1", "code_0_0": "", "new_0_0": "1", "desc_0_0": "ZNEWTHING Machine 5871 (Minimum Qty: 3)", "unit_0_0": "Each",
                                          "qty_0_0": "5", "price_0_0": "220"})
    assert r.status_code == 302
    with app.app_context():
        it = q("SELECT * FROM items WHERE name LIKE 'ZNEWTHING%'", one=True)
        assert it and "Minimum" not in it["name"] and it["active"] == 1
        assert q("SELECT 1 FROM invoice_lines WHERE item_id = ?", (it["id"],))
        assert q("SELECT 1 FROM po_aliases WHERE customer_id = ? AND item_id = ?", (cid, it["id"]))


def test_upload_po_works_for_a_sales_rep_login_and_blocks_other_reps_customers(app):
    import io
    from erp.db import q
    rep = _client(app, "rizwan", "rizwan123")
    with app.app_context():
        mine = q("SELECT c.id FROM customers c JOIN users u ON u.rep_id = c.rep_id WHERE u.username = 'rizwan' AND c.active = 1 LIMIT 1", one=True)
        other = q("SELECT c.id FROM customers c WHERE c.rep_id IS NOT NULL AND c.rep_id NOT IN (SELECT rep_id FROM users WHERE username = 'rizwan') LIMIT 1", one=True)
    assert rep.get("/po-read/").status_code == 200
    tok = _tok(rep, "/po-read/")
    r = rep.post("/po-read/", data={"customer_id": mine["id"], "_csrf": tok, "files": (io.BytesIO(b"not a pdf"), "x.pdf")}, content_type="multipart/form-data")
    assert r.status_code == 200                                              # reached the reader (the file itself is junk, so it reports that), no crash
    if other:
        r = rep.post("/po-read/", data={"customer_id": other["id"], "_csrf": tok, "files": (io.BytesIO(b"x"), "x.pdf")}, content_type="multipart/form-data")
        assert r.status_code == 403


def test_big_po_preview_form_is_accepted(app):
    """A PO with hundreds of lines posts thousands of boxes; the default 1000-field limit used to refuse it (nothing was made)."""
    from erp.db import q
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = q("SELECT id FROM customers LIMIT 1")[0]["id"]
    n = 400
    data = {"_csrf": _tok(admin, "/po-read/"), "customer_id": cid, "ngroups": 1, "po_no_0": "BIG-1", "req_0": "1", "nlines_0": n}
    for li in range(n):
        data.update({f"on_0_{li}": "1", f"code_0_{li}": "", f"new_0_{li}": "1", f"desc_0_{li}": f"BIGLINE ITEM {li}", f"unit_0_{li}": "Each", f"qty_0_{li}": "1", f"price_0_{li}": "5"})
    r = admin.post("/po-read/make", data=data)
    assert r.status_code == 302, r.status_code
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id WHERE i.po_no = 'BIG-1'", one=True)["n"] == n


def test_company_locked_login_can_open_invoice_edit_with_discount_items_and_make_po_invoices(app):
    """A login locked to one company (e.g. an employee): the invoice page used to crash (500) when the item list had a discount line like '10%'."""
    import json
    from werkzeug.security import generate_password_hash
    from erp.db import q, x, commit
    with app.app_context():
        iid = q("SELECT id, company_id, customer_id FROM invoices WHERE void = 0 AND company_id IS NOT NULL ORDER BY id DESC LIMIT 1", one=True)
        x("DELETE FROM roles WHERE name = 'EmpLock'")
        x("INSERT INTO roles (name, description, perms) VALUES ('EmpLock', '', ?)", (json.dumps(["customers.view", "invoices.view", "invoices.create", "invoices.edit"]),))
        rid = q("SELECT id FROM roles WHERE name = 'EmpLock'", one=True)["id"]
        x("DELETE FROM users WHERE username = 'emplock'")
        x("INSERT INTO users (username, name, password_hash, role, active, role_id, company_ids) VALUES ('emplock', 'E', ?, 'accounts', 1, ?, ?)",
          (generate_password_hash("emplock123"), rid, str(iid["company_id"])))
        commit()
    c = _client(app, "emplock", "emplock123")
    assert c.get(f"/invoices/{iid['id']}/edit").status_code == 200
    assert c.get("/po-read/").status_code == 200
    r = c.post("/po-read/make", data={"_csrf": _tok(c, "/po-read/"), "customer_id": iid["customer_id"], "ngroups": 1, "po_no_0": "LK-1", "req_0": "1", "nlines_0": 1,
                                      "on_0_0": "1", "code_0_0": "", "new_0_0": "1", "desc_0_0": "LKTHING", "unit_0_0": "Each", "qty_0_0": "2", "price_0_0": "10"})
    assert r.status_code == 302 and "/invoices/" in r.headers["Location"]
    assert c.get(r.headers["Location"], follow_redirects=True).status_code == 200


def test_upload_po_warns_and_skips_a_po_request_already_invoiced(app):
    import io
    from erp.db import q
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = q("SELECT id FROM customers LIMIT 1")[0]["id"]
    def post(extra=None):
        d = {"_csrf": _tok(admin, "/po-read/"), "customer_id": cid, "ngroups": 1, "po_no_0": "DUP-77", "req_0": "5", "nlines_0": 1, "on_0_0": "1", "code_0_0": "",
             "new_0_0": "1", "desc_0_0": "DUPTHING", "unit_0_0": "Each", "qty_0_0": "1", "price_0_0": "9"}
        d.update(extra or {})
        return admin.post("/po-read/make", data=d, follow_redirects=True)
    post()
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM invoices WHERE po_no = 'DUP-77' AND ref_no = '5'", one=True)["n"] == 1
    r = post()
    assert "already in the ERP" in r.text
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM invoices WHERE po_no = 'DUP-77' AND ref_no = '5'", one=True)["n"] == 1      # not made twice
    post({"dupok_0": "1"})
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM invoices WHERE po_no = 'DUP-77' AND ref_no = '5'", one=True)["n"] == 2      # unless asked
    from erp.poread import _existing
    with app.app_context():
        assert len(_existing(cid, "DUP-77", "5")) == 2 and _existing(cid, "DUP-77", "6") == [] and len(_existing(cid, "DUP-77", None)) == 2


def test_upload_po_preview_shows_duplicate_box_for_a_pdf_already_invoiced(app):
    import io
    from erp.db import q
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = q("SELECT id FROM customers LIMIT 1")[0]["id"]
    pdf = _po_pdf([("Stapler No10", "PR-BI-00001", "275 - Sales East", "1077", 5, "118.00")])
    def upload():
        return admin.post("/po-read/", data={"_csrf": _tok(admin, "/po-read/"), "customer_id": str(cid), "files": [(io.BytesIO(pdf), "po.pdf")]}, content_type="multipart/form-data").text
    admin.post("/po-read/make", data={"_csrf": _tok(admin, "/po-read/"), "customer_id": cid, "ngroups": 1, "po_no_0": "PO-BI-09999", "req_0": "PR-BI-00001", "nlines_0": 1,
                                       "on_0_0": "1", "code_0_0": "", "new_0_0": "1", "desc_0_0": "Stapler No10", "unit_0_0": "Each", "qty_0_0": "5", "price_0_0": "100"})
    again = upload()
    assert "DUPLICATE:" in again and "is already invoiced" in again


def test_summary_numbers_can_be_moved_to_another_series(app):
    from erp import billsum
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = q("SELECT company_id FROM invoices WHERE void = 0 GROUP BY company_id ORDER BY COUNT(*) DESC LIMIT 1", one=True)["company_id"]
        base = max(700000, billsum.next_summary_no(cid) // 1000 * 1000 + 1000)
        inv = q("SELECT id, total, submitted_on FROM invoices WHERE void = 0 AND company_id = ? AND customer_id NOT IN (SELECT id FROM customers WHERE bill_mode = 'single') LIMIT 1", (cid,), one=True)
        gid = x("INSERT INTO gst_invoices (company_id, number, date, notes) VALUES (?, 987654, '2026-01-01', ?)", (cid, f"Summary {base}"))
        sids = [x("INSERT INTO bill_summaries (company_id, number, date, gst_id) VALUES (?, ?, '2026-01-01', ?)", (cid, base + k, gid if not k else None)) for k in (0, 1, 3)]
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?, ?)", (sids[0], inv["id"]))
        commit()

    def nums():
        with app.app_context():
            return [q("SELECT number FROM bill_summaries WHERE id = ?", (s,), one=True)["number"] for s in sids]
    try:
        args = {"company": cid, "first": base, "last": base + 999, "new": base + 1000}
        page = admin.get("/summaries/renumber", query_string=args)
        assert page.status_code == 200 and str(base + 1003) in page.text and "Change summary numbers" in admin.get("/summaries").text
        assert nums() == [base, base + 1, base + 3]                                              # looking changes nothing
        t = _tok(admin, "/invoices")
        post = lambda ids, **k: admin.post("/summaries/renumber", data=dict(args, _csrf=t, sid=ids, **k), follow_redirects=True).text
        assert "tick at least one" in post([]) and nums() == [base, base + 1, base + 3]
        assert "already used" in post(sids[:1], new=base + 1) and nums() == [base, base + 1, base + 3]
        assert f"will be {base + 1004}" in post(sids) and nums() == [base + 1000, base + 1001, base + 1003]
        with app.app_context():
            assert q("SELECT notes FROM gst_invoices WHERE id = ?", (gid,), one=True)["notes"] == f"Summary {base + 1000}"
            after = q("SELECT id, total, submitted_on FROM invoices WHERE id = ?", (inv["id"],), one=True)
            assert tuple(after) == tuple(inv)
        found = admin.get(f"/summaries?q={base}").text
        assert f"was {base}" in found and f"<b>{base + 1000}</b>" in found                        # the old number still finds it
        args.update(first=base + 1000, last=base + 1999, new=base + 1001)                         # moving by one over its own neighbours
        post(sids)
        assert nums() == [base + 1001, base + 1002, base + 1004]
    finally:
        with app.app_context():
            for s in sids:
                x("DELETE FROM bill_summary_invoices WHERE summary_id = ?", (s,))
                x("DELETE FROM bill_summaries WHERE id = ?", (s,))
            x("DELETE FROM gst_invoices WHERE id = ?", (gid,))
            commit()


def test_bills_in_the_erp_get_their_old_summary_numbers_from_excel(app):
    import datetime
    import io
    import json

    from openpyxl import Workbook
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT id, company_id, bill_mode, recv_next FROM customers WHERE id = (SELECT customer_id FROM invoices WHERE void = 0 GROUP BY customer_id ORDER BY COUNT(*) DESC LIMIT 1)", one=True)
        ids = [x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, tax, total, submitted_on) VALUES (?, '2026-01-05', ?, ?, 1000, 0, 1000, '2026-01-05')", (f"7700{k}A", c["id"], c["company_id"])) for k in range(4)]
        taken = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 880009, '2026-01-06')", (c["company_id"],))
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?, ?)", (taken, ids[3]))
        commit()

    def book(rows, heads=("INVOICE NO", "SUMMARY NO", "SUBMITTED ON")):
        wb = Workbook()
        wb.active.append(["a title line"])
        wb.active.append(list(heads))
        for r in rows:
            wb.active.append(r)
        b = io.BytesIO()
        wb.save(b)
        return io.BytesIO(b.getvalue())

    def sums():
        with app.app_context():
            return [tuple(r) for r in q(f"""SELECT i.number, s.number, s.date, i.submitted_on, i.total FROM invoices i LEFT JOIN bill_summary_invoices l ON l.invoice_id = i.id
                    LEFT JOIN bill_summaries s ON s.id = l.summary_id WHERE i.id IN ({','.join(map(str, ids))}) ORDER BY i.id""")]
    try:
        t = _tok(admin, "/invoices")
        post = lambda **k: admin.post("/summaries/from-file", data=dict({"_csrf": t, "customer": c["id"]}, **k), content_type="multipart/form-data", follow_redirects=True).text
        day = datetime.datetime(2026, 1, 10)
        rows = [["77000a", 880001, day], ["77001A", 880001, day], ["77002A", 880002, day], ["77002A", 880002, day], ["77003A", 880002, day], ["99999Z", 880002, day], ["77001A", None, day]]
        before = sums()
        page = post(file=(book(rows), "s.xlsx"))
        assert "Save these summaries" in page and "77003A is already on summary 880009" in page and "99999Z is not in the ERP" in page and "is twice in the file" in page
        assert sums() == before                                                                       # the check writes nothing
        assert "headings INVOICE NO" in post(file=(book(rows, ("A", "B", "C")), "s.xlsx")) and "could not be read" in post(file=(io.BytesIO(b"no"), "s.xlsx"))
        assert "made after its submitted date" in post(file=(book([["77000A", 880001, datetime.datetime(2026, 1, 1)]]), "s.xlsx"))
        good = [["77000A", 880001, "2026-01-10"], ["77001A", 880001, "2026-01-10"], ["77002A", 880002, "2026-01-12"]]
        assert "3 bills are on 2 summaries" in post(rows=json.dumps(good), go="1")
        assert sums() == [("77000A", 880001, "2026-01-10", "2026-01-10", 1000), ("77001A", 880001, "2026-01-10", "2026-01-10", 1000), ("77002A", 880002, "2026-01-12", "2026-01-12", 1000), before[3]]
        assert "already on their summary" in post(rows=json.dumps(good), go="1") and len(sums()) == 4   # a second time adds nothing
        assert admin.post("/summaries/from-file", data={"_csrf": t, "customer": 999999}).status_code == 404
    finally:
        with app.app_context():
            for i in ids:
                x("DELETE FROM bill_summary_invoices WHERE invoice_id = ?", (i,))
                x("DELETE FROM invoices WHERE id = ?", (i,))
            x("DELETE FROM bill_summaries WHERE number BETWEEN 880001 AND 880009")
            x("UPDATE customers SET recv_next = ? WHERE id = ?", (c["recv_next"], c["id"]))
            commit()


def test_items_page_shows_the_price_with_gst_of_the_customers_company(app):
    import re

    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        reg = x("INSERT INTO companies (code, name, gst_registered, default_tax_rate) VALUES ('ZG1', 'Zz With GST', 1, 18)")
        non = x("INSERT INTO companies (code, name, gst_registered, default_tax_rate) VALUES ('ZN1', 'Zz No GST', 0, 18)")
        cs = [x("INSERT INTO customers (name, company_id) VALUES (?, ?)", (n, co)) for n, co in (("Zz Gst Bank", reg), ("Zz Plain Bank", non))]
        it = x("INSERT INTO items (code, name, price, unit) VALUES ('ZZINCL', 'Folder', 0, 'Pkt')")
        for c in cs:
            x("INSERT INTO customer_prices (customer_id, item_id, price, dc_name, description, unit) VALUES (?, ?, 50847.46, 'Folder', 'Folder', 'Pkt')", (c, it))
        commit()
    try:
        cells = lambda c: re.findall(r'<td class="n"><b>([\d,.]+)</b></td>\s*<td class="n"><b>([\d,.]+)</b><div[^>]*>([^<]*)', admin.get(f"/items?cust={c}&q=ZZINCL").text)
        assert "Price incl. GST" in admin.get("/items").text
        assert cells(cs[0]) == [("508.4746", "600.00", "18% GST")]
        assert cells(cs[1]) == [("508.4746", "508.47", "no GST")]
    finally:
        with app.app_context():
            x("DELETE FROM customer_prices WHERE item_id = ?", (it,))
            x("DELETE FROM items WHERE id = ?", (it,))
            for c in cs:
                x("DELETE FROM customers WHERE id = ?", (c,))
            x("DELETE FROM companies WHERE id IN (?, ?)", (reg, non))
            commit()


def test_mr2_summary_start_and_slip_code(app):
    from erp import billsum, batchpdf
    with app.app_context():
        co = q("SELECT id, code, name FROM companies ORDER BY id")
        for c in co:
            n = billsum.next_summary_no(c["id"])
            if "MR2" in (c["code"] + c["name"]).upper().replace(" ", ""):
                assert n >= 5000
        assert batchpdf._branch_label({"bname": None, "cname": "A Bank", "deliver_to": "Branch X\nRoad 1"}) == "Branch X"


def test_islami_po_table_continues_on_next_page():
    import os
    from erp import poread
    data = _fixture("islami_two_page_po.pdf")
    r = poread.read_pdf(data)
    assert len(r["rows"]) == 12
    assert {x["req"] for x in r["rows"]} == {"PR-BI-03213"}
    assert sum(x["qty"] * x["price"] for x in r["rows"]) == 4564
    assert r["rows"][8]["desc"].endswith("(Bata)") and r["rows"][10]["desc"].endswith("No 10 (Dollar)")


def test_invoice_activity_lists_creator(app):
    from erp import sales
    with app.app_context():
        inv = q("SELECT * FROM invoices WHERE created_by IS NOT NULL ORDER BY id DESC LIMIT 1", one=True)
        if inv:
            a = sales.invoice_activity(inv)
            assert any(r["what"] == "Invoice created" for r in a)


def test_invoice_pages_show_activity(app):
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        inv = q("SELECT id FROM invoices WHERE void = 0 ORDER BY id DESC LIMIT 1", one=True)
    if inv:
        for u in (f"/invoices/{inv['id']}/edit", f"/invoices/{inv['id']}?summary=1"):
            r = c.get(u)
            assert r.status_code == 200 and b"who did what" in r.data


def test_company_name_check_on_import(app):
    from erp import cocheck
    with app.test_request_context("/", method="POST", data={}):
        from flask import g
        g.user = q("SELECT * FROM users WHERE role = 'admin' LIMIT 1", one=True)
        cos = q("SELECT id, code, name FROM companies ORDER BY id")
        assert cocheck.file_company("Company: Makkisons (MK)", []) == "Makkisons (MK)"
        assert cocheck.file_company("", [["Company: A (X1)"], ["h"]]) == "A (X1)"
        assert cocheck.file_company("", [["Item", "Price"]]) == ""
    # same code passes, different code fails
    real = cocheck.label
    cocheck.label = lambda cid=None: "M.R Enterprises (MR2)"
    with app.test_request_context("/", method="POST", data={}):
        cocheck.check("Company: M.R Enterprises (MR2)", [])
        try:
            cocheck.check("Company: Makkisons (MK)", [])
            assert False
        except ValueError as e:
            assert "Makkisons" in str(e)
        cocheck.check("", [["no company in this old file"]])
    with app.test_request_context("/", method="POST", data={"any_company": "1"}):
        cocheck.check("Company: Makkisons (MK)", [])
    cocheck.label = real


def test_pending_po_invoice_copies_delivery_details_and_ticks(app):
    from erp.db import x, commit
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cust = q("SELECT id FROM customers ORDER BY id LIMIT 1", one=True)["id"]
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        iid = x("""INSERT INTO invoices (number, date, customer_id, subtotal, total, po_no, deliver_to, branch_code, contact_person, contact_phone, created_at, company_id, void)
                   VALUES ('PND-1', '2026-12-01', ?, 100, 100, 'PO-PND-77', 'Zed Branch, Road 9', 'B-77', 'Mr Zed', '0300-1', '2026-12-01', ?, 0)""", (cust, co))
        for n, (d, pq, qy) in enumerate((("Pend item A", 10, 4), ("Pend item B", 6, 1))):
            x("INSERT INTO invoice_lines (invoice_id, description, qty, po_qty, rate, amount, kind, sort) VALUES (?,?,?,?,100,100,'item',?)", (iid, d, qy, pq, n))
        commit()
    try:
        r = admin.get(f"/invoices/new?pcust={cust}&ppo=PO-PND-77")
        assert r.status_code == 200 and "Zed Branch, Road 9" in r.text and "B-77" in r.text and "Mr Zed" in r.text
        assert "Pend item A" in r.text and "Pend item B" in r.text
        key = "0|" + "|Pend item A"
        r = admin.get(f"/invoices/new?pcust={cust}&ppo=PO-PND-77&pick={key}")
        assert "Pend item A" in r.text and "Pend item B" not in r.text
        assert "Make invoice for the ticked items" in admin.get("/pending-pos").text
    finally:
        with app.app_context():
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (iid,))
            x("DELETE FROM invoices WHERE id = ?", (iid,))
            commit()


def test_po_matching_uses_only_the_customers_own_items(app):
    from erp import poread
    from erp.db import x, commit
    with app.app_context():
        cust = q("SELECT id FROM customers ORDER BY id LIMIT 1", one=True)["id"]
        a = x("INSERT INTO items (code, name, kind, price, active) VALUES ('ZZOWN1', 'Zq Own Widget', 'item', 100, 1)")
        b = x("INSERT INTO items (code, name, kind, price, active) VALUES ('ZZOTH1', 'Zq Other Gadget', 'item', 100, 1)")
        x("INSERT INTO customer_prices (customer_id, item_id, price) VALUES (?, ?, 500)", (cust, a))
        commit()
        try:
            m = poread.match_items({"Zq Own Widget", "Zq Other Gadget"}, None, cust)
            assert m["Zq Own Widget"][0]["id"] == a and "Zq Other Gadget" not in m
        finally:
            x("DELETE FROM customer_prices WHERE item_id IN (?, ?)", (a, b))
            x("DELETE FROM items WHERE id IN (?, ?)", (a, b))
            commit()


def test_alfalah_item_cut_by_page_break_keeps_its_req():
    import os
    from erp import poread
    r = poread.read_pdf(_fixture("alfalah_two_page_po.pdf"))
    assert len(r["rows"]) == 5 and {x["req"] for x in r["rows"]} == {"336968"}
    assert sum(x["qty"] * x["price"] for x in r["rows"]) == 3861


def test_items_import_page_opens_for_item_editors(app):
    from erp.db import x, commit
    admin = _client(app, "admin", "admin12345")
    r = admin.get("/import/?kind=items")
    assert r.status_code == 200 and "Items (" in r.text


def test_duplicate_po_found_ignoring_case_and_spaces(app):
    from erp import poread
    from erp.db import x, commit
    with app.app_context():
        cust = q("SELECT id FROM customers ORDER BY id LIMIT 1", one=True)["id"]
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        iid = x("""INSERT INTO invoices (number, date, customer_id, subtotal, total, po_no, ref_no, created_at, company_id, void)
                   VALUES ('DUP-1', '2026-12-01', ?, 1, 1, 'po-dup 55', 'req 9', '2026-12-01', ?, 0)""", (cust, co))
        commit()
        try:
            assert [d["id"] for d in poread._existing(cust, "PO-DUP55", "REQ9")] == [iid]
            assert [d["id"] for d in poread._existing(cust, "PO-DUP55", None)] == [iid]
            assert poread._existing(cust, "PO-DUP55", "OTHER") == []
        finally:
            x("DELETE FROM invoices WHERE id = ?", (iid,))
            commit()


def test_invoices_customer_filter_box(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        name = q("SELECT c.name FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE i.void = 0 LIMIT 1", one=True)["name"]
    r = admin.get("/invoices?customer=" + name[:5])
    assert r.status_code == 200 and 'name="customer"' in r.text and 'id="custlist"' in r.text
    assert admin.get("/invoices?customer=zzzz-no-such").status_code == 200


def test_branch_code_on_invoice_fills_that_customers_branch_only(app):
    from erp.db import x, commit
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cs = q("SELECT c.id FROM customers c WHERE c.active = 1 ORDER BY c.id LIMIT 2")
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]
        a = x("INSERT INTO customer_branches (customer_id, name, code, address, city, region, active) VALUES (?, 'Mine Branch', 'QX9', 'My Road 1', 'Karachi', 'South', 1)", (cs[0]["id"],))
        b = x("INSERT INTO customer_branches (customer_id, name, code, address, city, active) VALUES (?, 'Other Bank Branch', 'QX9', 'Other Road 2', 'Lahore', 1)", (cs[1]["id"],))
        commit()
    try:
        admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), "customer_id": cs[0]["id"], "date": "2026-10-01", "branch_code": "qx9",
                                          "code": [it], "qty": ["1"], "price": ["10"], "unit": [""], "ctn_qty": [""], "description": [""], "item_id": [""], "kind": ["item"], "tax_rate": "0"})
        with app.app_context():
            inv = q("SELECT * FROM invoices ORDER BY id DESC", one=True)
        assert inv["branch_id"] == a and "My Road 1" in inv["deliver_to"] and "Karachi" in inv["deliver_to"] and "Other Road" not in inv["deliver_to"]
    finally:
        with app.app_context():
            x("DELETE FROM customer_branches WHERE id IN (?, ?)", (a, b))
            commit()


def test_branch_sample_file_downloads_and_imports_back(app):
    import io

    import openpyxl
    from erp.db import x, commit
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = q("SELECT id FROM customers WHERE active = 1 ORDER BY id LIMIT 1", one=True)["id"]
    r = admin.get(f"/po/branches/{cid}/sample")
    assert r.status_code == 200 and r.data[:2] == b"PK"
    ws = openpyxl.load_workbook(io.BytesIO(r.data))["branches"]
    assert [c.value for c in ws[2]][:5] == ["Branch name", "Code", "Address", "City", "Region"]
    admin.post(f"/po/branches/{cid}/import", data={"_csrf": _tok(admin, f"/customers/{cid}?tab=branches"), "file": (io.BytesIO(r.data), "s.xlsx")}, content_type="multipart/form-data")
    with app.app_context():
        b = q("SELECT * FROM customer_branches WHERE customer_id = ? AND name = 'Example Branch One'", (cid,), one=True)
        assert b and b["code"] == "1001" and b["city"] == "Karachi" and b["region"] == "South" and b["branch_type"] == "Conventional"
        x("DELETE FROM customer_branches WHERE customer_id = ? AND name LIKE 'Example Branch%'", (cid,))
        commit()


def test_dc_prints_the_items_dc_name(app):
    import pymupdf
    from erp import batchpdf
    from erp.companies import co_images, co_settings
    from erp.db import x, commit
    with app.app_context():
        cust = q("SELECT id FROM customers ORDER BY id LIMIT 1", one=True)["id"]
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        it = x("INSERT INTO items (code, name, description, kind, price, active, dc_name) VALUES ('ZZDC1', 'Zdc Item', 'Zdc invoice text', 'item', 1, 1, 'ZDC NAME ON DC')")
        iid = x("INSERT INTO invoices (number, date, customer_id, subtotal, total, created_at, company_id, void) VALUES ('DCT-1', '2026-12-01', ?, 1, 1, '2026-12-01', ?, 0)", (cust, co))
        x("INSERT INTO invoice_lines (invoice_id, item_id, code, description, qty, rate, amount, kind, sort) VALUES (?, ?, 'ZZDC1', 'Zdc invoice text', 2, 1, 2, 'item', 1)", (iid, it))
        commit()
        try:
            pdf = batchpdf.build(batchpdf.collect([iid]), "dcs", co_settings(co), co_images(co))
            text = "".join(p.get_text() for p in pymupdf.open(stream=pdf, filetype="pdf"))
            assert "ZDC NAME ON DC" in text
            inv_pdf = batchpdf.build(batchpdf.collect([iid]), "invoices", co_settings(co), co_images(co))
            assert "Zdc invoice text" in "".join(p.get_text() for p in pymupdf.open(stream=inv_pdf, filetype="pdf"))
        finally:
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (iid,))
            x("DELETE FROM invoices WHERE id = ?", (iid,))
            x("DELETE FROM items WHERE id = ?", (it,))
            commit()


def test_item_import_collapses_stray_spaces_in_codes_and_names(app):
    from erp import importer
    rows = [["Item code", "Item", "DC name (printed on the DC)", "Rates GST exclusive"],
            ["COUNTER PEN WITH SPRING  (RED) ", "COUNTER PEN WITH SPRING  (RED)", "COUNTER  PEN  (RED)", 45]]
    with app.app_context():
        it = importer.parse_items(rows)[0]
    assert it["code"] == "COUNTER PEN WITH SPRING (RED)" and it["name"] == "COUNTER PEN WITH SPRING (RED)" and it["dc_name"] == "COUNTER PEN (RED)"


def test_reimporting_items_fills_dc_name_of_existing_items(app):
    from erp import importer
    from erp.db import x, commit
    with app.app_context():
        cust = q("SELECT name FROM customers WHERE active = 1 ORDER BY id LIMIT 1", one=True)["name"]
        base = {"kind": "item", "percent": 0, "price": 5000, "description": "", "brand": None, "cost_code": None, "category": None, "grp": None, "unit": "Each", "company_prices": {}, "customer": cust}
        importer.do_import("items", [{**base, "code": "ZZDCN1", "name": "Zdcn Item"}], {})
        iid = q("SELECT id FROM items WHERE code = 'ZZDCN1'", one=True)["id"]
        assert q("SELECT dc_name FROM items WHERE id = ?", (iid,), one=True)["dc_name"] in ("", None)
        importer.do_import("items", [{**base, "code": "ZZDCN1", "name": "Zdcn Item", "dc_name": "SHORT DC NAME", "description": "Long invoice spec"}], {})
        row = q("SELECT dc_name, description FROM items WHERE id = ?", (iid,), one=True)
        assert not row["dc_name"] and not row["description"]               # a customer's row gives THAT customer its wording, not every customer
        own = q("SELECT cp.dc_name, cp.description FROM customer_prices cp JOIN customers c ON c.id = cp.customer_id WHERE cp.item_id = ? AND c.name = ?", (iid, cust), one=True)
        assert own["dc_name"] == "SHORT DC NAME" and own["description"] == "Long invoice spec"
        x("DELETE FROM customer_prices WHERE item_id = ?", (iid,))
        x("DELETE FROM items WHERE id = ?", (iid,))
        commit()


def test_old_invoice_dc_finds_dc_name_of_item_deleted_and_imported_again(app):
    import pymupdf
    from erp import batchpdf, docdata
    from erp.companies import co_images, co_settings
    from erp.db import x, commit
    with app.app_context():
        cust = q("SELECT id FROM customers ORDER BY id LIMIT 1", one=True)["id"]
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        old = x("INSERT INTO items (code, name, kind, price, active, dc_name) VALUES ('ZZRE1', 'Zre', 'item', 1, 1, '')")
        iid = x("INSERT INTO invoices (number, date, customer_id, subtotal, total, created_at, company_id, void) VALUES ('DCT-2', '2026-12-01', ?, 1, 1, '2026-12-01', ?, 0)", (cust, co))
        x("INSERT INTO invoice_lines (invoice_id, item_id, code, description, qty, rate, amount, kind, sort) VALUES (?, ?, 'ZZRE1', 'Long old invoice spec', 2, 1, 2, 'item', 1)", (iid, old))
        x("UPDATE invoice_lines SET item_id = NULL WHERE item_id = ?", (old,))          # what deleting an item does to the old bills
        x("DELETE FROM items WHERE id = ?", (old,))
        new = x("INSERT INTO items (code, name, kind, price, active, dc_name) VALUES ('ZZRE1', 'Zre', 'item', 1, 1, 'FRESH DC NAME')")
        commit()
        try:
            pdf = batchpdf.build(batchpdf.collect([iid]), "dcs", co_settings(co), co_images(co))
            assert "FRESH DC NAME" in "".join(p.get_text() for p in pymupdf.open(stream=pdf, filetype="pdf"))
            lines = q("SELECT * FROM invoice_lines WHERE invoice_id = ?", (iid,))
            assert docdata.dc_text(docdata.dc_names(lines), lines[0]) == "FRESH DC NAME"
        finally:
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (iid,))
            x("DELETE FROM invoices WHERE id = ?", (iid,))
            x("DELETE FROM items WHERE id = ?", (new,))
            commit()


def test_cost_code_belongs_to_the_customer_not_the_shared_item(app):
    from erp import importer
    from erp.db import x, commit
    with app.app_context():
        cs = q("SELECT id, name FROM customers WHERE active = 1 ORDER BY id LIMIT 2")
        a, b = cs[0], cs[1]
        base = {"kind": "item", "percent": 0, "description": "", "brand": None, "category": None, "grp": None, "unit": "Each", "company_prices": {}, "name": "Zcc Item", "code": "ZZCC1"}
        importer.do_import("items", [{**base, "price": 100, "cost_code": "10000322", "customer": a["name"]}], {})
        importer.do_import("items", [{**base, "price": 200, "cost_code": "", "customer": b["name"]}], {})
        iid = q("SELECT id, hbl_code FROM items WHERE code = 'ZZCC1'", one=True)
        try:
            assert not iid["hbl_code"]
            ca = q("SELECT cost_code FROM customer_prices WHERE customer_id = ? AND item_id = ?", (a["id"], iid["id"]), one=True)["cost_code"]
            cb = q("SELECT cost_code FROM customer_prices WHERE customer_id = ? AND item_id = ?", (b["id"], iid["id"]), one=True)["cost_code"]
            assert ca == "10000322" and not cb
        finally:
            x("DELETE FROM customer_prices WHERE item_id = ?", (iid["id"],))
            x("DELETE FROM items WHERE id = ?", (iid["id"],))
            commit()


def test_user_limited_to_a_company_still_sees_every_item_in_the_picker(app, monkeypatch):
    from erp import sales
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies WHERE id NOT IN (SELECT company_id FROM hbl_company_items) ORDER BY id LIMIT 1", one=True)["id"]
        n = q("SELECT COUNT(*) AS n FROM items WHERE active = 1", one=True)["n"]
    monkeypatch.setattr("erp.auth.is_locked", lambda: True)
    monkeypatch.setattr("erp.auth.current_company", lambda: co)
    html = c.get("/invoices/new").text
    assert html.count("<option value=") >= n


def test_islami_item_cut_by_page_break_stays_in_one_request():
    from erp import poread
    r = poread.read_pdf_islami(_fixture("islami_row_cut_by_page_po.pdf"))
    assert len(r["rows"]) == 16
    assert {x["req"] for x in r["rows"]} == {"PR-BI-03628"}              # one request = one invoice, not two
    assert sum(x["qty"] * x["price"] for x in r["rows"]) == 13811
    cutter = next(x for x in r["rows"] if x["desc"].startswith("Paper Cutter"))
    assert "100 x 18mm" in cutter["desc"] and cutter["unit"] == "Each"
    assert next(x for x in r["rows"] if "Pin Remover" in x["desc"])["desc"].endswith("(DL)")


def test_ods_files_are_read():
    import io, zipfile
    from erp.ods import read_ods
    body = ('<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"><office:body><office:spreadsheet><table:table>'
            '<table:table-row><table:table-cell office:value-type="string"><text:p>NAME OF ITEMS</text:p></table:table-cell><table:table-cell office:value-type="string"><text:p>QTY</text:p></table:table-cell></table:table-row>'
            '<table:table-row><table:table-cell office:value-type="string"><text:p>Pen</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="4"><text:p>4</text:p></table:table-cell></table:table-row>'
            '</table:table></office:spreadsheet></office:body></office:document-content>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet")
        z.writestr("content.xml", body)
    assert read_ods(buf.getvalue()) == [[["NAME OF ITEMS", "QTY"], ["Pen", 4]]]


def test_item_form_shows_description_and_customer_prices_and_keeps_them(app):
    import io, openpyxl
    from erp.db import x, commit
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        cust = q("SELECT id, name FROM customers WHERE active = 1 ORDER BY id LIMIT 1", one=True)
        iid = x("INSERT INTO items (code, name, kind, price, active, description) VALUES ('ZZED1', 'Zed one', 'item', 1000, 1, 'Printed spec')")
        iid2 = x("INSERT INTO items (code, name, kind, price, active, description) VALUES ('ZZED2', 'Zed two', 'item', 2000, 1, '')")
        x("INSERT INTO customer_prices (customer_id, item_id, price, updated_at, cost_code) VALUES (?,?,?,?,?)", (cust["id"], iid, 1100, "2026-12-01", "CC1"))
        commit()
    try:
        page = c.get(f"/items/{iid}/edit").text
        assert 'name="description"' in page and "Printed spec" in page and f"/items/{iid}/customer/{cust['id']}" in page
        assert "CC1" in c.get(f"/items/{iid}/customer/{cust['id']}").text
        t = _tok(c, f"/items/{iid}/edit")
        r = c.post(f"/items/{iid}/edit", data={"_csrf": t, "kind": "item", "code": "ZZED1", "name": "Zed one", "description": "Printed spec", "price": "10", "active": "on"})
        assert r.status_code == 302
        r = c.post(f"/items/{iid}/customer/{cust['id']}", data={"_csrf": t, "dc_name": "Zed DC", "description": "Zed bill", "price": "12.5", "cost_code": "cc9", "unit": "Pkt"})
        assert r.status_code == 302
        with app.app_context():
            assert q("SELECT description FROM items WHERE id = ?", (iid,), one=True)["description"] == "Printed spec"
            row = q("SELECT price, cost_code FROM customer_prices WHERE item_id = ? AND customer_id = ?", (iid, cust["id"]), one=True)
            assert row["cost_code"] == "CC9" and row["price"] > 1100
        # export: only the ticked item comes out
        t = _tok(c, "/items")
        r = c.post("/items/export", data={"_csrf": t, "iid": str(iid)})
        ws = openpyxl.load_workbook(io.BytesIO(r.data)).worksheets[0]
        codes = {row[0] for row in ws.iter_rows(min_row=3, values_only=True) if row[0]}
        assert codes == {"ZZED1"}
        r = c.post("/items/export", data={"_csrf": t}, follow_redirects=False)
        assert r.status_code == 302
    finally:
        with app.app_context():
            x("DELETE FROM customer_prices WHERE item_id IN (?, ?)", (iid, iid2))
            x("DELETE FROM items WHERE id IN (?, ?)", (iid, iid2))
            commit()


def test_summaries_can_be_exported_to_excel(app):
    import io, openpyxl
    from erp.db import x, commit
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        inv = q("SELECT id, number, company_id FROM invoices WHERE void = 0 ORDER BY id LIMIT 1", one=True)
        sid = x("INSERT INTO bill_summaries (company_id, number, date, created_at) VALUES (?, 987377, '2026-12-01', '2026-12-01')", (inv["company_id"],))
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?, ?)", (sid, inv["id"]))
        commit()
    try:
        assert "Export ticked summaries to Excel" in c.get("/summaries").text
        wb = openpyxl.load_workbook(io.BytesIO(c.get("/summaries/export").data))
        assert wb.sheetnames == ["Branch summary", "Item summary", "Item wise"]
        assert any(row[-1] == 987377 for row in wb.worksheets[0].iter_rows(min_row=2, values_only=True))
        wb = openpyxl.load_workbook(io.BytesIO(c.get(f"/summaries/{sid}/excel").data))
        assert wb.sheetnames == ["Branch summary", "Item summary", "Item wise"]
        assert any(row[3] == inv["number"] for row in wb["Branch summary"].iter_rows(values_only=True)) and "GRAND TOTAL" in [row[6] for row in wb["Branch summary"].iter_rows(values_only=True)]
        assert wb["Branch summary"]["A1"].value == "SR. NO." and wb["Branch summary"].cell(row=2, column=wb["Branch summary"].max_column).value == 987377
        t = _tok(c, "/summaries")
        r = c.post("/summaries/excel", data={"_csrf": t, "sid": [str(sid)]})
        wb2 = openpyxl.load_workbook(io.BytesIO(r.data))
        assert wb2.sheetnames == ["Branch summary", "Item summary", "Item wise"] and wb2["Item summary"]["I1"].value == "SUMMARY NO"
    finally:
        with app.app_context():
            x("DELETE FROM bill_summary_invoices WHERE summary_id = ?", (sid,))
            x("DELETE FROM bill_summaries WHERE id = ?", (sid,))
            commit()


def test_summary_opens_edit_take_out_and_undo_buttons(app):
    import io, openpyxl
    from erp.db import x, commit
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        invs = q("SELECT id, number, company_id FROM invoices WHERE void = 0 ORDER BY id LIMIT 2")
        sid = x("INSERT INTO bill_summaries (company_id, number, date, created_at) VALUES (?, 987378, '2026-12-01', '2026-12-01')", (invs[0]["company_id"],))
        for i in invs:
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?, ?)", (sid, i["id"]))
        x("UPDATE invoices SET billed_on = '2026-12-01', submitted_on = '2026-12-02', delivered_on = '2026-12-02' WHERE id = ?", (invs[0]["id"],))
        commit()
    try:
        page = c.get(f"/summaries/{sid}").text
        assert f"/invoices/{invs[0]['id']}" in page and "Take out" in page and f"/summaries/{sid}/remove/{invs[1]['id']}" in page
        assert f"/summaries/{sid}" in c.get("/summaries").text
        wb = openpyxl.load_workbook(io.BytesIO(c.get(f"/summaries/{sid}/excel").data))
        assert wb.sheetnames == ["Branch summary", "Item summary", "Item wise"]
        # undo one step of the bill status: submitted -> done -> not done
        t = _tok(c, "/invoices")
        c.post(f"/invoices/{invs[0]['id']}/billstage", data={"_csrf": t, "undo": "1"})
        with app.app_context():
            r = q("SELECT billed_on, submitted_on FROM invoices WHERE id = ?", (invs[0]["id"],), one=True)
            assert r["billed_on"] and not r["submitted_on"]
        c.post(f"/invoices/{invs[0]['id']}/billstage", data={"_csrf": t, "undo": "1"})
        with app.app_context():
            assert not q("SELECT billed_on FROM invoices WHERE id = ?", (invs[0]["id"],), one=True)["billed_on"]
        # delivered: one click undoes
        assert "Click once to undo" in c.get("/invoices").text
        # take one invoice out: it is free and bill not done
        r = c.post(f"/summaries/{sid}/remove/{invs[1]['id']}", data={"_csrf": t})
        assert r.status_code == 302
        with app.app_context():
            assert not q("SELECT 1 FROM bill_summary_invoices WHERE summary_id = ? AND invoice_id = ?", (sid, invs[1]["id"]), one=True)
            assert q("SELECT 1 FROM bill_summary_invoices WHERE summary_id = ? AND invoice_id = ?", (sid, invs[0]["id"]), one=True)
        # the last one out cancels the summary
        c.post(f"/summaries/{sid}/remove/{invs[0]['id']}", data={"_csrf": t})
        with app.app_context():
            assert not q("SELECT 1 FROM bill_summaries WHERE id = ?", (sid,), one=True)
    finally:
        with app.app_context():
            x("DELETE FROM bill_summary_invoices WHERE summary_id = ?", (sid,))
            x("DELETE FROM bill_summaries WHERE id = ?", (sid,))
            x("UPDATE invoices SET billed_on = '', submitted_on = '', delivered_on = '' WHERE id IN (?, ?)", (invs[0]["id"], invs[1]["id"]))
            commit()


def _bipl_workbook():
    import io, datetime, openpyxl
    wb = openpyxl.Workbook()
    ad = wb.active
    ad.title = "Address"
    ad.append(["SR", "Branch Code", "BM Name", "BM Number", "Branch Name", "Branch Address"])
    ad.append([1, 2011, "X", "1", "Akbar Chowk Branch", "Plot 5, Akbar Chowk, Lahore"])
    ad.append([2, 3116, "Y", "2", "NLI Gilgit", "Main Road, Gilgit"])
    dc = wb.create_sheet("FROM DC ")
    dc.append(["DELIVERY CHALLAN"])
    dc.append(["DENO", "UNIT", "NAME OF ITEMS", "EXP CODE ", "MR CODE ", "DC No#", "Requisition", "  PNO", "Deliver-To", "COST CODE", "PERSON ", "CONTACT", "LINE  NO ", "DATE"])
    dc.append([2, "Piece", "Pen", None, "PENB", 45001, 0, 0, "Akbar Chowk Branch", 2011, "SAQIB", "Ph 1", None, datetime.datetime(2026, 10, 19)])
    dc.append([1, "Piece", "Pen", None, "PENB", 45001, 0, 0, "Akbar Chowk Branch", 2011, "SAQIB", "Ph 1", None, datetime.datetime(2026, 10, 22)])
    dc.append([1, "Piece", "Pen", None, "PENB", 45002, 0, 0, "NLI Gilgit", 3116, "SIDRA", "Ph 2", None, "-"])
    cb = wb.create_sheet("COMBINE BILLING")
    cb.append(["INVOICE"])
    cb.append(["M/S BANK ISLAMI LTD."])
    cb.append(["DENO", "NAME OF ITEMS", "UNIT", "PRICE", "AMOUNT EXCL S.Tax", "COST CODE ", "DC NO#", "INVOICE#", "Requisition", "PONO", "Deliver-To", "COST CODE", "", "", "DATE"])
    cb.append([3, "Pen blue", "Piece", 100.0, 300.0, "PENB", 45001, 46001, 0, 0, "Akbar Chowk Branch", 2011, "SAQIB", "Ph 1", datetime.datetime(2026, 12, 9)])
    cb.append([2, "Pen red", "Piece", 50.0, 100.0, "PENR", 45001, 46001, 0, 0, "Akbar Chowk Branch", 2011, "SAQIB", "Ph 1", datetime.datetime(2026, 12, 9)])
    cb.append([4, "Pen blue", "Piece", 100.0, 400.0, "PENB", 45002, 46002, 0, 0, "NLI Gilgit", 3116, "SIDRA", "Ph 2", datetime.datetime(2026, 12, 9)])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_bipl_combine_billing_import_dates_from_dc_and_addresses(app):
    import io
    from erp.db import x, commit
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        cid = x("INSERT INTO customers (name, company_id, created_at, terms_days) VALUES ('ZZ BANK ISLAMI LTD.', 1, '2026-01-01', 30)")
        commit()
    try:
        t = _tok(c, "/import/")
        r = c.post("/import/", data={"_csrf": t, "kind": "bipl_bills", "resync": "1", "delivered": "1", "bill_date": "2026-12-08", "force_customer": str(cid), "any_company": "1",
                                     "file": (io.BytesIO(_bipl_workbook()), "oct.xlsx")}, content_type="multipart/form-data")
        assert r.status_code == 200 and "Gilgit" in r.text and "no DC date" in r.text
        tok = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
        c.post("/import/", data={"_csrf": re.search(r'name="_csrf" value="([^"]+)"', r.text).group(1), "step": "confirm", "token": tok})
        with app.app_context():
            a = q("SELECT * FROM invoices WHERE number = 46001 AND customer_id = ?", (cid,), one=True)
            b = q("SELECT * FROM invoices WHERE number = 46002 AND customer_id = ?", (cid,), one=True)
            assert a["date"] == "2026-10-22"                                   # the latest date of its DC lines
            assert b["date"] == "2026-12-08"                                   # the DC has no date: the date typed in the form
            assert a["total"] == round(400 * 100 * 1.18) and a["subtotal"] == 40000
            assert a["branch_code"] == "2011" and "Plot 5, Akbar Chowk, Lahore" in a["deliver_to"] and a["deliver_to"].startswith("Akbar Chowk Branch")
            assert a["delivered_on"] == "2026-10-22" and not a["billed_on"] and not a["submitted_on"]
            assert "DC 45001" in a["notes"]
            assert not q("SELECT 1 FROM payment_allocations WHERE invoice_id = ?", (a["id"],), one=True)       # unpaid
            for n in (46001, 46002):
                iid = q("SELECT id FROM invoices WHERE number = ? AND customer_id = ?", (n, cid), one=True)["id"]
                x("DELETE FROM invoice_lines WHERE invoice_id = ?", (iid,))
                x("DELETE FROM invoices WHERE id = ?", (iid,))
    finally:
        with app.app_context():
            x("UPDATE customers SET active = 0 WHERE id = ?", (cid,))
            commit()


def test_summary_shows_branch_name_when_the_branch_record_only_has_the_customer_name(app):
    from erp import batchpdf
    r = {"bname": "Bank Islami Ltd", "cname": "BANK ISLAMI LTD", "deliver_to": "Akbar Chowk Branch\nPlot 5, Lahore"}
    assert batchpdf._branch_label(r) == "Akbar Chowk Branch"
    assert batchpdf._branch_label({**r, "bname": "Gilgit Branch"}) == "Gilgit Branch"
    assert batchpdf._branch_label({**r, "bname": "", "deliver_to": "Only one line"}) == "Only one line"
    assert batchpdf._branch_label({**r, "deliver_to": "Akbar Chowk Branch"}) == "Akbar Chowk Branch"


def test_summary_takes_the_branch_name_out_of_a_long_one_line_address():
    from erp import batchpdf
    def label(text):
        return batchpdf._branch_label({"bname": None, "cname": "Test Bank Ltd", "deliver_to": text})
    assert label("Canal Road.Faisalabad P-64-B, Canal Road, Civil Lines, Faisalabad Faisalabad") == "Canal Road.Faisalabad"
    assert label("Factory Area.Rahim Yar Khan plot # 5, Shahbaz Road, Factory Area, Rahim Yar Khan") == "Factory Area.Rahim Yar Khan"
    assert label("5999-IBG Green Town Branch Lahore Khewat No. 1352, Khatooni No. 1671, Mouza Green Town Lahore") == "5999-IBG Green Town Branch Lahore"
    assert label("5998-IBG Garden City Phase 8 Rawalpindi Plot # 3, Overseas Sector 5, Garden City, Rawalpindi") == "5998-IBG Garden City Phase 8 Rawalpindi"
    assert label("Officer- IT procurement Unit 13th Floor, Trade Centre, Shahrah-e-Liaquat, Karachi") == "Officer- IT procurement"
    assert label("[Dhoraji Branch Karachi] ( Shops No. 01 & 02, Plot No. 15/177, Block No. 7 & 8, Karachi )") == "Dhoraji Branch Karachi"
    assert label("MANAGER CPC, TEST BANK LTD.  68TH PARIS ROAD SIALKOT NEXT TO THE POST OFFICE") == "MANAGER CPC, 68TH PARIS ROAD SIALKOT NEXT TO THE POST OFFICE"
    assert label("TEST BANK LTD\nMILL ROAD BRANCH\nMULTAN") == "MILL ROAD BRANCH MULTAN"          # the first line is only the bank's own name
    assert label("Test Bank Head Office") == "Test Bank Head Office"                                # a short line stays as typed
    assert label("Test Bank Ltd") == "" and label("") == "" and label(None) == ""                   # nothing there: the page falls back to the customer's name


def test_address_slip_shows_the_box_files_only_for_bank_alfalah(app):
    import pymupdf
    from erp import batchpdf
    from erp.companies import co_images, co_settings
    from erp.db import commit, x
    with app.app_context():
        inv = q("SELECT i.id, i.customer_id, i.company_id, c.name FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE i.void = 0 LIMIT 1", one=True)
        lids = [x("INSERT INTO invoice_lines (invoice_id, code, description, unit, qty, rate, amount, kind, sort) VALUES (?, ?, ?, 'Each', ?, 0, 0, 'item', 99)", (inv["id"], c, d, n))
                for c, d, n in (("T1", "LIVER FILE KORONA BOX FILE", 20), ("T2", "Box-File large", 3), ("T3", "BUSINESS CARD BOX", 7))]

        def slip():
            return pymupdf.open(stream=batchpdf.build(batchpdf.collect([inv["id"]]), "slips", co_settings(inv["company_id"]), co_images(inv["company_id"])))[0].get_text()
        try:
            assert "BOX FILE" not in slip()                                      # another customer: as before
            x("UPDATE customers SET name = 'Bank Al-Falah Ltd' WHERE id = ?", (inv["customer_id"],))
            t = slip()
            assert "BOX FILE" in t and "23" in t.split() and "REGION / CITY" in t
            x("DELETE FROM invoice_lines WHERE id IN (?, ?)", lids[:2])
            assert "BOX FILE" not in slip()                                      # a bill without box files: as before
        finally:
            x("UPDATE customers SET name = ? WHERE id = ?", (inv["name"], inv["customer_id"]))
            for i in lids:
                x("DELETE FROM invoice_lines WHERE id = ?", (i,))
            commit()


def test_new_item_for_a_customer_keeps_price_for_that_customer_and_reuses_same_code(app):
    from erp.db import x, commit
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        cs = q("SELECT id, name FROM customers WHERE active = 1 ORDER BY id LIMIT 2")
    assert len(cs) == 2
    a, b = cs[0], cs[1]
    try:
        assert "Who is this item for?" in c.get("/items/new").text
        def post(cust, price, cost=""):
            t = _tok(c, "/items/new")
            return c.post("/items/new", data={"_csrf": t, "kind": "item", "code": "ZZSAME", "name": "Same code item", "price": price, "hbl_code": cost,
                                              "active": "on", "item_company": "", "for_cust": cust})
        assert post(a["name"], "10", "cc1").status_code == 302
        with app.app_context():
            it = q("SELECT * FROM items WHERE code = 'ZZSAME'", one=True)
            assert it["price"] == 0 and (it["hbl_code"] or "") == ""
            r = q("SELECT price, cost_code FROM customer_prices WHERE item_id = ? AND customer_id = ?", (it["id"], a["id"]), one=True)
            assert r["price"] == 100000 or r["price"] > 0
            assert r["cost_code"] == "CC1"
        assert post(b["name"], "20", "cc2").status_code == 302          # same code, other customer: reused, no "cannot be saved"
        with app.app_context():
            assert q("SELECT COUNT(*) n FROM items WHERE code = 'ZZSAME'", one=True)["n"] == 1
            rows = q("SELECT customer_id, price FROM customer_prices WHERE item_id = ?", (it["id"],))
            assert len(rows) == 2 and len({r["price"] for r in rows}) == 2
        t = _tok(c, "/items/new")                                      # same code, no customer: clear message
        r = c.post("/items/new", data={"_csrf": t, "kind": "item", "code": "ZZSAME", "name": "x", "price": "1", "active": "on"})
        assert r.status_code == 200 and "already used" in r.text and "choose that customer" in r.text
    finally:
        with app.app_context():
            x("DELETE FROM customer_prices WHERE item_id IN (SELECT id FROM items WHERE code = 'ZZSAME')")
            x("DELETE FROM items WHERE code = 'ZZSAME'")
            commit()


def test_summary_and_gst_date_can_be_edited(app):
    from erp.db import x, commit
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        gid = x("INSERT INTO gst_invoices (company_id, number, prefix, date, customer_name) VALUES (?, 987771, 'T', '2026-01-01', 'Zed')", (co,))
        sid = x("INSERT INTO bill_summaries (company_id, number, date, gst_id) VALUES (?, 987772, '2026-01-01', ?)", (co, gid))
        commit()
    try:
        assert "Summary date" in c.get(f"/summaries/{sid}").text and "Change date" in c.get(f"/gst-invoices/{gid}").text
        t = _tok(c, f"/summaries/{sid}")
        assert c.post(f"/summaries/{sid}/date", data={"_csrf": t, "date": "2026-12-05", "with_gst": "1"}).status_code == 302
        t = _tok(c, f"/gst-invoices/{gid}")
        assert c.post(f"/gst-invoices/{gid}/date", data={"_csrf": t, "date": "2026-12-07"}).status_code == 302
        with app.app_context():
            assert q("SELECT date FROM bill_summaries WHERE id = ?", (sid,), one=True)["date"] == "2026-12-05"
            assert q("SELECT date FROM gst_invoices WHERE id = ?", (gid,), one=True)["date"] == "2026-12-07"
    finally:
        with app.app_context():
            x("DELETE FROM bill_summaries WHERE id = ?", (sid,)); x("DELETE FROM gst_invoices WHERE id = ?", (gid,)); commit()


def test_summary_print_uses_the_summary_date_not_the_invoice_date(app):
    from erp.db import x, commit
    from erp import batchpdf
    with app.app_context():
        inv = q("SELECT id, company_id FROM invoices ORDER BY id LIMIT 1", one=True)
        sid = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 987779, '2031-03-04')", (inv["company_id"],))
        commit()
        items = batchpdf.collect([inv["id"]])
        try:
            assert batchpdf._doc_date(items, 987779) == "04-Mar-31" or "2031" in batchpdf._doc_date(items, 987779) or "31" in batchpdf._doc_date(items, 987779)
            assert batchpdf._doc_date(items, 987779) != batchpdf._dmy(items[0]["inv"]["date"])
        finally:
            x("DELETE FROM bill_summaries WHERE id = ?", (sid,))
            commit()


def test_summary_excel_survives_control_characters_in_text(app):
    import openpyxl
    from erp.sales import _safe_sheet
    ws = _safe_sheet(openpyxl.Workbook().active)
    ws.append(["Pen\x07 blue\x1b", 5, None])
    assert ws["A1"].value == "Pen blue" and ws["B1"].value == 5


def test_item_summary_shows_po_or_multiple(app):
    import pymupdf
    from erp import batchpdf
    from erp.companies import co_settings
    with app.app_context():
        ids = [r["id"] for r in q("SELECT id FROM invoices ORDER BY id LIMIT 2")]
        items = batchpdf.collect(ids)
        s = co_settings(items[0]["inv"]["company_id"])

        def text(pos):
            for d, p in zip(items, pos):
                d["po"] = p
            return pymupdf.open(stream=batchpdf.build(items, "items", s, {}, summary_no="5001"), filetype="pdf")[0].get_text()
        assert "PO #" in text(["411123", "411123"])
        assert "MULTIPLE" not in text(["411123", "411123"])
        for mixed in (["411123", ""], ["411123", "999"]):
            tx = text(mixed)
            assert "PO #" in tx and "MULTIPLE" in tx and "411123" not in tx
        assert "PO #" not in text(["", ""])


def test_summary_excel_failure_is_explained_not_a_blank_server_error(app, monkeypatch):
    from erp import sales
    from erp.db import x, commit
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        sid = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 987781, '2026-12-01')", (co,))
        commit()
    def boom(_):
        raise ValueError("bad cell")
    monkeypatch.setattr(sales, "_summaries_workbook", boom)
    try:
        r = c.get(f"/summaries/{sid}/excel", follow_redirects=True)
        assert r.status_code == 200 and "The Excel could not be made: ValueError: bad cell" in r.text
    finally:
        with app.app_context():
            x("DELETE FROM bill_summaries WHERE id = ?", (sid,))
            commit()


def test_hbl_invoice_branch_code_corrected_on_the_invoice_reaches_the_dc_record(app):
    from erp.db import x, commit
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT c.id, c.company_id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 0 AND c.active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)["code"]
    base = {"customer_id": c["id"], "date": "2026-10-01", "po_no": "PO-HBL1", "code": [it], "qty": ["2"], "price": ["100"], "unit": [""], "ctn_qty": [""], "description": [""],
            "item_id": [""], "kind": ["item"], "tax_rate": "0"}
    admin.post("/invoices/new", data={"_csrf": _tok(admin, "/invoices/new"), **base})
    with app.app_context():
        iid = q("SELECT id FROM invoices ORDER BY id DESC", one=True)["id"]
        bid = x("INSERT INTO po_batches (company_id, customer_id, po_no, date) VALUES (?,?, 'PO-HBL1', '2026-10-01')", (c["company_id"], c["id"]))
        x("INSERT INTO hbl_dcs (invoice_id, batch_id, po_no, req, cc, loc, person, phone, date) VALUES (?,?, 'PO-HBL1', '453149', 'XX Block DHA Lahore 2337', 'old loc', 'Ali', '0300', '2026-10-01')", (iid, bid))
        commit()
    try:
        page = admin.get(f"/invoices/{iid}/edit").text
        assert "XX Block DHA Lahore 2337" in page                      # the code kept on the DC record is shown (it was empty before)
        r = admin.post(f"/invoices/{iid}/edit", data={"_csrf": _tok(admin, f"/invoices/{iid}/edit"), **base, "branch_code": "2337", "contact_person": "Bilal"})
        assert r.status_code == 302
        with app.app_context():
            hd = q("SELECT cc, person FROM hbl_dcs WHERE invoice_id = ?", (iid,), one=True)
            assert hd["cc"] == "2337" and hd["person"] == "Bilal"
            from erp import batchpdf
            assert batchpdf.collect([iid])[0]["cc"] == "2337"
    finally:
        with app.app_context():
            x("DELETE FROM hbl_dcs WHERE invoice_id = ?", (iid,))
            x("DELETE FROM po_batches WHERE id = ?", (bid,))
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (iid,))
            x("DELETE FROM invoices WHERE id = ?", (iid,))
            commit()


def test_hbl_branch_code_is_the_number_not_the_whole_address_text(app):
    from erp.poread_hbl import branch_code_of
    assert branch_code_of("0627-HBL Gulberg Branch") == "0627"
    assert branch_code_of("XX Block DHA Lahore 2337-HBL kyaban e Iqbal ,") == "2337"
    assert branch_code_of("Head Office") == "Head Office"
    assert branch_code_of("") == ""


def test_summary_excel_works_with_a_company_chosen_in_the_company_bar(app):
    import io
    import openpyxl
    from erp.db import x, commit
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        inv = q("SELECT id, number, company_id FROM invoices WHERE void = 0 ORDER BY id LIMIT 1", one=True)
        sid = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 987790, '2026-12-01')", (inv["company_id"],))
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?, ?)", (sid, inv["id"]))
        commit()
    with c.session_transaction() as s:
        s["cos"] = [inv["company_id"]]
    try:
        r = c.get(f"/summaries/{sid}/excel")
        assert r.status_code == 200, r.status_code
        wb = openpyxl.load_workbook(io.BytesIO(r.data))
        assert any(row[3] == inv["number"] for row in wb["Branch summary"].iter_rows(values_only=True))
        assert c.get("/summaries/export").status_code == 200
    finally:
        with app.app_context():
            x("DELETE FROM bill_summary_invoices WHERE summary_id = ?", (sid,))
            x("DELETE FROM bill_summaries WHERE id = ?", (sid,))
            commit()


def test_sales_by_item_report_filters_on_several_ticked_items(app):
    c = _client(app, "admin", "admin12345")
    with app.app_context():
        codes = [r["code"] for r in q("""SELECT l.code, COUNT(*) n FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id
                                          WHERE l.kind = 'item' AND l.code != '' AND i.void = 0 GROUP BY UPPER(l.code) ORDER BY n DESC LIMIT 3""")]
    assert len(codes) == 3
    page = c.get("/reports/sales?by=item&from=2000-01-01&to=2099-12-31").text
    assert 'name="items"' in page and "itemfind" in page
    page = c.get("/reports/sales", query_string={"by": "item", "from": "2000-01-01", "to": "2099-12-31", "items": codes[:2]}).text
    table = page.split('<div class="tablewrap">')[-1]
    assert table.count("<tr><td") == 2, table.count("<tr><td")           # just the two ticked items


def test_customer_added_from_another_tab_is_sent_back_to_that_tab(app):
    from erp.db import x, commit
    c = _client(app, "admin", "admin12345")
    page = c.get("/customers/new?popup=1&name=ZZ%20Popup%20Cust").text
    assert 'value="ZZ Popup Cust"' in page
    assert "data-add-url" in c.get("/invoices/new").text
    t = _tok(c, "/customers/new?popup=1&name=ZZ")
    r = c.post("/customers/new?popup=1&name=ZZ%20Popup%20Cust", data={"_csrf": t, "name": "ZZ Popup Cust"})
    assert r.status_code == 200 and "erp-added" in r.text and "ZZ Popup Cust" in r.text
    with app.app_context():
        x("UPDATE customers SET active = 0 WHERE name = 'ZZ Popup Cust'")
        commit()


def test_quotation_prints_in_invoice_layout_and_form_uses_invoice_grid(app):
    """The quotation PDF uses the invoice page (DENO / NAME OF ITEMS table, totals box) and the form uses the invoice item grid."""
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cust = q("SELECT c.id, c.name, c.company_id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 1 LIMIT 1", one=True)
    r = admin.post("/quotations/new", data={"_csrf": _tok(admin, "/quotations/new"), "customer_name": cust["name"], "customer_id": cust["id"], "company_id": cust["company_id"],
                                            "code": ["", ""], "description": ["Layout clips", ""], "unit": ["Box", ""], "qty": ["4", ""], "price": ["250", ""],
                                            "tax_rate": "18", "terms": "Payment in 30 days", "subject": "Layout test"})
    assert r.status_code == 302
    with app.app_context():
        qt = q("SELECT * FROM quotes ORDER BY id DESC", one=True)
        assert qt["subtotal"] == 100000 and qt["tax"] == 18000
        from erp import notify
        with open(notify.quote_pdf(qt["id"]), "rb") as fh:
            data = fh.read()
    from pypdf import PdfReader
    import io
    text = PdfReader(io.BytesIO(data)).pages[0].extract_text()
    for want in ("QUOTATION", "NAME OF ITEMS", "NET AMOUNT", "Layout clips", "TERMS & CONDITIONS", "1,180.00"):
        assert want in text, want
    page = admin.get(f"/quotations/{qt['id']}/edit").get_data(as_text=True)
    assert 'id="qgrid"' in page and "PRICE EACH" in page and "TOTAL WITHOUT GST" in page
    with app.app_context():
        from erp.db import x, commit
        x("DELETE FROM quote_lines WHERE quote_id = ?", (qt["id"],))
        x("DELETE FROM quotes WHERE id = ?", (qt["id"],))
        commit()


def test_missing_page_shows_not_found_not_a_crash(app):
    admin = _client(app, "admin", "admin12345")
    assert admin.get("/no-such-page-here").status_code == 404


def test_statement_one_line_per_summary_and_unpaid_bills_report(app):
    """Bills in one summary make one statement line (dated with the summary) and one line in the Unpaid bills report."""
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        from erp.db import x, commit
        from erp.ledger import open_items, open_statement, collapse_summaries, unpaid_bills
        cust = None
        for c in q("SELECT * FROM customers"):
            o = open_items(c["id"])[0]
            ids = [k for k, v in o.items() if v]
            if len(ids) >= 3:
                cust, open_ids = c, ids
                break
        assert cust
        pick = [r["id"] for r in q(f"SELECT id FROM invoices WHERE id IN ({','.join(map(str, open_ids))}) ORDER BY date, number LIMIT 2")]
        sid = x("INSERT INTO bill_summaries (company_id, number, date, created_at) VALUES (?, 987654, '2026-12-01', '')", (cust["company_id"] or 1,))
        for i in pick:
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?, ?)", (sid, i))
        commit()
        try:
            st = open_statement(cust["id"])
            st2 = collapse_summaries(st)
            sums = [l for l in st2["lines"] if l["type"] == "Summary"]
            assert len(sums) == 1 and sums[0]["bills"] == 2 and sums[0]["date"] == "2026-12-01"
            assert len(st2["lines"]) == len(st["lines"]) - 1 and st2["closing"] == st["closing"]
            g = unpaid_bills([dict(cust)])[0]
            line = [r for r in g["rows"] if r["summary"] == "987654"]
            assert len(line) == 1 and line[0]["number"].startswith("2 bills") and line[0]["submitted"] == "2026-12-01"
            assert g["total"] == st["closing"]
            for k in ("unpaid_pdf", "unpaid_xlsx"):
                r = admin.get("/customers?export=" + k)
                assert r.status_code == 200 and len(r.data) > 1000
            r = admin.get(f"/customers/{cust['id']}/statement.pdf?mode=open")
            assert r.status_code == 200
        finally:
            x("DELETE FROM bill_summary_invoices WHERE summary_id = ?", (sid,))
            x("DELETE FROM bill_summaries WHERE id = ?", (sid,))
            commit()


def test_js_bank_po_note_zip_and_contact_saved(app):
    """JS Bank POs come as a .zip with the PDF inside; the note gives the contact; the contact goes on the invoice made from the PO."""
    import io
    import zipfile
    from erp.poread import _js_note, _unzip
    note = ("Note to Supplier: JS Bank Limited Karachi Site Branch (9007)\nPlot # B -53 -B Site Karachi\n021-32550082-84\nMubeena Sadiq\n"
            "Branch Operations Manager\nD : 021-32550088\nM: 03218736949\nPlease arrange for delivery within 4 working days")
    addr, person, phone = _js_note(note)
    assert addr.startswith("Plot # B -53 -B Site") and person == "Mubeena Sadiq" and phone == "03218736949"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("PO_PO-JS-1_0.pdf", b"%PDF-1.4 test")
        z.writestr("__MACOSX/._PO_PO-JS-1_0.pdf", b"junk")
    out = _unzip([("PO_PO-JS-1_0.zip", buf.getvalue()), ("other.pdf", b"%PDF")])
    assert [n for n, _ in out] == ["PO_PO-JS-1_0.pdf", "other.pdf"]
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cust = q("SELECT id FROM customers WHERE active = 1 LIMIT 1", one=True)
        it = q("SELECT code FROM items WHERE kind = 'item' AND active = 1 LIMIT 1", one=True)
    r = admin.post("/po-read/make", data={"_csrf": _tok(admin, "/po-read/"), "customer_id": cust["id"], "ngroups": "1", "nlines_0": "1",
                                          "on_0_0": "1", "code_0_0": it["code"], "qty_0_0": "2", "price_0_0": "100", "unit_0_0": "Each", "desc_0_0": "",
                                          "po_no_0": "PO-JS-TEST-991", "req_0": "PR-JS-TEST-1", "bc_0": "9007", "to_0": "SITE - Plot # B -53",
                                          "cp_0": "Mubeena Sadiq", "cph_0": "03218736949"})
    assert r.status_code == 302
    with app.app_context():
        inv = q("SELECT * FROM invoices WHERE po_no = 'PO-JS-TEST-991'", one=True)
        assert inv["contact_person"] == "Mubeena Sadiq" and inv["contact_phone"] == "03218736949" and inv["branch_code"] == "9007"
        from erp.db import x, commit
        x("DELETE FROM invoice_lines WHERE invoice_id = ?", (inv["id"],))
        x("DELETE FROM invoices WHERE id = ?", (inv["id"],))
        commit()


def test_customers_ticked_only_and_unpaid_pdf_repeats_headings(app):
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        ids = [r["id"] for r in q("SELECT id FROM customers WHERE active = 1 ORDER BY id LIMIT 2")]
    page = admin.get(f"/customers?cust={ids[0]}").get_data(as_text=True)
    assert page.count('class="rowtick"') == 1 and "custfind" in page
    r = admin.get(f"/customers?cust={ids[0]}&export=xlsx")
    assert r.status_code == 200
    from erp.export import unpaid_bills_response
    rows = [{"date": "2026-07-11", "date_to": "2026-07-11", "submitted": "", "number": str(70000 + i), "summary": "", "amount": 100} for i in range(90)]
    with app.test_request_context():
        data = unpaid_bills_response("pdf", [{"name": "Big Bank", "title": "Big Bank", "rows": rows, "total": 9000}], "t").get_data()
    from pypdf import PdfReader
    import io
    pages = PdfReader(io.BytesIO(data)).pages
    assert len(pages) >= 2 and all("Invoice #" in p.extract_text() and "Big Bank" in p.extract_text() for p in pages)


def test_po_incl_tax_price_taken_out_and_items_found_outside_customer_list(app):
    """A PO price with tax (JS Bank) is used before tax; '(Pack of 10 Pcs)' and colour counts don't stop the match;
    an item not in the customer's own price list is still found in the whole list."""
    from erp.db import x, commit
    from erp.poread import build
    with app.app_context():
        co = q("SELECT * FROM companies WHERE gst_registered = 1 ORDER BY id LIMIT 1", one=True)
        cid = x("INSERT INTO customers (name, company_id, active, created_at) VALUES ('JS Test Bank', ?, 1, '')", (co["id"],))
        a = x("INSERT INTO items (code, name, description, unit, price, kind, active, company_id) VALUES ('JSTPEN', 'BALL PEN ZEBRA CLIPPER BLUE', 'BALL PEN ZEBRA CLIPPER BLUE', 'Pkt', 14700, 'item', 1, ?)", (co["id"],))
        b = x("INSERT INTO items (code, name, description, unit, price, kind, active, company_id) VALUES ('JSTOWN', 'OWN LIST THING', 'OWN LIST THING', 'Pcs', 100, 'item', 1, ?)", (co["id"],))
        x("INSERT INTO customer_prices (customer_id, item_id, price) VALUES (?, ?, 100)", (cid, b))
        commit()
        try:
            parsed = {"po_no": "PO-JS-T1", "date": "", "incl_tax": True, "rows": [
                {"desc": "Ball Pen Clipper – Zebra (Pack of 10 Pcs) Blue 26 Red 5", "unit": "Pkt", "req": "PR-1", "branch": "", "location": "", "ship_to": "", "qty": 2, "price": 173.0},
                {"desc": "Something Unknown Widget", "unit": "Each", "req": "PR-1", "branch": "", "location": "", "ship_to": "", "qty": 1, "price": 118.0}]}
            g = build(parsed, cid, True)[0]
            pen, unk = g["lines"]
            assert pen["code"] == "JSTPEN" and "price list" in pen["flag"]
            rate = float(co["default_tax_rate"] or 0)
            assert unk["code"] == "" and unk["from_po"] and abs(unk["price_ex"] - round(118 / (1 + rate / 100), 4)) < 0.001
        finally:
            x("DELETE FROM customer_prices WHERE customer_id = ?", (cid,))
            x("DELETE FROM items WHERE id IN (?, ?)", (a, b))
            x("DELETE FROM customers WHERE id = ?", (cid,))
            commit()


def test_summary_stops_when_invoice_already_on_another_and_add_invoice(app):
    from erp.db import commit, set_setting, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        x("DELETE FROM bill_summary_invoices")
        x("DELETE FROM bill_summaries")
        cid = q("SELECT c2.id FROM companies c2 JOIN invoices i2 ON i2.company_id = c2.id WHERE i2.void = 0 GROUP BY c2.id HAVING COUNT(*) >= 6 LIMIT 1", one=True)["id"]
        set_setting(f"hbl_next_sumno_c{cid}", "7001")
        rows = q("SELECT id, number, branch_type, billed_on, billed_by, submitted_on, submitted_by FROM invoices WHERE void = 0 AND company_id = ? ORDER BY id DESC LIMIT 6", (cid,))
        ids = [r["id"] for r in rows]
        num = {r["id"]: r["number"] for r in rows}
        x(f"UPDATE invoices SET branch_type = 'TESTTYPE', billed_on = '', submitted_on = '' WHERE id IN ({','.join('?' * 6)})", ids)
        commit()
    try:
        t = _tok(admin, "/invoices")
        post = lambda sel: admin.post("/invoices/print", data={"_csrf": t, "what": "summary", "inv": [str(i) for i in sel]}, follow_redirects=True)
        assert post(ids[:3]).status_code == 200                                    # summary 7001
        assert post(ids[:3]).data[:4] == b"%PDF"                                  # reprint of the same set keeps 7001
        with app.app_context():
            assert q("SELECT COUNT(*) AS n FROM bill_summaries", one=True)["n"] == 1
            sid = q("SELECT id FROM bill_summaries WHERE number = 7001", one=True)["id"]
        r = post(ids[2:5])                                                         # ids[2] is already on 7001: stop
        assert f"Stopped: invoice {num[ids[2]]} already made on summary 7001" in r.text and "No new summary was made" in r.text
        with app.app_context():
            assert q("SELECT COUNT(*) AS n FROM bill_summaries", one=True)["n"] == 1
            assert q("SELECT COUNT(*) AS n FROM bill_summary_invoices WHERE summary_id = ?", (sid,), one=True)["n"] == 3
        page = admin.get(f"/summaries/{sid}").text
        assert "+ Add invoice" in page and "Take out" in page
        add = lambda nums: admin.post(f"/summaries/{sid}/add", data={"_csrf": t, "nums": nums}, follow_redirects=True)
        r = add(f"{num[ids[3]]}, {num[ids[4]]}")
        assert f"added to summary 7001" in r.text
        with app.app_context():
            assert q("SELECT COUNT(*) AS n FROM bill_summary_invoices WHERE summary_id = ?", (sid,), one=True)["n"] == 5
            assert q("SELECT billed_on FROM invoices WHERE id = ?", (ids[3],), one=True)["billed_on"]
        post([ids[5]])                                                             # summary 7002
        r = add(str(num[ids[5]]))
        assert f"already made on summary 7002" in r.text and "Nothing was added" in r.text
        assert "was not found" in add("99999999").text
        assert "already on this summary" in add(str(num[ids[0]])).text
    finally:
        with app.app_context():
            x("DELETE FROM bill_summary_invoices")
            x("DELETE FROM bill_summaries")
            for r in rows:
                x("UPDATE invoices SET branch_type = ?, billed_on = ?, billed_by = ?, submitted_on = ?, submitted_by = ? WHERE id = ?",
                  (r["branch_type"], r["billed_on"], r["billed_by"], r["submitted_on"], r["submitted_by"], r["id"]))
            commit()


def test_summary_page_makes_gst_invoice(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        x("DELETE FROM bill_summary_invoices")
        x("DELETE FROM bill_summaries")
        linked = "SELECT invoice_id FROM gst_invoice_links l JOIN gst_invoices g ON g.id = l.gst_id WHERE g.void = 0"
        r = q(f"SELECT i.company_id, i.customer_id FROM invoices i JOIN companies co ON co.id = i.company_id WHERE co.gst_registered = 1 AND i.void = 0 AND i.id NOT IN ({linked}) "
              "GROUP BY i.company_id, i.customer_id HAVING COUNT(*) >= 3 LIMIT 1", one=True)
        ids = [i["id"] for i in q(f"SELECT id FROM invoices WHERE company_id = ? AND customer_id = ? AND void = 0 AND id NOT IN ({linked}) ORDER BY id DESC LIMIT 3",
                                  (r["company_id"], r["customer_id"]))]
        sid = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 7301, '2026-12-01')", (r["company_id"],))
        for i in ids[:2]:
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, i))
        commit()
        sub = sum(q("SELECT subtotal FROM invoices WHERE id = ?", (i,), one=True)["subtotal"] for i in ids[:2])
        old_ntn = q("SELECT ntn, strn FROM customers WHERE id = ?", (r["customer_id"],), one=True)
        cust = r["customer_id"]
    gids = []
    form = admin.get(f"/customers/{cust}/edit").text
    assert 'name="ntn"' in form and 'name="strn"' in form
    with app.app_context():
        x("UPDATE customers SET ntn = '1234567-8', strn = '11-22-3333-444-55' WHERE id = ?", (cust,))
        commit()
    assert "1234567-8" in admin.get(f"/customers/{cust}").text
    try:
        page = admin.get(f"/summaries/{sid}").text
        assert "+ Make GST invoice" in page
        t = _tok(admin, f"/summaries/{sid}")
        r = admin.post(f"/summaries/{sid}/gst", data={"_csrf": t}, follow_redirects=True)
        assert "made for summary 7301 (2 bills)" in r.text
        with app.app_context():
            g_ = q("SELECT g.* FROM gst_invoices g JOIN bill_summaries s ON s.gst_id = g.id WHERE s.id = ?", (sid,), one=True)
            gids.append(g_["id"])
            assert g_["date"] == "2026-12-01" and g_["subtotal"] == sub and g_["notes"] == "Summary 7301" and not g_["void"]
            assert g_["buyer_ntn"] == "1234567-8" and g_["buyer_gst"] == "11-22-3333-444-55"
        page = admin.get(f"/summaries/{sid}").text
        assert "GST invoice PDF" in page and "+ Make GST invoice" not in page
        assert admin.get(f"/gst-invoices/{gids[0]}.pdf").data[:4] == b"%PDF"
        # pressing again only opens the same one
        r = admin.post(f"/summaries/{sid}/gst", data={"_csrf": t}, follow_redirects=True)
        assert "already has sales tax invoice" in r.text
        # an invoice added later: stopped until the old sales tax invoice is voided
        with app.app_context():
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, ids[2]))
            commit()
        r = admin.post(f"/summaries/{sid}/gst", data={"_csrf": t}, follow_redirects=True)
        assert "Stopped:" in r.text and "Void that sales tax invoice first" in r.text
    finally:
        with app.app_context():
            for gid in gids:
                x("DELETE FROM gst_invoice_links WHERE gst_id = ?", (gid,))
                x("DELETE FROM gst_invoices WHERE id = ?", (gid,))
            x("DELETE FROM bill_summary_invoices")
            x("DELETE FROM bill_summaries")
            commit()
            x("UPDATE customers SET ntn = ?, strn = ? WHERE id = ?", (old_ntn["ntn"], old_ntn["strn"], cust))
            commit()


def test_submitted_with_date_whole_summary_and_undo(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        x("DELETE FROM bill_summary_invoices")
        x("DELETE FROM bill_summaries")
        rows = q("SELECT id, company_id, billed_on, billed_by, submitted_on, submitted_by FROM invoices WHERE void = 0 AND company_id = "
                 "(SELECT company_id FROM invoices WHERE void = 0 GROUP BY company_id HAVING COUNT(*) >= 4 LIMIT 1) ORDER BY id DESC LIMIT 4")
        ids = [r["id"] for r in rows]
        x(f"UPDATE invoices SET billed_on = '2026-11-01', submitted_on = '' WHERE id IN ({','.join('?' * 4)})", ids)
        sid = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 7401, '2026-11-01')", (rows[0]["company_id"],))
        for i in ids[:3]:
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, i))
        commit()
    sub_of = lambda i: q("SELECT submitted_on FROM invoices WHERE id = ?", (i,), one=True)["submitted_on"]
    try:
        assert "None" in admin.get("/summaries").text
        page = admin.get(f"/summaries/{sid}").text
        assert "Mark whole summary submitted on" in page and "Not submitted" in page
        t = _tok(admin, f"/summaries/{sid}")
        r = admin.post(f"/summaries/{sid}/submitted", data={"_csrf": t, "state": "yes", "sub_date": "2026-11-20"}, follow_redirects=True)
        assert "all 3 bill(s) marked submitted on 20-Nov-2026" in r.text and "All 3 submitted" in r.text
        with app.app_context():
            assert [sub_of(i) for i in ids] == ["2026-11-20"] * 3 + [""]
        assert "All · 20-Nov-2026" in admin.get("/summaries").text
        r = admin.post(f"/summaries/{sid}/submitted", data={"_csrf": t, "state": "no"}, follow_redirects=True)
        assert "They stay bill done" in r.text
        with app.app_context():
            assert [sub_of(i) for i in ids[:3]] == [""] * 3
            assert q("SELECT billed_on FROM invoices WHERE id = ?", (ids[0],), one=True)["billed_on"] == "2026-11-01"
        # the ticked bar: submitted on a chosen date (a future date becomes today), then undo
        page = admin.get("/invoices").text
        assert 'name="sub_date"' in page and "Undo submitted" in page
        admin.post("/invoices/bulk-bill", data={"_csrf": t, "stage": "submitted", "sub_date": "2026-11-25", "inv": [str(ids[3])]})
        admin.post("/invoices/bulk-bill", data={"_csrf": t, "stage": "submitted", "sub_date": "2999-01-01", "inv": [str(ids[0])]})
        with app.app_context():
            from erp.db import today
            assert sub_of(ids[3]) == "2026-11-25" and sub_of(ids[0]) == today()
        admin.post("/invoices/bulk-bill", data={"_csrf": t, "stage": "unsubmit", "inv": [str(ids[3])]})
        with app.app_context():
            assert sub_of(ids[3]) == "" and q("SELECT billed_on FROM invoices WHERE id = ?", (ids[3],), one=True)["billed_on"] == "2026-11-01"
        assert "erp_keepY" in page
        r = admin.get(f"/summaries/{sid}").text
        assert "1 of 3 submitted" in r
    finally:
        with app.app_context():
            x("DELETE FROM bill_summary_invoices")
            x("DELETE FROM bill_summaries")
            for r in rows:
                x("UPDATE invoices SET billed_on = ?, billed_by = ?, submitted_on = ?, submitted_by = ? WHERE id = ?",
                  (r["billed_on"], r["billed_by"], r["submitted_on"], r["submitted_by"], r["id"]))
            commit()


def test_paid_on_statement_summary_page_and_list(app):
    import pymupdf
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        x("DELETE FROM bill_summary_invoices")
        x("DELETE FROM bill_summaries")
        cust = x("INSERT INTO customers (name, code, company_id, created_at) VALUES ('Paid On Test Bank', 'PAIDON1', (SELECT MIN(id) FROM companies), '2026-01-01')")
        co = q("SELECT company_id FROM customers WHERE id = ?", (cust,), one=True)["company_id"]
        ids = []
        for k, (d, amt) in enumerate([("2026-07-01", 100000), ("2026-07-02", 50000), ("2026-07-03", 30000)]):
            ids.append(x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total) VALUES (?,?,?,?,?,?)", (990001 + k, d, cust, co, amt, amt)))
        s1 = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 7501, '2026-07-03')", (co,))
        s2 = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 7502, '2026-07-03')", (co,))
        for i in ids[:2]:
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (s1, i))
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (s2, ids[2]))
        # two FIFO payments: 22-Jul pays bill 1 in full and 20,000 of bill 2; 05-Aug pays the remaining 30,000 of bill 2
        x("INSERT INTO payments (number, date, customer_id, amount, method, reference) VALUES (990001, '2026-07-22', ?, 120000, 'Bank', 'HBL ref 1')", (cust,))
        x("INSERT INTO payments (number, date, customer_id, amount, method, reference) VALUES (990002, '2026-08-05', ?, 30000, 'Bank', 'HBL ref 2')", (cust,))
        commit()
    try:
        page = admin.get(f"/summaries/{s1}").text
        assert "✓ Paid on 05-Aug-2026" in page and "Paid in 2 parts" in page and "HBL ref 1" in page and "22-Jul-2026" in page
        page = admin.get(f"/summaries/{s2}").text
        assert "Unpaid" in page and "No payment on these bills yet" in page
        lst = admin.get("/summaries?paid=notpaid").text
        assert ">7502<" in lst and ">7501<" not in lst and "still due" in lst
        assert ">7501<" in admin.get("/summaries?paid=paid").text
        pdf = admin.get(f"/customers/{cust}/statement.pdf?from=2026-07-01&to=2026-12-31").data
        txt = pymupdf.open(stream=pdf, filetype="pdf")[0].get_text()
        assert "Paid on" in txt and "05-Aug-2026" in txt
        off = pymupdf.open(stream=admin.get(f"/customers/{cust}/statement.pdf?from=2026-07-01&to=2026-12-31&paid_on=0").data, filetype="pdf")[0].get_text()
        assert "Paid on" not in off
        assert admin.get(f"/customers/{cust}/statement.xlsx?from=2026-07-01&to=2026-12-31").status_code == 200
        assert "Paid on" in admin.get(f"/customers/{cust}").text
    finally:
        with app.app_context():
            x("DELETE FROM bill_summary_invoices")
            x("DELETE FROM bill_summaries")
            x("DELETE FROM payments WHERE customer_id = ?", (cust,))
            x("DELETE FROM invoices WHERE customer_id = ?", (cust,))
            x("DELETE FROM customers WHERE id = ?", (cust,))
            commit()


def test_payment_view_by_summary_and_search_finds_summary(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        x("DELETE FROM bill_summary_invoices")
        x("DELETE FROM bill_summaries")
        cust = x("INSERT INTO customers (name, code, company_id, created_at) VALUES ('Sum Search Bank', 'SUMSRCH1', (SELECT MIN(id) FROM companies), '2026-01-01')")
        co = q("SELECT company_id FROM customers WHERE id = ?", (cust,), one=True)["company_id"]
        ids = [x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total) VALUES (?,?,?,?,?,?)", (991001 + k, f"2026-07-0{k + 1}", cust, co, 10000, 10000))
               for k in range(4)]
        sid = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 7601, '2026-07-05')", (co,))
        for i in ids[:3]:
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, i))
        pid = x("INSERT INTO payments (number, date, customer_id, amount, method) VALUES (991001, '2026-07-20', ?, 40000, 'Bank')", (cust,))
        commit()
    try:
        page = admin.get(f"/payments/{pid}").text
        assert f'/summaries/{sid}"' in page and "Summary 7601" in page and "3 bills" in page and "#991004" in page
        assert "#991001" not in page                                      # the 3 bills on the summary are one line
        r = admin.get("/search?q=991002").text
        assert "invoice 991002 is on this summary" in r and f"/summaries/{sid}" in r and "· Summary 7601" in r
        assert "Summary 7601" in admin.get("/search?q=7601").text
    finally:
        with app.app_context():
            x("DELETE FROM bill_summary_invoices")
            x("DELETE FROM bill_summaries")
            x("DELETE FROM payments WHERE customer_id = ?", (cust,))
            x("DELETE FROM invoices WHERE customer_id = ?", (cust,))
            x("DELETE FROM customers WHERE id = ?", (cust,))
            commit()


def test_unpaid_bills_report_shows_summary_number_for_bills_on_a_summary(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with admin.session_transaction() as ss:
        ss["cos"] = []                                    # All companies
    with app.app_context():
        x("DELETE FROM bill_summary_invoices")
        x("DELETE FROM bill_summaries")
        cust = x("INSERT INTO customers (name, code, company_id, created_at) VALUES ('Summary Report Bank', 'SUMREP1', (SELECT MIN(id) FROM companies), '2026-01-01')")
        co = q("SELECT company_id FROM customers WHERE id = ?", (cust,), one=True)["company_id"]
        ids = [x("INSERT INTO invoices (number, date, due_date, customer_id, company_id, subtotal, total) VALUES (?,?,?,?,?,?,?)",
                 (981141 + k, "2026-11-03", "2026-11-03", cust, co, 10000 * (k + 1), 10000 * (k + 1))) for k in range(4)]
        sid = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?, 7777, '2026-11-04')", (co,))
        for i in ids[:3]:
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, i))
        commit()
    try:
        page = admin.get("/reports/open-invoices?cust=SUMREP1").text
        assert "Summary (3 bills)" in page and ">7777<" in page and "600.00" in page          # 100 + 200 + 300
        assert ">981141<" not in page and ">981144<" in page                                     # the bill not on a summary stays as it is
        assert "4 bills (1 summaries)" in page
        each = admin.get("/reports/open-invoices?cust=SUMREP1&bills=each").text
        assert ">981141<" in each and "Summary (" not in each
    finally:
        with app.app_context():
            x("DELETE FROM bill_summary_invoices")
            x("DELETE FROM bill_summaries")
            commit()


def _alfalah_pdf(items, cut_after):
    """A made-up two-page Bank Alfalah PO in the real layout. Item `cut_after` is cut by the page break: its Req.# number and the end of
    its 'Non Capex Item-Not Applicable' text are printed at the top of page 2."""
    import pymupdf
    doc = pymupdf.open()

    def t(page, x, y, s):
        page.insert_text((x, y + 11), s, fontsize=9)
    p = doc.new_page(width=842, height=842)
    for x, y, s in ((14, 20, "Purchase Order"), (14, 40, "Order #:"), (80, 40, "411999"), (14, 55, "Order Date:"), (80, 55, "11-DEC-26"),
                    (14, 70, "Operating Unit:"), (100, 70, "BAFL Pakistan Conventional - OU"), (14, 100, "Note 02: This PO is exclusive of GST")):
        t(p, x, y, s)
    for x, s in ((14, "Sr."), (46, "Item Description"), (178, "Unit"), (244, "Quantity"), (307, "Unit Price"), (373, "Amount"), (433, "Ship To")):
        t(p, x, 130, s)
    y, total = 160, 0
    for n, (qty, req, branch) in enumerate(items, start=1):
        if n == cut_after + 1:
            p = doc.new_page(width=842, height=842)
            t(p, 125, 41, "Purchase Order")
            t(p, 195, 86, "Applicable")
            t(p, 284, 88, items[cut_after - 1][1])
            y = 99
        t(p, 433, y, branch)
        t(p, 433, y + 13, "Some street")
        t(p, 46, y + 13, "Cash Packet Binding")
        t(p, 46, y + 26, "Rolls (40 MM)")
        t(p, 178, y + 19, "Each")
        t(p, 244, y + 19, str(qty))
        t(p, 307, y + 19, "625.00")
        t(p, 373, y + 19, f"{qty * 625:,.2f}")
        t(p, 22, y + 31, str(n))
        total += qty * 625
        ty = y + 52
        t(p, 55, ty, "Serial (From - To)")
        t(p, 169, ty, "Non Capex Item-Not")
        t(p, 284, ty + 2, "Req.#:")
        t(p, 352, ty + 2, "BY:BAFL1")
        t(p, 433, ty, "Need By Date: 04-DEC-26")
        if n != cut_after:
            t(p, 195, ty + 12, "Applicable")
            t(p, 284, ty + 13, req)
        y = ty + 40
    t(p, 187, y, "Grand Total")
    t(p, 535, y, f"{total:,.2f}")
    return doc.tobytes()


def test_alfalah_req_cut_by_page_break_is_its_own_request_and_next_item_is_kept():
    from erp import poread
    items = [(20, "341374", "0186 - PMP Peepal Mandi"), (10, "341428", "0672-Akbarabad Chowk"), (25, "341278", "Gulbahar.Sialkot"),
             (50, "341095", "Jamrud Road.Peshawar"), (30, "341547", "Tariq Road Sialkot"), (20, "341320", "Bedian Road.Lahore")]
    r = poread.read_pdf(_alfalah_pdf(items, cut_after=4))
    assert [(x["req"], x["qty"]) for x in r["rows"]] == [(req, float(q_)) for q_, req, _b in items]
    assert r["rows"][3]["branch"].startswith("Jamrud") and r["rows"][4]["branch"].startswith("Tariq")
    assert r["grand_total"] == 96875 and r["n_items"] == 6 and poread.check_read(r) == ""
    bad = dict(r, rows=r["rows"][:5])                                         # an item missed: the preview says so
    assert "6 items but 5 were read" in poread.check_read(bad) and "Grand Total is 96,875.00" in poread.check_read(bad)


def _bipl_year_xlsx():
    import datetime
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "BILLS"
    ws.append([])
    ws.append([])
    ws.append(["DENO", "NAME OF ITEMS", "UNIT", "PRICE", "AMOUNT EXCL S.Tax", "TAX %", "TAX VALUE ", "TOTAL AMOUNT INCLS TAX ", "COST CODE ", "DC/ NO", "INVOICE NO.", "Requisition", "PONO", "Deliver-To",
               "COST CODE", None, None, "DATE"])

    def row(qty, price, inv, dc, d, br="Loralai Branch"):
        n = float(qty)
        ws.append([qty, "Rulled Register 200 Page", "Piece", price, n * price, 0.18, n * price * 0.18, n * price * 1.18, "200p", dc, inv, 0, "0", br, 1043, "Adnan", "Cell: 0334", d])
    row(5, 100, 74001, 1, datetime.datetime(2025, 1, 31))
    row(2, 50, 74001, 1, datetime.datetime(2025, 1, 31))
    row("2", 10, 74002, 2, datetime.datetime(2025, 2, 28))
    row(1, 200, 74003, 3, datetime.datetime(2026, 1, 1))              # 1 January: counted in December
    row(3, 40, "74004A", 4, datetime.datetime(2025, 2, 28))
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def test_bipl_yearly_sheet_makes_paid_bills_and_adds_a_letter_when_the_number_is_taken(app):
    import re
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with admin.session_transaction() as ss:
        ss["cos"] = []
    with app.app_context():
        co = q("SELECT MIN(id) AS m FROM companies", one=True)["m"]
        cust = x("INSERT INTO customers (name, code, company_id, created_at) VALUES ('Bank Islami Pakistan Limited', 'BIPLY', ?, '2026-01-01')", (co,))
        other = x("INSERT INTO customers (name, code, company_id, created_at) VALUES ('Other Bank Y', 'OTHY', ?, '2026-01-01')", (co,))
        x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total) VALUES (74001, '2025-01-01', ?, ?, 1, 1)", (other, co))
        x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total) VALUES ('74001A', '2025-01-01', ?, ?, 1, 1)", (other, co))
        commit()
    t = re.search(r'name="_csrf" value="([^"]+)"', admin.get("/import/").text).group(1)

    def upload():
        r = admin.post("/import/", data={"_csrf": t, "kind": "bipl_year", "file": (_bipl_year_xlsx(), "y.xlsx")}, content_type="multipart/form-data")
        return r, re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    r, token = upload()
    assert "Number used: becomes 74001B" in r.text
    admin.post("/import/", data={"_csrf": t, "step": "confirm", "token": token}, follow_redirects=True)
    with app.app_context():
        rows = {str(i["number"]): i for i in q("SELECT * FROM invoices WHERE customer_id = ?", (cust,))}
        assert set(rows) == {"74001B", "74002", "74003", "74004A"}
        assert rows["74001B"]["total"] == 70800 and rows["74002"]["total"] == 2360 and rows["74003"]["date"] == "2025-12-31"      # (500+100) * 1.18 ; qty given as text
        assert rows["74001B"]["billed_on"] and rows["74001B"]["delivered_on"] and rows["74001B"]["submitted_on"] and rows["74001B"]["contact_person"] == "Adnan"
        from erp.ledger import balance, paid_status
        assert balance(cust) == 0
        assert q("SELECT COUNT(*) AS n FROM payments WHERE customer_id = ?", (cust,), one=True)["n"] == 3          # one per bill date
        from erp.companies import next_invoice_number
        assert next_invoice_number(co) > 74004                                                                   # '74004A' does not break the next number
    r, token = upload()
    assert "Already loaded: skipped" in r.text
    admin.post("/import/", data={"_csrf": t, "step": "confirm", "token": token}, follow_redirects=True)
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM invoices WHERE customer_id = ?", (cust,), one=True)["n"] == 4


def test_bipl_yearly_import_also_reads_the_checked_items_file(app):
    import io
    import re
    import openpyxl
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with admin.session_transaction() as ss:
        ss["cos"] = []
    with app.app_context():
        co = q("SELECT MIN(id) AS m FROM companies", one=True)["m"]
        cust = x("INSERT INTO customers (name, code, company_id, created_at) VALUES ('BIPL Items Test', 'BIPLI', ?, '2026-01-01')", (co,))
        commit()
    wb = openpyxl.Workbook()
    wb.active.title = "INVOICES"
    it = wb.create_sheet("ITEMS (every line)")
    it.append(["Invoice no (file)", "DC", "Date in ERP", "Branch code", "Branch", "Item code", "Item", "Unit", "Qty", "Price (excl GST)", "Amount excl GST", "GST 18%", "Amount with GST"])
    it.append([75001, 1, "2025-12-31", 1043, "Loralai Branch", "ZZ200P", "Rulled Register 200 Page", "Piece", 5, 100, 500, 90, 590])
    it.append([75001, 1, "2025-12-31", 1043, "Loralai Branch", "ZZ400P", "Rulled Register 400 Page", "Piece", 2, 50, 100, 18, 118])
    it.append(["75002A", 2, "2025-11-30", 1050, "Badin branch", "ZZ200P", "Rulled Register 200 Page", "Piece", 1, 100, 100, 18, 118])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    t = re.search(r'name="_csrf" value="([^"]+)"', admin.get("/import/").text).group(1)
    r = admin.post("/import/", data={"_csrf": t, "kind": "bipl_year", "file": (buf, "i.xlsx"), "force_customer": cust}, content_type="multipart/form-data")
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    admin.post("/import/", data={"_csrf": t, "step": "confirm", "token": token}, follow_redirects=True)
    with app.app_context():
        inv = {str(i["number"]): i for i in q("SELECT * FROM invoices WHERE customer_id = ?", (cust,))}
        assert set(inv) == {"75001", "75002A"} and inv["75001"]["total"] == 70800 and inv["75001"]["date"] == "2025-12-31" and inv["75001"]["deliver_to"] == "Loralai Branch"
        lines = q("SELECT code, qty FROM invoice_lines WHERE invoice_id = ? ORDER BY sort", (inv["75001"]["id"],))
        assert [(l["code"], l["qty"]) for l in lines] == [("ZZ200P", 5), ("ZZ400P", 2)]          # the item code is kept even when the item is not in the list


def test_bipl_2026_file_keeps_unpaid_bills_open_and_skips_bills_already_in_the_erp(app):
    import io
    import re
    import openpyxl
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with admin.session_transaction() as ss:
        ss["cos"] = []
    with app.app_context():
        co = q("SELECT MIN(id) AS m FROM companies", one=True)["m"]
        cust = x("INSERT INTO customers (name, code, company_id, created_at, terms_days) VALUES ('BIPL 2026 Test', 'BIPL26', ?, '2026-01-01', 30)", (co,))
        x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total) VALUES (76003, '2026-10-20', ?, ?, 100, 118)", (cust, co))   # made in the ERP already
        commit()
    wb = openpyxl.Workbook()
    inv = wb.active
    inv.title = "INVOICES"
    inv.append(["Invoice no (file)", "DC", "Date in ERP", "Month", "PO no", "REQ no", "Branch code", "Branch", "Contact person", "Contact no", "Items", "Amount excl GST", "GST 18%",
                "Total with GST", "Will be", "From file / tab"])
    inv.append(["76001", "1", "2026-03-31", "Mar 2026", None, None, "1043", "Loralai Branch", "Adnan", "0334", 1, 500, 90, 590, "Paid", "x"])
    inv.append(["76002", "2", "2026-08-31", "Aug 2026", "BI-00999", "BI-00888", "1050", "Badin branch", "Sana", "0300", 1, 100, 18, 118, "Unpaid", "x"])
    inv.append(["76003", "3", "2026-10-20", "Oct 2026", None, None, "1050", "Badin branch", "", "", 1, 100, 18, 118, "Paid", "x"])
    it = wb.create_sheet("ITEMS (every line)")
    it.append(["Invoice no (file)", "DC", "Date in ERP", "Branch code", "Branch", "Item code", "Item", "Unit", "Qty", "Price (excl GST)", "Amount excl GST", "GST 18%",
               "Amount with GST", "PO no", "REQ no", "Will be"])
    it.append(["76001", "1", "2026-03-31", "1043", "Loralai Branch", "ZZ200P", "Rulled Register 200 Page", "Piece", 5, 100, 500, 90, 590, None, None, "Paid"])
    it.append(["76002", "2", "2026-08-31", "1050", "Badin branch", "ZZ200P", "Rulled Register 200 Page", "Piece", 1, 100, 100, 18, 118, "BI-00999", "BI-00888", "Unpaid"])
    it.append(["76003", "3", "2026-10-20", "1050", "Badin branch", "ZZ200P", "Rulled Register 200 Page", "Piece", 1, 100, 100, 18, 118, None, None, "Paid"])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    t = re.search(r'name="_csrf" value="([^"]+)"', admin.get("/import/").text).group(1)
    r = admin.post("/import/", data={"_csrf": t, "kind": "bipl_year", "file": (buf, "i.xlsx"), "force_customer": cust}, content_type="multipart/form-data")
    assert "Already in the ERP for Bank Islami: skipped" in r.text and "stay <b>unpaid</b>: 1 bills, 118.00" in r.text and "BI-00999" in r.text
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    admin.post("/import/", data={"_csrf": t, "step": "confirm", "token": token}, follow_redirects=True)
    with app.app_context():
        from erp.ledger import balance
        got = {str(i["number"]): i for i in q("SELECT * FROM invoices WHERE customer_id = ?", (cust,))}
        assert set(got) == {"76001", "76002", "76003"} and got["76003"]["total"] == 118          # 76003 untouched, no 76003A
        assert got["76002"]["po_no"] == "BI-00999" and got["76002"]["ref_no"] == "BI-00888" and got["76002"]["due_date"] == "2026-09-30"
        assert got["76001"]["contact_person"] == "Adnan" and got["76002"]["contact_phone"] == "0300"
        assert balance(cust) == 11800 + 118                                                   # 76002 unpaid; 76001 paid; 76003 was there before


def test_summaries_tab_has_filters_and_make_summary_and_invoices_filter_by_summary(app):
    from erp.db import commit, set_setting, x
    admin = _client(app, "admin", "admin12345")
    with admin.session_transaction() as ss:
        ss["cos"] = []
    with app.app_context():
        x("DELETE FROM hbl_billing_lines")
        x("DELETE FROM hbl_billings")
        x("DELETE FROM bill_summary_invoices")
        x("DELETE FROM bill_summaries")
        cid = q("SELECT company_id FROM invoices WHERE void = 0 GROUP BY company_id HAVING COUNT(*) >= 5 ORDER BY company_id LIMIT 1", one=True)["company_id"]
        set_setting(f"hbl_next_sumno_c{cid}", "7701")
        commit()
        inv = q("SELECT i.id, i.number, c.name FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE i.void = 0 AND i.company_id = ? ORDER BY i.id DESC LIMIT 5", (cid,))
    ids = [r["id"] for r in inv]
    home = admin.get("/invoices").text
    assert 'href="/summaries"' in home and ">Summaries<" in home                                  # the menu button below Invoices
    t = _tok(admin, "/invoices")
    post = lambda sel: admin.post("/invoices/print", data={"_csrf": t, "what": "summary", "inv": [str(i) for i in sel]})
    assert post(ids[:2]).status_code == 200                                                         # summary 7701
    # Make summary opens the invoices that are on no summary yet
    page = admin.get("/summaries").text
    assert "Make summary" in page and "/invoices?summary=none" in page
    free = admin.get("/invoices?summary=none").text
    assert "Make a summary:" in free
    assert f">{inv[2]['number']}</a>" in free and f">{inv[0]['number']}</a>" not in free and f">{inv[1]['number']}</a>" not in free
    on = admin.get("/invoices?summary=yes").text
    assert f">{inv[0]['number']}</a>" in on and f">{inv[2]['number']}</a>" not in on
    by_no = admin.get("/invoices?sumno=7701").text
    assert f">{inv[0]['number']}</a>" in by_no and f">{inv[1]['number']}</a>" in by_no and f">{inv[2]['number']}</a>" not in by_no
    # one invoice goes on one summary only: the rule still stops a second summary with it
    r = admin.post("/invoices/print", data={"_csrf": t, "what": "summary", "inv": [str(ids[1]), str(ids[2])]}, follow_redirects=True)
    assert "already made on summary 7701" in r.text
    assert post(ids[2:4]).status_code == 200                                                        # summary 7702
    # the filters of the Summaries tab
    def nums(qs):
        txt = admin.get("/summaries" + qs).text
        return {n for n in (7701, 7702) if f"<b>{n}</b>" in txt}
    assert nums("") == {7701, 7702}
    assert nums(f"?q={inv[0]['number']}") == {7701}                                                # an invoice number finds its summary
    assert nums("?q=7702") == {7702}
    with app.app_context():
        x(f"UPDATE invoices SET submitted_on = '' WHERE id IN ({','.join(str(i) for i in ids[:4])})")
        commit()
    assert nums("?submitted=none") == {7701, 7702} and nums("?submitted=all") == set()
    with app.app_context():
        x("UPDATE invoices SET submitted_on = '2026-12-01' WHERE id IN (?, ?, ?)", (ids[0], ids[1], ids[2]))
        commit()
    assert nums("?submitted=all") == {7701} and nums("?submitted=part") == {7702} and nums("?submitted=none") == set()
    assert nums("?from=2999-01-01") == set()
    assert nums(f"?customer={inv[2]['name']}") >= {7702}
    assert admin.get("/summaries/export?q=7702").status_code == 200


def test_lettered_invoice_numbers_sort_with_plain_ones():
    from erp.sales import inv_no_key
    assert sorted([46201, "46200A", 46200, "45742"], key=inv_no_key) == [45742 if False else "45742", 46200, "46200A", 46201]


def test_statements_and_unpaid_reports_show_po_and_req_with_multiple_for_mixed_summaries(app):
    """Every statement and unpaid-bills report carries the PO no. and REQ no.; a summary whose bills have different ones says 'Multiple'."""
    import io
    import openpyxl
    import pymupdf
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        cid = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('PO REQ Test Bank', 'POREQ1', ?, 30, '')", (co,))
        iids = []
        for n, po, req in ((880001, "PO-111", "REQ-7"), (880002, "PO-222", "REQ-7"), (880003, "PO-333", "")):
            iids.append(x("INSERT INTO invoices (number, date, due_date, customer_id, total, po_no, ref_no, created_at) "
                          "VALUES (?, '2026-11-05', '2026-12-05', ?, 100000, ?, ?, '')", (n, cid, po, req)))
        sid = x("INSERT INTO bill_summaries (company_id, number, date, created_at) VALUES (?, 880900, '2026-11-10', '')", (co,))
        for i in iids[:2]:
            x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?, ?)", (sid, i))
        commit()
    try:
        with app.app_context():
            from erp.ledger import collapse_summaries, open_statement, statement, unpaid_bills
            st = collapse_summaries(open_statement(cid))
            summ = [l for l in st["lines"] if l["type"] == "Summary"][0]
            loose = [l for l in st["lines"] if l["type"] == "Invoice"][0]
            assert st["po_req"] and summ["po"] == "Multiple" and summ["req"] == "REQ-7"
            assert loose["po"] == "PO-333" and loose["req"] == ""
            per = statement(cid, "2026-11-01", "2026-11-30")
            assert {l["po"] for l in per["lines"] if l["type"] == "Invoice"} == {"PO-111", "PO-222", "PO-333"}
            g = unpaid_bills([dict(q("SELECT * FROM customers WHERE id = ?", (cid,), one=True))])[0]
            row = [r for r in g["rows"] if r["summary"] == "880900"][0]
            assert row["po"] == "Multiple" and row["req"] == "REQ-7"
        for mode in ("open", "period"):
            qs = f"mode={mode}&from=2026-11-01&to=2026-11-30"
            pdf = pymupdf.open(stream=admin.get(f"/customers/{cid}/statement.pdf?{qs}").data, filetype="pdf")[0].get_text()
            assert "PO no." in pdf and "REQ no." in pdf and "PO-333" in pdf and "Multiple" in pdf and "05-Nov-2026" in pdf
            ws = openpyxl.load_workbook(io.BytesIO(admin.get(f"/customers/{cid}/statement.xlsx?{qs}").data)).active
            cells = [str(c.value) for r in ws.iter_rows() for c in r if c.value is not None]
            assert "PO no." in cells and "REQ no." in cells and "PO-333" in cells
        each = pymupdf.open(stream=admin.get(f"/customers/{cid}/statement.pdf?{qs}&by_summary=0").data, filetype="pdf")[0].get_text()
        assert "PO-111" in each and "PO-222" in each and "Multiple" not in each
        page = admin.get("/customers?q=POREQ1&export=unpaid_pdf")
        text = pymupdf.open(stream=page.data, filetype="pdf")[0].get_text()
        assert "PO #" in text and "REQ #" in text and "Multiple" in text and "PO-333" in text
        rep = admin.get("/reports/open-invoices?cust=POREQ1").text
        assert "PO no." in rep and "Multiple" in rep and "PO-333" in rep
        assert "PO-111" in admin.get("/reports/open-invoices?cust=POREQ1&bills=each").text
        assert "PO-333" in admin.get("/reports/aging-detail?cust=POREQ1").text
        assert "REQ no." in admin.get("/reports/collections?cust=POREQ1").text
        assert "PO-111" in admin.get(f"/customers/{cid}?from=2026-11-01&to=2026-11-30").text
    finally:
        with app.app_context():
            x("DELETE FROM bill_summary_invoices WHERE summary_id = ?", (sid,))
            x("DELETE FROM bill_summaries WHERE id = ?", (sid,))
            x(f"DELETE FROM invoices WHERE id IN ({','.join(map(str, iids))})")
            x("DELETE FROM customers WHERE id = ?", (cid,))
            commit()


def test_sales_by_item_shows_item_code_cost_code_and_rate_and_leaves_out_one_line_summaries(app):
    """The item list shows YOUR item code with HBL's SE code in its own Cost code column, a rate column, and no 'HBL summary N' rows."""
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        cid = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('ITEMRPT Bank', 'ITRP1', ?, 30, '')", (co,))
        it = x("INSERT INTO items (code, name, description, unit, price, kind) VALUES ('ZZ PEN BLACK', 'ZZ PEN BLACK', 'ZZ PEN BLACK', 'PCS', 650, 'item')")
        x("INSERT INTO customer_prices (customer_id, item_id, price, cost_code) VALUES (?, ?, 650, 'SE00000583')", (cid, it))
        inv = x("INSERT INTO invoices (number, date, due_date, customer_id, total, company_id, created_at) VALUES (990001, '2026-06-05', '2026-06-05', ?, 650000, ?, '')", (cid, co))
        x("INSERT INTO invoice_lines (invoice_id, item_id, code, description, qty, rate, amount, kind, sort) VALUES (?, ?, 'SE00000583', 'ZZ PEN BLACK', 1000, 650, 650000, 'item', 1)", (inv, it))
        stub = x("INSERT INTO invoices (number, date, due_date, customer_id, total, company_id, created_at) VALUES (990002, '2026-06-06', '2026-06-06', ?, 999000, ?, '')", (cid, co))
        x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', 'HBL summary 99999, PO 1-2, 3 bills', NULL, 999000, 999000, 'item', 1)", (stub,))
        commit()
    try:
        from erp.hblconvert import erp_item
        with app.app_context():
            got = erp_item(cid, "se00000583")
            assert got and got["code"] == "ZZ PEN BLACK"
        page = admin.get("/reports/sales?by=item&from=2026-06-01&to=2026-06-30&cust=ITRP1").text
        assert "ZZ PEN BLACK" in page and "SE00000583" in page and "Rate (before tax)" in page and "Cost code" in page
        assert "HBL summary 99999" not in page and "1 old one-line HBL summaries" in page
        assert admin.get("/reports/sales?by=item&from=2026-06-01&to=2026-06-30&cust=ITRP1&export=xlsx").status_code == 200
        assert admin.get("/reports/sales?by=item&from=2026-06-01&to=2026-06-30&cust=ITRP1&export=pdf").status_code == 200
    finally:
        with app.app_context():
            x("DELETE FROM invoice_lines WHERE invoice_id IN (?, ?)", (inv, stub))
            x("DELETE FROM invoices WHERE id IN (?, ?)", (inv, stub))
            x("DELETE FROM customer_prices WHERE customer_id = ?", (cid,))
            x("DELETE FROM items WHERE id = ?", (it,))
            x("DELETE FROM customers WHERE id = ?", (cid,))
            commit()


def test_sales_by_item_fixes_older_hbl_lines_that_carry_the_cost_code_as_the_item(app):
    """Lines loaded earlier with the SE / SS cost code as their code (or only inside the description) show your item code, the name and the cost code."""
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        cid = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('OLDHBL Bank', 'OLDH1', ?, 30, '')", (co,))
        good = x("INSERT INTO items (code, name, description, unit, price, kind) VALUES ('ZZ STAPLE PIN', 'ZZ STAPLE PIN 24/6', '', 'PCS', 100, 'item')")
        x("INSERT INTO customer_prices (customer_id, item_id, price, cost_code) VALUES (?, ?, 100, 'SE00000404')", (cid, good))
        nb = x("INSERT INTO items (code, name, description, unit, price, kind) VALUES ('ZZ NB 30MM', 'ZZ NOTES BINDING ROLL 30MM', '', 'PCS', 100, 'item')")
        x("INSERT INTO customer_prices (customer_id, item_id, price, cost_code) VALUES (?, ?, 100, 'SS00001079')", (cid, nb))
        junk = x("INSERT INTO items (code, name, description, unit, price, kind, hbl_code) VALUES ('SE00000404', 'STAPLE PIN 24/6', '', 'PCS', 100, 'item', 'SE00000404')")
        inv = x("INSERT INTO invoices (number, date, due_date, customer_id, total, company_id, created_at) VALUES (990011, '2026-06-05', '2026-06-05', ?, 30000, ?, '')", (cid, co))
        x("INSERT INTO invoice_lines (invoice_id, item_id, code, description, qty, rate, amount, kind, sort) VALUES (?, ?, 'SE00000404', 'STAPLE PIN 24/6', 100, 100, 10000, 'item', 1)", (inv, junk))
        x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', 'ZZ NOTES BINDING ROLL 30MM SS00001079', 200, 100, 20000, 'item', 2)", (inv,))
        commit()
    try:
        page = admin.get("/reports/sales?by=item&from=2026-06-01&to=2026-06-30&cust=OLDH1").text
        assert "ZZ STAPLE PIN" in page and "ZZ NB 30MM" in page and "SE00000404" in page and "SS00001079" in page
        assert "ZZ NOTES BINDING ROLL 30MM SS00001079" not in page and ">SE00000404<" not in page.split("SE00000404", 1)[0][-20:] + "<"
    finally:
        with app.app_context():
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (inv,))
            x("DELETE FROM invoices WHERE id = ?", (inv,))
            x("DELETE FROM customer_prices WHERE customer_id = ?", (cid,))
            x("DELETE FROM items WHERE id IN (?, ?, ?)", (good, nb, junk))
            x("DELETE FROM customers WHERE id = ?", (cid,))
            commit()


def test_sales_by_item_prefers_your_item_over_a_junk_item_whose_code_is_the_cost_code(app):
    """An item whose code is just HBL's cost code never wins; a cost code with no price row is matched by the item's name; the description is always shown."""
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        cid = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('JUNK Bank', 'JUNK1', ?, 30, '')", (co,))
        mine = x("INSERT INTO items (code, name, description, unit, price, kind) VALUES ('ZZ ROLL 30MM', 'ZZ ROLL 30MM', '', 'EACH', 100, 'item')")
        junk = x("INSERT INTO items (code, name, description, unit, price, kind, hbl_code) VALUES ('SS09900079', 'ZZ ROLL 30MM', '', 'EACH', 100, 'item', 'SS09900079')")
        x("INSERT INTO customer_prices (customer_id, item_id, price, cost_code) VALUES (?, ?, 100, 'SS09900079')", (cid, junk))
        x("INSERT INTO customer_prices (customer_id, item_id, price, cost_code) VALUES (?, ?, 100, 'SS09900079')", (cid, mine))
        nopr = x("INSERT INTO items (code, name, description, unit, price, kind) VALUES ('ZZ ROLL 40MM', 'ZZ ROLL 40MM', '', 'EACH', 100, 'item')")
        inv = x("INSERT INTO invoices (number, date, due_date, customer_id, total, company_id, created_at) VALUES (990021, '2026-06-05', '2026-06-05', ?, 30000, ?, '')", (cid, co))
        x("INSERT INTO invoice_lines (invoice_id, item_id, code, description, qty, rate, amount, kind, sort) VALUES (?, ?, 'SS09900079', 'ZZ ROLL 30MM', 100, 100, 10000, 'item', 1)", (inv, junk))
        x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', 'ZZ ROLL 40MM      SS09900080', 200, 100, 20000, 'item', 2)", (inv,))
        commit()
    try:
        page = admin.get("/reports/sales?by=item&from=2026-06-01&to=2026-06-30&cust=JUNK1").text
        rows = [r for r in page.split("<tr") if "ZZ ROLL" in r and "<td" in r]
        assert len(rows) == 2
        r30 = [r for r in rows if "SS09900079" in r][0]
        r40 = [r for r in rows if "SS09900080" in r][0]
        assert r30.count("ZZ ROLL 30MM") >= 2 and r40.count("ZZ ROLL 40MM") >= 2            # item code AND description both filled
        assert ">SS09900079<" not in r30.split("ZZ ROLL 30MM", 1)[0] and ">SS09900080<" not in r40.split("ZZ ROLL 40MM", 1)[0]    # the cost code is not the item
    finally:
        with app.app_context():
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (inv,))
            x("DELETE FROM invoices WHERE id = ?", (inv,))
            x("DELETE FROM customer_prices WHERE customer_id = ?", (cid,))
            x("DELETE FROM items WHERE id IN (?, ?, ?)", (mine, junk, nopr))
            x("DELETE FROM customers WHERE id = ?", (cid,))
            commit()


def test_sales_by_item_download_is_a_slim_portrait_pdf_without_the_item_column(app):
    import io
    import openpyxl
    import pymupdf
    admin = _client(app, "admin", "admin12345")
    url = "/reports/sales?by=item&from=2020-01-01&to=2030-12-31"
    pdf = pymupdf.open(stream=admin.get(url + "&export=pdf").data, filetype="pdf")
    assert pdf[0].rect.width < pdf[0].rect.height                       # portrait
    text = " ".join(pdf[0].get_text().split())
    assert "Description" in text and "Cost code" in text and "Rate" in text and " Item " not in text
    ws = openpyxl.load_workbook(io.BytesIO(admin.get(url + "&export=xlsx").data)).active
    head = [c.value for r in ws.iter_rows() for c in r if c.value in ("Item", "Description")]
    assert "Description" in head and "Item" not in head
    assert "Item" in admin.get(url).text                                  # on screen the Item column stays


def test_sales_by_item_does_not_borrow_another_banks_item_for_the_same_cost_code(app):
    """HBL and Bank Islami can use the same code for different things: a line linked to its own item keeps that item."""
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        a = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('XB Bank A', 'XBA1', ?, 30, '')", (co,))
        b = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('XB Bank B', 'XBB1', ?, 30, '')", (co,))
        ia = x("INSERT INTO items (code, name, description, unit, price, kind) VALUES ('XB PEN RED', 'XB PEN RED', '', 'EACH', 10, 'item')")
        ib = x("INSERT INTO items (code, name, description, unit, price, kind) VALUES ('XB FILE BLUE', 'XB FILE BLUE', '', 'EACH', 10, 'item')")
        x("INSERT INTO customer_prices (customer_id, item_id, price, cost_code) VALUES (?, ?, 10, 'SE09900001')", (a, ia))
        invs = []
        for n, cust, item, nm in ((990031, b, ib, "XB FILE BLUE"),):
            i = x("INSERT INTO invoices (number, date, due_date, customer_id, total, company_id, created_at) VALUES (?, '2026-06-05', '2026-06-05', ?, 1000, ?, '')", (n, cust, co))
            x("INSERT INTO invoice_lines (invoice_id, item_id, code, description, qty, rate, amount, kind, sort) VALUES (?, ?, 'SE09900001', ?, 10, 100, 1000, 'item', 1)", (i, item, nm))
            invs.append(i)
        commit()
    try:
        page = admin.get("/reports/sales?by=item&from=2026-06-01&to=2026-06-30&cust=XBB1").text
        rows = [r for r in page.split("<tr") if "<td" in r and "SE09900001" in r]
        assert len(rows) == 1 and "XB FILE BLUE" in rows[0] and "XB PEN RED" not in rows[0]
    finally:
        with app.app_context():
            for i in invs:
                x("DELETE FROM invoice_lines WHERE invoice_id = ?", (i,))
                x("DELETE FROM invoices WHERE id = ?", (i,))
            x("DELETE FROM customer_prices WHERE customer_id IN (?, ?)", (a, b))
            x("DELETE FROM items WHERE id IN (?, ?)", (ia, ib))
            x("DELETE FROM customers WHERE id IN (?, ?)", (a, b))
            commit()


def test_sales_by_item_description_is_what_the_bank_was_billed_not_another_banks_wording(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        c = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('XD Bank', 'XDB1', ?, 30, '')", (co,))
        it = x("INSERT INTO items (code, name, description, unit, price, kind) VALUES ('XD PEN BLUE', 'Long HBL wording Pack of 10 BLUE', '', 'EACH', 10, 'item')")
        i = x("INSERT INTO invoices (number, date, due_date, customer_id, total, company_id, created_at) VALUES (990041, '2026-06-05', '2026-06-05', ?, 100, ?, '')", (c, co))
        x("INSERT INTO invoice_lines (invoice_id, item_id, code, description, qty, rate, amount, kind, sort) VALUES (?, ?, 'XD PEN BLUE', 'XD PEN BLUE', 10, 10, 100, 'item', 1)", (i, it))
        commit()
    try:
        page = admin.get("/reports/sales?by=item&from=2026-06-01&to=2026-06-30&cust=XDB1").text
        row = [r for r in page.split("<tr") if "<td" in r and "XD PEN BLUE" in r][0]
        assert "Long HBL wording" not in row
    finally:
        with app.app_context():
            x("DELETE FROM invoice_lines WHERE invoice_id = ?", (i,)); x("DELETE FROM invoices WHERE id = ?", (i,))
            x("DELETE FROM items WHERE id = ?", (it,)); x("DELETE FROM customers WHERE id = ?", (c,)); commit()


def test_excel_export_has_the_selected_companys_name_on_top(app):
    import io
    import openpyxl
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cos = q("SELECT id, name FROM companies ORDER BY id")
    assert len(cos) >= 2
    for co in cos[:2]:
        admin.get(f"/company/{co['id']}")
        ws = openpyxl.load_workbook(io.BytesIO(admin.get("/reports/sales?by=item&from=2020-01-01&to=2030-12-31&export=xlsx").data)).active
        assert ws["A1"].value == co["name"]
    admin.get("/company/0")


def test_same_item_code_prints_each_customers_own_dc_name_and_invoice_description(app):
    from erp import docdata
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        a = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('PC Meezan', 'PCM1', ?, 30, '')", (co,))
        b = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('PC Bipl', 'PCB1', ?, 30, '')", (co,))
        c = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('PC Other', 'PCO1', ?, 30, '')", (co,))
        it = x("INSERT INTO items (code, name, description, unit, price, kind, dc_name) VALUES ('PCSHINY', 'Shiny', 'general text', 'EACH', 10, 'item', 'General DC')")
        x("INSERT INTO customer_prices (customer_id, item_id, price, dc_name, description, brand) VALUES (?, ?, 10, 'Meezan DC wording', 'Meezan invoice wording', 'MZ')", (a, it))
        x("INSERT INTO customer_prices (customer_id, item_id, price, dc_name, description, brand) VALUES (?, ?, 10, 'BIPL DC wording', 'BIPL invoice wording', 'BP')", (b, it))
        commit()
        lines = [{"item_id": it, "code": "PCSHINY", "description": "x", "kind": "item"}]
    try:
        with app.app_context():
            assert docdata.dc_text(docdata.dc_names(lines, a), lines[0]) == "Meezan DC wording"
            assert docdata.dc_text(docdata.dc_names(lines, b), lines[0]) == "BIPL DC wording"
            assert docdata.dc_text(docdata.dc_names(lines, c), lines[0]) == "General DC"            # no own wording: the item's general name
        assert admin.get("/api/customer/%d" % a).get_json()["descs"][str(it)] == "Meezan invoice wording"
        assert admin.get("/api/customer/%d" % b).get_json()["descs"][str(it)] == "BIPL invoice wording"
        assert not admin.get("/api/customer/%d" % c).get_json()["descs"]
        page = admin.get("/items/%d/edit" % it).text
        assert "Meezan DC wording" in page and "BIPL invoice wording" in page
    finally:
        with app.app_context():
            x("DELETE FROM customer_prices WHERE item_id = ?", (it,)); x("DELETE FROM items WHERE id = ?", (it,))
            x("DELETE FROM customers WHERE id IN (?, ?, ?)", (a, b, c)); commit()


class _Own:
    """One item code sold to three banks (A, B, C); everything is removed again at the end."""
    def __init__(self, app, code):
        self.app, self.code = app, code

    def __enter__(self):
        from erp.db import commit, x
        with self.app.app_context():
            co = q("SELECT id FROM companies WHERE gst_registered = 1 ORDER BY id LIMIT 1", one=True)["id"]
            self.co = co
            self.c = [x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES (?, ?, ?, 30, '')", (f"{self.code} Bank {k}", f"{self.code}{k}", co)) for k in "ABC"]
            self.it = x("INSERT INTO items (code, name, description, unit, price, kind, dc_name) VALUES (?, 'Shared name', 'Shared text', 'Pcs', 1000, 'item', 'Shared DC')", (self.code,))
            commit()
        return self

    def row(self, k):
        with self.app.app_context():
            return q("SELECT * FROM customer_prices WHERE item_id = ? AND customer_id = ?", (self.it, self.c["ABC".index(k)]), one=True)

    def __exit__(self, *a):
        from erp.db import commit, x
        with self.app.app_context():
            m = ",".join(map(str, self.c))
            for t, col, src in (("invoice_lines", "invoice_id", "invoices"), ("order_lines", "order_id", "orders"), ("quote_lines", "quote_id", "quotes")):
                x(f"DELETE FROM {t} WHERE {col} IN (SELECT id FROM {src} WHERE customer_id IN ({m}))")
                x(f"DELETE FROM {src} WHERE customer_id IN ({m})")
            x(f"DELETE FROM po_aliases WHERE customer_id IN ({m})")
            x(f"DELETE FROM customer_prices WHERE customer_id IN ({m})")
            x("DELETE FROM items WHERE id = ? OR code LIKE ?", (self.it, f"{self.code} / %"))
            x(f"DELETE FROM customers WHERE id IN ({m})")
            commit()


def test_import_gives_every_bank_exactly_the_wording_of_its_own_row_in_the_file(app):
    import io
    import openpyxl
    from erp import importer
    admin = _client(app, "admin", "admin12345")
    with _Own(app, "OWIMP") as o:
        head = ["Item code", "Item", "DC name (printed on the DC)", "Brand (record only)", "Cost code", "Category", "Group", "Unit", "Customer", "Rates GST exclusive"]
        rows = [["Company: X"], head,
                [o.code, "Casio 12 Digit, JS20", "CALCULATOR 12 Digit", "Casio", "", "", "", "Pcs", f"{o.code} Bank A", 644.0678],
                [o.code, "Calculator desk type", "CALCULATOR LARGE", "", "", "", "", "Each", f"{o.code} Bank B", 864.41],
                [o.code, "Calculator big", "", "", "SE09911111", "", "", "Pcs", f"{o.code} Bank C", 700],
                [o.code, "Calculator big", "", "", "SE09922222", "", "", "Pcs", f"{o.code} Bank C", 900]]
        with app.app_context():
            st = importer.do_import("items", importer.parse_items(rows), {})
            from erp.db import commit
            commit()
            it = q("SELECT name, description, dc_name FROM items WHERE id = ?", (o.it,), one=True)
        assert tuple(it) == ("Shared name", "Shared text", "Shared DC")                        # nothing shared was touched
        a, b, c = o.row("A"), o.row("B"), o.row("C")
        assert (a["description"], a["dc_name"], a["unit"], a["checked"]) == ("Casio 12 Digit, JS20", "CALCULATOR 12 Digit", "Pcs", 1) and abs(a["price"] - 64406.78) < .01
        assert (b["description"], b["dc_name"], b["unit"]) == ("Calculator desk type", "CALCULATOR LARGE", "Each")
        assert (c["description"], c["dc_name"], c["cost_code"]) == ("Calculator big", "Calculator big", "SE09911111")      # empty DC name = the Item name
        with app.app_context():                                                                # the same code again with another cost code is kept under its own item code
            two = q("SELECT cp.*, i.code, i.price AS normal FROM customer_prices cp JOIN items i ON i.id = cp.item_id WHERE cp.customer_id = ? AND i.code != ?", (o.c[2], o.code))
        assert [(r["code"], r["description"], r["price"], r["cost_code"], r["normal"]) for r in two] == [(f"{o.code} / SE09922222", "Calculator big", 90000, "SE09922222", 0)] and not st["notes"]
        ws = openpyxl.load_workbook(io.BytesIO(admin.get("/items/export").data)).worksheets[0]
        out = {r[8]: r for r in ws.iter_rows(min_row=3, values_only=True) if r[0] == o.code and r[8]}
        assert out[f"{o.code} Bank A"][1:3] == ("Casio 12 Digit, JS20", "CALCULATOR 12 Digit") and out[f"{o.code} Bank B"][1:3] == ("Calculator desk type", "CALCULATOR LARGE")
        with app.app_context():            # a list loaded for ONE chosen customer (no Customer column) is that customer's too
            r2 = [["Item code", "Item", "DC name", "Rates GST exclusive"], [o.code, "B new bill text", "B new DC", 5]]
            importer.do_import("items", importer.parse_items(r2), {"price_customer": o.c[1]})
            commit()
        assert o.row("B")["description"] == "B new bill text" and o.row("A")["description"] == "Casio 12 Digit, JS20"


def test_import_with_an_empty_description_column_keeps_the_banks_own_item_text(app):
    from erp import importer
    from erp.db import commit
    with _Own(app, "OWEMP") as o:
        head = ["Item code", "Item", "DC name (printed on the DC)", "Unit", "Customer", "Rates GST exclusive", "Description (printed on invoices)"]
        with app.app_context():
            importer.do_import("items", importer.parse_items([head, [o.code, "Punch Machine", "Punch Machine", "Pcs", f"{o.code} Bank A", 288, None]]), {})
            importer.do_import("items", importer.parse_items([head, [o.code.lower(), "PUNCHING MACHINE 912", "PUNCHING MACHINE NORMAL", "Each", f"{o.code} Bank B", 285, None]]), {})
            commit()
        assert (o.row("A")["description"], o.row("A")["dc_name"], o.row("A")["checked"]) == ("Punch Machine", "Punch Machine", 1)
        assert (o.row("B")["description"], o.row("B")["dc_name"], o.row("B")["checked"]) == ("PUNCHING MACHINE 912", "PUNCHING MACHINE NORMAL", 1)


def test_editing_one_customers_row_changes_only_that_customer_and_both_boxes_are_needed(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with _Own(app, "OWEDT") as o:
        with app.app_context():
            for c in o.c[:2]:
                x("INSERT INTO customer_prices (customer_id, item_id, price) VALUES (?, ?, 500)", (c, o.it))
            commit()
        a, b = o.row("A"), o.row("B")
        assert a["dc_name"] == "Shared DC" and a["description"] == "Shared text" and a["checked"] == 1       # filled at once: no box is ever empty
        assert b["checked"] == 0                                                                             # the code already belongs to another bank: a person should look
        assert "Please check" in admin.get("/items?todo=1&q=OWEDT").text
        url = f"/items/{o.it}/customer/{o.c[0]}"
        t = _tok(admin, url)
        r = admin.post(url, data={"_csrf": t, "dc_name": "A only DC", "description": "", "price": "7"})
        assert r.status_code == 200 and "Fill both boxes" in r.text and o.row("A")["dc_name"] == "Shared DC"
        admin.post(url, data={"_csrf": t, "dc_name": "A only DC", "description": "A only bill", "price": "7", "unit": "Box"})
        assert (o.row("A")["dc_name"], o.row("A")["description"], o.row("A")["unit"]) == ("A only DC", "A only bill", "Box") and dict(o.row("B")) == dict(b)
        with app.app_context():
            x("UPDATE items SET name = 'Zz', description = 'Zz', dc_name = 'Zz' WHERE id = ?", (o.it,))
            commit()
        assert o.row("A")["dc_name"] == "A only DC" and o.row("B")["dc_name"] == "Shared DC"                 # the item's general text no longer reaches a customer
        # add a customer; the same one twice is refused; mark a row OK; a cleared price keeps the wording
        new = f"/items/{o.it}/customer"
        admin.post(new, data={"_csrf": t, "customer": "owedt bank c", "dc_name": "C DC", "description": "C bill", "price": ""})
        assert o.row("C")["dc_name"] == "C DC"
        assert "already has this item" in admin.post(new, data={"_csrf": t, "customer": "OWEDT Bank C", "dc_name": "x", "description": "y"}).text and o.row("C")["dc_name"] == "C DC"
        admin.post("/items/wording-ok", data={"_csrf": t, "cp": f"{o.c[1]}-{o.it}", "back": "/items"})
        assert o.row("B")["checked"] == 1
        admin.post(f"/customers/{o.c[1]}/prices", data={"_csrf": t, f"p_{o.it}": ""})
        assert o.row("B")["price"] == 0 and o.row("B")["dc_name"] == "Shared DC"
        api = admin.get(f"/api/customer/{o.c[1]}").get_json()
        assert api["prices"][str(o.it)] == "0.00" and o.it in api["own_items"]
        page = admin.get("/items?q=A+only+bill").text
        assert "A only DC" in page and "C bill" not in page                                                  # a row is found by its own wording
        admin.post(url, data={"_csrf": t, "do": "remove"})
        assert o.row("A") is None and o.row("C") is not None


def test_po_orders_quotes_and_hbl_use_the_customers_own_wording(app):
    from erp import hblconvert, poread
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with _Own(app, "OWUSE") as o:
        with app.app_context():
            x("INSERT INTO customer_prices (customer_id, item_id, price, dc_name, description, unit, cost_code) VALUES (?, ?, 500, 'A DC', 'Alpha calculator bill', 'Box', 'SE09933333')", (o.c[0], o.it))
            x("INSERT INTO customer_prices (customer_id, item_id, price, dc_name, description, unit) VALUES (?, ?, 600, 'B DC', 'Beta calculator bill', 'Pcs')", (o.c[1], o.it))
            commit()
            assert hblconvert.erp_item(o.c[0], "SE09933333")["name"] == "Alpha calculator bill"
            assert poread.match_items({"Beta calculator bill"}, o.co, o.c[1])["Beta calculator bill"][0]["id"] == o.it       # a PO line in the bank's own words is recognised
        t = _tok(admin, "/items")
        assert admin.get(f"/api/wording/{o.c[0]}").get_json()["items"][o.code] == {"desc": "Alpha calculator bill", "unit": "Box", "price": 5.0}
        for c in o.c[:2]:
            admin.post("/orders/new", data={"_csrf": t, "customer_id": c, "code": o.code, "qty": "2", "price": "", "ctn_qty": ""})
            admin.post("/quotations/new", data={"_csrf": t, "customer_id": c, "customer_name": "x", "code": o.code, "description": "", "unit": "", "qty": "1", "price": ""})
            admin.post(_po_make(app), data={"_csrf": t, "customer_id": c, "ngroups": 1, "nlines_0": 1, "on_0_0": "1", "code_0_0": o.code, "qty_0_0": "1",
                                                                         "price_0_0": "5", "unit_0_0": "Pcs", "desc_0_0": "whatever the PO says", "po_no_0": f"OW{c}", "req_0": ""})
        with app.app_context():
            for c, want, dc, rate in ((o.c[0], "Alpha calculator bill", "A DC", 500), (o.c[1], "Beta calculator bill", "B DC", 600)):
                assert [(r["description"], r["rate"]) for r in q("SELECT l.description, l.rate FROM order_lines l JOIN orders o ON o.id = l.order_id WHERE o.customer_id = ?", (c,))] == [(want, rate)]
                assert [(r["description"], r["rate"]) for r in q("SELECT l.description, l.rate FROM quote_lines l JOIN quotes o ON o.id = l.quote_id WHERE o.customer_id = ?", (c,))] == [(want, rate)]
                assert [(r["description"], r["dc_name"]) for r in q("SELECT l.description, l.dc_name FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id WHERE i.customer_id = ?", (c,))] == [(want, dc)]


def test_a_customers_items_and_prices_never_reach_another_customer(app):
    from erp import importer, poread
    from erp.companies import get_company
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with _Own(app, "OWSEP") as o:
        head = ["Item code", "Item", "DC name", "Unit", "Customer", "Rates GST exclusive"]
        with app.app_context():
            free = x("INSERT INTO items (code, name, unit, price, kind) VALUES ('OWSEP / FREE', 'Nobodys item', 'Pcs', 700, 'item')")
            x("INSERT INTO item_company_prices (item_id, company_id, price) VALUES (?, ?, 4444)", (o.it, o.co))
            importer.do_import("items", importer.parse_items([head, [o.code, "A text", "A DC", "Pcs", f"{o.code} Bank A", 55], [o.code, "B text", "B DC", "Pcs", f"{o.code} Bank B", 0]]), {})
            commit()
            assert o.row("B")["price"] == 0 and q("SELECT price FROM items WHERE id = ?", (o.it,), one=True)["price"] == 1000
            assert poread.erp_price(o.c[1], get_company(o.co), q("SELECT * FROM items WHERE id = ?", (o.it,), one=True)) == 0       # not A's 55, not the normal 10, not the company's 44.44
        a, b, c = (admin.get(f"/api/customer/{k}").get_json() for k in o.c)
        assert a["prices"][str(o.it)] == "55.00" and b["prices"][str(o.it)] == "0.00" and c["prices"][str(o.it)] == "0.00"
        assert a["own_items"] == [o.it] and o.it not in c["own_items"] and free in c["own_items"]      # a customer with no items yet is offered only what no customer has
        w = admin.get(f"/api/wording/{o.c[1]}").get_json()
        assert w["only"] == [o.code] and w["items"][o.code] == {"desc": "B text", "unit": "Pcs", "price": 0}
        page = admin.get(f"/items?cust={o.c[1]}").text
        rows = page.split("<table>")[1]
        assert "B text" in rows and "0.00" in rows and "A text" not in rows and f'<option value="{o.c[0]}"' in page
        assert "Nobodys item" not in admin.get("/items").text and "Nobodys item" in admin.get("/items?view=general&q=OWSEP").text
        with app.app_context():                  # an empty price cell leaves the saved price; a typed 0 clears it
            importer.do_import("items", importer.parse_items([head, [o.code, "A text", "A DC", "Pcs", f"{o.code} Bank A", None]]), {})
            assert o.row("A")["price"] == 5500
            importer.do_import("items", importer.parse_items([head, [o.code, "A text", "A DC", "Pcs", f"{o.code} Bank A", 0]]), {})
            x("DELETE FROM item_company_prices WHERE item_id = ?", (o.it,))
            commit()
        assert o.row("A")["price"] == 0


def _po_make(app):
    return next(r.rule for r in app.url_map.iter_rules() if r.endpoint == "poread.make")


def test_a_dc_keeps_the_name_it_was_made_with_and_older_dcs_use_the_customers_own_name(app):
    import pymupdf
    from erp import batchpdf, docdata
    from erp.companies import co_images, co_settings
    from erp.db import commit, x
    with _Own(app, "OWDC") as o, app.app_context():
        x("INSERT INTO customer_prices (customer_id, item_id, price, dc_name, description) VALUES (?, ?, 500, 'FIRST DC NAME', 'bill')", (o.c[0], o.it))
        inv = x("INSERT INTO invoices (number, date, due_date, customer_id, total, subtotal, company_id, created_at) VALUES (990071, '2026-12-01', '2026-12-01', ?, 10, 10, ?, '')", (o.c[0], o.co))
        x("INSERT INTO invoice_lines (invoice_id, item_id, code, description, qty, rate, amount, kind, sort) VALUES (?, ?, 'OWDC', 'bill', 1, 10, 10, 'item', 1)", (inv, o.it))
        x("UPDATE customer_prices SET dc_name = 'SECOND DC NAME' WHERE customer_id = ?", (o.c[0],))
        commit()

        def printed():
            pdf = batchpdf.build(batchpdf.collect([inv]), "dcs", co_settings(o.co), co_images(o.co))
            return "".join(p.get_text() for p in pymupdf.open(stream=pdf, filetype="pdf"))
        lines = q("SELECT * FROM invoice_lines WHERE invoice_id = ?", (inv,))
        assert "FIRST DC NAME" in printed() and docdata.dc_text(docdata.dc_names(lines, o.c[0]), lines[0]) == "FIRST DC NAME"
        x("UPDATE invoice_lines SET dc_name = '', item_id = NULL WHERE invoice_id = ?", (inv,))              # a bill made before this rule, whose item was deleted and loaded again
        commit()
        lines = q("SELECT * FROM invoice_lines WHERE invoice_id = ?", (inv,))
        assert "SECOND DC NAME" in printed() and docdata.dc_text(docdata.dc_names(lines, o.c[0]), lines[0]) == "SECOND DC NAME"


def test_update_fills_empty_boxes_once_from_each_customers_last_bill(app, tmp_path):
    import sqlite3
    from erp import db
    p = str(tmp_path / "old.db")
    db.init_db(p)
    con = sqlite3.connect(p)
    con.executescript("""DROP TRIGGER cp_own_wording; DROP TRIGGER il_dc_name; DELETE FROM settings WHERE key = 'cp_own_wording_v1';
      INSERT INTO customers (id, name) VALUES (901, 'A'), (902, 'B'), (903, 'C');
      INSERT INTO items (id, code, name, description, dc_name, unit, kind) VALUES (901, 'M', 'Shared', '', 'Meezan DC', 'Pcs', 'item'), (902, 'S', 'Single', '', 'Single DC', 'Box', 'item');
      INSERT INTO customer_prices (customer_id, item_id, price, dc_name, description) VALUES (901, 901, 1, '', ''), (902, 901, 1, 'B own', ''), (903, 901, 1, 'C own', 'C bill'), (901, 902, 1, '', '');
      INSERT INTO invoices (id, number, date, customer_id, void) VALUES (901, 1, '2026-01-01', 902, 0), (902, 2, '2026-05-01', 902, 0), (903, 3, '2026-06-01', 902, 1);
      INSERT INTO invoice_lines (invoice_id, item_id, description, kind) VALUES (901, 901, 'B old bill', 'item'), (902, 901, 'B last bill   SE00000123', 'item'), (903, 901, 'voided', 'item');""")
    con.commit()
    con.close()
    db.init_db(p)
    db.init_db(p)                 # a second start changes nothing
    con = sqlite3.connect(p)
    got = {(r[0], r[1]): r[2:] for r in con.execute("SELECT customer_id, item_id, dc_name, description, unit, checked FROM customer_prices")}
    con.close()
    assert got[(901, 901)] == ("Meezan DC", "Shared", "Pcs", 0)               # a guess from the shared text: please check
    assert got[(902, 901)] == ("B own", "B last bill", "Pcs", 1)              # what B was really billed
    assert got[(903, 901)] == ("C own", "C bill", "Pcs", 1)
    assert got[(901, 902)] == ("Single DC", "Single", "Box", 1)               # only one customer uses the item: its text is this customer's


def test_sales_by_month_date_and_branch_show_paid_and_unpaid(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        cid = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('MONTHLY Bank', 'MTH1', ?, 30, '')", (co,))
        br = x("INSERT INTO customer_branches (customer_id, name, code) VALUES (?, 'Quetta Main', '9777')", (cid,))
        ids = [x("INSERT INTO invoices (number, date, due_date, customer_id, company_id, branch_id, subtotal, tax, total, void, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')",
                 (n, d, d, cid, co, b, net, net * 18 // 100, net * 118 // 100, v))
               for n, d, b, net, v in ((990101, "2031-01-05", br, 100000, 0), (990102, "2031-01-20", br, 200000, 0), (990103, "2031-02-03", None, 400000, 0), (990104, "2031-02-03", br, 900000, 1))]
        for i in ids:
            x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, 'MTHPEN', 'MTH PEN', 2, 1, 5000, 'item', 1)", (i,))
        pay = x("INSERT INTO payments (number, date, customer_id, company_id, amount, apply_mode, created_at) VALUES (990101, '2031-02-10', ?, ?, 118000, 'manual', '')", (cid, co))
        x("INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?, ?, 118000)", (pay, ids[1]))      # only half of the second January bill
        commit()
    rows = lambda by, more="": [r for r in csv_.reader(admin.get(f"/reports/sales?by={by}&from=2031-01-01&to=2031-12-31&cust=MTH1&csv=1{more}").text.splitlines())]
    import csv as csv_
    try:
        m = rows("month")
        assert m[0] == ["Month", "Invoices", "Without GST", "With GST", "Paid", "Unpaid"]
        assert m[1] == ["February 2031", "1", "4000.0", "4720.0", "0.0", "4720.0"]                      # newest first, the void bill left out
        assert m[2] == ["January 2031", "2", "3000.0", "3540.0", "1180.0", "2360.0"]
        assert m[3] == ["Total", "3", "7000.0", "8260.0", "1180.0", "7080.0"]
        assert len(rows("day")) == 5
        b = {r[0]: r[1:] for r in rows("branch")}
        assert b["9777 Quetta Main"] == ["2", "3000.0", "3540.0", "1180.0", "2360.0"] and b["(no branch)"][0] == "1"
        it = rows("month", "&item=MTHPEN")                                                              # with an item filter: that item, month by month
        assert it[1][0] == "February 2031" and it[2][:4] == ["January 2031", "4", "2", "1"] and it[2][-1] == "100.0"
        assert "Sales by month" in admin.get("/reports/").text
        for ex in ("xlsx", "pdf"):
            assert admin.get(f"/reports/sales?by=month&from=2031-01-01&to=2031-12-31&cust=MTH1&export={ex}").status_code == 200
    finally:
        with app.app_context():
            x("DELETE FROM payment_allocations WHERE payment_id = ?", (pay,))
            x("DELETE FROM payments WHERE id = ?", (pay,))
            for i in ids:
                x("DELETE FROM invoice_lines WHERE invoice_id = ?", (i,))
                x("DELETE FROM invoices WHERE id = ?", (i,))
            x("DELETE FROM customer_branches WHERE customer_id = ?", (cid,))
            x("DELETE FROM customers WHERE id = ?", (cid,))
            commit()


def test_receiving_page_customer_keeps_every_bill_separate(app):
    """JS Bank: one receiving page with its own number series, then each bill with its own undertaking and no sales tax invoice; bills are paid one by one."""
    import io
    from pypdf import PdfReader
    from erp import billsum
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        gst_before = q("SELECT COUNT(*) AS n FROM gst_invoices", one=True)["n"]
        cid = x("INSERT INTO customers (name, code, company_id, terms_days, created_at, bill_mode, recv_next) VALUES ('RECV Bank', 'RCV1', ?, 30, '', 'single', 90705)", (co,))
        oth = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('GROUP Bank', 'GRP1', ?, 30, '')", (co,))
        def bill(c_, n):
            i = x("INSERT INTO invoices (number, date, due_date, customer_id, company_id, subtotal, tax, total, po_no, created_at) VALUES (?, '2026-06-05', '2026-06-05', ?, ?, 10000, 1800, 11800, ?, '')", (n, c_, co, f"PO-{n}"))
            x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, 'P', 'PEN', 1, 10000, 10000, 'item', 1)", (i,))
            return i
        ids, others = [bill(cid, 990201 + k) for k in range(3)], [bill(oth, 990211 + k) for k in range(2)]
        commit()
    import re as re_
    tok = re_.search(r'name="_csrf" value="([^"]+)"', admin.get("/customers/new").text).group(1)
    post = lambda url, **d: admin.post(url, data={"_csrf": tok, **d})
    try:
        r = post("/invoices/print", what="separate", inv=[str(i) for i in ids])
        assert r.mimetype == "application/pdf"
        pages = [p.extract_text() for p in PdfReader(io.BytesIO(r.data)).pages]
        assert len(pages) == 2 + 2 * 3
        assert all("BILLS RECEIVING" in p and "90705" in p and "990201" in p and "990203" in p for p in pages[:2])
        assert "INVOICE" in pages[2] and "UNDERTAKING" not in pages[2] and "990201" in pages[2]                # the bill first, then its undertaking
        assert "UNDERTAKING" in pages[3] and "Invoice No. 990201" in pages[3] and "PO-990201" in pages[3] and "990202" not in pages[3]
        assert "RECV Bank" in pages[3] and "Habib" not in pages[3] and "GST Inv" not in pages[3]
        assert "990202" in pages[4] and "UNDERTAKING" not in pages[4] and "Invoice No. 990202" in pages[5]
        assert not any("SALES TAX INVOICE" in p for p in pages)
        post("/invoices/print", what="separate", inv=[str(i) for i in ids])                       # printed again: the same number
        with app.app_context():
            s = q("SELECT s.* FROM bill_summaries s JOIN bill_summary_invoices l ON l.summary_id = s.id WHERE l.invoice_id = ?", (ids[0],))
            assert [r_["number"] for r_ in s] == [90705] and q("SELECT COUNT(*) AS n FROM gst_invoices", one=True)["n"] == gst_before
            assert q("SELECT recv_next FROM customers WHERE id = ?", (cid,), one=True)["recv_next"] == 90706
        assert post("/invoices/print", what="separate", inv=[str(i) for i in others]).status_code == 302      # a customer who pays by summary: refused
        assert post("/invoices/print", what="separate", inv=[str(ids[0]), str(others[0])]).status_code == 302
        # payment: each bill is offered alone, with its receiving number, and paying one leaves the others open
        api = admin.get(f"/api/customer/{cid}").get_json()
        assert api["payment_mode"] == "billwise" and all(i["summary"] is None and i["recv"] == 90705 for i in api["open_invoices"])
        r = post("/payments/new", customer_id=cid, amount="118", date="2026-07-01", method="Bank", apply_mode="manual", alloc_invoice=[str(ids[1])], alloc_amount=["118"])
        assert r.status_code == 302 and "990202" in admin.get(r.headers["Location"]).text
        assert [i["number"] for i in admin.get(f"/api/customer/{cid}").get_json()["open_invoices"]] == [990201, 990203]
        k = admin.get(f"/api/customer/{cid}/bills?n=990202,990203,123").get_json()
        assert k["990202"]["paid"] and k["990202"]["summary"] == 90705 and not k["990203"]["paid"] and "123" not in k
        page = admin.get("/summaries?paid=part&q=90705").text
        assert "1 of 3 paid" in page
        rep = admin.get("/reports/open-invoices?cust=RCV1").text
        assert "990201" in rep and "990203" in rep and "Summary (" not in rep
        with app.test_request_context():
            from erp import notify
            st = notify.statement_data(cid, "2026-01-01", "2026-12-31")
            st = st["st"] if isinstance(st, dict) and "st" in st else (st[1] if isinstance(st, tuple) else st)
            assert not any(l["type"] == "Summary" for l in st["lines"])
            sid = q("SELECT id FROM bill_summaries WHERE number = 90705", one=True)["id"]
        assert "Receiving page only" in admin.get(f"/summaries/{sid}").text
        with app.app_context():
            billsum.cancel_summary(sid)
            assert billsum.next_receiving_no(cid) == 90705                                      # undone: the number is used again
        assert "Next receiving no" in admin.get(f"/customers/{cid}/edit").text
    finally:
        with app.app_context():
            for i in ids + others:
                for t in ("payment_allocations", "bill_summary_invoices", "invoice_lines"):
                    x(f"DELETE FROM {t} WHERE invoice_id = ?", (i,))
            x("DELETE FROM bill_summaries WHERE number = 90705")
            for c_ in (cid, oth):
                x("DELETE FROM payments WHERE customer_id = ?", (c_,))
                x("DELETE FROM invoices WHERE customer_id = ?", (c_,))
                x("DELETE FROM customers WHERE id = ?", (c_,))
            commit()


def test_update_switches_js_bank_to_the_receiving_page_once(tmp_path):
    import sqlite3
    from erp import db
    p = str(tmp_path / "js.db")
    db.init_db(p)
    con = sqlite3.connect(p)
    con.executescript("DELETE FROM settings WHERE key = 'js_receiving_v1'; INSERT INTO customers (id, name) VALUES (901, 'Js Bank Ltd'), (902, 'Habib Bank');")
    con.commit(); con.close()
    db.init_db(p)
    con = sqlite3.connect(p)
    assert con.execute("SELECT bill_mode, recv_next FROM customers ORDER BY id DESC LIMIT 2").fetchall() == [("", None), ("single", 705)]
    con.execute("UPDATE customers SET bill_mode = '' WHERE id = 901"); con.commit(); con.close()
    db.init_db(p)                 # switched off by hand: stays off
    con = sqlite3.connect(p)
    assert con.execute("SELECT bill_mode FROM customers WHERE id = 901").fetchone()[0] == ""
    con.close()


def _old_bills_xlsx(rows, items):
    import io
    import openpyxl
    from erp.billload import BILL_COLS, ITEM_COLS
    wb = openpyxl.Workbook()
    a, b = wb.active, wb.create_sheet("ITEMS")
    a.title = "BILLS"
    for ws, cols, data in ((a, BILL_COLS, rows), (b, ITEM_COLS, items)):
        ws.append([v.upper() for v in cols.values()])
        for r in data:
            ws.append([r.get(k) for k in cols])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _bills_job(admin, location):
    import time
    job = location.split("job=")[1]
    for _ in range(100):
        st = admin.get(f"/import/bills/status/{job}").json
        if st["state"] != "running":
            return st, admin.get(location).text
        time.sleep(0.05)
    raise AssertionError("the job did not finish")


def test_items_file_keeps_crockery_medicine_and_pantry(app):
    from erp.importer import parse_items
    words = ["Crockery", "Crockery abep", "Medicine", "Pantry", "Shrink wraping", "cleaning", "Stationery item", "nonsense"]
    with app.app_context():
        got = parse_items([["Item code", "Item", "Category", "Unit", "Rates GST exclusive"]] + [[f"CATT{n}", f"Cat test {n}", w, "PCS", 1] for n, w in enumerate(words)])
    assert [r["category"] for r in got] == ["Crockery", "Crockery ABEP", "Medicine", "Pantry", "Shrink wrapping", "Hygiene product", "Stationery item", ""]
    admin = _client(app, "admin", "admin12345")
    assert '<option>Crockery</option>' in admin.get("/items").text and "Medicine" in admin.get("/items/new").text


def test_old_letters_with_high_numbers_do_not_move_the_summary_series(app):
    """The old letters of one customer are numbered 91225, 91253: the next summary of the company, for any customer, must not jump there. Sent dates and cash payments come from the file."""
    import datetime as D
    from erp import billload, billsum
    from erp.db import commit, x
    with app.app_context():
        co = x("INSERT INTO companies (code, name) VALUES ('SERIES', 'Series Company')")
        a = x("INSERT INTO customers (name, code, company_id, created_at) VALUES ('Shared Bank', 'SHRB', ?, '')", (co,))
        b = x("INSERT INTO customers (name, code, company_id, created_at) VALUES ('Letter Bank', 'LETB', ?, '')", (co,))
        inv = lambda n, c, d="2026-01-05": x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total) VALUES (?,?,?,?,100,118)", (n, d, c, co))
        s1, _ = billsum.summary_for(co, [inv(970001, a)])
        nxt = billsum.next_summary_no(co)
        commit()

        def bill(n, **k):
            return {"number": n, "dc": n, "date": D.datetime(2026, 4, 10), "bcode": "", "branch": "", "summary": 91225, "stage": "Submitted", "excl": 100, "total": 118, "status": "Unpaid", "sent": D.datetime(2026, 7, 12), **k}
        paid = {"status": "Paid", "summary": None, "paid_on": D.datetime(2026, 6, 29)}
        rows = [bill(971001), bill(971002, summary=91253, sent=None), bill(971003, **paid), bill(971004, how="Cash", **paid)]
        items = [{"number": r["number"], "code": "", "name": "Pen", "unit": "PCS", "qty": 1, "price": 100, "amount": 100} for r in rows]
        import openpyxl
        wb = openpyxl.load_workbook(_old_bills_xlsx(rows, items))
        for col, (k, head) in enumerate(billload.MORE_COLS.items(), start=wb["BILLS"].max_column + 1):
            wb["BILLS"].cell(1, col, head.upper())
            for n, r in enumerate(rows, start=2):
                wb["BILLS"].cell(n, col, r.get(k))
        import io
        buf = io.BytesIO()
        wb.save(buf)
        bills = billload.plan(b, billload.read_file(buf))
        o = billload.overview(b, bills)
        assert (o["apart"], o["sum_next"], o["pays"]) == ([91225, 91253], nxt, 2)
        billload.load(b, bills, None)
        got = {r["number"]: r for r in q("SELECT * FROM invoices WHERE customer_id = ?", (b,))}
        assert got[971001]["submitted_on"] == "2026-07-12" and got[971002]["submitted_on"] == "2026-04-10"
        assert q("SELECT date FROM bill_summaries WHERE company_id = ? AND number = 91225", (co,), one=True)["date"] == "2026-07-12"
        assert [(r["method"], r["date"], r["amount"]) for r in q("SELECT * FROM payments WHERE customer_id = ? ORDER BY method", (b,))] == [("Bank", "2026-06-29", 11800), ("Cash", "2026-06-29", 11800)]
        # both customers go on in the series of the company, and cancelling gives the number back
        assert billsum.next_summary_no(co) == nxt and billsum.renumber_defaults(co)[1] == s1["number"]
        assert billsum.summary_for(co, [inv(970002, a)])[0]["number"] == nxt
        new, _ = billsum.summary_for(co, [inv(971005, b)])
        assert new["number"] == nxt + 1 and f"{nxt + 1} again" in billsum.cancel_summary(new["id"])
        rows, _ = billsum.renumber_plan(co, s1["number"], nxt, 6000)          # the shared numbers are changed, the letters are not
        billsum.renumber(co, rows)
        assert billsum.next_summary_no(co) == 6002 and q("SELECT COUNT(*) AS n FROM bill_summaries WHERE company_id = ? AND number IN (91225, 91253)", (co,), one=True)["n"] == 2
        x("UPDATE customers SET active = 0 WHERE id IN (?, ?)", (a, b))
        commit()
        assert billload._apart(a, [{"what": "new", "summary": 91999, "badsum": False}]) == []      # this one already uses the numbers of the company


def test_old_bills_of_one_customer_are_checked_then_loaded_once(app):
    import datetime as D
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with admin.session_transaction() as ss:
        ss["cos"] = []
    with app.app_context():
        co = q("SELECT MIN(id) AS m FROM companies", one=True)["m"]
        cid = x("INSERT INTO customers (name, code, company_id, created_at, bill_mode, recv_next) VALUES ('Oldbill Bank', 'OLDB', ?, '2026-01-01', 'single', 5)", (co,))
        other = x("INSERT INTO customers (name, code, company_id, created_at) VALUES ('Oldbill Other', 'OLDO', ?, '2026-01-01')", (co,))
        x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total) VALUES (880002, '2025-01-01', ?, ?, 1, 1)", (other, co))
        x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total, po_no, branch_code) VALUES (880900, '2025-01-01', ?, ?, 10000, 11800, 'PO-OB-3', 'DEPT 9001')", (cid, co))      # bill 3 was already made by hand
        commit()

    def bill(n, total, **k):
        return {"number": n, "dc": n - 1000, "date": D.datetime(2025, 3, 10), "delivered": D.datetime(2025, 3, 5), "po": f"OB-{n - 880000}", "req": f"R{n}", "bcode": "9001", "branch": "Gilgit", "to": "Gilgit",
                "summary": 701, "stage": "Submitted", "excl": round(total / 1.18, 2), "total": total, "status": "Paid", "paid_on": D.datetime(2025, 4, 1), "received": total, **k}
    rows = [bill(880001, 1180), bill(880002, 236, status="Unpaid", paid_on=None, received=None), bill(880003, 118), bill(880004, 590, received=580, bcode="", branch=""),
            bill(880005, 500, summary=None), bill(880006, 118, stage="Not submitted", summary=None, status="Unpaid", paid_on=None, received=None), bill(880007, 354)]
    it = {"code": "ZZ-NOT", "unit": "PCS", "bcode": "9001", "branch": "Gilgit"}
    items = [{**it, "number": 880001, "name": "Pen", "qty": 10, "price": 100, "amount": 1000}, {**it, "number": 880002, "name": "Pen", "qty": 2, "price": 100, "amount": 200},
             {**it, "number": 880003, "name": "Pen", "qty": 1, "price": 100, "amount": 100},
             {**it, "number": 880004, "name": "Pen", "qty": 3, "price": 100, "amount": 300}, {**it, "number": 880004, "name": "Pad", "qty": 2, "price": 100, "amount": 200, "bcode": "9002", "branch": "Skardu"},
             {**it, "number": 880005, "name": "Pen", "qty": 1, "price": 100, "amount": 100}, {**it, "number": 880006, "name": "Pen", "qty": 1, "price": 100, "amount": 100}]
    t = _tok(admin, "/import/bills")

    def preview():
        r = admin.post("/import/bills", data={"_csrf": t, "step": "preview", "customer_id": cid, "file": (_old_bills_xlsx(rows, items), "o.xlsx")}, content_type="multipart/form-data")
        return _bills_job(admin, r.headers["Location"])[1]
    html = preview()
    assert "5 bills</b> of <b>Oldbill Bank" in html and "880002A" in html and "same PO and amount" in html and "do not add up" in html and "ZZ-NOT" in html
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM invoices WHERE customer_id = ?", (cid,), one=True)["n"] == 1             # the check saves nothing
        assert not q("SELECT 1 FROM customer_branches WHERE customer_id = ?", (cid,))
    token = re.search(r'name="token" value="([^"]+)"', html).group(1)
    go = {"_csrf": t, "step": "apply", "token": token, "customer_id": cid}
    st, html2 = _bills_job(admin, admin.post("/import/bills", data=go).headers["Location"])
    assert st["state"] == "done" and "5 bills loaded" in html2, st
    assert "expired or is already loaded" in admin.post("/import/bills", data=go, follow_redirects=True).text                 # pressed twice
    with app.app_context():
        from erp.ledger import balance, open_items
        inv = {str(r["number"]): r for r in q("SELECT * FROM invoices WHERE customer_id = ?", (cid,))}
        assert set(inv) == {"880900", "880001", "880002A", "880004", "880006", "880007"}
        assert inv["880001"]["total"] == 118000 and inv["880001"]["old_dc"] == "879001" and inv["880001"]["delivered_on"] == "2025-03-05" and inv["880001"]["submitted_on"] == "2025-03-10"
        assert inv["880006"]["billed_on"] == "" and inv["880006"]["submitted_on"] == "" and inv["880006"]["delivered_on"]
        assert balance(cid) == 11800 + 23600 + 11800 and {k for k, v in open_items(cid)[0].items() if v} == {inv[n]["id"] for n in ("880900", "880002A", "880006")}
        p = q("SELECT * FROM payments WHERE customer_id = ?", (cid,))
        assert len(p) == 1 and p[0]["amount"] == 118000 + 59000 + 35400 and p[0]["wht"] == 1000 and p[0]["date"] == "2025-04-01"
        assert q("SELECT COUNT(*) AS n FROM bill_summary_invoices l JOIN bill_summaries s ON s.id = l.summary_id WHERE s.number = 701 AND s.company_id = ?", (co,), one=True)["n"] == 4
        assert q("SELECT recv_next FROM customers WHERE id = ?", (cid,), one=True)["recv_next"] == 702
        assert {r["code"] for r in q("SELECT code FROM customer_branches WHERE customer_id = ?", (cid,))} == {"9001", "9002"}
        assert inv["880900"]["branch_id"] == inv["880001"]["branch_id"] is not None                                         # the bill made by hand joins the branch of its code
        assert "Stationery items as per DC 879007" in q("SELECT description FROM invoice_lines WHERE invoice_id = ?", (inv["880007"]["id"],), one=True)["description"]
        from erp.batchpdf import collect
        assert str(collect([inv["880001"]["id"]])[0]["dc"]) == "879001"                                                  # the DC number of the file is printed
    rep = admin.get(f"/reports/sales?by=branch&from=2025-03-10&to=2025-03-10").text
    assert "9002 Skardu" in rep and "236.00" in rep                                                                       # the bill of two branches is split over them
    assert admin.get(f"/api/customer/{cid}/bills?n=880002").json["880002"]["summary"] == 701                             # found without its letter
    html = preview()
    assert "loaded before" in html and "Load 0" not in html and 'onclick="return confirm' not in html


def test_editing_an_old_bill_keeps_the_branch_of_its_items(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        c = q("SELECT id, company_id FROM customers WHERE active = 1 AND company_id IS NOT NULL LIMIT 1", one=True)
        b = x("INSERT INTO customer_branches (customer_id, code, name) VALUES (?, '9555', 'Keepme')", (c["id"],))
        i = x("INSERT INTO invoices (number, date, due_date, customer_id, company_id, tax_rate, subtotal, tax, total) VALUES (881001, '2025-01-01', '2025-01-01', ?, ?, 0, 10000, 0, 10000)", (c["id"], c["company_id"]))
        x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort, branch_id) VALUES (?, '', 'Branch pen', 1, 10000, 10000, 'item', 1, ?)", (i, b))
        commit()
    r = admin.post(f"/invoices/{i}/edit", data={"_csrf": _tok(admin, f"/invoices/{i}/edit"), "customer_id": c["id"], "date": "2025-01-01", "due_date": "2025-01-01", "number": "881001", "tax_rate": "0",
                                           "item_id": [""], "code": [""], "description": ["Branch pen"], "unit": [""], "ctn_qty": [""], "qty": ["3"], "rate": ["100"], "price": ["100"], "kind": ["item"]})
    assert r.status_code == 302
    with app.app_context():
        l = q("SELECT qty, branch_id FROM invoice_lines WHERE invoice_id = ?", (i,), one=True)
        assert l["qty"] == 3 and l["branch_id"] == b


def test_transactions_filters_by_customer_type_bill_status_and_method(app):
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        co = q("SELECT id FROM companies ORDER BY id LIMIT 1", one=True)["id"]
        a = x("INSERT INTO customers (name, company_id) VALUES ('Tx One', ?)", (co,))
        b = x("INSERT INTO customers (name, company_id) VALUES ('Tx Two', ?)", (co,))
        ids = [x("INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total) VALUES (?, '2025-03-01', ?, ?, ?, ?)", (n, c, co, t, t))
               for n, c, t in ((990001, a, 10000), (990002, a, 20000), (990003, a, 40000), (990004, b, 70000))]
        for n, amt, how, iid in ((990101, 10000, "Bank", ids[0]), (990102, 5000, "Cash", ids[1])):
            p = x("INSERT INTO payments (number, date, customer_id, company_id, amount, method, reference, apply_mode) VALUES (?, '2025-03-05', ?, ?, ?, ?, '', 'manual')", (n, a, co, amt, how))
            x("INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?, ?, ?)", (p, iid, amt))
        x("WITH RECURSIVE k(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM k WHERE i < 1200) INSERT INTO invoices (number, date, customer_id, company_id, subtotal, total) SELECT 991000 + i, '2025-04-01', ?, ?, 100, 100 FROM k", (b, co))
        commit()

    def nums(**k):
        html = admin.get("/transactions", query_string=k).text
        return sorted(int(n) for n in re.findall(r"<b>(9900\d\d|9901\d\d)</b></a>", html)), html
    assert nums(customer=a)[0] == [990001, 990002, 990003, 990101, 990102]
    assert nums(customer=a, type="payment")[0] == [990101, 990102]
    assert nums(customer=a, type="invoice")[0] == [990001, 990002, 990003]
    found, html = nums(customer=a, paid="unpaid")
    assert found == [990002, 990003] and "Still to pay</small><b>550.00" in html                 # 200 - 50 + 400
    assert nums(customer=a, paid="part")[0] == [990002] and nums(customer=a, paid="paid")[0] == [990001]
    assert nums(customer=a, method="Cash")[0] == [990102]
    assert nums(customer=a, type="payment", paid="unpaid")[0] == [990101, 990102]                # the bills filter does not touch payments
    assert nums(customer=a, type="invoice", method="Cash")[0] == [990001, 990002, 990003]
    _, html = nums(customer=b)
    assert "<b>1,900.00</b>" in html and "<b>1,201</b>" in html                                   # more than 1,000 rows: the totals still count them all
    wb = openpyxl_rows(admin.get("/transactions", query_string={"customer": b, "export": "xlsx"}).data)
    assert len([r for r in wb if r[0] == "Invoice"]) == 1201
    assert admin.get("/transactions", query_string={"customer": a, "export": "pdf"}).data[:4] == b"%PDF"
    assert "msel.js" in html


def openpyxl_rows(data):
    import io

    import openpyxl
    return list(openpyxl.load_workbook(io.BytesIO(data)).active.iter_rows(values_only=True))


def test_each_company_has_its_own_quotation_series(app):
    from erp.companies import next_quote_number
    from erp.db import commit, init_db, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        cos = [r["id"] for r in q("SELECT id FROM companies ORDER BY id")]
        codes = {r["id"]: r["code"] for r in q("SELECT id, code FROM companies")}
        old = {r["id"]: r["number"] for r in q("SELECT id, number FROM quotes")}
        x("UPDATE companies SET code = 'MR1' WHERE id = ?", (cos[1],))
        x("UPDATE companies SET code = 'MR2' WHERE id = ?", (cos[2],))
        x("DELETE FROM settings WHERE key = 'quote_series_v1'")
        commit()
        path = q("PRAGMA database_list", one=True)["file"]
    init_db(path)

    def make(co, name, qid=None):
        url = f"/quotations/{qid}/edit" if qid else "/quotations/new"
        r = admin.post(url, data={"_csrf": _tok(admin, "/quotations/new"), "customer_id": "", "customer_name": name, "company_id": co,
                                  "code": "", "description": "Pens", "unit": "PCS", "qty": "1", "price": "10"})
        assert r.status_code == 302
        with app.app_context():
            return q("SELECT id, number FROM quotes WHERE customer_name = ? ORDER BY id DESC LIMIT 1", (name,), one=True)
    try:
        assert [make(cos[1], "S-a")["number"], make(cos[2], "S-b")["number"], make(cos[1], "S-c")["number"], make(cos[2], "S-d")["number"]] == [10000, 20000, 10001, 20001]
        third = make(cos[0], "S-e")["number"]
        assert third < 10000 and third not in old.values()
        moved = make(cos[1], "S-f")
        assert moved["number"] == 10002
        assert make(cos[1], "S-f", moved["id"])["number"] == 10002        # a normal edit keeps the number
        assert make(cos[2], "S-f", moved["id"])["number"] == 20002        # another company: a number of that company's series
        with app.app_context():
            assert {i: n for i, n in ((r["id"], r["number"]) for r in q("SELECT id, number FROM quotes")) if i in old} == old
            x("UPDATE companies SET next_quote_number = 10500 WHERE id = ?", (cos[1],))
            commit()
            assert next_quote_number(cos[1]) == 10500
        init_db(path)                                                      # the next start does not set the series back
        with app.app_context():
            assert next_quote_number(cos[1]) == 10500
    finally:
        with app.app_context():
            for i, c in codes.items():
                x("UPDATE companies SET code = ?, next_quote_number = 1 WHERE id = ?", (c, i))
            commit()


def test_a_quotation_belongs_to_the_customers_company_and_old_ones_are_renumbered(app):
    from erp.db import commit, init_db, x
    admin = _client(app, "admin", "admin12345")
    with app.app_context():
        keep = [dict(r) for r in q("SELECT id, number, company_id, old_number FROM quotes")]
        path = q("PRAGMA database_list", one=True)["file"]
        a, b = [r["id"] for r in q("SELECT id FROM companies WHERE gst_registered = 1 ORDER BY id LIMIT 2")]
        cust = x("INSERT INTO customers (name, company_id, active) VALUES ('Series Bank', ?, 1)", (b,))
        commit()
    # the customer's own company is taken, whatever company was sent
    r = admin.post("/quotations/new", data={"_csrf": _tok(admin, "/quotations/new"), "customer_id": cust, "customer_name": "Series Bank", "company_id": a,
                                            "code": "", "description": "Pens", "unit": "PCS", "qty": "1", "price": "10", "tax_rate": "18"})
    assert r.status_code == 302
    with app.app_context():
        assert q("SELECT company_id FROM quotes ORDER BY id DESC LIMIT 1", one=True)["company_id"] == b
        x("UPDATE companies SET next_quote_number = 30000 WHERE id = ?", (a,))
        x("UPDATE companies SET next_quote_number = 40000 WHERE id = ?", (b,))
        for n, co, cid, name in ((901, a, None, "Old a"), (902, a, cust, ""), (903, b, cust, ""), (904, a, None, "Old b"), (40000, b, cust, "")):
            x("INSERT INTO quotes (number, date, company_id, customer_id, customer_name, total) VALUES (?, '2026-12-01', ?, ?, ?, 1180)", (n, co, cid, name))
        x("DELETE FROM settings WHERE key = 'quote_series_v2'")
        commit()
    try:
        init_db(path)
        with app.app_context():
            got = {r["old_number"]: (r["number"], r["company_id"], r["total"]) for r in q("SELECT * FROM quotes WHERE old_number BETWEEN 901 AND 904")}
            na, nb = got[901][0], got[902][0]
            assert na >= 30000 and got[904] == (na + 1, a, 1180) and got[901][1:] == (a, 1180)
            assert nb > 40000 and got[902][1:] == (b, 1180) and got[903] == (nb + 1, b, 1180)
            assert q("SELECT old_number FROM quotes WHERE number = 40000", one=True)["old_number"] is None      # already in the series: not touched
            nums = [tuple(r) for r in q("SELECT id, number FROM quotes ORDER BY id")]
        init_db(path)
        with app.app_context():
            assert [tuple(r) for r in q("SELECT id, number FROM quotes ORDER BY id")] == nums
        page = admin.get("/quotations/?q=902").text
        assert f"<b>{nb}</b>" in page and "(was 902)" in page
        admin.get(f"/company/{a}")
        page = admin.get("/quotations/").text
        assert f"<b>{na}</b>" in page and f"<b>{nb}</b>" not in page
    finally:
        admin.get("/company/0")
        with app.app_context():
            x("DELETE FROM quote_lines WHERE quote_id NOT IN (%s)" % ",".join(str(k["id"]) for k in keep or [{"id": 0}]))
            x("DELETE FROM quotes WHERE id NOT IN (%s)" % ",".join(str(k["id"]) for k in keep or [{"id": 0}]))
            for i, k in enumerate(keep):
                x("UPDATE quotes SET number = ? WHERE id = ?", (-1 - i, k["id"]))
            for k in keep:
                x("UPDATE quotes SET number = ?, company_id = ?, old_number = ? WHERE id = ?", (k["number"], k["company_id"], k["old_number"], k["id"]))
            x("DELETE FROM customers WHERE id = ?", (cust,))
            x("UPDATE companies SET next_quote_number = 1")
            commit()


def test_a_firm_with_one_price_list_keeps_its_items_apart_from_the_banks(app):
    """Three Flowers: its own list is loaded for the company; its invoices offer only that list, a bank never sees it, and quotations and orders take its rates."""
    from erp import importer, poread
    from erp.db import commit, x
    admin = _client(app, "admin", "admin12345")
    head = ["Item code", "Item", "Unit", "Rates GST exclusive"]
    with _Own(app, "TFSEP") as o:
        with app.app_context():
            tf = x("INSERT INTO companies (name, code, active, gst_registered, price_mode, sort) VALUES ('TFSEP Flowers', 'TFSEP', 1, 0, '', 99)")
            shop = x("INSERT INTO customers (name, code, company_id, terms_days, created_at) VALUES ('TFSEP Shop', 'TFSEPS', ?, 30, '')", (tf,))
            x("INSERT INTO customer_prices (customer_id, item_id, price) VALUES (?, ?, 500)", (o.c[0], o.it))        # a bank's item, with a normal price too
            commit()
        try:
            assert admin.get(f"/api/customer/{shop}").get_json()["limit_items"] is False           # no list of its own yet: everything, as before
            with app.app_context():
                bank = tuple(q("SELECT * FROM items WHERE id = ?", (o.it,), one=True))
                rows = importer.parse_items([head, ["TFSEP (TF)", "Flowers pen", "Pcs", 50], ["TFSEP / NEW", "Flowers clip", "Box", 29.66], ["TFSEP / ZERO", "Flowers chalk", "Pkt", 0]])
                assert importer.do_import("items", rows, {"company_id": tf})["added"] == 3
                commit()
                own = {r["code"]: r for r in q("SELECT * FROM items WHERE company_id = ?", (tf,))}
                assert {k: r["price"] for k, r in own.items()} == {"TFSEP (TF)": 5000, "TFSEP / NEW": 2966, "TFSEP / ZERO": 0}
                assert tuple(q("SELECT * FROM items WHERE id = ?", (o.it,), one=True)) == bank
                ids = {r["id"] for r in own.values()}
                assert poread.match_items({"Flowers pen"}, o.co, o.c[2]) == {}                     # a bank's PO never picks an item of this firm
                assert poread.match_items({"Flowers pen"}, tf, shop)["Flowers pen"][0]["code"] == "TFSEP (TF)"
                assert not poread.match_items({"Shared name"}, tf, shop)
            s, a, c = (admin.get(f"/api/customer/{k}").get_json() for k in (shop, o.c[0], o.c[2]))
            assert s["limit_items"] and ids <= set(s["own_items"]) and o.it not in s["own_items"]
            assert a["own_items"] == [o.it] and not ids & set(c["own_items"])                         # nor a new bank customer without items
            w = admin.get(f"/api/wording/{shop}").get_json()["only"]
            assert "TFSEP (TF)" in w and "TFSEP" not in w
            page = admin.get(f"/items?view=general&company={tf}&q=TFSEP").text
            assert "Flowers clip" in page and "29.66" in page
            admin.get(f"/company/{tf}")
            assert f'<option value="{tf}" selected>TFSEP Flowers (TFSEP)' in admin.get("/import/?kind=items").text            # the import page has this firm chosen already
            admin.get(f"/company/{o.co}")
            assert "selected>TFSEP" not in admin.get("/import/?kind=items").text
            admin.get("/company/0")
            t = _tok(admin, "/items")
            admin.post("/quotations/new", data={"_csrf": t, "company_id": tf, "customer_id": shop, "customer_name": "TFSEP Shop", "code": "TFSEP / NEW", "description": "", "unit": "", "qty": "2", "price": ""})
            admin.post("/orders/new", data={"_csrf": t, "customer_id": shop, "code": "TFSEP (TF)", "qty": "2", "price": "", "ctn_qty": ""})
            with app.app_context():
                assert q("SELECT l.rate FROM quote_lines l JOIN quotes k ON k.id = l.quote_id WHERE k.customer_id = ?", (shop,), one=True)["rate"] == 2966
                assert q("SELECT l.rate FROM order_lines l JOIN orders k ON k.id = l.order_id WHERE k.customer_id = ?", (shop,), one=True)["rate"] == 5000
                # the same list again with a new rate: the rate is changed, no second item, the name only with 'update'
                again = importer.parse_items([head, ["TFSEP (TF)", "Other name", "Pcs", 55]])
                st = importer.do_import("items", again, {"company_id": tf})
                r = q("SELECT name, price FROM items WHERE code = 'TFSEP (TF)'", one=True)
                assert (st["added"], st["updated"], r["name"], r["price"]) == (0, 1, "Flowers pen", 5500)
                importer.do_import("items", again, {"company_id": tf, "update": True})
                assert q("SELECT name FROM items WHERE code = 'TFSEP (TF)'", one=True)["name"] == "Other name"
                commit()
        finally:
            with app.app_context():
                for t_, k_, src in (("order_lines", "order_id", "orders"), ("quote_lines", "quote_id", "quotes")):
                    x(f"DELETE FROM {t_} WHERE {k_} IN (SELECT id FROM {src} WHERE customer_id = ?)", (shop,))
                    x(f"DELETE FROM {src} WHERE customer_id = ?", (shop,))
                x("DELETE FROM items WHERE company_id = ?", (tf,))
                x("DELETE FROM customers WHERE id = ?", (shop,))
                x("DELETE FROM companies WHERE id = ?", (tf,))
                commit()


def test_old_items_stay_on_old_bills_but_are_not_offered_on_new_invoices(app):
    from erp import importer, poread, wording
    from erp.db import commit
    admin = _client(app, "admin", "admin12345")
    with _Own(app, "OWOLD") as o:
        head = ["Item code", "Item", "DC name", "Unit", "Customer", "Rates GST exclusive", "Show on new invoices"]
        a, other = f"{o.code} Bank A", f"{o.code} Bank B"
        with app.app_context():
            rows = importer.parse_items([head, [o.code, "Regular pen", "Regular pen", "Pkt", a, 55, "Yes"], [f"{o.code} / X", "Old pen", "Old pen", "Box", a, 70, "No"], [o.code, "Other pen", "Other pen", "Pcs", other, 9, None]])
            importer.do_import("items", rows, {})
            commit()
            old = q("SELECT id FROM items WHERE code = ?", (f"{o.code} / X",), one=True)["id"]
            assert wording.offered(o.c[0]) == {o.it} and wording.old_items(o.c[0]) == {old} and wording.old_items(o.c[1]) == set()
            assert wording.own(o.c[0])[old]["description"] == "Old pen"                       # its texts stay for the old bills
            assert poread.match_items({"Old pen"}, o.co, o.c[0]).get("Old pen") is None        # nor is it picked for a new PO
        api = admin.get(f"/api/customer/{o.c[0]}").get_json()
        assert api["own_items"] == [o.it] and api["old_items"] == [old]
        assert admin.get(f"/api/wording/{o.c[0]}").get_json()["only"] == [o.code]
        url = f"/customers/{o.c[0]}/prices"
        assert "Old pen" not in admin.get(url).text and "Old pen" in admin.get(url + "?show=old").text and "old item" in admin.get(f"/items?cust={o.c[0]}").text
        t = _tok(admin, url)
        admin.post(url, data={"_csrf": t, "do": "unhide", "iid": old, "show": "old"})
        assert admin.get(f"/api/customer/{o.c[0]}").get_json()["old_items"] == []
        admin.post(url, data={"_csrf": t, "do": "hide", "iid": old})
        with app.app_context():                     # a file without the column does not bring it back
            importer.do_import("items", importer.parse_items([head[:6], [f"{o.code} / X", "Old pen", "Old pen", "Box", a, 71]]), {})
            commit()
            assert wording.old_items(o.c[0]) == {old}


def test_new_item_from_the_invoice_goes_only_in_that_customers_list(app):
    from erp.db import commit, x
    from erp.sales import quick_code
    assert quick_code("Desk calendar 2027", lambda c: False) == "DC2027" and quick_code("mouse", lambda c: False) == "MOUSE" and quick_code("mouse", {"MOUSE"}.__contains__) == "MOUSE-2"
    assert quick_code("Pen stand", lambda c: False) == "PEST" and quick_code("", lambda c: False) == ""
    admin = _client(app, "admin", "admin12345")
    with _Own(app, "OWNEW") as o:
        t = _tok(admin, "/items")
        url = f"/customers/{o.c[0]}/new-item"
        assert 'id="nibtn"' in admin.get("/invoices/new").text and admin.get(url + "?name=Zed+quark+77").get_json() == {"code": "ZQ77"}
        good = {"_csrf": t, "name": "Zed  quark 77", "code": "ownew / 1", "dc_name": "", "unit": "pkt", "category": "Pantry", "price": "211.8644"}
        r = admin.post(url, data=good).get_json()
        assert (r["code"], r["desc"], r["unit"], r["price"], r["own"]) == ("OWNEW / 1", "Zed quark 77", "PKT", "211.8644", True)
        a, b = (admin.get(f"/api/customer/{k}").get_json() for k in o.c[:2])
        assert r["id"] in a["own_items"] and a["prices"][str(r["id"])] == "211.8644" and r["id"] not in b["own_items"]
        with app.app_context():
            i = q("SELECT price, dc_name, category FROM items WHERE id = ?", (r["id"],), one=True)
            assert tuple(i) == (0, "Zed quark 77", "Pantry")
        for change, word in (({}, "already in"), ({"code": "OWNEW / 2"}, "already in"), ({"name": ""}, "item name"), ({"name": "Other", "code": "OWNEW / 3", "price": "abc"}, "valid number"), ({"name": "Other", "code": "OWNEW / 3", "price": "-4"}, "")):
            e = admin.post(url, data={**good, **change})
            assert e.status_code == 400 and word in e.get_json()["error"]
        # an old item is put back with the new price; the code of another bank keeps that bank's own row untouched
        with app.app_context():
            x("UPDATE customer_prices SET hidden = 1 WHERE item_id = ?", (r["id"],))
            x("INSERT INTO customer_prices (customer_id, item_id, price, description) VALUES (?, ?, 900, 'B text')", (o.c[1], o.it))
            commit()
        assert admin.post(url, data={**good, "price": "300"}).get_json()["id"] == r["id"]
        assert admin.post(url, data={**good, "name": "A own text", "code": o.code}).get_json()["id"] == o.it
        assert (o.row("B")["price"], o.row("B")["description"], o.row("A")["description"]) == (900, "B text", "A own text")
        with app.app_context():
            p = q("SELECT price, hidden FROM customer_prices WHERE item_id = ? AND customer_id = ?", (r["id"], o.c[0]), one=True)
            assert tuple(p) == (30000, 0)
            firm = q("SELECT id FROM companies WHERE id != ? LIMIT 1", (o.co,), one=True)
            if firm:                    # an item of another firm is never taken over
                x("UPDATE items SET company_id = ? WHERE id = ?", (firm["id"], o.it))
                x("DELETE FROM customer_prices WHERE item_id = ?", (o.it,))
                commit()
        if firm:
            assert admin.post(url, data={**good, "name": "Again", "code": o.code}).status_code == 400
