"""Update the system from inside the ERP: upload the new ERP-latest.zip, the code is replaced and the data folder is never touched."""
import io
import os
import shutil
import signal
import sys
import threading
import time
import zipfile
from datetime import datetime

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from .backup import make_backup

bp = Blueprint("upd", __name__, url_prefix="/system")

KEEP_OLD = 5            # how many old code copies to keep
SKIP_TOP = {"data", "dist", ".git", "__pycache__", "tests", "shots"}


def app_root():
    return os.path.abspath(os.path.join(current_app.root_path, ".."))


def _find_root(names):
    """The folder inside the zip that holds wsgi.py and erp/__init__.py (the zip may have an extra 'erp/' folder in front)."""
    for n in names:
        if n.endswith("wsgi.py"):
            pre = n[: -len("wsgi.py")]
            if f"{pre}erp/__init__.py" in names:
                return pre
    return None


def check_zip(data):
    """Returns (prefix, file_names) or raises ValueError with a message in plain words."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("That is not a zip file. Upload the ERP-latest.zip you were sent.")
    names = z.namelist()
    pre = _find_root(set(names))
    if pre is None:
        raise ValueError("This zip is not an ERP update (wsgi.py and the erp folder were not found in it).")
    for n in names:
        if n.startswith("/") or ".." in n.split("/"):
            raise ValueError("The zip has unsafe file paths, so it was refused.")
    return z, pre


def apply_update(data, root, data_dir, db_path):
    """Backs up the database and the current code, then writes the new code over the old. Returns a short report."""
    z, pre = check_zip(data)
    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    if os.path.exists(db_path):
        make_backup(db_path, os.path.join(data_dir, "backups"))
    old = os.path.join(data_dir, "code_backups", stamp)
    os.makedirs(old, exist_ok=True)
    for name in os.listdir(root):
        if name in SKIP_TOP or name.startswith("."):
            continue
        src = os.path.join(root, name)
        if os.path.abspath(src) == os.path.abspath(data_dir):
            continue
        shutil.copytree(src, os.path.join(old, name), ignore=shutil.ignore_patterns("__pycache__")) if os.path.isdir(src) else shutil.copy2(src, old)
    folders = sorted(os.listdir(os.path.join(data_dir, "code_backups")))
    for f in folders[:-KEEP_OLD]:
        shutil.rmtree(os.path.join(data_dir, "code_backups", f), ignore_errors=True)
    n = 0
    for member in z.infolist():
        if member.is_dir() or not member.filename.startswith(pre):
            continue
        rel = member.filename[len(pre):]
        if not rel or rel.split("/")[0] in SKIP_TOP:
            continue
        dest = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with z.open(member) as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out)
        n += 1
    return n, stamp


def _restart_soon():
    """In Docker (ERP_AUTORESTART=1) the container's main process is stopped; the NAS starts it again at once (restart: always)."""
    def go():
        time.sleep(1.5)
        try:
            os.kill(os.getppid(), signal.SIGTERM)       # gunicorn's main process
        finally:
            time.sleep(2)
            os._exit(0)
    threading.Thread(target=go, daemon=True).start()


@bp.route("/update", methods=["GET", "POST"])
def update():
    root = app_root()
    old = sorted(os.listdir(os.path.join(current_app.config["DATA_DIR"], "code_backups")), reverse=True) \
        if os.path.isdir(os.path.join(current_app.config["DATA_DIR"], "code_backups")) else []
    auto = os.environ.get("ERP_AUTORESTART") == "1" and sys.platform != "win32"
    if request.method == "POST":
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Choose the ERP-latest.zip file first.", "err")
            return redirect(url_for("upd.update"))
        try:
            n, stamp = apply_update(f.read(), root, current_app.config["DATA_DIR"], current_app.config["DATABASE"])
        except ValueError as e:
            flash(str(e), "err")
            return redirect(url_for("upd.update"))
        except OSError as e:
            flash(f"Could not write the files: {e}. Nothing was lost; your data was not touched.", "err")
            return redirect(url_for("upd.update"))
        if auto:
            _restart_soon()
            return render_template("update_done.html", n=n, stamp=stamp, auto=True)
        return render_template("update_done.html", n=n, stamp=stamp, auto=False)
    return render_template("update.html", root=root, old=old, auto=auto)
