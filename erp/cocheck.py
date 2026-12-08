"""The company name inside Excel files: written on every export / sample sheet, and checked when a file is imported."""
import re

from flask import request

from .auth import current_company
from .db import q


def label(cid=None):
    """'M.R Enterprises (MR2)' for the company in the top bar (or the one given)."""
    cid = cid or current_company()
    co = q("SELECT code, name FROM companies WHERE id = ?", (cid,), one=True) if cid else None
    return f"{co['name']} ({co['code']})" if co else ""


def stamp(wb, ws=None, visible=False):
    """Hidden: the workbook title. visible=True also puts 'Company: ...' in a new first row of ws (importers skip rows above the headings)."""
    lab = label()
    if not lab:
        return
    wb.properties.title = f"Company: {lab}"
    if visible and ws is not None:
        ws.insert_rows(1)
        ws["A1"] = f"Company: {lab}"
        from openpyxl.styles import Font
        ws["A1"].font = Font(bold=True, size=12)


def _key(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def file_company(title, rows):
    """The 'Name (CODE)' written in the file, or ''."""
    for t in [title or ""] + [str(c) for r in rows[:6] for c in r[:3] if isinstance(c, str)]:
        m = re.match(r"\s*Company:\s*(.+?)\s*$", t, re.I)
        if m:
            return m.group(1)
    return ""


def check(title, rows):
    """Raise ValueError when the file belongs to another company than the one in the top bar (unless 'import anyway' is ticked)."""
    mine = label()
    theirs = file_company(title, rows)
    if not mine or not theirs:
        return
    try:
        if request.form.get("any_company") == "1":
            return
    except RuntimeError:
        return
    mc, tc = re.search(r"\(([^()]*)\)\s*$", mine), re.search(r"\(([^()]*)\)\s*$", theirs)
    same = (_key(mc.group(1)) == _key(tc.group(1))) if (mc and tc) else (_key(re.sub(r"\(.*", "", mine)) == _key(re.sub(r"\(.*", "", theirs)))
    if not same:
        raise ValueError(f"This file is for {theirs}, but you are in {mine}. Nothing was imported. Switch company in the top bar and import again"
                         " (or tick 'import here anyway').")
