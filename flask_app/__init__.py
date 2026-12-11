from flask import Flask
from flask_session import Session
import os, sys, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

def create_app():
    from dotenv import load_dotenv
    load_dotenv()
    app = Flask(__name__)
    app.secret_key = os.environ.get("APP_SECRET_KEY", "recoveryos-secret-2026")
    app.config["SESSION_TYPE"] = "filesystem"
    app.config["SESSION_PERMANENT"] = False

    if os.getenv("APP_ENV") == "beta":
        from config import DB_NAME, DB_USER
        if DB_NAME != "tally_erp_beta" or DB_USER != "rangruchi_beta_app":
            raise RuntimeError("Unsafe beta database configuration")
        if not os.getenv("APP_SECRET_KEY"):
            raise RuntimeError("Beta secret key required")
        app.config.update(SESSION_COOKIE_NAME="rangruchi_beta_session", SESSION_FILE_DIR=os.path.join(os.path.dirname(os.path.dirname(__file__)), "flask_session"))
        from flask import request, abort
        @app.before_request
        def block_beta_external_actions():
            if request.path.startswith("/admin/sync") or request.path == "/admin/save-settings":
                abort(403)
    Session(app)

    # Indian number format filter
    @app.template_filter("indian")
    def indian_format(n):
        try:
            n = int(float(n or 0))
            if n < 0: return "-" + indian_format(-n)
            s = str(n)
            if len(s) <= 3: return s
            result = s[-3:]
            s = s[:-3]
            while len(s) > 2:
                result = s[-2:] + "," + result
                s = s[:-2]
            if s: result = s + "," + result
            return result
        except: return str(n)

    # Register urlencode filter for templates
    @app.template_filter("urlencode")
    def urlencode_filter(s):
        return urllib.parse.quote(str(s), safe="")

    # Register blueprints
    from flask_app.routes.auth      import auth_bp
    from flask_app.routes.home      import home_bp
    from flask_app.routes.tickets   import tickets_bp
    from flask_app.routes.followups import followups_bp
    from flask_app.routes.ledger    import ledger_bp
    from flask_app.routes.analytics import analytics_bp
    from flask_app.routes.admin     import admin_bp
    from flask_app.routes.api       import api_bp
    from flask_app.routes.ledger_pdf import ledger_pdf_bp
    from flask_app.routes.invoices   import invoices_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(home_bp)
    app.register_blueprint(tickets_bp)
    app.register_blueprint(followups_bp)
    app.register_blueprint(ledger_bp)
    app.register_blueprint(analytics_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(ledger_pdf_bp)
    app.register_blueprint(invoices_bp)

    from flask_app.routes.internal_tasks import internal_tasks_bp
    app.register_blueprint(internal_tasks_bp)

    import secrets
    from flask import request, session, abort, redirect, url_for
    from db import fetchone
    @app.before_request
    def enforce_module_access():
        if not session.get("logged_in"):
            return
        user = fetchone("SELECT role,module_access FROM users WHERE id=%s AND is_active", (session.get("user_id"),))
        if not user:
            session.clear()
            return redirect(url_for("auth.login"))
        session["role"] = user["role"]
        session["module_access"] = user["module_access"]
        if user["module_access"] in ("task","both"):
            session.setdefault("task_csrf", secrets.token_urlsafe(32))
        endpoint = request.endpoint or ""
        if endpoint.startswith("internal_tasks.") and user["module_access"] == "payment":
            abort(403)
        if user["module_access"] == "task":
            if endpoint == "home.dashboard":
                return redirect(url_for("internal_tasks.page"))
            if endpoint and endpoint != "static" and not endpoint.startswith(("auth.","internal_tasks.")):
                abort(403)

    return app
