"""Outreach admin panel (Flask). Run:  python app.py

The app is split into feature packages; this file only wires them together:
  core/      settings, database, shared helpers
  contacts/  contact database, opt-outs, CSV import
  fetcher/   ContactOut API + background fetch worker + dashboard
  sender/    senders, campaigns, background send worker, email providers, unsubscribe
  team/      member accounts, login, activity history, admin Dashboard
"""
import logging
import os
import secrets
from urllib.parse import urlsplit

from core import config  # noqa: F401  (must be first: loads .env)
from flask import Flask, abort, request  # noqa: E402

from contacts.routes import bp as contacts_bp  # noqa: E402
from core.db import Session, init_db  # noqa: E402
from core.web import fmt_dt  # noqa: E402
from fetcher import worker as fetch_worker  # noqa: E402
from fetcher.routes import bp as fetcher_bp  # noqa: E402
from sender import mailbox as sender_mailbox  # noqa: E402
from sender import worker as send_worker  # noqa: E402
from sender.routes import bp as sender_bp  # noqa: E402
from team import auth  # noqa: E402
from team.routes import bp as team_bp  # noqa: E402


def create_app() -> Flask:
    app = Flask(__name__)
    if os.environ.get("HOST", "127.0.0.1") == "127.0.0.1":
        # Only Caddy (on this machine) can reach the app: take the visitor's real IP from its
        # X-Forwarded-For header, so the wrong-password lockout is per visitor, not for everyone.
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    # Sessions are signed with SECRET_KEY; without a fixed one everyone is logged out on restart.
    app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
    app.add_template_filter(fmt_dt, "dt")

    @app.before_request
    def same_site_posts_only():
        """Block form posts coming from other websites."""
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if origin and origin != "null" and urlsplit(origin).netloc != request.host:
                abort(403)

    auth.init_app(app)  # login required on every page except login/setup/invite/unsubscribe
    for bp in (team_bp, fetcher_bp, contacts_bp, sender_bp):
        app.register_blueprint(bp)

    @app.teardown_appcontext
    def _remove_session(_exc):
        Session.remove()

    return app


app = create_app()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    init_db()
    fetch_worker.start_worker()
    send_worker.start_worker()
    sender_mailbox.start_worker()  # bounces and opt-out replies from the senders' inboxes
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "5000"))
    logging.info("Outreach running at http://%s:%s", "localhost" if host == "127.0.0.1" else host, port)
    from waitress import serve
    serve(app, host=host, port=port, threads=8)
