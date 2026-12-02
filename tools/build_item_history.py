"""Builds HBL_ITEM_HISTORY.xlsx (one row per item line sold to HBL) from the old working sheets.

usage: python3 tools/build_item_history.py OUT.xlsx MASTER.xlsx RECORD.xlsx WORKING1.xlsx [WORKING2 ...]
 - MASTER  : HBL_MASTER_for_ERP.xlsx (gives the date of every PO)
 - RECORD  : HBL_RECORD_*.xlsx       (DATA = delivered lines with date; the old notes-binding years)
 - WORKING : WORKING_SHEET_*.xls[xm] (tab 'PURCHASE ORDER ' = every PO line; 'price' = item names;
                                      'TOTAL COUNT SUM' = notes-binding totals per PO)
"""
import re
import sys

import pandas as pd


def clean(d):
    d = d.copy()
    d.columns = [str(c).strip().replace("\n", " ").lower() for c in d.columns]
    return d


def build(master, record, workings):
    m = pd.read_excel(master, sheet_name="BILLS")
    m["PO No"] = m["PO No"].astype(str).str.strip()
    po_date = m.groupby("PO No")["Summary Date"].min().to_dict()
    rec = pd.read_excel(record, sheet_name="DATA")
    rec["PO NO"] = rec["PO NO"].astype(str).str.strip()
    rec["DATE"] = pd.to_datetime(rec["DATE"], errors="coerce")
    for p, dt in rec.dropna(subset=["DATE"]).groupby("PO NO")["DATE"].min().items():
        po_date.setdefault(p, dt)
    names = {}
    for c, n in zip(rec["SE CODE"], rec["ITEM"]):
        names.setdefault(str(c).strip(), str(n).strip())
    rows, seen_po = [], set()
    for f in workings:
        xl = pd.ExcelFile(f)
        tabs = {t.strip().upper(): t for t in xl.sheet_names}
        if "PRICE" in tabs:
            pr = pd.read_excel(f, sheet_name=tabs["PRICE"], header=None)
            for _, r in pr.iterrows():
                code, name = str(r[2]).strip(), str(r[3]).strip()
                if re.match(r"^S[ES]\d{6,}", code) and name not in ("", "nan"):
                    names.setdefault(code, name)
        if "PURCHASE ORDER" in tabs:
            d = clean(pd.read_excel(f, sheet_name=tabs["PURCHASE ORDER"]))
            d = d[d["item number"].notna() & d["qty"].notna()]
            for _, r in d.iterrows():
                po = str(r["po number"]).strip()
                if po in seen_po_prev(seen_po, f):
                    continue
                q = pd.to_numeric(r["qty"], errors="coerce")
                p = pd.to_numeric(r["unit price"], errors="coerce")
                code = str(r["item number"]).strip()
                if pd.isna(q) or not code.startswith(("SE", "SS")):
                    continue
                loc = str(r["deliver location"] or "")
                rows.append([po_date.get(po), po, code, names.get(code, ""), q, 0 if pd.isna(p) else p, loc[:4] if loc[:4].isdigit() else "", "PO sheet"])
            seen_po |= set(d["po number"].astype(str).str.strip())
    # delivered lines from the record for POs that have no PO sheet (the old notes-binding years and strays)
    rd = rec[~rec["PO NO"].isin(seen_po)]
    for _, r in rd.iterrows():
        rows.append([r["DATE"], r["PO NO"], str(r["SE CODE"]).strip(), str(r["ITEM"]).strip(), r["QTY"], r["PRICE"], str(r["BRANCH CODE"]), "Record"])
    have = set(rec["PO NO"]) | seen_po
    # notes-binding totals per PO (only POs that are in no other source)
    nb = {"20MM": ("SS00001077", "NOTES BINDING ROLL 20MM"), "25MM": ("SS00001078", "NOTES BINDING ROLL 25MM"),
          "30MM": ("SS00001079", "NOTES BINDING ROLL 30MM"), "40MM": ("SS00001080", "NOTES BINDING ROLL 40MM")}
    price = {c: float(rec.loc[rec["SE CODE"] == c, "PRICE"].mode().iloc[0]) for c, _ in nb.values() if (rec["SE CODE"] == c).any()}
    for f in workings:
        xl = pd.ExcelFile(f)
        tabs = {t.strip().upper(): t for t in xl.sheet_names}
        if "TOTAL COUNT SUM" in tabs:
            t = pd.read_excel(f, sheet_name=tabs["TOTAL COUNT SUM"], header=None)
            for _, r in t.iloc[3:].iterrows():
                po = str(r[1]).strip()
                if po in ("nan", "") or po in have or not str(r[0]).strip().isdigit():
                    continue
                dt = pd.to_datetime(r[2], errors="coerce")
                for k, col in zip(("20MM", "25MM", "30MM", "40MM"), (3, 4, 5, 6)):
                    v = pd.to_numeric(r[col], errors="coerce")
                    if pd.notna(v) and v > 0:
                        c, n = nb[k]
                        rows.append([dt if pd.notna(dt) else po_date.get(po), po, c, n, v, price.get(c, 0), "", "Notes binding total"])
    out = pd.DataFrame(rows, columns=["DATE", "PO NO", "CODE", "ITEM", "QTY", "PRICE", "BRANCH", "SOURCE"])
    out["DATE"] = pd.to_datetime(out["DATE"], errors="coerce")
    out["ITEM"] = [n or names.get(c, c) for c, n in zip(out["CODE"], out["ITEM"])]
    out["AMOUNT"] = (out["QTY"] * out["PRICE"]).round(2)
    out = out.dropna(subset=["DATE"]).sort_values(["DATE", "PO NO", "CODE"]).reset_index(drop=True)
    return out


def seen_po_prev(seen, f):
    return seen


if __name__ == "__main__":
    out, master, record, *w = sys.argv[1:]
    df = build(master, record, w)
    with pd.ExcelWriter(out) as xw:
        df.to_excel(xw, sheet_name="ITEM_LINES", index=False)
    print(len(df), df["DATE"].min(), df["DATE"].max(), df["QTY"].sum())
