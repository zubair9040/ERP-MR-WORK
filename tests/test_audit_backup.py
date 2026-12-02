import os
import re


def _login(app):
    c = app.test_client()
    t = re.search(r'name="_csrf" value="([^"]+)"', c.get("/login").text).group(1)
    r = c.post("/login", data={"username": "admin", "password": "admin12345", "_csrf": t})
    assert r.status_code == 302
    return c


def test_audit_log_records_saves_and_page_loads(app):
    c = _login(app)
    page = c.get("/audit")
    assert page.status_code == 200
    t = re.search(r'name="_csrf" value="([^"]+)"', c.get("/settings").text).group(1)
    r = c.post("/settings", data={"_csrf": t, "company_name": "Demo Stationers"})
    assert r.status_code < 400
    assert "core.settings" in c.get("/audit").text


def test_rep_cannot_open_audit_log(app):
    c = app.test_client()
    t = re.search(r'name="_csrf" value="([^"]+)"', c.get("/login").text).group(1)
    c.post("/login", data={"username": "rizwan", "password": "rizwan123", "_csrf": t})
    assert c.get("/audit").status_code == 403


def test_backup_file_is_created_and_readable(app, tmp_path):
    import sqlite3
    from erp.backup import make_backup
    dest = make_backup(app.config["DATABASE"], str(tmp_path))
    assert os.path.exists(dest)
    assert sqlite3.connect(dest).execute("SELECT COUNT(*) FROM customers").fetchone()[0] > 0


def test_backup_button_zip_page_and_daily_email(app, tmp_path):
    import io
    import re
    import zipfile

    from erp import backup as bk
    from erp.db import commit, set_setting

    c = app.test_client()
    t = re.search(r'name="_csrf" value="([^"]+)"', c.get("/login").text).group(1)
    c.post("/login", data={"username": "admin", "password": "admin12345", "_csrf": t})
    home = c.get("/").text
    assert "/backup/download" in home and ">Backup<" in home.replace(" ", "").replace("\n", "") or "Backup" in home
    r = c.get("/backup/download")
    assert r.status_code == 200 and r.mimetype == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.data))
    assert "erp.sqlite3" in z.namelist() and "HOW_TO_RESTORE.txt" in z.namelist()
    page = c.get("/backup/")
    assert page.status_code == 200 and "Email me a backup every day" in page.text
    t = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    bad = c.post("/backup/settings", data={"_csrf": t, "backup_email_to": "not an email", "backup_email_on": "1"}, follow_redirects=True)
    assert "look right" in bad.text
    ok = c.post("/backup/settings", data={"_csrf": t, "backup_email_to": "me@gmail.com", "backup_email_on": "1", "backup_email_hour": "0"}, follow_redirects=True)
    assert "me@gmail.com" in ok.text
    with app.app_context():
        set_setting("email_dry_run", "1")
        set_setting("smtp_user", "a@gmail.com")
        set_setting("smtp_password", "xxxx")
        commit()
        stamp = None
        bk._daily_email(app)
        import glob
        import os
        stamps = glob.glob(os.path.join(app.config["DATA_DIR"], "backups", ".emailed_*"))
        assert len(stamps) == 1                                  # once a day, whatever the number of workers
        bk._daily_email(app)
        ok_, msg = bk.email_backup(app)
        assert ok_ and "NOT sent" in msg                         # test mode: made but not sent
        for p in stamps:
            os.remove(p)
    # sales reps cannot reach it
    rep = app.test_client()
    t = re.search(r'name="_csrf" value="([^"]+)"', rep.get("/login").text).group(1)
    rep.post("/login", data={"username": "rizwan", "password": "rizwan123", "_csrf": t})
    assert rep.get("/backup/download").status_code in (302, 403)
