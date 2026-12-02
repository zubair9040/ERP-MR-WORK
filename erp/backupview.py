"""Backup page: download a full backup now, see the automatic daily copies, and have a backup emailed to you every day."""
import os
import re
from datetime import datetime

from flask import Blueprint, after_this_request, current_app, flash, redirect, render_template, request, send_file, url_for

from . import backup as bk
from .db import commit, set_setting, settings

bp = Blueprint("bk", __name__, url_prefix="/backup")


def _folder():
    d = os.path.join(current_app.config["DATA_DIR"], "backups")
    os.makedirs(d, exist_ok=True)
    return d


@bp.route("/")
def index():
    s = settings()
    files = []
    for f in sorted(os.listdir(_folder()), reverse=True):
        if re.fullmatch(r"erp_\d{8}(_\d{4})?\.sqlite3", f):
            p = os.path.join(_folder(), f)
            files.append({"name": f, "mb": os.path.getsize(p) / 1048576, "when": datetime.fromtimestamp(os.path.getmtime(p))})
    return render_template("backup.html", files=files[:40], s=s, mail_ready=bool((s.get("smtp_user") or "").strip() and (s.get("smtp_password") or "").strip()),
                           db_mb=os.path.getsize(current_app.config["DATABASE"]) / 1048576)


@bp.route("/download")
def download():
    """A zip with the whole ERP data: database + pictures. Save it to your PC, Drive or Gmail."""
    out = os.path.join(_folder(), f"ERP_backup_{datetime.now():%Y%m%d_%H%M%S}.zip")
    bk.make_zip(current_app.config["DATABASE"], current_app.config["DATA_DIR"], out)

    @after_this_request
    def _cleanup(resp):
        try:
            os.remove(out)
        except OSError:
            pass
        return resp
    return send_file(out, mimetype="application/zip", as_attachment=True, download_name=f"ERP_backup_{datetime.now():%Y%m%d_%H%M}.zip")


@bp.route("/file/<name>")
def file(name):
    if not re.fullmatch(r"erp_\d{8}(_\d{4})?\.sqlite3", name) or not os.path.exists(os.path.join(_folder(), name)):
        flash("That backup is not there.", "err")
        return redirect(url_for("bk.index"))
    return send_file(os.path.join(_folder(), name), as_attachment=True, download_name=name)


@bp.route("/settings", methods=["POST"])
def save_settings():
    from .notify import valid_emails
    f = request.form
    to = ", ".join(valid_emails(f.get("backup_email_to")))
    if f.get("backup_email_to", "").strip() and not to:
        flash("That email address doesn't look right.", "err")
        return redirect(url_for("bk.index"))
    try:
        hour = max(0, min(23, int(f.get("backup_email_hour") or 21)))
    except ValueError:
        hour = 21
    set_setting("backup_email_to", to)
    set_setting("backup_email_on", "1" if f.get("backup_email_on") and to else "0")
    set_setting("backup_email_hour", str(hour))
    commit()
    flash("Backup settings saved." + (f" A backup will be emailed to {to} every day after {hour}:00." if f.get("backup_email_on") and to else ""), "ok")
    return redirect(url_for("bk.index"))


@bp.route("/email", methods=["POST"])
def email_now():
    ok, msg = bk.email_backup(current_app._get_current_object())
    flash(msg, "ok" if ok else "err")
    return redirect(url_for("bk.index"))
