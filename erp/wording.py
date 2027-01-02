"""Every customer's OWN wording for an item code: what prints on its DC, what prints on its invoice, its unit and brand.

The same item code (one stock count) can be sold to many customers who each call it something else. Each customer's row in customer_prices holds its own texts; a new row
is filled at once by the database trigger below, so a customer never depends on another customer's text afterwards. The item's general texts are used only for
customers who have no row for the item. checked = 0 marks a row that was filled from the shared text of an item several customers use: a person should look at it."""
import re

COST = re.compile(r"\b((?:SE|SS)\d{6,})\b", re.I)

TRIGGERS = """
DROP TRIGGER IF EXISTS cp_own_wording;
CREATE TRIGGER cp_own_wording AFTER INSERT ON customer_prices
WHEN TRIM(COALESCE(NEW.dc_name, '')) = '' OR TRIM(COALESCE(NEW.description, '')) = '' OR TRIM(COALESCE(NEW.unit, '')) = ''
BEGIN
  UPDATE customer_prices SET
    checked = CASE WHEN (TRIM(COALESCE(NEW.dc_name, '')) = '' OR TRIM(COALESCE(NEW.description, '')) = '')
                    AND EXISTS (SELECT 1 FROM customer_prices o WHERE o.item_id = NEW.item_id AND o.customer_id != NEW.customer_id) THEN 0 ELSE COALESCE(NEW.checked, 1) END,
    dc_name = COALESCE(NULLIF(TRIM(NEW.dc_name), ''),
      CASE WHEN EXISTS (SELECT 1 FROM customer_prices o WHERE o.item_id = NEW.item_id AND o.customer_id != NEW.customer_id) THEN NULLIF(TRIM(NEW.description), '') END,
      (SELECT COALESCE(NULLIF(TRIM(i.dc_name), ''), NULLIF(TRIM(NEW.description), ''), NULLIF(TRIM(i.description), ''), i.name) FROM items i WHERE i.id = NEW.item_id), ''),
    description = COALESCE(NULLIF(TRIM(NEW.description), ''), (SELECT COALESCE(NULLIF(TRIM(i.description), ''), i.name) FROM items i WHERE i.id = NEW.item_id), ''),
    unit = COALESCE(NULLIF(TRIM(NEW.unit), ''), (SELECT i.unit FROM items i WHERE i.id = NEW.item_id), '')
  WHERE customer_id = NEW.customer_id AND item_id = NEW.item_id;
END;
DROP TRIGGER IF EXISTS il_dc_name;
CREATE TRIGGER il_dc_name AFTER INSERT ON invoice_lines
WHEN NEW.item_id IS NOT NULL AND COALESCE(NEW.dc_name, '') = '' AND COALESCE(NEW.kind, 'item') = 'item'
BEGIN
  UPDATE invoice_lines SET dc_name = COALESCE(
    (SELECT NULLIF(TRIM(cp.dc_name), '') FROM invoices i JOIN customer_prices cp ON cp.customer_id = i.customer_id AND cp.item_id = NEW.item_id WHERE i.id = NEW.invoice_id),
    (SELECT NULLIF(TRIM(dc_name), '') FROM items WHERE id = NEW.item_id), '')
  WHERE id = NEW.id;
END;
"""


def migrate(con):
    """Runs at every start: keeps the triggers up to date and, once, fills the empty boxes of the rows that are already there."""
    if con.execute("SELECT 1 FROM settings WHERE key = 'cp_own_wording_v1'").fetchone():
        con.executescript("BEGIN IMMEDIATE;" + TRIGGERS + "COMMIT;")
        return
    con.executescript("BEGIN IMMEDIATE;" + TRIGGERS + "COMMIT;")
    con.execute("BEGIN IMMEDIATE") if not con.in_transaction else None
    if con.execute("SELECT 1 FROM settings WHERE key = 'cp_own_wording_v1'").fetchone():          # another program of the same start did it while this one waited
        con.commit()
        return
    last = {}
    for cust, item, text, _ in con.execute("""SELECT i.customer_id, l.item_id, l.description, MAX(i.date || printf('%012d', l.id)) FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id
                                              WHERE i.void = 0 AND l.kind = 'item' AND l.item_id IS NOT NULL AND TRIM(COALESCE(l.description, '')) != ''
                                                AND l.description NOT LIKE 'HBL summary %' GROUP BY i.customer_id, l.item_id"""):
        last[(cust, item)] = " ".join(COST.sub("", text).split())
    users = dict(con.execute("SELECT item_id, COUNT(*) FROM customer_prices GROUP BY item_id"))
    clean = lambda v: (v or "").strip()          # noqa: E731
    for cust, item, dc, desc, unit, idc, idesc, iname, iunit in con.execute("""SELECT cp.customer_id, cp.item_id, cp.dc_name, cp.description, cp.unit, i.dc_name, i.description, i.name, i.unit
                                                                               FROM customer_prices cp JOIN items i ON i.id = cp.item_id""").fetchall():
        shared = users.get(item, 0) > 1
        billed = last.get((cust, item), "")
        new_desc = clean(desc) or billed or clean(idesc) or clean(iname)
        new_dc = clean(dc) or clean(idc) or new_desc
        guess = shared and ((not clean(dc) and bool(clean(idc))) or (not clean(desc) and not billed))
        con.execute("UPDATE customer_prices SET dc_name = ?, description = ?, unit = ?, checked = ? WHERE customer_id = ? AND item_id = ?",
                    (new_dc, new_desc, clean(unit) or clean(iunit), 0 if guess else 1, cust, item))
    con.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('cp_own_wording_v1', '1')")
    con.commit()


def own(customer_id):
    """{item id: this customer's own row}"""
    from .db import q
    return {r["item_id"]: r for r in q("SELECT item_id, dc_name, description, unit, brand, cost_code FROM customer_prices WHERE customer_id = ?", (customer_id,))} if customer_id else {}


def _per_customer(customer_id):
    from .companies import customer_company, get_company, price_mode
    return bool(customer_id) and price_mode(get_company(customer_company(customer_id))) == "customer"


def own_prices(customer_id):
    """{item id: price} in a firm that prices per customer: this customer's own price (0 when none is set) and 0 for an item that belongs to other customers only,
    so a price never comes from anybody else's list. Items no customer has are not in the answer (their normal price is used). {} for a catalogue firm: one price for everybody."""
    from .db import q
    if not _per_customer(customer_id):
        return {}
    out = {r["item_id"]: 0 for r in q("SELECT DISTINCT item_id FROM customer_prices")}
    out.update({r["item_id"]: r["price"] or 0 for r in q("SELECT item_id, price FROM customer_prices WHERE customer_id = ?", (customer_id,))})
    return out


def offered(customer_id):
    """The item ids to offer for this customer: its own items; when it has none yet, the items no customer has (never those of another firm).
    A firm with one price list offers its own items, plus the shared ones that have a price of this firm. None = every item (such a firm with no items of its own yet)."""
    from .companies import customer_company
    from .db import q
    if not customer_id:
        return None
    co = customer_company(customer_id)
    if not _per_customer(customer_id):
        if not q("SELECT 1 FROM items WHERE company_id = ? AND kind = 'item' LIMIT 1", (co,)):
            return None
        return {r["id"] for r in q("""SELECT id FROM items WHERE company_id = ? OR (company_id IS NULL AND kind != 'item')
                                      OR id IN (SELECT item_id FROM item_company_prices WHERE company_id = ? AND price > 0)""", (co, co))}
    return ({r["item_id"] for r in q("SELECT item_id FROM customer_prices WHERE customer_id = ? AND COALESCE(hidden, 0) = 0", (customer_id,))}
            or {r["id"] for r in q("SELECT id FROM items WHERE (company_id IS NULL OR company_id = ?) AND id NOT IN (SELECT item_id FROM customer_prices)", (co,))})


def old_items(customer_id):
    """The items kept for this customer's old bills only: they still print and count there, but are not offered on a new invoice, order or quotation."""
    from .db import q
    return {r["item_id"] for r in q("SELECT item_id FROM customer_prices WHERE customer_id = ? AND hidden = 1", (customer_id,))} if customer_id else set()


def overlay(items, customer_id, with_price=False):
    """The items as THIS customer calls them (description, DC name and unit are the customer's own where it has a row); with_price: its own price too."""
    mine, out = own(customer_id), []
    prices = own_prices(customer_id) if with_price else {}
    for it in items:
        d, r = dict(it), mine.get(it["id"])
        for k in ("description", "dc_name", "unit") if r else ():
            if k in d and (r[k] or "").strip():
                d[k] = r[k]
        if d["id"] in prices:
            d["price"] = prices[d["id"]]
        out.append(d)
    return out


def text(item, customer_id):
    """What prints on this customer's invoice for the item."""
    d = overlay([item], customer_id)[0]
    return d.get("description") or d["name"]
