"""Reads an OpenDocument spreadsheet (.ods, e.g. saved from LibreOffice / OpenOffice) with the standard library only: every sheet as a list of rows."""
import io
import zipfile
from xml.etree import ElementTree as ET

NS = {"t": "urn:oasis:names:tc:opendocument:xmlns:table:1.0", "x": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
      "o": "urn:oasis:names:tc:opendocument:xmlns:office:1.0"}
T = "{%s}" % NS["t"]
O = "{%s}" % NS["o"]


def _text(cell):
    parts = []
    for p in cell.findall("x:p", NS):
        parts.append("".join(p.itertext()))
    return "\n".join(parts)


def _value(cell):
    kind = cell.get(O + "value-type")
    if kind in ("float", "percentage", "currency"):
        try:
            v = float(cell.get(O + "value"))
            return int(v) if v == int(v) else v
        except (TypeError, ValueError):
            pass
    return _text(cell)


def read_ods(raw):
    """[[row, row ...] per sheet]; empty trailing rows / columns are dropped, repeated cells and rows are expanded (capped so a huge blank block can't hang)."""
    try:
        root = ET.fromstring(zipfile.ZipFile(io.BytesIO(raw)).read("content.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError):
        raise ValueError("That doesn't look like a valid .ods file. Please save it again as Excel (.xlsx) or CSV.")
    sheets = []
    for tab in root.iter(T + "table"):
        rows = []
        for row in tab.iter(T + "table-row"):
            cells = []
            for c in row:
                if c.tag not in (T + "table-cell", T + "covered-table-cell"):
                    continue
                rep = min(int(c.get(T + "number-columns-repeated", "1")), 60)
                cells.extend([_value(c)] * rep)
            while cells and cells[-1] == "":
                cells.pop()
            rows.extend([cells] * min(int(row.get(T + "number-rows-repeated", "1")), 1 if not cells else 200))
        while rows and not rows[-1]:
            rows.pop()
        width = max((len(r) for r in rows), default=0)
        sheets.append([r + [""] * (width - len(r)) for r in rows])
    return sheets
