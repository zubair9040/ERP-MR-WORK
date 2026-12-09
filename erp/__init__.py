import os
import secrets

from flask import Flask, abort, g, redirect, render_template, request, session, url_for

from . import db
from .hr import allowed as hr_allowed
from .auth import can, check_csrf, csrf_field, csrf_token, is_locked, is_rep, is_store, load_user, sees_cost
from .perms import role_name


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    data_dir = os.environ.get("ERP_DATA_DIR", os.path.join(app.root_path, "..", "data"))
    os.makedirs(data_dir, exist_ok=True)

    secret = os.environ.get("ERP_SECRET_KEY")
    if not secret:
        key_file = os.path.join(data_dir, ".secret_key")
        if not os.path.exists(key_file):
            with open(key_file, "w") as f:
                f.write(secrets.token_hex(32))
            try:
                os.chmod(key_file, 0o600)         # the signing key is readable by the ERP's own user only
            except OSError:
                pass
        secret = open(key_file).read().strip()

    app.config.update(
        SECRET_KEY=secret,
        DATABASE=os.path.join(data_dir, "erp.sqlite3"),
        DATA_DIR=data_dir,
        PDF_DIR=os.path.join(data_dir, "pdfs"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("ERP_HTTPS", "0") == "1",
        PERMANENT_SESSION_LIFETIME=60 * 60 * 12,
        MAX_CONTENT_LENGTH=25 * 1024 * 1024,
    )
    if test_config:
        app.config.update(test_config)
    os.makedirs(app.config["PDF_DIR"], exist_ok=True)
    db.init_db(app.config["DATABASE"])
    if not test_config or test_config.get("LIST_HBL_ITEMS", True):
        with app.app_context():
            from .hbl import list_hbl_items
            try:
                list_hbl_items()
            except Exception:  # noqa: BLE001 - the item list is a convenience; never stop the ERP from starting
                pass
    app.teardown_appcontext(db.close_db)
    if not test_config and os.environ.get("ERP_NO_AUTO_BACKUP") != "1":
        from .backup import start_auto_backup
        start_auto_backup(app)

    open_endpoints = {"core.login", "core.forgot", "core.setup", "static", "pwa_manifest", "pwa_sw", "pwa_icon"}

    @app.before_request
    def before():
        if request.path.startswith("/import"):
            request.max_content_length = 250 * 1024 * 1024         # a working sheet with a huge unused range can be 60+ MB (everything else stays at 25 MB)
        load_user()
        check_csrf()
        if request.endpoint in open_endpoints or request.endpoint is None:
            return
        if not db.q("SELECT 1 FROM users LIMIT 1"):
            return redirect(url_for("core.setup"))
        if not g.user:
            return redirect(url_for("core.login", next=request.full_path))
        from .perms import allowed, home_endpoint, any_of
        if request.endpoint == "core.dashboard" and not any_of("customers.view", "invoices.view", "payments.view"):
            return redirect(url_for(home_endpoint()))
        if not allowed(request.endpoint, request.method):
            abort(403)

    @app.route("/manifest.webmanifest")
    def pwa_manifest():
        s = db.settings()
        name = s.get("company_name") or "ERP"
        from flask import jsonify
        return jsonify(name=f"{name} ERP", short_name=name[:12], start_url="/", scope="/", display="standalone",
                       background_color="#f4f5fa", theme_color="#0f1224",
                       icons=[{"src": url_for("pwa_icon", size=n), "sizes": f"{n}x{n}", "type": "image/png", "purpose": "any maskable"} for n in (192, 512)])

    @app.route("/sw.js")
    def pwa_sw():
        from flask import Response
        return Response("self.addEventListener('install', e => self.skipWaiting());\n"
                        "self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));\n"
                        "self.addEventListener('fetch', () => {});\n", mimetype="application/javascript",
                        headers={"Service-Worker-Allowed": "/"})

    @app.route("/pwa-icon-<int:size>.png")
    def pwa_icon(size):
        import io
        from flask import send_file
        from PIL import Image, ImageDraw, ImageFont
        size = 512 if size > 300 else 192
        im = Image.new("RGB", (size, size), "#4f46e5")
        dr = ImageDraw.Draw(im)
        txt = "".join(w[0] for w in (db.settings().get("company_name") or "ERP").split()[:2]).upper() or "ERP"
        try:
            font = ImageFont.truetype("DejaVuSans-Bold.ttf", int(size * 0.42))
        except OSError:
            font = ImageFont.load_default()
        w = dr.textlength(txt, font=font)
        dr.text(((size - w) / 2, size * 0.28), txt, fill="white", font=font)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        buf.seek(0)
        return send_file(buf, mimetype="image/png", max_age=3600)

    SKIP_AUDIT = {"static", "core.login", "core.forgot"}

    @app.after_request
    def audit(resp):
        """Who changed what: every save / delete / void (POST) is recorded with user, time and address."""
        try:
            if request.method == "POST" and request.endpoint not in SKIP_AUDIT and g.get("user") and resp.status_code < 400:
                ids = {k: v for k, v in (request.view_args or {}).items()}
                from .auth import current_company
                db.x("INSERT INTO audit_log (at, user_id, user_name, ip, method, endpoint, path, status, detail, company_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (db.now(), g.user["id"], g.user["name"], request.remote_addr or "", request.method,
                      request.endpoint or "", request.path, resp.status_code, str(ids) if ids else "", current_company()))
                db.commit()
        except Exception:  # noqa: BLE001 - never block a real save because logging failed
            pass
        return resp

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), payment=(), usb=()")
        resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'; base-uri 'self'; form-action 'self'; object-src 'none'")      # no outside site may frame the ERP or receive its forms
        if request.endpoint != "static":
            resp.headers.setdefault("Cache-Control", "no-store")
        if app.config.get("SESSION_COOKIE_SECURE"):
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return resp

    def _companies():
        from .companies import companies
        return companies()

    def _co_tag(cid):
        from markupsafe import Markup, escape
        for c in _companies_all():
            if c["id"] == cid:
                return Markup(f'<span class="co-tag" style="background:{escape(c["color"])}" title="{escape(c["name"])}">{escape(c["code"])}</span>')
        return ""

    def _co_logo(cid):
        from flask import url_for
        from .core import image_path
        return url_for("co.logo", cid=cid) if image_path(f"logo_c{cid}") else None

    def _companies_all():
        from .companies import companies
        return companies(active_only=False)

    def _cur_company():
        from .auth import current_company
        from .companies import get_company
        cid = current_company()
        return get_company(cid) if cid else None

    def _stage_of(inv):
        return 2 if inv["submitted_on"] else (1 if inv["billed_on"] else 0)

    def _gst_of(invoice_id):
        r = db.q("""SELECT g.id, g.prefix, g.number FROM gst_invoice_links l JOIN gst_invoices g ON g.id = l.gst_id
                 WHERE l.invoice_id = ? AND g.void = 0 LIMIT 1""", (invoice_id,), one=True)
        return {"id": r["id"], "label": f"{r['prefix'] or ''}{r['number']}"} if r else None

    def _cur_companies():
        from .auth import current_companies
        from .companies import get_company
        return [get_company(i) for i in current_companies()]

    def _void_pending(kind, ref_id):
        from .approvals import pending_for
        return pending_for(kind, ref_id)

    def _pending_count():
        from .approvals import pending_count
        return pending_count()

    @app.context_processor
    def ctx():
        s = db.settings()
        return dict(csrf_field=csrf_field, csrf_token=csrf_token, can=can, is_locked=is_locked, is_rep=is_rep, is_store=is_store, sees_cost=sees_cost, role_name=role_name, void_pending=_void_pending, pending_count=_pending_count, orders_pending=_orders_pending, team_summary=_team_summary, S=s,
                    cur=s.get("currency", "Rs"), today=db.today(), hr_allowed=hr_allowed,
                    all_companies=_companies, stage_of=_stage_of, cur_company=_cur_company, cur_companies=_cur_companies, gst_of=_gst_of, co_tag=_co_tag, co_logo=_co_logo)

    app.jinja_env.filters["money"] = db.fmt
    app.jinja_env.filters["rate"] = db.fmt_rate
    app.jinja_env.filters["rate_plain"] = db.rate_str
    app.jinja_env.filters["plain"] = db.plain
    app.jinja_env.filters["d"] = db.nice_date
    from .icons import icon
    app.jinja_env.globals["icon"] = icon
    app.jinja_env.filters["initials"] = lambda s: "".join(w[0] for w in str(s or "?").replace(".", " ").split()[:2]).upper() or "?"

    from .core import bp as core_bp
    from .sales import bp as sales_bp
    from .reports import bp as reports_bp
    from .importer import bp as importer_bp
    from .ops import bp as ops_bp
    from .wh import bp as wh_bp
    from .hr import bp as hr_bp
    from .companies import bp as co_bp
    app.register_blueprint(co_bp)
    from .supdocs import bp as sup_bp
    app.register_blueprint(sup_bp)
    from .updater import bp as upd_bp
    app.register_blueprint(upd_bp)
    from .track import bp as track_bp
    app.register_blueprint(track_bp)
    from .backupview import bp as bk_bp
    app.register_blueprint(bk_bp)
    from .gstinv import bp as gst_bp
    app.register_blueprint(gst_bp)
    from .xlall import bp as xl_bp
    app.register_blueprint(xl_bp)
    from .approvals import bp as ap_bp
    app.register_blueprint(ap_bp)
    from .poread import bp as poread_bp
    app.register_blueprint(poread_bp)
    from .batch import bp as po_bp
    app.register_blueprint(po_bp)
    from .designer import bp as pd_bp
    app.register_blueprint(pd_bp)
    from .orders import bp as orders_bp, pending_count as _orders_pending
    from .quotes import bp as quotes_bp
    app.register_blueprint(orders_bp)
    from .hbl import bp as hbl_bp
    app.register_blueprint(hbl_bp)
    from .team import bp as team_bp, summary as _team_summary
    app.register_blueprint(team_bp)
    app.register_blueprint(quotes_bp)
    app.register_blueprint(hr_bp)
    app.register_blueprint(ops_bp)
    app.register_blueprint(wh_bp)
    app.register_blueprint(importer_bp)
    app.register_blueprint(core_bp)
    app.register_blueprint(sales_bp)
    app.register_blueprint(reports_bp)

    @app.errorhandler(403)
    def forbidden(e):
        return render_template("message.html", title="Not allowed",
                               text="You don't have permission for this page."), 403

    @app.errorhandler(404)
    def not_found(e):
        return render_template("message.html", title="Not found", text="That page or record doesn't exist."), 404

    @app.errorhandler(400)
    def bad(e):
        return render_template("message.html", title="Please try again", text=e.description), 400

    return app
