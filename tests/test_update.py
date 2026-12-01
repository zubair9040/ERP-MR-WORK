import io
import os
import re
import zipfile

import pytest

from erp.updater import apply_update, check_zip


def _zip(files, prefix="erp/"):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, c in files.items():
            z.writestr(prefix + n, c)
    return b.getvalue()


def _tree(tmp_path):
    root = tmp_path / "app"
    (root / "erp").mkdir(parents=True)
    (root / "erp" / "__init__.py").write_text("OLD")
    (root / "wsgi.py").write_text("old wsgi")
    data = tmp_path / "data"
    data.mkdir()
    (data / "erp.sqlite3").write_text("precious")
    return root, data


def test_update_replaces_code_keeps_data_and_saves_old_code(tmp_path):
    root, data = _tree(tmp_path)
    new = _zip({"wsgi.py": "new wsgi", "erp/__init__.py": "NEW", "erp/extra.py": "x", "data/erp.sqlite3": "EVIL", "tests/t.py": "skip"})
    n, stamp = apply_update(new, str(root), str(data), str(data / "nothing.sqlite3"))
    assert (root / "erp" / "__init__.py").read_text() == "NEW" and (root / "erp" / "extra.py").exists() and (root / "wsgi.py").read_text() == "new wsgi"
    assert (data / "erp.sqlite3").read_text() == "precious"              # the zip's data folder is ignored
    assert not (root / "data").exists() and not (root / "tests").exists()
    assert (data / "code_backups" / stamp / "erp" / "__init__.py").read_text() == "OLD"


def test_bad_zips_are_refused(tmp_path):
    with pytest.raises(ValueError):
        check_zip(b"not a zip")
    with pytest.raises(ValueError):
        check_zip(_zip({"hello.txt": "x"}))
    with pytest.raises(ValueError):
        check_zip(_zip({"wsgi.py": "w", "erp/__init__.py": "x", "../evil.py": "x"}))


def test_update_page_is_admin_only_and_rejects_junk(app):
    c = app.test_client()
    t = re.search(r'name="_csrf" value="([^"]+)"', c.get("/login").text).group(1)
    c.post("/login", data={"username": "admin", "password": "admin12345", "_csrf": t})
    page = c.get("/system/update")
    assert page.status_code == 200 and "Upload and update" in page.text
    t = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    r = c.post("/system/update", data={"_csrf": t, "file": (io.BytesIO(b"junk"), "x.zip")}, content_type="multipart/form-data", follow_redirects=True)
    assert "not a zip file" in r.text
    rep = app.test_client()
    t = re.search(r'name="_csrf" value="([^"]+)"', rep.get("/login").text).group(1)
    rep.post("/login", data={"username": "rizwan", "password": "rizwan123", "_csrf": t})
    assert rep.get("/system/update").status_code in (302, 403)
