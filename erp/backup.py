"""Automatic daily backup of the database (kept for 30 days) - runs quietly in the background."""
import os
import sqlite3
import threading
import time
from datetime import datetime

KEEP_DAYS = 30
_started = False


def make_backup(db_path, folder):
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, f"erp_{datetime.now():%Y%m%d_%H%M}.sqlite3")
    src = sqlite3.connect(db_path)
    out = sqlite3.connect(dest)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    cutoff = time.time() - KEEP_DAYS * 86400
    for f in os.listdir(folder):
        p = os.path.join(folder, f)
        if f.startswith("erp_") and os.path.getmtime(p) < cutoff:
            os.remove(p)
    return dest


def make_zip(db_path, data_dir, out_path, with_uploads=True):
    """One zip with everything: a clean copy of the database, the uploaded pictures (logos, letterheads) and a restore note."""
    import zipfile
    tmp = out_path + ".db"
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    try:
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(tmp, "erp.sqlite3")
            if with_uploads:
                for folder in ("uploads", "fonts"):
                    root = os.path.join(data_dir, folder)
                    if os.path.isdir(root):
                        for d, _, files in os.walk(root):
                            for f in files:
                                p = os.path.join(d, f)
                                z.write(p, os.path.relpath(p, data_dir))
            z.writestr("HOW_TO_RESTORE.txt",
                       "ERP backup made %s.\n\nTo go back to this backup: stop the ERP, then copy erp.sqlite3 and the uploads folder from this zip "
                       "into the ERP 'data' folder (replace the files there), and start the ERP again.\nKeep this file somewhere safe: it holds all your accounts.\n"
                       % datetime.now().strftime("%d-%b-%Y %H:%M"))
    finally:
        os.remove(tmp)
    return out_path


def email_backup(app, force=False):
    """Emails the backup zip to the address in Backup settings. Returns (ok, message)."""
    from . import notify
    from .db import settings
    s = settings()
    to = notify.valid_emails(s.get("backup_email_to"))
    if not to:
        return False, "Type the email address to send the backup to, and save."
    data_dir = app.config["DATA_DIR"]
    folder = os.path.join(data_dir, "backups")
    os.makedirs(folder, exist_ok=True)
    out = os.path.join(folder, f"ERP_backup_{datetime.now():%Y%m%d_%H%M}.zip")
    try:
        make_zip(app.config["DATABASE"], data_dir, out)
        note = ""
        if os.path.getsize(out) > 20 * 1024 * 1024:       # Gmail refuses attachments over 25 MB: send the database alone
            make_zip(app.config["DATABASE"], data_dir, out, with_uploads=False)
            note = " (pictures left out because the file was too big for email)"
        try:
            res = notify._send_mail(to, f"ERP backup {datetime.now():%d-%b-%Y}", "The ERP backup is attached. Keep it safe.\n" + note, [out], s)
        except notify.EmailError as e:
            return False, str(e)
    finally:
        if os.path.exists(out):
            os.remove(out)
    if res is None:
        return True, "Test mode is on in Settings → Email, so the backup was made but NOT sent."
    return True, f"Backup emailed to {', '.join(to)}{note}."


def _daily_email(app):
    from .db import settings
    s = settings()
    if s.get("backup_email_on") != "1" or not s.get("backup_email_to"):
        return
    hour = int(s.get("backup_email_hour") or 21)
    if datetime.now().hour < hour:
        return
    stamp = os.path.join(app.config["DATA_DIR"], "backups", f".emailed_{datetime.now():%Y%m%d}")
    try:
        fd = os.open(stamp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)      # only one worker sends it
        os.close(fd)
    except FileExistsError:
        return
    ok, msg = email_backup(app)
    if not ok:
        os.remove(stamp)           # try again next hour


def start_auto_backup(app):
    """One backup shortly after start-up if today's is missing, then one every 24 hours."""
    global _started
    if _started:
        return
    _started = True
    db_path, folder = app.config["DATABASE"], os.path.join(app.config["DATA_DIR"], "backups")

    def loop():
        time.sleep(30)
        while True:
            try:
                today = f"erp_{datetime.now():%Y%m%d}"
                if os.path.exists(db_path) and not any(f.startswith(today) for f in os.listdir(folder) if os.path.isdir(folder)):
                    make_backup(db_path, folder)
            except Exception:  # noqa: BLE001
                pass
            try:
                with app.app_context():
                    _daily_email(app)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(3600)

    threading.Thread(target=loop, daemon=True, name="erp-auto-backup").start()
