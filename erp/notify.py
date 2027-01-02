"""Builds PDFs and sends them to customers on WhatsApp (Meta WhatsApp Business Cloud API)."""
import os
import re
import socket
import threading
import time
from urllib.request import getproxies

import requests
from flask import current_app, g

from . import pdfs
from .db import commit, fmt, nice_date, now, q, settings, x
from .ledger import balance, customer_aging, open_items, open_statement, statement


NO_INTERNET = "there is no internet right now. Everything is saved in the ERP; send it again when the internet is back."
_offline_until = {}          # host -> until when it is taken as not reachable, so sending to many customers does not wait for each one


def _reachable(host, port, wait=4):
    """Quick look whether the internet is there, before a send that would otherwise hang (a router without internet answers nothing: about 10 seconds a message)."""
    if _offline_until.get(host, 0) > time.monotonic():
        return False
    ok = []

    def look():
        try:
            socket.create_connection((host, port), wait).close()
            ok.append(1)
        except OSError:
            pass
    t = threading.Thread(target=look, daemon=True)      # looking up the name has no time limit of its own
    t.start()
    t.join(wait)
    if not ok:
        _offline_until[host] = time.monotonic() + 30
    return bool(ok)


def normalize(raw, country_code=None):
    """'0300-1234567' / '+92 300 1234567' -> '923001234567'. Returns None if it can't be a phone number."""
    if not raw:
        return None
    cc = country_code or settings().get("country_code", "92") or "92"
    digits = re.sub(r"\D", "", str(raw))
    if digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = cc + digits[1:]
    elif len(digits) == 10 and not digits.startswith(cc):
        digits = cc + digits
    return digits if 10 <= len(digits) <= 15 else None


def _safe(s):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(s)).strip("_")[:50] or "file"


def _pdf_path(name):
    return os.path.join(current_app.config["PDF_DIR"], name)


def _use_pack(doc, company_id):
    """The bill / challan print in the HBL pack style unless a company chose another design (or the old QuickBooks look)."""
    from .docdata import active_layout
    lay = active_layout(doc, company_id)
    if lay:
        return lay.get("engine") == "pack"
    return settings().get("print_classic") != "1"


def _flowers(doc, company_id):
    """The Three Flowers letterhead (erp/tfpdf.py) is switched on for this paper."""
    from .docdata import design_of
    return design_of(doc, company_id) == "flowers"


def _flowers_bill(inv, c, name, dc=False):
    from . import tfpdf
    from .companies import co_images, co_settings
    s, imgs = co_settings(inv["company_id"]), co_images(inv["company_id"])
    lines = q("SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY sort", (inv["id"],))
    if dc:
        return tfpdf.delivery_memo(_pdf_path(name), s, inv, lines, deliver_to(c, inv), imgs)
    return tfpdf.invoice(_pdf_path(name), s, inv, lines, c, imgs)


def _pack_pdf(iid, what, name):
    from . import batchpdf
    from .companies import co_images, co_settings
    items = batchpdf.collect([iid])
    cid = items[0]["inv"]["company_id"]
    data = batchpdf.build(items, what, co_settings(cid), co_images(cid))
    path = _pdf_path(name)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def _file_name(inv, c, suffix=""):
    from .batchpdf import safe_name
    return f"{inv['number']}_{safe_name(c['name'])}{suffix}.pdf"


def invoice_pdf(iid):
    inv = q("SELECT * FROM invoices WHERE id = ?", (iid,), one=True)
    c = q("SELECT * FROM customers WHERE id = ?", (inv["customer_id"],), one=True)
    if _flowers("invoice", inv["company_id"]):
        return _flowers_bill(inv, c, _file_name(inv, c))
    if _use_pack("invoice", inv["company_id"]):
        return _pack_pdf(iid, "invoices", _file_name(inv, c))
    rep = q("SELECT * FROM reps WHERE id = ?", (inv["rep_id"],), one=True) if inv["rep_id"] else None
    lines = q("SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY sort", (iid,))
    open_amt = open_items(inv["customer_id"])[0].get(iid, 0)
    from .companies import co_images, co_settings
    from .docdata import invoice_data
    s, imgs = co_settings(inv["company_id"]), co_images(inv["company_id"])
    name = _file_name(inv, c)
    return (_designed("invoice", inv["company_id"], name, lambda: invoice_data(s, inv, lines, c, rep, open_amt, imgs))
            or pdfs.invoice(_pdf_path(name), s, inv, lines, c, rep, open_amt, imgs))


def receipt_parts(pid):
    """Customer, which bills the receipt paid, and the balance before / after it."""
    from .ledger import apply_payments
    p = q("SELECT * FROM payments WHERE id = ?", (pid,), one=True)
    c = q("SELECT * FROM customers WHERE id = ?", (p["customer_id"],), one=True)
    ap = apply_payments(p["customer_id"])
    applied = []
    for inv_id, amt in ap["applied"].get(pid, []):
        if inv_id is None:
            applied.append({"label": "Opening balance", "date": c["opening_date"], "total": None, "amount": amt, "left": None})
        else:
            i = q("SELECT number, date, total FROM invoices WHERE id = ?", (inv_id,), one=True)
            applied.append({"label": f"Invoice #{i['number']}", "date": i["date"], "total": i["total"], "amount": amt,
                            "left": ap["open"].get(inv_id, 0)})
    after = balance(p["customer_id"], p["date"])
    before = None if p["void"] else after + p["amount"]
    return c, applied, before, after


def _designed(doc, company_id, name, build):
    """If a designed layout is switched on for this document, print with it."""
    from .docdata import active_layout, preset
    layout = active_layout(doc, company_id)
    if not layout:
        if settings().get("print_classic") == "1":
            return None
        layout = preset("modern", doc)
    from .layout_pdf import add_font_dir, render
    from flask import current_app
    add_font_dir(os.path.join(current_app.config["DATA_DIR"], "fonts"))
    return render(_pdf_path(name), layout, build())


def receipt_pdf(pid):
    from .companies import co_images, co_settings
    from .docdata import receipt_data
    p = q("SELECT * FROM payments WHERE id = ?", (pid,), one=True)
    c, applied, before, after = receipt_parts(pid)
    s, imgs = co_settings(c["company_id"]), co_images(c["company_id"])
    from .batchpdf import safe_name
    name = f"Receipt_{p['number']}_{safe_name(c['name'])}.pdf"
    if _flowers("receipt", c["company_id"]):
        from . import tfpdf
        return tfpdf.receipt(_pdf_path(name), s, p, c, after, applied, imgs, before)
    return (_designed("receipt", c["company_id"], name, lambda: receipt_data(s, p, c, applied, before, after, imgs))
            or pdfs.receipt(_pdf_path(name), s, p, c, after, applied, imgs, before))


def deliver_to(c, inv):
    """For a branch delivery the challan goes to the branch: its name, address and phone replace head office's."""
    if not inv["branch_id"]:
        return c
    b = q("SELECT * FROM customer_branches WHERE id = ?", (inv["branch_id"],), one=True)
    if not b:
        return c
    d = dict(c)
    d.update(name=f"{c['name']} - {b['name']}", address=b["address"] or c["address"],
             phone=b["phone"] or c["phone"], whatsapp=b["phone"] or c["whatsapp"])
    return d


def dc_pdf(iid):
    from .core import image_path
    inv = q("SELECT * FROM invoices WHERE id = ?", (iid,), one=True)
    c = q("SELECT * FROM customers WHERE id = ?", (inv["customer_id"],), one=True)
    if _flowers("dc", inv["company_id"]):
        return _flowers_bill(inv, c, _file_name(inv, c, "_DC"), dc=True)
    if _use_pack("dc", inv["company_id"]):
        return _pack_pdf(iid, "dcs", _file_name(inv, c, "_DC"))
    lines = q("SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY sort", (iid,))
    from .companies import co_images, co_settings
    from .docdata import invoice_data
    s, imgs = co_settings(inv["company_id"]), co_images(inv["company_id"])
    name = _file_name(inv, c, "_DC")
    c = deliver_to(c, inv)
    rep = q("SELECT * FROM reps WHERE id = ?", (inv["rep_id"],), one=True) if inv["rep_id"] else None
    return (_designed("dc", inv["company_id"], name, lambda: invoice_data(s, inv, lines, c, rep, None, imgs, "dc"))
            or pdfs.delivery_challan(_pdf_path(name), s, inv, lines, c, imgs))


def statement_data(cid, start, end, mode="period", opts=None):
    """Everything a statement needs, for PDF, Excel or WhatsApp. opts: aging (bool), details (bool)."""
    opts = {"aging": True, "details": False, "by_summary": True, "paid_on": True, **(opts or {})}
    c = q("SELECT * FROM customers WHERE id = ?", (cid,), one=True)
    st = open_statement(cid, end) if mode == "open" else statement(cid, start, end)
    if opts["by_summary"] and not opts["details"] and c["bill_mode"] != "single":          # one line per bill summary, not every invoice (JS Bank: every bill, it pays them one by one)
        from .ledger import collapse_summaries
        st = collapse_summaries(st)
    if opts["paid_on"]:                                     # 'Paid on' column: when each bill / summary was paid
        from .ledger import add_paid_on
        st = add_paid_on(st, cid)
    aging = customer_aging(cid, end, basis="invoice") if opts["aging"] else None
    details = None
    if opts["details"]:
        ids = [l["id"] for l in st["lines"] if l["type"] == "Invoice" and l.get("id")]
        details = {}
        if ids:
            for d in q(f"SELECT * FROM invoice_lines WHERE invoice_id IN ({','.join('?' * len(ids))}) ORDER BY invoice_id, sort", ids):
                details.setdefault(d["invoice_id"], []).append(d)
    return c, st, aging, details


def _statement(cid, start, end, mode="period", opts=None):
    c, st, aging, details = statement_data(cid, start, end, mode, opts)
    suffix = "_unpaid" if mode == "open" else ""
    from .companies import co_images, co_settings
    path = pdfs.statement(_pdf_path(f"Statement_{_safe(c['name'])}_{end}{suffix}.pdf"), co_settings(c["company_id"]), c, st, aging,
                          details, co_images(c["company_id"]))
    return c, st, path


def statement_pdf(cid, start, end, mode="period", opts=None):
    return _statement(cid, start, end, mode, opts)[2]


def last_sent(kind, ref_id, period=None):
    sql = "SELECT created_at FROM messages WHERE kind = ? AND ref_id = ? AND status IN ('sent', 'test')"
    args = [kind, ref_id]
    if period:
        sql += " AND period = ?"
        args.append(period)
    r = q(sql + " ORDER BY id DESC LIMIT 1", args, one=True)
    return r["created_at"] if r else None


def _log(kind, customer_id, ref_id, phone, status, detail, period="", channel="whatsapp", supplier_id=None):
    user = g.user["name"] if g.get("user") else "system"
    x("""INSERT INTO messages (created_at, kind, customer_id, ref_id, period, phone, status, detail, user, channel, supplier_id)
         VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (now(), kind, customer_id, ref_id, period, phone or "", status, detail, user, channel, supplier_id))
    commit()


class WhatsAppError(Exception):
    pass


def pdf_to_jpeg(pdf_path, dpi=150, quality=85):
    """First page of a one-page PDF as a JPEG next to it. Returns None for multi-page PDFs or if it can't be done
    (WhatsApp templates carry one picture, so longer documents stay PDF)."""
    try:
        import pymupdf
        doc = pymupdf.open(pdf_path)
        if doc.page_count != 1:
            return None
        out = os.path.splitext(pdf_path)[0] + ".jpg"
        doc[0].get_pixmap(dpi=dpi, alpha=False).save(out, jpg_quality=quality)
        return out
    except Exception:  # noqa: BLE001 - fall back to the PDF
        return None


def _send_document(to, template, pdf_path, body_params, fmt=None):
    s = settings()
    if s.get("wa_dry_run") == "1":
        return None
    pnid, token = s.get("wa_phone_number_id", "").strip(), s.get("wa_access_token", "").strip()
    if not (pnid and token):
        raise WhatsAppError("WhatsApp isn't set up yet. Add the phone number ID and access token in Settings.")
    if not getproxies().get("https") and not _reachable("graph.facebook.com", 443):
        raise WhatsAppError(NO_INTERNET)
    base = f"https://graph.facebook.com/{s.get('wa_api_version') or 'v21.0'}/{pnid}"
    headers = {"Authorization": f"Bearer {token}"}
    as_image = bool(pdf_path) and (fmt or s.get("wa_send_as")) == "image"  # fmt = what the person chose on the spot; blank = the Settings default
    if as_image:
        jpg = pdf_to_jpeg(pdf_path)
        if jpg:
            pdf_path, template = jpg, template + (s.get("wa_image_suffix") or "_img")
        else:
            as_image = False  # multi-page or conversion failed: send the PDF with the normal template
    filename = os.path.basename(pdf_path) if pdf_path else ""
    mime, kind = ("image/jpeg", "image") if as_image else ("application/pdf", "document")

    def check(r):
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400 or "error" in data:
            err = data.get("error", {}) if isinstance(data, dict) else {}
            detail = err.get("error_data", {}).get("details") if isinstance(err.get("error_data"), dict) else None
            raise WhatsAppError("WhatsApp refused: " + (detail or err.get("message") or r.text[:200]))
        return data

    try:
        components = [{"type": "body", "parameters": [{"type": "text", "text": str(p)} for p in body_params]}]
        if pdf_path:
            with open(pdf_path, "rb") as fh:
                up = requests.post(f"{base}/media", headers=headers, timeout=60,
                                   data={"messaging_product": "whatsapp", "type": mime},
                                   files={"file": (filename, fh, mime)})
            media_id = check(up)["id"]
            media = {"id": media_id} if as_image else {"id": media_id, "filename": filename}
            components.insert(0, {"type": "header", "parameters": [{"type": kind, kind: media}]})
        payload = {
            "messaging_product": "whatsapp", "to": to, "type": "template",
            "template": {"name": template, "language": {"code": s.get("wa_language") or "en"}, "components": components},
        }
        return check(requests.post(f"{base}/messages", headers=headers, json=payload, timeout=30))["messages"][0]["id"]
    except requests.RequestException as e:
        raise WhatsAppError(f"Couldn't reach WhatsApp (internet problem?): {e}")


def _deliver(kind, customer, ref_id, phone, template, pdf_path, params, label, period="", fmt=None):
    to = normalize(phone or customer["whatsapp"])
    if not to:
        msg = f"{customer['name']} has no valid WhatsApp number."
        _log(kind, customer["id"], ref_id, phone, "failed", msg, period)
        return False, msg
    try:
        mid = _send_document(to, template, pdf_path, params, fmt)
    except WhatsAppError as e:
        _log(kind, customer["id"], ref_id, to, "failed", str(e), period)
        return False, f"{label} not sent to {customer['name']}: {e}"
    if mid is None:
        _log(kind, customer["id"], ref_id, to, "test", "test mode - not sent", period)
        return True, f"{label} ready for +{to} (test mode: not actually sent)."
    _log(kind, customer["id"], ref_id, to, "sent", mid, period)
    return True, f"{label} sent to {customer['name']} on WhatsApp (+{to})."


def send_invoice(iid, phone=None, how=None):
    inv = q("SELECT * FROM invoices WHERE id = ?", (iid,), one=True)
    c = q("SELECT * FROM customers WHERE id = ?", (inv["customer_id"],), one=True)
    cur = settings().get("currency", "Rs")
    params = [c["name"], inv["number"], f"{cur} {fmt(inv['total'])}", nice_date(inv["due_date"] or inv["date"])]
    return _deliver("invoice", c, iid, phone, settings().get("wa_invoice_template"), invoice_pdf(iid), params,
                    f"Invoice {inv['number']}", fmt=how)


def send_receipt(pid, phone=None, how=None):
    p = q("SELECT * FROM payments WHERE id = ?", (pid,), one=True)
    c = q("SELECT * FROM customers WHERE id = ?", (p["customer_id"],), one=True)
    cur = settings().get("currency", "Rs")
    params = [c["name"], f"{cur} {fmt(p['amount'])}", nice_date(p["date"]), f"{cur} {fmt(balance(c['id']))}"]
    return _deliver("receipt", c, pid, phone, settings().get("wa_receipt_template"), receipt_pdf(pid), params,
                    f"Receipt {p['number']}", fmt=how)


def send_statement(cid, start, end, phone=None, mode="period", opts=None):
    c, st, path = _statement(cid, start, end, mode, opts)
    cur = settings().get("currency", "Rs")
    params = [c["name"], f"{cur} {fmt(st['closing'])}", nice_date(end)]
    return _deliver("statement", c, cid, phone, settings().get("wa_statement_template"), path, params,
                    "Statement", period=f"{start}..{end}", fmt="pdf")  # statements are long: always a PDF


def default_period(customer):
    """Period used by the one-click statement button: from the 1st of last month to today."""
    from datetime import date, timedelta
    t = date.today()
    start = (t.replace(day=1) - timedelta(days=1)).replace(day=1)
    return start.isoformat(), t.isoformat(), ("open" if customer["statement_mode"] == "open" else "period")


def send_quick_statement(cid, phone=None):
    c = q("SELECT * FROM customers WHERE id = ?", (cid,), one=True)
    start, end, mode = default_period(c)
    return send_statement(cid, start, end, phone, mode)


def send_balance(cid, phone=None):
    """Short balance message (no attachment)."""
    from datetime import date
    c = q("SELECT * FROM customers WHERE id = ?", (cid,), one=True)
    cur = settings().get("currency", "Rs")
    today_s = date.today().isoformat()
    params = [c["name"], f"{cur} {fmt(balance(cid))}", nice_date(today_s)]
    return _deliver("balance", c, cid, phone, settings().get("wa_balance_template") or "balance_reminder", None, params,
                    "Balance message", period=today_s)


# ---- email (Gmail or any SMTP server) ------------------------------------------------------------
class EmailError(Exception):
    pass


EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


def valid_emails(raw):
    out = [e.strip() for e in re.split(r"[,;\s]+", raw or "") if e.strip()]
    return [e for e in out if EMAIL_RE.match(e)]


def _send_mail(to_list, subject, body, pdf_paths, s):
    """Returns None in test mode, 'sent' when the server accepted the email."""
    import smtplib
    from email.message import EmailMessage
    from email.utils import formataddr
    if s.get("email_dry_run") == "1":
        return None
    user, pw = (s.get("smtp_user") or "").strip(), (s.get("smtp_password") or "").replace(" ", "").strip()
    if not (user and pw):
        raise EmailError("Email isn't set up yet. Add the Gmail address and App Password in Settings → Email.")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((s.get("email_from_name") or s.get("company_name") or "", user))
    msg["To"] = ", ".join(to_list)
    cc = valid_emails(s.get("email_cc"))
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg.set_content(body)
    for p in pdf_paths or []:
        with open(p, "rb") as fh:
            msg.add_attachment(fh.read(), maintype="application", subtype="zip" if p.lower().endswith(".zip") else "pdf", filename=os.path.basename(p))
    host, port = s.get("smtp_host") or "smtp.gmail.com", int(s.get("smtp_port") or 587)
    if not _reachable(host, port):
        raise EmailError(f"{NO_INTERNET} ({host} did not answer)")
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=40)
        else:
            server = smtplib.SMTP(host, port, timeout=40)
            server.starttls()
        with server:
            server.login(user, pw)
            server.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise EmailError("Gmail refused the login. Check the Gmail address, and use an App Password (not your normal password).")
    except (smtplib.SMTPException, OSError) as e:
        raise EmailError(f"Couldn't send the email (internet problem?): {e}")
    return "sent"


def _email_body(s, c, lines):
    sig = s.get("email_signature") or ""
    return f"Dear {c['contact'] or c['name']},\n\n" + "\n".join(lines) + f"\n\n{sig}\n{s.get('company_name', '')}\n{s.get('company_phone', '')}"


def _deliver_email(kind, c, ref_id, to, subject, lines, pdf_path, label, period=""):
    from .companies import co_settings
    s = co_settings(c["company_id"])
    to_list = valid_emails(to or c["email"])
    if not to_list:
        msg = f"{c['name']} has no email address. Add it on the customer's page."
        _log(kind, c["id"], ref_id, to or "", "failed", msg, period, "email")
        return False, msg
    try:
        res = _send_mail(to_list, subject, _email_body(s, c, lines), [pdf_path] if pdf_path else [], s)
    except EmailError as e:
        _log(kind, c["id"], ref_id, ", ".join(to_list), "failed", str(e), period, "email")
        return False, f"{label} not emailed to {c['name']}: {e}"
    shown = ", ".join(to_list)
    if res is None:
        _log(kind, c["id"], ref_id, shown, "test", "test mode - not sent", period, "email")
        return True, f"{label} ready for {shown} (email test mode: not actually sent)."
    _log(kind, c["id"], ref_id, shown, "sent", "sent", period, "email")
    return True, f"{label} emailed to {c['name']} ({shown})."


def email_invoice(iid, to=None):
    from .companies import co_settings
    inv = q("SELECT * FROM invoices WHERE id = ?", (iid,), one=True)
    c = q("SELECT * FROM customers WHERE id = ?", (inv["customer_id"],), one=True)
    s = co_settings(inv["company_id"])
    cur = s.get("currency", "Rs")
    po = f" (PO {inv['po_no']})" if inv["po_no"] else ""
    lines = [f"Please find attached invoice no. {inv['number']}{po} dated {nice_date(inv['date'])}.",
             f"Amount: {cur} {fmt(inv['total'])}. Due date: {nice_date(inv['due_date'] or inv['date'])}."]
    return _deliver_email("invoice", c, iid, to, f"Invoice {inv['number']}{po} from {s.get('company_name', '')}", lines,
                          invoice_pdf(iid), f"Invoice {inv['number']}")


def email_receipt(pid, to=None):
    from .companies import co_settings
    p = q("SELECT * FROM payments WHERE id = ?", (pid,), one=True)
    c = q("SELECT * FROM customers WHERE id = ?", (p["customer_id"],), one=True)
    s = co_settings(c["company_id"])
    cur = s.get("currency", "Rs")
    lines = [f"Thank you for your payment of {cur} {fmt(p['amount'])} received on {nice_date(p['date'])}.",
             f"Your balance now is {cur} {fmt(balance(c['id']))}. The receipt is attached."]
    return _deliver_email("receipt", c, pid, to, f"Payment receipt {p['number']} from {s.get('company_name', '')}", lines,
                          receipt_pdf(pid), f"Receipt {p['number']}")


def email_statement(cid, start, end, to=None, mode="period", opts=None):
    from .companies import co_settings
    c, st, path = _statement(cid, start, end, mode, opts)
    s = co_settings(c["company_id"])
    cur = s.get("currency", "Rs")
    what = "a list of your unpaid bills" if mode == "open" else f"your statement from {nice_date(start)} to {nice_date(end)}"
    lines = [f"Please find attached {what}.", f"Amount due: {cur} {fmt(st['closing'])}."]
    return _deliver_email("statement", c, cid, to, f"Statement of account - {s.get('company_name', '')}", lines, path,
                          "Statement", period=f"{start}..{end}")


def email_balance(cid, to=None):
    from datetime import date
    from .companies import co_settings
    c = q("SELECT * FROM customers WHERE id = ?", (cid,), one=True)
    s = co_settings(c["company_id"])
    cur = s.get("currency", "Rs")
    lines = [f"Your balance with us as of {nice_date(date.today().isoformat())} is {cur} {fmt(balance(cid))}."]
    return _deliver_email("balance", c, cid, to, f"Account balance - {s.get('company_name', '')}", lines, None, "Balance",
                          period=date.today().isoformat())


def send_by(c, whatsapp_fn, email_fn):
    """Sends using the customer's preferred channel(s). Returns a list of (ok, message)."""
    pref = (c["send_by"] if "send_by" in c.keys() else None) or "whatsapp"
    out = []
    if pref in ("whatsapp", "both"):
        out.append(whatsapp_fn())
    if pref in ("email", "both"):
        out.append(email_fn())
    return out


# ---- quotations ------------------------------------------------------------------------------
def quote_pdf(qid):
    from .companies import pdf_settings
    qt = q("""SELECT q.*, COALESCE(c.name, q.customer_name) AS party, COALESCE(c.address, q.customer_address) AS addr,
              COALESCE(c.whatsapp, q.customer_phone) AS phone FROM quotes q LEFT JOIN customers c ON c.id = q.customer_id WHERE q.id = ?""",
           (qid,), one=True)
    lines = q("SELECT * FROM quote_lines WHERE quote_id = ? ORDER BY sort", (qid,))
    path = _pdf_path(f"Quotation_{qt['number']}.pdf")
    if _use_pack("invoice", qt["company_id"]):          # the same look as the invoice
        from . import batchpdf
        from .companies import co_images, co_settings
        with open(path, "wb") as fh:
            fh.write(batchpdf.build_quote(qt, lines, co_settings(qt["company_id"]), co_images(qt["company_id"])))
        return path
    return pdfs.quotation(path, pdf_settings(qt["company_id"]), qt, lines)


def _quote_party(qid):
    """The quotation plus a customer-like record (a prospect has no customer row, so one is made up for sending)."""
    qt = q("SELECT * FROM quotes WHERE id = ?", (qid,), one=True)
    c = q("SELECT * FROM customers WHERE id = ?", (qt["customer_id"],), one=True) if qt["customer_id"] else None
    party = dict(c) if c else {"id": None, "name": qt["customer_name"], "whatsapp": qt["customer_phone"], "contact": "",
                               "email": qt["customer_email"], "company_id": qt["company_id"]}
    return qt, party


def send_quote(qid, phone=None, how=None):
    qt, c = _quote_party(qid)
    cur = settings().get("currency", "Rs")
    params = [c["name"], qt["number"], f"{cur} {fmt(qt['total'])}", nice_date(qt["valid_until"] or qt["date"])]
    return _deliver("quotation", c, qid, phone, settings().get("wa_quotation_template"), quote_pdf(qid), params, f"Quotation {qt['number']}", fmt=how)


def email_quote(qid, to=None):
    from .companies import co_settings
    qt, c = _quote_party(qid)
    s = co_settings(qt["company_id"])
    cur = s.get("currency", "Rs")
    lines = [f"Please find attached our quotation no. {qt['number']} dated {nice_date(qt['date'])}"
             + (f" for {qt['subject']}." if qt["subject"] else "."),
             f"Total: {cur} {fmt(qt['total'])}. Valid until {nice_date(qt['valid_until'] or qt['date'])}."]
    return _deliver_email("quotation", c, qid, to, f"Quotation {qt['number']} from {s.get('company_name', '')}", lines,
                          quote_pdf(qid), f"Quotation {qt['number']}")
