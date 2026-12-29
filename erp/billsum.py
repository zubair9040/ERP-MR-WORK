"""Summary numbers: ticking invoices and pressing Summary gives them the next summary number. The series is the same one the HBL batch billing uses,
so the numbers simply continue whichever way the summary was made."""
from .db import commit, now, q, settings, today, x


def _digits(v):
    d = "".join(ch for ch in str(v or "") if ch.isdigit())
    return int(d) if d else 0


MR2_START = 5000


def next_summary_no(company_id):
    """One more than the highest summary number used by this company (HBL billings, summaries made from the Invoices tab, or the seed number)."""
    last = int(settings().get(f"hbl_next_sumno_c{company_id}") or 1) - 1
    co = q("SELECT code, name FROM companies WHERE id = ?", (company_id,), one=True)
    if co and "MR2" in f"{co['code']} {co['name']}".upper().replace(" ", ""):
        last = max(last, MR2_START - 1)          # M.R Enterprises (MR2) summaries start at 5000
    for r in q("SELECT bl.sumno FROM hbl_billings bl JOIN po_batches b ON b.id = bl.batch_id WHERE b.company_id = ?", (company_id,)):
        last = max(last, _digits(r["sumno"]))
    last = max(last, q("SELECT COALESCE(MAX(number), 0) AS m FROM bill_summaries WHERE company_id = ?", (company_id,), one=True)["m"])
    return last + 1


def single_customers():
    """Ids of the customers whose bills stay separate: their summary is only a receiving page, every bill is sent and paid by its own number."""
    return {r["id"] for r in q("SELECT id FROM customers WHERE bill_mode = 'single'")}


def next_receiving_no(customer_id):
    """The receiving series of such a customer (its own numbers, e.g. JS Bank 705, 706 ...)."""
    c = q("SELECT company_id, recv_next FROM customers WHERE id = ?", (customer_id,), one=True)
    n = c["recv_next"] or next_summary_no(c["company_id"])
    while q("SELECT 1 FROM bill_summaries WHERE company_id = ? AND number = ?", (c["company_id"], n), one=True):
        n += 1
    return n


def _one_single(invoice_ids):
    """The customer id when all these bills belong to ONE customer whose bills stay separate, else None."""
    ids = sorted(set(invoice_ids))
    cs = [r["customer_id"] for r in q(f"SELECT DISTINCT customer_id FROM invoices WHERE id IN ({','.join('?' * len(ids))})", ids)] if ids else []
    return cs[0] if len(cs) == 1 and cs[0] in single_customers() else None


def renumber_defaults(company_id):
    """(from, to, new first) to start with: the thousand the last summary is in, moved to the next free thousand (5000-5010 -> 6000)."""
    top = q("SELECT COALESCE(MAX(number), 0) AS m FROM bill_summaries WHERE company_id = ?", (company_id,), one=True)["m"]
    start = top // 1000 * 1000
    return (start, top, start + 1000) if top else (0, 0, 0)


def renumber_plan(company_id, first, last, new_first):
    """What changing the summary numbers first..last would do (5000 -> 6000, 5001 -> 6001 ...); nothing is written.
    Returns (rows, problem). A customer whose bills stay separate has its own receiving series and is left out."""
    if first < 1 or last < first or new_first < 1:
        return [], "Please type the first and the last number, and the new first number."
    if new_first == first:
        return [], "The new first number is the same as the old one."
    rows = q("""SELECT s.*, COUNT(i.id) AS n, COALESCE(SUM(i.total), 0) AS total, group_concat(DISTINCT c.name) AS custs, group_concat(DISTINCT i.customer_id) AS cids,
                  SUM(CASE WHEN i.void = 0 AND i.submitted_on != '' THEN 1 ELSE 0 END) AS n_sub, MAX(i.submitted_on) AS sub_last,
                  (SELECT g.prefix || g.number FROM gst_invoices g WHERE g.id = s.gst_id AND g.void = 0) AS gst_no
                FROM bill_summaries s LEFT JOIN bill_summary_invoices l ON l.summary_id = s.id LEFT JOIN invoices i ON i.id = l.invoice_id LEFT JOIN customers c ON c.id = i.customer_id
                WHERE s.company_id = ? AND s.number BETWEEN ? AND ? GROUP BY s.id ORDER BY s.number""", (company_id, first, last))
    single = {str(i) for i in single_customers()}
    rows = [dict(r, new=r["number"] - first + new_first) for r in rows if not single & set((r["cids"] or "").split(","))]
    return rows, "" if rows else f"There is no summary from {first} to {last} in this company."


def renumber_taken(company_id, rows):
    """The new numbers that another summary already uses."""
    ids, new = {r["id"] for r in rows}, {r["new"] for r in rows}
    used = {r["number"] for r in q("SELECT id, number FROM bill_summaries WHERE company_id = ?", (company_id,)) if r["id"] not in ids}
    used |= {r["sno"] for r in q("SELECT sno FROM hbl_hist_summaries WHERE company_id = ?", (company_id,))}
    used |= {_digits(r["sumno"]) for r in q("SELECT bl.sumno FROM hbl_billings bl JOIN po_batches b ON b.id = bl.batch_id WHERE b.company_id = ?", (company_id,))}
    return sorted(new & used)


def renumber(company_id, rows):
    """Give the planned rows their new numbers, all or none. Bills, dates, submitted marks and payments are not touched; the old number stays findable."""
    for r in rows:                              # first out of the way, so 5000 -> 5001 does not hit the old 5001
        x("UPDATE bill_summaries SET number = ? WHERE id = ?", (-r["id"], r["id"]))
    for r in rows:
        x("UPDATE bill_summaries SET number = ?, old_number = ? WHERE id = ?", (r["new"], r["number"], r["id"]))
        if r["gst_id"]:
            x("UPDATE gst_invoices SET notes = ? WHERE id = ? AND notes = ?", (f"Summary {r['new']}", r["gst_id"], f"Summary {r['number']}"))
    commit()


class SummaryClash(Exception):
    """Some ticked invoices already sit on another summary: the new summary is stopped."""


def on_summaries(invoice_ids, except_summary=None):
    """[(invoice number, summary number)] for those invoices that are already on a summary (other than except_summary)."""
    ids = sorted(set(invoice_ids))
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return [(r["inv_no"], r["sum_no"]) for r in q(f"""SELECT i.number AS inv_no, s.number AS sum_no FROM bill_summary_invoices l JOIN bill_summaries s ON s.id = l.summary_id
        JOIN invoices i ON i.id = l.invoice_id WHERE l.invoice_id IN ({marks}) AND s.id != ? ORDER BY s.number, i.number""", ids + [except_summary or 0])]


def clash_text(taken):
    """'Stopped: invoice 12, 13 already made on summary 5001.' (grouped per summary)"""
    per = {}
    for inv_no, sum_no in taken:
        per.setdefault(sum_no, []).append(str(inv_no))
    parts = []
    for sum_no, invs in per.items():
        more = f" and {len(invs) - 8} more" if len(invs) > 8 else ""
        parts.append(f"invoice {', '.join(invs[:8])}{more} already made on summary {sum_no}")
    return "Stopped: " + "; ".join(parts) + "."


def summary_for(company_id, invoice_ids, who_id=None, date=None):
    """The summary these exact invoices already belong to (reprint = same number), otherwise a new one with the next number.
    If some of them are already on another summary, it stops with SummaryClash (an invoice goes on one summary only).
    Returns (summary row, created)."""
    ids = sorted(set(invoice_ids))
    marks = ",".join("?" * len(ids))
    cands = q(f"SELECT DISTINCT summary_id FROM bill_summary_invoices WHERE invoice_id IN ({marks})", ids)
    for c in cands:
        have = sorted(r["invoice_id"] for r in q("SELECT invoice_id FROM bill_summary_invoices WHERE summary_id = ?", (c["summary_id"],)))
        if have == ids:
            return q("SELECT * FROM bill_summaries WHERE id = ?", (c["summary_id"],), one=True), False
    taken = on_summaries(ids)
    if taken:                   # some of them are already on another summary: stop, nothing is made
        raise SummaryClash(clash_text(taken) + " No new summary was made. Untick them, or open that summary and press Take out first.")
    single = _one_single(ids)
    num = next_receiving_no(single) if single else next_summary_no(company_id)
    sid = x("INSERT INTO bill_summaries (company_id, number, date, created_by, created_at) VALUES (?,?,?,?,?)", (company_id, num, date or today(), who_id, now()))
    for i in ids:
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, i))
    if single:
        x("UPDATE customers SET recv_next = ? WHERE id = ?", (num + 1, single))
    commit()
    return q("SELECT * FROM bill_summaries WHERE id = ?", (sid,), one=True), True


def cancel_summary(summary_id):
    """Undo a summary made by mistake: its invoices are free again, the sales tax invoice that the pack made with it is voided, and the number is
    given up (if it was the highest, the next summary takes it again). Returns a message."""
    s = q("SELECT * FROM bill_summaries WHERE id = ?", (summary_id,), one=True)
    if not s:
        return "That summary is not there any more."
    single = _one_single([r["invoice_id"] for r in q("SELECT invoice_id FROM bill_summary_invoices WHERE summary_id = ?", (summary_id,))])
    x("DELETE FROM bill_summary_invoices WHERE summary_id = ?", (summary_id,))
    gst_msg = ""
    if s["gst_id"]:
        g = q("SELECT * FROM gst_invoices WHERE id = ?", (s["gst_id"],), one=True)
        if g and not g["void"] and g["hbl_billing_id"] is None:
            x("UPDATE gst_invoices SET void = 1 WHERE id = ?", (g["id"],))
            gst_msg = f" The sales tax invoice {g['prefix'] or ''}{g['number']} made with it was voided."
    x("DELETE FROM bill_summaries WHERE id = ?", (summary_id,))
    if single:
        x("UPDATE customers SET recv_next = ? WHERE id = ? AND recv_next = ?", (s["number"], single, s["number"] + 1))
    commit()
    nxt = next_receiving_no(single) if single else next_summary_no(s["company_id"])
    return (f"Summary {s['number']} was cancelled: its invoices are free again.{gst_msg} "
            + (f"The next summary will take number {s['number']} again." if nxt == s["number"] else f"The next summary number stays {nxt}."))
