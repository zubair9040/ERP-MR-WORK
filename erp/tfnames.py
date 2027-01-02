"""Three Flowers item descriptions: the TF number (and the DL number of a DL brand item; DL and Deli are two brands) belongs at the very end ('BINDER CLIP 15MM THREE FLOWERS TF0015')."""
import re

_NUM = re.compile(r"(?<![A-Z0-9])(?:TF[A-Z]?|DL)[\s-]?\d[A-Z0-9]*(?:-\d+)?(?![A-Z0-9])", re.I)


def _key(t):
    return re.sub(r"[^A-Z0-9]", "", t.upper())


def number_last(text):
    """The text with its TF number moved to the end (TF or DL). Nothing changes when it has no number, two different ones, or the number is last already."""
    text = text or ""
    found = list(_NUM.finditer(text))
    if not found or len({_key(m.group()) for m in found}) > 1:
        return text
    last = found[-1]
    if len(found) == 1 and not text[last.end():].strip(" .,;:-"):
        return text
    rest = " ".join(_NUM.sub(" ", text).split()).strip(" ,;:-")
    rest = re.sub(r"\.+$", "", re.sub(r"^\.+\s*", "", rest)).strip()
    return f"{rest} {last.group()}" if rest else text


def number_added(code, text):
    """The text with the TF number of the item code put at the end, for a description that has no number ('' = nothing to add)."""
    m = _NUM.match((code or "").strip())
    if not m or not m.group().upper().startswith("TF") or not (text or "").strip() or re.search(r"(?<![A-Z0-9])TF[A-Z]?[\s-]?\d", text, re.I):
        return ""
    num = m.group()
    bare = re.sub(r"^\D+", "", num)
    rest = re.sub(rf"\s+{re.escape(bare)}$", "", text.strip())          # '... THREE FLOWERS 0231' gets TF0231, not 0231 TF0231
    return f"{rest} {num}"


def changes(items):
    """(rows whose number moves, rows that have no number), each {id, code, field, old, new}; the description is what prints, else the name."""
    move, missing = [], []
    for i in items:
        for field in ("name", "description"):
            old = i[field] or ""
            new = number_last(old)
            if new != old:
                move.append({"id": i["id"], "code": i["code"], "field": field, "old": old, "new": new})
        field = "description" if (i["description"] or "").strip() else "name"
        new = number_added(i["code"], i[field])
        if new:
            missing.append({"id": i["id"], "code": i["code"], "field": field, "old": i[field], "new": new})
    return move, missing
