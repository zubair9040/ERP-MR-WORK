"""Summary numbers: ticking invoices and pressing Summary gives them the next summary number. The series is the same one the HBL batch billing uses,
so the numbers simply continue whichever way the summary was made."""
from .db import commit, now, q, settings, today, x


def _digits(v):
    d = "".join(ch for ch in str(v or "") if ch.isdigit())
    return int(d) if d else 0


def next_summary_no(company_id):
    """One more than the highest summary number used by this company (HBL billings, summaries made from the Invoices tab, or the seed number)."""
    last = int(settings().get(f"hbl_next_sumno_c{company_id}") or 1) - 1
    for r in q("SELECT bl.sumno FROM hbl_billings bl JOIN po_batches b ON b.id = bl.batch_id WHERE b.company_id = ?", (company_id,)):
        last = max(last, _digits(r["sumno"]))
    last = max(last, q("SELECT COALESCE(MAX(number), 0) AS m FROM bill_summaries WHERE company_id = ?", (company_id,), one=True)["m"])
    return last + 1


def summary_for(company_id, invoice_ids, who_id=None, date=None):
    """The summary these exact invoices already belong to (reprint = same number), otherwise a new one with the next number.
    Returns (summary row, created)."""
    ids = sorted(set(invoice_ids))
    marks = ",".join("?" * len(ids))
    cands = q(f"SELECT DISTINCT summary_id FROM bill_summary_invoices WHERE invoice_id IN ({marks})", ids)
    for c in cands:
        have = sorted(r["invoice_id"] for r in q("SELECT invoice_id FROM bill_summary_invoices WHERE summary_id = ?", (c["summary_id"],)))
        if have == ids:
            return q("SELECT * FROM bill_summaries WHERE id = ?", (c["summary_id"],), one=True), False
    for c in cands:             # some of them were on an older summary: they move to the new one
        x(f"DELETE FROM bill_summary_invoices WHERE summary_id = ? AND invoice_id IN ({marks})", [c["summary_id"]] + ids)
    num = next_summary_no(company_id)
    sid = x("INSERT INTO bill_summaries (company_id, number, date, created_by, created_at) VALUES (?,?,?,?,?)", (company_id, num, date or today(), who_id, now()))
    for i in ids:
        x("INSERT INTO bill_summary_invoices (summary_id, invoice_id) VALUES (?,?)", (sid, i))
    commit()
    return q("SELECT * FROM bill_summaries WHERE id = ?", (sid,), one=True), True
