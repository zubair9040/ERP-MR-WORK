import re

from erp.db import commit, q, set_setting, x


def _client(app, user="admin", pw="admin12345"):
    c = app.test_client()
    t = re.search(r'name="_csrf" value="([^"]+)"', c.get("/login").text).group(1)
    assert c.post("/login", data={"username": user, "password": pw, "_csrf": t}).status_code == 302
    return c


def _csrf(c):
    return re.search(r'name="_csrf" value="([^"]+)"', c.get("/team/tasks").text).group(1)


def _post(c, url, body):
    return c.post(url, json=body, headers={"X-CSRF": _csrf(c)})


def _dc(req, cc, loc, lines):
    return {"req": req, "cc": cc, "loc": loc, "person": "Ali", "phone": "0300-1", "lines": [
        {"code": code, "name": name, "unit": "PCS", "qty": qty, "origQty": qty, "price": price, "tax": 0.18} for code, name, qty, price in lines]}


PO = "55555-001"


def _setup(app):
    with app.app_context():
        c = q("SELECT id, company_id FROM customers WHERE active = 1 ORDER BY company_id, id LIMIT 1", one=True)
        x("UPDATE companies SET hbl_enabled = 0")
        x("UPDATE companies SET hbl_enabled = 1, hbl_customer_id = ? WHERE id = ?", (c["id"], c["company_id"]))
        set_setting(f"hbl_next_dc_c{c['company_id']}", "56988")
        set_setting(f"hbl_dc_rule_c{c['company_id']}", "series")
        commit()
    return c["id"]


def test_import_gives_real_invoice_numbers_and_is_repeatable(app):
    cid = _setup(app)
    admin = _client(app)
    with app.app_context():
        before = q("SELECT MAX(number) AS m FROM invoices", one=True)["m"]
    body = {"po": PO, "date": "2026-11-09", "header": {"excl": 3508.5, "tax": 631.53, "incl": 4140.03},
            "dcs": [_dc("700001", "102", "102-BAHAWALPUR", [("SE00000581", "BALL PEN RED", 100, 6.48), ("SE00000085", "BALL PEN COUNTER SPRING", 50, 31.29)]),
                    _dc("700002", "105", "105-CHISHTIAN", [("SE00000581", "BALL PEN RED", 200, 6.48)])]}
    r = _post(admin, "/hbl/api/import", body).json
    assert r["ok"] and len(r["created"]) == 2
    nums = [c["dc"] for c in r["created"]]
    invs = [c["inv"] for c in r["created"]]
    assert nums == [56988, 56989] and invs[1] == invs[0] + 1 and invs[0] > before
    with app.app_context():
        inv = q("SELECT * FROM invoices WHERE number = ?", (invs[0],), one=True)
        assert inv["subtotal"] == 221250 and inv["tax"] == 39825 and inv["total"] == 261075 and inv["customer_id"] == cid and inv["po_no"] == PO
        assert q("SELECT COUNT(*) AS n FROM invoice_lines WHERE invoice_id = ?", (inv["id"],), one=True)["n"] == 2
        assert q("SELECT batch_id FROM invoices WHERE id = ?", (inv["id"],), one=True)["batch_id"]
    again = _post(admin, "/hbl/api/import", body).json
    assert again["created"] == [] and again["skipped"] == 2
    st = admin.get(f"/hbl/api/po/{PO}").json
    assert st["exists"] and [d["dc"] for d in st["dcs"]] == nums and st["bills"] == [] and st["header"]["incl"] == 4140.03


def test_partial_billing_in_parts_keeps_the_invoice_equal_to_what_was_billed(app):
    _setup(app)
    admin = _client(app)
    st = admin.get(f"/hbl/api/po/{PO}").json
    dc1, dc2 = st["dcs"][0]["dc"], st["dcs"][1]["dc"]
    inv2_no = st["dcs"][1]["inv"]
    line = lambda qty: {"code": "SE00000581", "name": "BALL PEN RED", "unit": "PCS", "qty": qty, "price": 6.48, "tax": 0.18}
    # first summary: DC 1 in full
    r = _post(admin, "/hbl/api/bill", {"po": PO, "date": "2026-11-10", "sumno": "501", "sinv": "9001", "dcs": [
        {"dc": dc1, "lines": [line(100), {**line(50), "code": "SE00000085", "name": "BALL PEN COUNTER SPRING", "price": 31.29}]}]})
    assert r.json["ok"]
    # second summary: only 120 of the 200 pens on DC 2 (partial)
    assert _post(admin, "/hbl/api/bill", {"po": PO, "date": "2026-11-12", "sumno": "502", "sinv": "9002", "dcs": [{"dc": dc2, "lines": [line(120)]}]}).json["ok"]
    with app.app_context():
        inv2 = q("SELECT * FROM invoices WHERE number = ?", (inv2_no,), one=True)
        assert inv2["subtotal"] == 77760 and inv2["total"] == 91757  # 120 x 6.48 = 777.60 + 18%
    # third summary: the remaining 80
    assert _post(admin, "/hbl/api/bill", {"po": PO, "date": "2026-12-01", "sumno": "503", "sinv": "9003", "dcs": [{"dc": dc2, "lines": [line(80)]}]}).json["ok"]
    with app.app_context():
        inv2 = q("SELECT * FROM invoices WHERE number = ?", (inv2_no,), one=True)
        assert inv2["subtotal"] == 129600 and inv2["total"] == 152928  # all 200 pens
        assert q("SELECT qty FROM invoice_lines WHERE invoice_id = ?", (inv2["id"],), one=True)["qty"] == 200
    st = admin.get(f"/hbl/api/po/{PO}").json
    assert sorted({b["sumno"] for b in st["bills"]}) == ["501", "502", "503"] and st["next_summary"] == 504 and st["next_sinv"] == 9004


def test_billing_numbers_cannot_be_reused_and_cancelled_lines_drop_off(app):
    _setup(app)
    admin = _client(app)
    st = admin.get(f"/hbl/api/po/{PO}").json
    dc2 = st["dcs"][1]["dc"]
    bad = _post(admin, "/hbl/api/bill", {"po": PO, "sumno": "501", "sinv": "9500", "dcs": [{"dc": dc2, "lines": []}]})
    assert bad.status_code == 400 and "already used" in bad.json["error"]
    assert _post(admin, "/hbl/api/bill", {"po": PO, "sumno": "", "sinv": "1", "dcs": []}).status_code == 400


def test_hbl_pages_need_back_office_rights(app):
    admin = _client(app)
    assert admin.get("/hbl/").status_code == 200 and admin.get("/hbl/app").status_code == 302 and admin.get("/hbl/items").status_code == 200
    look = admin.get("/hbl/api/lookup").json
    assert len(look["PRICES"]) > 200
    rep = _client(app, "rizwan", "rizwan123")
    assert rep.get("/hbl/").status_code == 403 and rep.get("/hbl/api/lookup").status_code == 403


def test_hbl_invoices_work_with_the_normal_erp_pages(app):
    _setup(app)
    admin = _client(app)
    st = admin.get(f"/hbl/api/po/{PO}").json
    with app.app_context():
        inv = q("SELECT id, batch_id FROM invoices WHERE number = ?", (st["dcs"][0]["inv"],), one=True)
    for url in (f"/po/{inv['batch_id']}", "/po/", f"/invoices/{inv['id']}?summary=1", f"/invoices/{inv['id']}/edit", f"/invoices/{inv['id']}.pdf",
                f"/invoices/{inv['id']}/dc.pdf", "/invoices"):
        assert admin.get(url).status_code == 200, url


def test_hbl_customer_is_found_automatically_and_branches_load_by_themselves(app):
    admin = _client(app)
    with app.app_context():
        c = q("SELECT id, company_id FROM customers WHERE active = 1 ORDER BY company_id, id LIMIT 1", one=True)
        x("UPDATE companies SET hbl_enabled = 0")
        x("UPDATE companies SET hbl_enabled = 1, hbl_customer_id = NULL WHERE id = ?", (c["company_id"],))
        x("DELETE FROM customer_branches WHERE customer_id = ?", (c["id"],))
        x("UPDATE customers SET name = 'HBL Head Office (test)' WHERE id = ?", (c["id"],))
        commit()
    # no customer chosen: a clear message, not a bare 400
    look = admin.get("/hbl/api/lookup").json
    assert look["customer"] is True and len(look["ADDR"]) > 2000  # exactly one customer looks like HBL: picked, branches loaded
    with app.app_context():
        assert q("SELECT hbl_customer_id FROM companies WHERE id = ?", (c["company_id"],), one=True)["hbl_customer_id"] == c["id"]
    with app.app_context():
        x("UPDATE companies SET hbl_customer_id = NULL WHERE id = ?", (c["company_id"],))
        x("UPDATE customers SET name = 'Some Shop' WHERE id = ?", (c["id"],))
        commit()
    r = admin.get("/hbl/api/po/99999-001")
    assert r.status_code == 400 and "Setup" in r.json["error"]


def test_default_dc_number_is_the_invoice_number_and_invoices_screen_ticks_and_delivery(app):
    cid = _setup(app)
    with app.app_context():
        x("DELETE FROM settings WHERE key LIKE 'hbl_dc_rule_c%'")
        commit()
    admin = _client(app)
    body = {"po": "66666-001", "date": "2026-11-09", "header": {"excl": 100, "tax": 18, "incl": 118},
            "dcs": [_dc("800001", "102", "102-BAHAWALPUR", [("SE00000581", "BALL PEN RED", 100, 6.48)]),
                    _dc("800002", "105", "105-CHISHTIAN", [("SE00000581", "BALL PEN RED", 200, 6.48)])]}
    r = _post(admin, "/hbl/api/import", body).json
    assert r["ok"] and all(c["dc"] == c["inv"] for c in r["created"])
    page = admin.get("/invoices?po=66666-001").text
    assert "selform" in page and str(r["created"][0]["inv"]) in page
    ids = []
    with app.app_context():
        ids = [q("SELECT id FROM invoices WHERE number = ?", (c["inv"],), one=True)["id"] for c in r["created"]]
    t = _csrf(admin)
    resp = admin.post("/hbl/delivered", data={"_csrf": t, "inv": [str(i) for i in ids], "state": "yes"})
    assert resp.status_code in (200, 302)
    with app.app_context():
        row = q("SELECT delivered_on FROM invoices WHERE id = ?", (ids[0],), one=True)
        assert row["delivered_on"]
    sb = admin.post("/hbl/submitted", data={"_csrf": t, "inv": [str(i) for i in ids], "state": "yes"})
    assert sb.status_code in (200, 302)
    with app.app_context():
        assert all(q("SELECT submitted_on FROM invoices WHERE id = ?", (i,), one=True)["submitted_on"] for i in ids)
    pk = admin.get("/hbl/app?" + "&".join(f"inv={i}" for i in ids))
    assert pk.status_code == 200


def _master_xlsx():
    import datetime
    import io

    import openpyxl
    wb = openpyxl.Workbook()
    s = wb.active
    s.title = "SUMMARY_INVOICES"
    s.append(["Summary / Invoice No", "Invoice Date", "No. of Bills", "Amount Excl GST", "GST Amount", "Invoice Amount (Net)", "Bank Invoice No", "PO No",
              "Payment Received Date", "Payment Received Amount", "Balance", "Status"])
    s.append([100, datetime.datetime(2026, 11, 1), 2, 1000, 180, 1180, None, "48466-1", datetime.datetime(2026, 11, 20), 1127, 53, "PAID"])
    s.append([101, datetime.datetime(2026, 11, 28), 1, 500, 90, 590, None, "48466-2", None, None, None, "UNPAID"])
    s.append([49320, datetime.datetime(2026, 1, 5), 1, None, None, 51920, None, "manually", None, None, None, "UNPAID"])   # odd manual number
    b = wb.create_sheet("BILLS")
    b.append(["Summary", "Summary Date", "Branch Code", "DC No", "Bill Invoice No", "ST No", "Req", "PO", "Branch", "Exempt", "Excl", "GST", "Net", "Paid", "Source"])
    b.append([100, datetime.datetime(2026, 11, 1), "102", 700, 1700, 55, "R1", "48466-1", "BAHAWALPUR", 0, 500, 90, 590, None, "x"])
    b.append([100, datetime.datetime(2026, 11, 1), "105", 701, 1701, 55, "R2", "48466-1", "CHISHTIAN", 0, 500, 90, 590, None, "x"])
    b.append([101, datetime.datetime(2026, 11, 28), "102", 702, 1702, 56, "R3", "48466-2", "BAHAWALPUR", 0, 500, 90, 590, None, "x"])
    p = wb.create_sheet("PAYMENTS")
    p.append(["Bank inv", "Summary", "Inv date", "Pay date", "Inv amt", "Paid", "Ded %", "Short"])
    p.append([100, 100, datetime.datetime(2026, 11, 1), datetime.datetime(2026, 11, 20), 1180, 1127, 4.5, 53])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def test_old_record_loads_sets_numbers_and_can_be_searched(app):
    cid = _setup(app)
    admin = _client(app)
    t = _csrf(admin)
    r = admin.post("/hbl/history/upload", data={"_csrf": t, "master": (_master_xlsx(), "m.xlsx")}, content_type="multipart/form-data", follow_redirects=True)
    assert r.status_code == 200 and "History loaded: 3 summaries, 3 bills, 1 bank payments" in r.text and "next summary no 102" in r.text.replace("Next summary no", "next summary no")
    with app.app_context():
        company = q("SELECT id, next_invoice_number FROM companies WHERE id = (SELECT company_id FROM customers WHERE id = ?)", (cid,), one=True)
        from erp.db import settings
        s = settings()
        assert s[f"hbl_next_dc_c{company['id']}"] == "703" and s[f"hbl_next_sumno_c{company['id']}"] == "102" and s[f"hbl_next_sinv_c{company['id']}"] == "57"
        assert company["next_invoice_number"] >= 1703
    assert "101" in admin.get("/hbl/history?q=702").text and "48466-2" in admin.get("/hbl/history?q=48466-2").text
    assert "BAHAWALPUR" in admin.get("/hbl/history/100").text and "4.5" in admin.get("/hbl/history/100").text
    # a PO that is already in the old record is flagged when imported again
    body = {"po": "48466-2", "date": "2026-12-01", "header": {"excl": 100, "tax": 18, "incl": 118}, "dcs": [_dc("800010", "102", "102-BAHAWALPUR", [("SE00000581", "BALL PEN RED", 100, 6.48)])]}
    j = _post(admin, "/hbl/api/import", body).json
    assert j["ok"] and "already in your old HBL record" in j["history"] and "summary 101" in j["history"]


def test_open_invoices_import_with_memo_on_the_chosen_customer(app):
    import io

    import openpyxl
    cid = _setup(app)
    admin = _client(app)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Type", "Date", "Num", "Name", "Due Date", "Amount", "Open Balance", "Memo"])
    ws.append(["Invoice", "2026-11-28", 91001, "WHOEVER", None, 590, 590, "HBL summary 91001, PO 48466-2, 1 bill"])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    t = _csrf(admin)
    r = admin.post("/import/", data={"_csrf": t, "kind": "open_invoices", "force_customer": str(cid), "cutover": "2026-12-01", "file": (buf, "o.xlsx")},
                   content_type="multipart/form-data")
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    admin.post("/import/", data={"_csrf": t, "step": "confirm", "token": token})
    with app.app_context():
        inv = q("SELECT * FROM invoices WHERE number = 91001", one=True)
        assert inv["customer_id"] == cid and inv["total"] == 59000 and "Imported" in inv["notes"]
        assert q("SELECT description FROM invoice_lines WHERE invoice_id = ?", (inv["id"],), one=True)["description"] == "HBL summary 91001, PO 48466-2, 1 bill"
        assert q("SELECT COUNT(*) n FROM customers WHERE name = 'WHOEVER'", one=True)["n"] == 0


def test_gst_invoice_own_series_linked_to_invoices_and_one_combined_hbl_bill(app):
    cid = _setup(app)
    admin = _client(app)
    with app.app_context():
        gst_co = q("SELECT id FROM companies WHERE gst_registered = 1 ORDER BY id LIMIT 1", one=True)["id"]
    body = {"po": "77777-001", "date": "2026-12-01", "header": {"excl": 100, "tax": 18, "incl": 118},
            "dcs": [_dc("910001", "102", "102-BAHAWALPUR", [("SE00000581", "BALL PEN RED", 100, 6.48), ("SE00000085", "BALL PEN COUNTER SPRING", 10, 31.29)]),
                    _dc("910002", "105", "105-CHISHTIAN", [("SE00000581", "BALL PEN RED", 200, 6.48)]),
                    _dc("910003", "106", "106-OTHER", [("SE00000581", "BALL PEN RED", 50, 6.48)])]}
    created = _post(admin, "/hbl/api/import", body).json["created"]
    nums = [c["inv"] for c in created]
    t = _csrf(admin)
    # preview, then make ONE combined GST invoice for the 3 DC invoices (typed as a range)
    rng = f"{min(nums)}-{max(nums)}"
    pv = admin.post("/gst-invoices/new", data={"_csrf": t, "step": "preview", "numbers": rng, "company_id": str(gst_co), "tax_rate": "18", "date": "2026-12-02"})
    assert pv.status_code == 200 and "MR-50001" in pv.text and "STATIONERY ITEMS" in pv.text and "BALL PEN RED" not in pv.text
    ids = []
    with app.app_context():
        ids = [q("SELECT id FROM invoices WHERE number = ?", (n,), one=True)["id"] for n in nums]
    mk = admin.post("/gst-invoices/new", data={"_csrf": t, "step": "save", "inv": [str(i) for i in ids], "company_id": str(gst_co), "tax_rate": "18", "date": "2026-12-02"})
    assert mk.status_code == 302
    with app.app_context():
        gi = q("SELECT * FROM gst_invoices ORDER BY id DESC", one=True)
        assert gi["number"] == 50001 and gi["prefix"] == "MR-" and gi["total"] == gi["subtotal"] + gi["tax"]
        assert gi["desc_text"] == "STATIONERY ITEMS" and gi["qty_text"] == "1 LOT"       # one line, the amount, nothing more
        assert q("SELECT COUNT(*) AS n FROM gst_invoice_lines WHERE gst_id = ?", (gi["id"],), one=True)["n"] == 0
        assert q("SELECT COUNT(*) AS n FROM gst_invoice_links WHERE gst_id = ?", (gi["id"],), one=True)["n"] == 3
        assert gi["subtotal"] == sum(q("SELECT subtotal FROM invoices WHERE id = ?", (i,), one=True)["subtotal"] for i in ids)
    assert "MR-50001" in admin.get("/invoices").text and "MR-50001" in admin.get("/gst-invoices/").text
    assert admin.get(f"/gst-invoices/{gi['id']}.pdf").status_code == 200 and "Make ONE GST invoice" in admin.get("/invoices").text
    # the same invoices cannot be put on a second GST invoice
    dup = admin.post("/gst-invoices/new", data={"_csrf": t, "step": "preview", "numbers": str(nums[0]), "company_id": str(gst_co), "tax_rate": "18"})
    assert "Already on a GST invoice" in dup.text
    # voiding frees them; the next GST invoice gets the next number
    admin.post(f"/gst-invoices/{gi['id']}/void", data={"_csrf": t})
    ok = admin.post("/gst-invoices/new", data={"_csrf": t, "step": "preview", "numbers": str(nums[0]), "company_id": str(gst_co), "tax_rate": "18"})
    assert "MR-50002" in ok.text and "Already on a GST invoice" not in ok.text
    # prefix / next number can be changed
    admin.post("/gst-invoices/numbering", data={"_csrf": t, "company_id": str(gst_co), "prefix": "MRE-", "next": "70001"})
    assert "MRE-70001" in admin.post("/gst-invoices/new", data={"_csrf": t, "step": "preview", "numbers": str(nums[0]), "company_id": str(gst_co), "tax_rate": "18"}).text


def test_hbl_billing_makes_the_linked_sales_tax_invoice_in_the_mr_series(app):
    with app.app_context():
        x("DELETE FROM gst_invoice_links")
        x("DELETE FROM gst_invoices")
        x("DELETE FROM settings WHERE key LIKE 'gst_%'")
        c = q("SELECT c.id, c.company_id FROM customers c JOIN companies co ON co.id = c.company_id WHERE co.gst_registered = 1 AND c.active = 1 ORDER BY c.company_id, c.id LIMIT 1", one=True)
        x("UPDATE companies SET hbl_enabled = 0")
        x("UPDATE companies SET hbl_enabled = 1, hbl_customer_id = ? WHERE id = ?", (c["id"], c["company_id"]))
        set_setting(f"hbl_dc_rule_c{c['company_id']}", "series")
        set_setting(f"hbl_next_dc_c{c['company_id']}", "88000")
        commit()
    admin = _client(app)
    po = "88888-001"
    body = {"po": po, "date": "2026-12-01", "header": {"excl": 100, "tax": 18, "incl": 118},
            "dcs": [_dc("920001", "102", "102-BAHAWALPUR", [("SE00000581", "BALL PEN RED", 100, 6.48)]), _dc("920002", "105", "105-CHISHTIAN", [("SE00000581", "BALL PEN RED", 200, 6.48)])]}
    assert _post(admin, "/hbl/api/import", body).json["ok"]
    st = admin.get(f"/hbl/api/po/{po}").json
    assert st["next_sinv"] == 50001                                          # the HBL pack offers the MR- series number
    line = lambda qty: {"code": "SE00000581", "name": "BALL PEN RED", "unit": "PCS", "qty": qty, "price": 6.48, "tax": 0.18}
    dcs = [{"dc": d["dc"], "lines": [line(100 if i == 0 else 200)]} for i, d in enumerate(st["dcs"])]
    assert _post(admin, "/hbl/api/bill", {"po": po, "date": "2026-12-02", "sumno": "23515", "sinv": "50001", "dcs": dcs}).json["ok"]
    with app.app_context():
        gi = q("SELECT * FROM gst_invoices WHERE number = 50001", one=True)
        assert gi and gi["prefix"] == "MR-" and gi["subtotal"] == 194400 and gi["tax"] == 34992
        assert gi["po_no"] == po and q("SELECT COUNT(*) AS n FROM gst_invoice_links WHERE gst_id = ?", (gi["id"],), one=True)["n"] == 2
    # printing the same billing again keeps ONE GST invoice; a different billing cannot take the same number
    assert _post(admin, "/hbl/api/bill", {"po": po, "date": "2026-12-02", "sumno": "23515", "sinv": "50001", "dcs": dcs}).json["ok"]
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM gst_invoices WHERE number = 50001", one=True)["n"] == 1
    assert admin.get(f"/hbl/api/po/{po}").json["next_sinv"] == 50002
    assert admin.get(f"/gst-invoices/{gi['id']}.pdf").status_code == 200


def test_search_finds_invoices_and_payments_by_anything_and_old_hbl_payments_show_up(app):
    cid = _setup(app)
    admin = _client(app)
    po = "31313-77"
    body = {"po": po, "date": "2026-12-01", "header": {"excl": 100, "tax": 18, "incl": 118},
            "dcs": [_dc("612345", "777", "777-SPECIAL BRANCH", [("SE00000581", "BALL PEN RED", 10, 6.48)])]}
    created = _post(admin, "/hbl/api/import", body).json["created"]
    inv = created[0]["inv"]
    with app.app_context():
        x("UPDATE invoices SET contact_person = 'Rana Tahir', contact_phone = '0345-1112223', deliver_to = 'Shop 9, Anarkali Bazar Lahore', courier = 'TCS', tracking_no = 'CN-424242' WHERE number = ?", (inv,))
        commit()
    for term in (str(inv), po, "612345", "SPECIAL BRANCH", "Rana Tahir", "0345-1112223", "Anarkali", "CN-424242", "BALL PEN RED"):
        html = admin.get("/invoices", query_string={"q": term}).text
        assert f">{inv}<" in html, term                                             # PO, REQ, branch, person, phone, address, tracking and item all find it
        assert f"{inv}" in admin.get("/transactions", query_string={"q": term}).text, term
    assert f">{inv}<" not in admin.get("/invoices", query_string={"q": "no-such-thing-xyz"}).text
    # a payment is found by its cheque no, the invoice it paid and the amount
    with app.app_context():
        c = q("SELECT customer_id FROM invoices WHERE number = ?", (inv,), one=True)["customer_id"]
    t = _csrf(admin)
    admin.post("/payments/new", data={"_csrf": t, "customer_id": str(c), "amount": "12.34", "method": "Cheque", "reference": "CHQ-998877", "date": "2026-12-02", "apply_mode": "auto"})
    for term in ("CHQ-998877", "12.34", "Cheque"):
        assert "CHQ-998877" in admin.get("/payments", query_string={"q": term}).text, term
    # the old HBL record's payments are shown in the Payments tab (searchable) and on the HBL customer's page
    admin.post("/hbl/history/upload", data={"_csrf": t, "master": (_master_xlsx(), "m.xlsx")}, content_type="multipart/form-data")
    assert "Old HBL payments" not in admin.get("/payments").text      # no longer shown on the Payments page
    assert "Old HBL record" in admin.get(f"/customers/{cid}").text


def _item_hist_xlsx():
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "ITEM_LINES"
    ws.append(["DATE", "PO NO", "CODE", "ITEM", "QTY", "PRICE", "BRANCH", "SOURCE", "AMOUNT"])
    ws.append(["2025-01-10", "48466-1", "SE1", "BALL PEN BLUE", 1000, 10, "0106", "PO sheet", 10000])
    ws.append(["2025-06-10", "48466-9", "SE1", "BALL PEN BLUE", 3000, 10, "0106", "PO sheet", 30000])
    ws.append(["2026-01-10", "48466-20", "SE2", "FILE COVER", 50, 20, "0107", "PO sheet", 1000])
    ws.append(["2023-01-10", "11111", "SE3", "OLD ITEM", 5, 100, "", "Record", 500])
    b = io.BytesIO()
    wb.save(b)
    b.seek(0)
    return b


def test_item_movement_report(app):
    admin = _client(app)
    _setup(app)
    t = _csrf(admin)
    with app.app_context():
        cid = q("SELECT id FROM companies WHERE hbl_enabled = 1", one=True)["id"]
        x("DELETE FROM hbl_company_items WHERE company_id = ?", (cid,))
        x("INSERT INTO hbl_company_items (company_id, code, name) VALUES (?, 'SE9', 'NEVER SOLD ITEM')", (cid,))
        commit()
    r = admin.post("/hbl/item-history/upload", data={"_csrf": t, "file": (_item_hist_xlsx(), "h.xlsx")}, content_type="multipart/form-data", follow_redirects=True)
    assert "4 item lines" in r.text
    page = admin.get("/hbl/item-report?from=2023-01-01&to=2026-06-30").text
    assert "BALL PEN BLUE" in page and "4,000" in page and "NEVER SOLD ITEM" in page and "Never sold" in page
    assert "Not selling" in admin.get("/hbl/item-report?from=2023-01-01&to=2026-06-30&show=dead").text
    assert "BALL PEN BLUE" not in admin.get("/hbl/item-report?from=2023-01-01&to=2026-06-30&show=never").text
    assert "Jan 2025" in admin.get("/hbl/item-report?from=2023-01-01&to=2026-06-30&view=months").text
    x_ = admin.get("/hbl/item-report?from=2023-01-01&to=2026-06-30&export=xlsx")
    assert x_.status_code == 200 and x_.data[:2] == b"PK"


def _dc_items_xlsx():
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DC_LINES"
    ws.append(["DC NO", "PO NO", "SE CODE", "ITEM", "UNIT", "QTY", "PRICE", "TAX"])
    ws.append([700, "48466-1", "SE00000081", "BALL PEN BLUE", "PCS", 50, 8.94, 0.18])
    ws.append([700, "48466-1", "SE00000085", "BALL PEN COUNTER SPRING", "PCS", 10, 31.29, 0.18])
    ws.append([702, "48466-2", "SE00000087", "BALL PEN BLACK", "PCS", 5, 100, 0.18])
    b = io.BytesIO()
    wb.save(b)
    b.seek(0)
    return b


def test_convert_open_summaries_into_dc_invoices(app, tmp_path):
    cust = _setup(app)
    admin = _client(app)
    t = _csrf(admin)
    admin.post("/hbl/history/upload", data={"_csrf": t, "master": (_master_xlsx(), "m.xlsx")}, content_type="multipart/form-data")
    with app.app_context():
        c = q("SELECT company_id FROM customers WHERE id = ?", (cust,), one=True)["company_id"]
        x("DELETE FROM invoices WHERE number IN (100, 101, 1700, 1701, 1702) AND company_id = ?", (c,))
        x("DELETE FROM invoices WHERE notes = 'Imported (balance brought forward)' AND company_id = ?", (c,))
        x("DELETE FROM invoices WHERE id IN (SELECT invoice_id FROM hbl_dcs WHERE dc_no IN (700, 701, 702))")
        x("DELETE FROM hbl_dcs WHERE dc_no IN (700, 701, 702)")
        x("DELETE FROM bill_summaries WHERE number IN (100, 101) AND company_id = ?", (c,))
        x("DELETE FROM payments WHERE reference LIKE 'HBL summary %'")
        for n, amt in ((100, 5300), (101, 59000)):         # 100 was paid 1,127 of 1,180 (short): 53 is still owed
            iid = x("INSERT INTO invoices (number, date, due_date, customer_id, notes, subtotal, total, company_id) VALUES (?,?,?,?,?,?,?,?)",
                    (n, "2026-11-01", "2026-11-01", cust, "Imported (balance brought forward)", amt, amt, c))
            x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', ?, NULL, ?, ?, 'item', 1)",
              (iid, f"HBL summary {n}, PO 48466-x, 2 bills", amt, amt))
        commit()
    with app.app_context():
        from erp.ledger import balance
        before = balance(cust)
    r = admin.post("/hbl/convert", data={"_csrf": t, "step": "preview", "file": (_dc_items_xlsx(), "i.xlsx")}, content_type="multipart/form-data")
    assert r.status_code == 200 and "2</b> summaries" in r.text and "3</b> DC invoices" in r.text
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    r = admin.post("/hbl/convert", data={"_csrf": t, "step": "apply", "token": token}, follow_redirects=True)
    assert "Converted 2 summaries into 3 DC invoices" in r.text
    with app.app_context():
        assert not q("SELECT 1 FROM invoices WHERE number IN (100, 101) AND company_id = ?", (c,))
        i1 = q("SELECT i.*, d.dc_no FROM invoices i JOIN hbl_dcs d ON d.invoice_id = i.id WHERE i.number = 1700 AND i.company_id = ?", (c,), one=True)
        assert i1["dc_no"] == 700 and i1["po_no"] == "48466-1" and i1["submitted_on"]
        assert i1["total"] == 59000                                   # always the amount billed in the old record
        assert q("SELECT COUNT(*) AS n FROM invoice_lines WHERE invoice_id = ?", (i1["id"],), one=True)["n"] == 3    # 2 items + the adjustment line
        i2 = q("SELECT total FROM invoices WHERE number = 1701 AND company_id = ?", (c,), one=True)
        assert i2["total"] == 59000                                   # no items known: the amount of the old record
        s = q("SELECT COUNT(*) AS n FROM bill_summary_invoices bi JOIN bill_summaries s ON s.id = bi.summary_id WHERE s.number = 100 AND s.company_id = ?", (c,), one=True)
        assert s["n"] == 2
        from erp.ledger import balance
        assert balance(cust) == before                                # what you are still owed did not change
        pay = q("SELECT amount FROM payments WHERE reference = 'HBL summary 100' AND customer_id = ?", (cust,), one=True)
        assert pay["amount"] == 112700
        assert q("SELECT SUM(amount) AS s FROM payment_allocations WHERE payment_id = (SELECT id FROM payments WHERE reference = 'HBL summary 100')", one=True)["s"] == 112700
    again = admin.post("/hbl/convert", data={"_csrf": t, "step": "preview", "file": (_dc_items_xlsx(), "i.xlsx")}, content_type="multipart/form-data")
    assert "0</b> summaries" in again.text or "summaries are waiting" in again.text


def _record_xlsx():
    import datetime
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    d = wb.active
    d.title = "DATA"
    d.append(["DATE", "PO NO", "DC NO", "INVOICE NO", "REQ NO", "BRANCH CODE", "BRANCH NAME", "CONTACT PERSON", "PHONE", "SE CODE", "ITEM", "UNIT", "PO QTY", "QTY", "PRICE", "AMOUNT EXCL TAX", "TAX %"])
    d.append([None, "48466-900", 800, 1800, "R9", "102", "BAHAWALPUR", "Ali", "0300", "SE00000081", "BALL PEN BLUE", "PCS", 100, 100, 10, 1000, 0.18])
    b = wb.create_sheet("BRANCH SUMMARY")
    b.append(["SUMMARY NO", "DATE", "BR. / COST CODE", "DC NO.", "INVOICE NO.", "RQ. NO.", "P.O NO.", "BRANCH NAME / DEPARTMENT", "EXEMPTED AMOUNT", "AMOUNT WITHOUT GST", "GST AMOUNT", "NET AMOUNT", "SALES TAX INV", "STATUS"])
    b.append([101, datetime.datetime(2026, 11, 28), "102", 702, 1702, "R3", "48466-2", "old, already in the old record", 0, 500, 90, 590, None, "BILLED"])
    b.append([102, datetime.datetime(2026, 11, 30), "102", 800, 1800, "R9", "48466-900", "BAHAWALPUR", 0, 1000, 180, 1180, None, "BILLED"])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def test_newer_summaries_from_the_record_file_are_added_and_numbers_continue(app):
    import re
    cust = _setup(app)
    admin = _client(app)
    t = _csrf(admin)
    admin.post("/hbl/history/upload", data={"_csrf": t, "master": (_master_xlsx(), "m.xlsx")}, content_type="multipart/form-data")
    with app.app_context():
        c = q("SELECT company_id FROM customers WHERE id = ?", (cust,), one=True)["company_id"]
        x("DELETE FROM invoices WHERE number = 1800 AND company_id = ?", (c,))
        x("DELETE FROM hbl_dcs WHERE dc_no = 800")
        x("DELETE FROM bill_summaries WHERE number = 102 AND company_id = ?", (c,))
        commit()
    r = admin.post("/hbl/newsums", data={"_csrf": t, "step": "preview", "file": (_record_xlsx(), "r.xlsx")}, content_type="multipart/form-data")
    assert "<b>1</b> summaries" in r.text and "102" in r.text and "48466-900" in r.text      # 101 is already in the old record: not added
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    r = admin.post("/hbl/newsums", data={"_csrf": t, "step": "apply", "token": token}, follow_redirects=True)
    assert "Added 1 summaries" in r.text and "next summary number is" in r.text
    with app.app_context():
        inv = q("SELECT * FROM invoices WHERE number = 1800 AND company_id = ?", (c,), one=True)
        assert inv and inv["total"] == 118000 and inv["billed_on"] and inv["delivered_on"] and not inv["submitted_on"] and inv["contact_person"] == "Ali"
        assert q("SELECT COUNT(*) AS n FROM invoice_lines WHERE invoice_id = ?", (inv["id"],), one=True)["n"] == 1
    again = admin.post("/hbl/newsums", data={"_csrf": t, "step": "preview", "file": (_record_xlsx(), "r.xlsx")}, content_type="multipart/form-data")
    assert "Nothing new" in again.text


def _older_record_xlsx():
    import datetime
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    d = wb.active
    d.title = "DATA"
    d.append(["DATE", "PO NO", "DC NO", "INVOICE NO", "REQ NO", "BRANCH CODE", "BRANCH NAME", "CONTACT PERSON", "PHONE", "SE CODE", "ITEM", "UNIT", "PO QTY", "QTY", "PRICE", "AMOUNT EXCL TAX", "TAX %"])
    d.append([None, "48466-50", 650, 1650, "R5", "102", "BAHAWALPUR", "Ali", "0300", "SE00000081", "BALL PEN BLUE", "PCS", 10, 10, 50, 500, 0.18])
    d.append([None, "48466-51", 651, 1651, "R6", "102", "BAHAWALPUR", "Ali", "0300", "SE00000081", "BALL PEN BLUE", "PCS", 10, 10, 50, 500, 0.18])
    b = wb.create_sheet("BRANCH SUMMARY")
    b.append(["SUMMARY NO", "DATE", "BR. / COST CODE", "DC NO.", "INVOICE NO.", "RQ. NO.", "P.O NO.", "BRANCH NAME / DEPARTMENT", "EXEMPTED AMOUNT", "AMOUNT WITHOUT GST", "GST AMOUNT", "NET AMOUNT", "SALES TAX INV", "STATUS"])
    b.append([50, datetime.datetime(2026, 11, 25), "102", 650, 1650, "R5", "48466-50", "BAHAWALPUR", 0, 500, 90, 590, 12507, "BILLED"])
    b.append([51, datetime.datetime(2026, 11, 25), "102", 651, 1651, "R6", "48466-51", "BAHAWALPUR", 0, 500, 90, 590, 12508, "BILLED"])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def test_older_summaries_are_added_only_when_ticked_and_replace_the_one_line_import(app):
    import re
    cust = _setup(app)
    admin = _client(app)
    t = _csrf(admin)
    admin.post("/hbl/history/upload", data={"_csrf": t, "master": (_master_xlsx(), "m.xlsx")}, content_type="multipart/form-data")
    with app.app_context():
        c = q("SELECT company_id FROM customers WHERE id = ?", (cust,), one=True)["company_id"]
        iid = x("INSERT INTO invoices (number, date, due_date, customer_id, notes, subtotal, total, company_id) VALUES (?,?,?,?,?,?,?,?)",
                (50, "2026-11-25", "2026-11-25", cust, "Imported (balance brought forward)", 59000, 59000, c))
        x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', ?, NULL, ?, ?, 'item', 1)",
          (iid, "HBL summary 50, PO 48466-50, 1 bills", 59000, 59000))
        commit()
        from erp.ledger import balance
        before = balance(cust)
    r = admin.post("/hbl/newsums", data={"_csrf": t, "step": "preview", "file": (_older_record_xlsx(), "r.xlsx")}, content_type="multipart/form-data")
    assert "Older summaries" in r.text and 'name="older" value="50"' in r.text and 'name="older" value="51"' in r.text
    assert "Replaces the one-line import 50" in r.text
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    r = admin.post("/hbl/newsums", data={"_csrf": t, "step": "apply", "token": token, "older": ["50"]}, follow_redirects=True)
    assert "Added 1 summaries" in r.text
    with app.app_context():
        assert not q("SELECT 1 FROM invoices WHERE number = 50 AND company_id = ?", (c,))      # the one-line import is gone
        inv = q("SELECT * FROM invoices WHERE number = 1650 AND company_id = ?", (c,), one=True)
        assert inv and inv["total"] == 59000 and inv["billed_on"] and not inv["submitted_on"]
        assert q("SELECT 1 FROM bill_summaries WHERE number = 50 AND company_id = ?", (c,))
        assert not q("SELECT 1 FROM bill_summaries WHERE number = 51 AND company_id = ?", (c,))     # not ticked: not added
        assert balance(cust) == before                                                       # same money owed, now with the real bills


def _open_xlsx(light=True):
    import datetime
    import io
    import openpyxl
    from openpyxl.styles import PatternFill
    wb = openpyxl.Workbook()
    d = wb.active
    d.title = "DATA"
    d.append(["DATE", "PO NO", "DC NO", "INVOICE NO", "REQ NO", "BRANCH CODE", "BRANCH NAME", "CONTACT PERSON", "PHONE", "SE CODE", "ITEM", "UNIT", "PO QTY", "QTY", "PRICE", "AMOUNT EXCL TAX", "TAX %"])
    for dc in (850, 851):
        d.append([None, "48466-901", dc, dc + 1000, "R7", "102", "BAHAWALPUR", "", "", "SE00000081", "BALL PEN BLUE", "PCS", 100, 100, 10, 1000, 0.18])
        d.append([None, "48466-901", dc, dc + 1000, "R7", "102", "BAHAWALPUR", "", "", "SE00000082", "PENCIL", "PCS", 50, 50, 20, 1000, 0.18])
    b = wb.create_sheet("BRANCH SUMMARY")
    b.append(["SUMMARY NO", "DATE", "BR. / COST CODE", "DC NO.", "INVOICE NO.", "RQ. NO.", "P.O NO.", "BRANCH NAME / DEPARTMENT", "EXEMPTED AMOUNT", "AMOUNT WITHOUT GST", "GST AMOUNT", "NET AMOUNT", "SALES TAX INV", "STATUS"])
    b.append([103, datetime.datetime(2026, 11, 30), "102", 849, 1849, "R6", "48466-901", "BAHAWALPUR", 0, 500, 90, 590, None, "BILLED"])
    b.append([None, datetime.datetime(2026, 12, 1), "102", 850, 1850, "R7", "48466-901", "BAHAWALPUR", 0, 2000, 360, 2360, None, "BILLED"])      # highlighted: not really billed
    b.append([None, datetime.datetime(2026, 12, 1), "102", 851, 1851, "R7", "48466-901", "BAHAWALPUR", 0, 2000, 360, 2360, None, "NOT YET BILLED"])  # not highlighted: left alone
    if light:
        for c in b[3]:
            c.fill = PatternFill("solid", fgColor="FFFFFF00")
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def test_highlighted_dcs_become_open_invoices_and_wrongly_billed_ones_go_back_to_open(app):
    import re
    cust = _setup(app)
    admin = _client(app)
    t = _csrf(admin)
    with app.app_context():
        c = q("SELECT company_id FROM customers WHERE id = ?", (cust,), one=True)["company_id"]
        for n in (1850, 1851):
            x("DELETE FROM hbl_dcs WHERE invoice_id IN (SELECT id FROM invoices WHERE number = ? AND company_id = ?)", (n, c))
            x("DELETE FROM invoices WHERE number = ? AND company_id = ?", (n, c))
        commit()
    assert "Add delivered DCs not billed yet" in admin.get("/hbl/").text
    r = admin.post("/hbl/openbills", data={"_csrf": t, "step": "preview", "file": (_open_xlsx(), "r.xlsx")}, content_type="multipart/form-data")
    assert "<b>1</b> DCs to add" in r.text and "48466-901" in r.text and "highlighted</b> rows" in r.text and "1 DCs marked NOT YET BILLED are not highlighted" in r.text
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    r = admin.post("/hbl/openbills", data={"_csrf": t, "step": "apply", "token": token}, follow_redirects=True)
    assert "Added 1 open DC invoices" in r.text
    with app.app_context():
        inv = q("SELECT * FROM invoices WHERE number = 1850 AND company_id = ?", (c,), one=True)
        assert inv and inv["total"] == 236000 and inv["delivered_on"] and not inv["billed_on"] and not inv["submitted_on"]
        assert inv["date"] == "2026-12-01" and inv["po_no"] == "48466-901"
        assert q("SELECT COUNT(*) AS n FROM invoice_lines WHERE invoice_id = ?", (inv["id"],), one=True)["n"] == 2
        assert not q("SELECT 1 FROM bill_summary_invoices WHERE invoice_id = ?", (inv["id"],))
        assert q("SELECT COUNT(*) AS n FROM hbl_lines WHERE invoice_id = ?", (inv["id"],), one=True)["n"] == 2
        assert not q("SELECT 1 FROM invoices WHERE number = 1851 AND company_id = ?", (c,))
        # the same DC was wrongly in a summary in the ERP: it is taken out and goes back to open
        from erp.hblconvert import _create_dc
        x("UPDATE invoices SET billed_on = '2026-12-01', billed_by = 'Imported' WHERE id = ?", (inv["id"],))
        sid = x("INSERT INTO bill_summaries (company_id, number, date) VALUES (?,?,?)", (c, 99999, "2026-12-01"))
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, inv["id"]))
        commit()
    r = admin.post("/hbl/openbills", data={"_csrf": t, "step": "preview", "file": (_open_xlsx(), "r.xlsx")}, content_type="multipart/form-data")
    assert "<b>0</b> DCs to add" in r.text and "<b>1</b> DCs that are in the ERP as billed" in r.text
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    r = admin.post("/hbl/openbills", data={"_csrf": t, "step": "apply", "token": token}, follow_redirects=True)
    assert "took 1 DCs that were wrongly billed out of their summaries" in r.text
    with app.app_context():
        inv = q("SELECT * FROM invoices WHERE number = 1850 AND company_id = ?", (c,), one=True)
        assert not inv["billed_on"] and not q("SELECT 1 FROM bill_summaries WHERE number = 99999 AND company_id = ?", (c,))
    again = admin.post("/hbl/openbills", data={"_csrf": t, "step": "preview", "file": (_open_xlsx(), "r.xlsx")}, content_type="multipart/form-data")
    assert "Nothing to add" in again.text


def _hbl_po_pdf():
    """A made-up HBL purchase order laid out like the bank's (same column positions): two branch requests, three lines."""
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page(width=992, height=792)

    def t(xx, yy, s, size=9):
        page.insert_text((xx, yy), s, fontsize=size)
    t(40, 40, "Habib Bank Limited")
    t(40, 60, "PURCHASE ORDER")
    t(600, 120, "Purchase Order")
    t(600, 135, "48466-999")
    t(700, 135, "APPROVED")
    t(800, 120, "Date")
    t(800, 135, "02-DEC-")
    t(800, 148, "2026")
    for xx, s in ((36, "Line"), (74, "Deliver"), (190, "Contact"), (310, "Item"), (374, "Description"), (555, "UOM"), (600, "QTY"), (720, "Tax"), (843, "Serial"), (947, "Req")):
        t(xx, 222, s)
    t(659, 246, "Tax")
    rows = [("1.1", "7010-HBL Tower Islamabad", "SE00000081", "BALL PEN PIANO", "PCS", "50", "8.94", "447.00", "446872"),
            ("1.2", "7010-HBL Tower Islamabad", "SE00000085", "BALL PEN COUNTER", "PCS", "10", "31.29", "312.90", "446872"),
            ("2.1", "0895-HBL Jamke Cheema", "SE00000081", "BALL PEN PIANO", "PCS", "100", "8.94", "894.00", "452166")]
    y = 268
    for line, loc, item, desc, uom, qty, price, net, req in rows:
        t(36, y, line)
        t(74, y, loc.split()[0])
        t(74, y + 10, " ".join(loc.split()[1:]))
        t(310, y, item)
        t(374, y, desc)
        t(556, y, uom)
        t(604, y, qty)
        t(682, y, price)
        t(722, y, "GST 18%")
        t(805, y, net)
        t(943, y, req)
        y += 40
    t(36, 400, "Comments : test")
    t(520, 440, "Total Amount Exclusive of Tax")
    t(923, 440, "1,653.90")
    t(520, 456, "Total Tax")
    t(928, 456, "297.70")
    t(520, 472, "Total Discount")
    t(953, 472, "0.00")
    t(520, 488, "Total Amount Inclusive of Tax")
    t(923, 488, "1,951.60")
    t(40, 750, "BY ACCEPTING THIS PURCHASE ORDER")
    return doc.tobytes()


def test_upload_po_reads_hbl_and_makes_dcs(app):
    import io
    from erp import poread_hbl
    cid = _setup(app)
    data = _hbl_po_pdf()
    assert poread_hbl.looks_like_hbl(data)
    P = poread_hbl.parse(data)
    assert P["po"] == "48466-999" and P["date"] == "2026-12-02" and len(P["rows"]) == 3 and P["header"]["excl"] == 1653.9
    assert [r["req"] for r in P["rows"]] == ["446872", "446872", "452166"] and P["rows"][0]["loc"].startswith("7010")
    admin = _client(app)
    tok = re.search(r'name="_csrf" value="([^"]+)"', admin.get("/po-read/").text).group(1)
    r = admin.post("/po-read/", data={"customer_id": cid, "_csrf": tok, "files": (io.BytesIO(data), "po.pdf")}, content_type="multipart/form-data")
    assert r.status_code == 200 and "48466-999" in r.text and "446872" in r.text and "452166" in r.text
    payload = re.search(r'<textarea name="payload" hidden>(.*?)</textarea>', r.text, re.S).group(1)
    import html
    import json
    pl = json.loads(html.unescape(payload))
    assert "x_0_0_0" in r.text and "q_0_1_0" in r.text and 'name="d_0_1"' in r.text          # every item is on the page, editable
    form = {"customer_id": cid, "_csrf": tok, "payload": html.unescape(payload), "on_48466-999": "1", "date_48466-999": "2026-12-02"}
    for di, d in enumerate(pl[0]["dcs"]):
        form[f"d_0_{di}"] = "1"
        for li, l in enumerate(d["lines"]):
            form[f"x_0_{di}_{li}"] = "1"
            form[f"q_0_{di}_{li}"] = str(l["qty"])
            form[f"p_0_{di}_{li}"] = str(l["price"])
    form["q_0_0_0"] = "40"                                                     # edited on the preview: 40 instead of 50
    r = admin.post("/po-read/hbl-make", data=form)
    assert r.status_code == 302
    with app.app_context():
        n = q("SELECT COUNT(*) AS n FROM hbl_dcs WHERE po_no = '48466-999'", one=True)["n"]
        assert n == 2
    # a second upload only keeps the existing requests
    r = admin.post("/po-read/hbl-make", data=form)
    with app.app_context():
        assert q("SELECT COUNT(*) AS n FROM hbl_dcs WHERE po_no = '48466-999'", one=True)["n"] == 2
        assert q("SELECT qty FROM hbl_lines l JOIN hbl_dcs d ON d.invoice_id = l.invoice_id WHERE d.po_no = '48466-999' AND d.req = '446872' AND l.code = 'SE00000081'", one=True)["qty"] == 40
    r = admin.post("/po-read/", data={"customer_id": cid, "_csrf": tok, "files": (io.BytesIO(data), "po.pdf")}, content_type="multipart/form-data")
    assert "DUPLICATE PO" in r.text


def _year_xlsx(with_stub_summary=False):
    import datetime
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    d = wb.active
    d.title = "DATA"
    d.append(["DATE", "PO NO", "DC NO", "INVOICE NO", "REQ NO", "BRANCH CODE", "BRANCH NAME", "CONTACT PERSON", "PHONE", "SE CODE", "ITEM", "UNIT", "PO QTY", "QTY", "PRICE", "AMOUNT EXCL TAX", "TAX %"])
    d.append([None, "48466-7001", 9801, 1901, "Q1", "102", "BAHAWALPUR", "Ali", "0300", "SE00000081", "BALL PEN BLUE", "PCS", 100, 100, 10, 1000, 0.18])
    d.append([None, "48466-7001", 9801, 1901, "Q1", "102", "BAHAWALPUR", "Ali", "0300", "SE00000081", "BALL PEN BLUE", "PCS", 50, 50, 10, 500, 0.18])
    d.append([None, "48466-7002", 9802, 1902, "Q2", "102", "BAHAWALPUR", "Sara", "0311", "SE00000081", "BALL PEN BLUE", "PCS", 10, 10, 20, 200, 0.18])
    b = wb.create_sheet("BRANCH SUMMARY")
    b.append(["SUMMARY NO", "DATE", "BR. / COST CODE", "DC NO.", "INVOICE NO.", "RQ. NO.", "P.O NO.", "BRANCH NAME / DEPARTMENT", "EXEMPTED AMOUNT", "AMOUNT WITHOUT GST", "GST AMOUNT",
              "NET AMOUNT", "SALES TAX INV", "STATUS", "CONTACT PERSON", "PHONE", "ITEMS", "ITEMS CHECK", "SUBMITTED ON", "PAID ON", "WILL BE"])
    b.append([7101, datetime.datetime(2026, 3, 2), "102", 9801, 1901, "Q1", "48466-7001", "BAHAWALPUR", 0, 1500, 270, 1770, None, "BILLED", "Ali", "0300", 2, "OK",
              datetime.datetime(2026, 3, 9), datetime.datetime(2026, 3, 20), "Paid"])
    b.append([7102, datetime.datetime(2026, 9, 2), "102", 9802, 1902, "Q2", "48466-7002", "BAHAWALPUR", 0, 200, 36, 236, None, "BILLED", "Sara", "0311", 1, "OK",
              datetime.datetime(2026, 9, 9), None, "Unpaid"])
    if with_stub_summary:
        d.append([None, "48466-7003", 9803, 1903, "Q3", "102", "BAHAWALPUR", "Ali", "0300", "SE00000081", "BALL PEN BLUE", "PCS", 10, 10, 30, 300, 0.18])
        b.append([7103, datetime.datetime(2026, 4, 2), "102", 9803, 1903, "Q3", "48466-7003", "BAHAWALPUR", 0, 300, 54, 354, None, "BILLED", "Ali", "0300", 1, "OK",
                  datetime.datetime(2026, 4, 9), datetime.datetime(2026, 4, 25), "Paid"])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _year_post(admin, t, step, file=None, token=""):
    """Starts the background check / load and waits for it; returns the finished page."""
    import re
    import time
    data = {"_csrf": t, "step": step}
    if file is not None:
        data["file"] = (file, "y.xlsx")
    if token:
        data["token"] = token
    r = admin.post("/hbl/year", data=data, content_type="multipart/form-data")
    assert r.status_code == 302
    job = re.search(r"job=(\w+)", r.headers["Location"]).group(1)
    for _ in range(200):
        st = admin.get(f"/hbl/year/status/{job}").get_json()
        if st["state"] != "running":
            break
        time.sleep(0.1)
    assert st["state"] == "done", st
    return admin.get(f"/hbl/year?job={job}").text


def _wipe_year(c):
    """Removes everything the year-file tests make (the test app is shared, so leave nothing behind)."""
    ids = [r["id"] for r in q("SELECT id FROM invoices WHERE company_id = ? AND number IN (1901, 1902, 1903, 5903)", (c,))]
    for i in ids:
        for t in ("payment_allocations", "hbl_billing_lines", "hbl_lines", "hbl_dcs", "bill_summary_invoices", "invoice_lines"):
            x(f"DELETE FROM {t} WHERE invoice_id = ?", (i,))
        x("DELETE FROM invoices WHERE id = ?", (i,))
    x("DELETE FROM payments WHERE company_id = ? AND reference IN ('HBL summary 7101', 'HBL summary 7102', 'HBL summary 7103')", (c,))
    x("DELETE FROM hbl_billings WHERE sumno IN ('7101', '7102', '7103')")
    x("DELETE FROM bill_summaries WHERE number IN (7101, 7102, 7103) AND company_id = ?", (c,))
    commit()


def test_hbl_2025_2026_file_loads_summaries_bills_items_and_payments_and_leaves_what_is_there(app):
    import re
    cust = _setup(app)
    admin = _client(app)
    t = _csrf(admin)
    with app.app_context():
        c = q("SELECT company_id FROM customers WHERE id = ?", (cust,), one=True)["company_id"]
        _wipe_year(c)
    page = _year_post(admin, t, "preview", _year_xlsx())
    assert "What will happen" in page and "7101" in page and "7102" in page
    token = re.search(r'name="token" value="([^"]+)"', page).group(1)
    with app.app_context():
        assert not q("SELECT 1 FROM invoices WHERE number = 1901 AND company_id = ?", (c,), one=True)        # the preview writes nothing
    assert "Loaded 2 summaries" in _year_post(admin, t, "apply", token=token)
    with app.app_context():
        a = q("SELECT * FROM invoices WHERE number = 1901 AND company_id = ?", (c,), one=True)
        b = q("SELECT * FROM invoices WHERE number = 1902 AND company_id = ?", (c,), one=True)
        assert a["total"] == 177000 and a["submitted_on"] == "2026-03-09" and a["billed_on"] and a["contact_person"] == "Ali"
        assert q("SELECT COUNT(*) AS n FROM invoice_lines WHERE invoice_id = ?", (a["id"],), one=True)["n"] == 2
        assert b["total"] == 23600 and b["submitted_on"] == "2026-09-09"
        pay = q("SELECT p.* FROM payments p JOIN payment_allocations pa ON pa.payment_id = p.id WHERE pa.invoice_id = ?", (a["id"],), one=True)
        assert pay and pay["amount"] == 177000 and pay["date"] == "2026-03-20" and pay["method"] == "Bank"
        assert not q("SELECT 1 FROM payment_allocations WHERE invoice_id = ?", (b["id"],), one=True)          # the unpaid summary stays unpaid
        assert q("SELECT COUNT(*) AS n FROM bill_summary_invoices bsi JOIN bill_summaries s ON s.id = bsi.summary_id WHERE s.number = 7101 AND s.company_id = ?", (c,), one=True)["n"] == 1
    again = _year_post(admin, t, "preview", _year_xlsx())
    assert "Already in the ERP" in again and "Load them now" not in again          # nothing is loaded twice
    with app.app_context():
        _wipe_year(c)


def test_hbl_2025_2026_file_replaces_a_one_line_summary(app):
    import re
    cust = _setup(app)
    admin = _client(app)
    t = _csrf(admin)
    with app.app_context():
        c = q("SELECT company_id FROM customers WHERE id = ?", (cust,), one=True)["company_id"]
        _wipe_year(c)
        sid = x("""INSERT INTO invoices (number, date, due_date, customer_id, total, notes, company_id, created_at)
                   VALUES (5903, '2026-04-02', '2026-04-02', ?, 35400, 'Imported (balance brought forward)', ?, '')""", (cust, c))
        x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', 'HBL summary 7103, PO 48466-7003, 1 bills', NULL, 35400, 35400, 'item', 1)", (sid,))
        commit()
    page = _year_post(admin, t, "preview", _year_xlsx(True))
    assert "Replaces the one-line import 5903" in page
    token = re.search(r'name="token" value="([^"]+)"', page).group(1)
    _year_post(admin, t, "apply", token=token)
    with app.app_context():
        assert not q("SELECT 1 FROM invoices WHERE number = 5903 AND company_id = ?", (c,), one=True)          # the one-line invoice is gone
        assert q("SELECT total FROM invoices WHERE number = 1903 AND company_id = ?", (c,), one=True)["total"] == 35400
        assert q("SELECT COUNT(*) AS n FROM invoices WHERE number IN (1901, 1902, 1903) AND company_id = ?", (c,), one=True)["n"] == 3
    with app.app_context():
        _wipe_year(c)


def test_payment_of_a_one_line_summary_moves_to_its_real_bills(app):
    """Two one-line summaries on one payment: 7103 was paid 50.00 too much, 7102 30.00 too little -> the 30.00 is used there, 20.00 stays as credit. 7101 is 1.00 short and stays so."""
    import re
    cust = _setup(app)
    admin = _client(app)
    t = _csrf(admin)
    with app.app_context():
        c = q("SELECT company_id FROM customers WHERE id = ?", (cust,), one=True)["company_id"]
        _wipe_year(c)
        stubs = {}
        for sno, number, total in ((7101, 5901, 176900), (7102, 5902, 20600), (7103, 5903, 40400)):
            stubs[sno] = x("""INSERT INTO invoices (number, date, due_date, customer_id, total, notes, company_id, created_at)
                              VALUES (?, '2026-04-02', '2026-04-02', ?, ?, 'Imported (balance brought forward)', ?, '')""", (number, cust, total, c))
            x("INSERT INTO invoice_lines (invoice_id, code, description, qty, rate, amount, kind, sort) VALUES (?, '', ?, NULL, ?, ?, 'item', 1)", (stubs[sno], f"HBL summary {sno}, 1 bills", total, total))
        pays = []
        for number, amount, snos in ((980001, 61000, (7102, 7103)), (980002, 176900, (7101,))):
            pid = x("INSERT INTO payments (number, date, customer_id, amount, method, reference, apply_mode, company_id) VALUES (?, '2026-05-01', ?, ?, 'Bank', 'T', 'manual', ?)", (number, cust, amount, c))
            pays.append(pid)
            for s in snos:
                x("INSERT INTO payment_allocations (payment_id, invoice_id, amount) SELECT ?, id, total FROM invoices WHERE id = ?", (pid, stubs[s]))
        commit()
    page = _year_post(admin, t, "preview", _year_xlsx(True))
    assert "its payment moves to these bills" in page and "50.00 more than the bills" in page and "30.00 less than the bills" in page
    token = re.search(r'name="token" value="([^"]+)"', page).group(1)
    done = _year_post(admin, t, "apply", token=token)
    assert "Summary 7103: 30.00 of its payment is more than its bills and now pays summary 7102" in done
    assert "Summary 7101: 1.00 of its bills stays unpaid." in done
    assert "Payment 980001 of 2026-05-01: 20.00 is more than its bills and stays as credit." in done
    with app.app_context():
        got = {(r["pay"], r["bill"]): r["amount"] for r in q("""SELECT p.number AS pay, i.number AS bill, SUM(a.amount) AS amount FROM payment_allocations a JOIN payments p ON p.id = a.payment_id
               JOIN invoices i ON i.id = a.invoice_id WHERE p.id IN (?, ?) GROUP BY 1, 2""", pays)}
        assert got == {(980001, 1902): 23600, (980001, 1903): 35400, (980002, 1901): 176900}          # 1902 and 1903 fully paid, 1901 paid but for 1.00
        assert not q("SELECT 1 FROM invoices WHERE company_id = ? AND number IN (5901, 5902, 5903)", (c,), one=True)
        assert not q("SELECT 1 FROM payments WHERE company_id = ? AND reference LIKE 'HBL summary 710%'", (c,), one=True)          # no second payment
        assert [(p["amount"], p["wht"] or 0) for p in q("SELECT * FROM payments WHERE id IN (?, ?) ORDER BY number", pays)] == [(61000, 0), (176900, 0)]
        _wipe_year(c)
        x(f"DELETE FROM payment_allocations WHERE payment_id IN ({pays[0]}, {pays[1]})")
        x("DELETE FROM payments WHERE id IN (?, ?)", pays)
        commit()


def test_item_lines_with_the_cost_code_glued_to_the_name_are_split():
    from erp.hblconvert import split_cost
    assert split_cost(None, "NOTES BINDING ROLL 30MM                      SS00001079") == ("SS00001079", "NOTES BINDING ROLL 30MM")
    assert split_cost("", "BALL PEN BLUE se00000081") == ("SE00000081", "BALL PEN BLUE")
    assert split_cost("SE00000081", "BALL PEN BLUE") == ("SE00000081", "BALL PEN BLUE")          # a real code is never touched
    assert split_cost(None, "CLOTH BINDING TAPE 3") == ("", "CLOTH BINDING TAPE 3")
