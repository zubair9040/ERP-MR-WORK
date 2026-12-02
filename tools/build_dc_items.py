"""Builds HBL_DC_ITEMS.xlsx: the real item lines of every old DC (tab DC_LINES: DC NO, PO NO, SE CODE, ITEM, UNIT, QTY, PRICE, TAX).

usage: python3 tools/build_dc_items.py OUT.xlsx MASTER.xlsx RECORD.xlsx WORKING1.xlsx [WORKING2 ...]
 - items of a DC come from the HBL_RECORD (DATA tab, by DC no) when it has them, otherwise from the BILLS tab of the working sheets
   (matched by PO + request no + branch code, which the MASTER file ties to the DC no).
"""
import sys

import pandas as pd


def build(master, record, workings):
    m = pd.read_excel(master, sheet_name="BILLS")
    m["PO No"] = m["PO No"].astype(str).str.strip()
    m["req"] = pd.to_numeric(m["Req No"], errors="coerce")
    m["cc"] = m["Branch Code"].astype(str).str.strip()
    rec = pd.read_excel(record, sheet_name="DATA")
    rec["PO NO"] = rec["PO NO"].astype(str).str.strip()
    rows, seen = [], set()
    for _, r in rec.iterrows():
        rows.append([int(r["DC NO"]), r["PO NO"], str(r["SE CODE"]).strip(), str(r["ITEM"]).strip(), str(r["UNIT"] or "PCS"), r["QTY"], r["PRICE"], r["TAX %"]])
        seen.add(int(r["DC NO"]))
    parts = []
    for f in workings:
        try:
            d = pd.read_excel(f, sheet_name="BILLS", header=None, skiprows=17, usecols=range(17))
        except ValueError:
            continue
        d.columns = ["qty", "item", "unit", "price", "amt", "tax", "taxval", "total", "code", "dcold", "dc", "req", "po", "loc", "cc", "sno", "date"]
        d = d[d["code"].astype(str).str.startswith(("SE", "SS")) & d["qty"].notna()].copy()
        d["src"] = f
        parts.append(d)
    b = pd.concat(parts)
    for c in ("qty", "price", "tax", "req"):
        b[c] = pd.to_numeric(b[c], errors="coerce")
    b = b.dropna(subset=["qty", "price"])
    b["cc"] = b["cc"].astype(str).str.strip()
    b["po"] = b["po"].astype(str).str.strip()
    first = b.groupby("po")["src"].first()
    b = b[b["src"] == b["po"].map(first)]
    grp = {k: v for k, v in b.groupby(["po", "req", "cc"])}
    dup = m.duplicated(["PO No", "req", "cc"], keep=False)
    for (_, r), d in zip(m.iterrows(), dup):
        dc = r["DC No"]
        if pd.isna(dc) or int(dc) in seen or d:
            continue
        g = grp.get((r["PO No"], r["req"], r["cc"]))
        if g is None:
            continue
        for _, l in g.iterrows():
            rows.append([int(dc), r["PO No"], str(l["code"]).strip(), str(l["item"]).strip(), str(l["unit"] or "PCS"), l["qty"], l["price"], l["tax"] if pd.notna(l["tax"]) else 0.18])
        seen.add(int(dc))
    return pd.DataFrame(rows, columns=["DC NO", "PO NO", "SE CODE", "ITEM", "UNIT", "QTY", "PRICE", "TAX"]).sort_values(["DC NO", "SE CODE"])


if __name__ == "__main__":
    out, master, record, *w = sys.argv[1:]
    df = build(master, record, w)
    with pd.ExcelWriter(out) as xw:
        df.to_excel(xw, sheet_name="DC_LINES", index=False)
    print(len(df), df["DC NO"].nunique())
