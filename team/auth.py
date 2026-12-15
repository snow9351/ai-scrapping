"""Login for team members (session cookie), replacing the old shared password.

Every page needs a logged-in, active member, except the public paths below.
The Dashboard and member management need an admin.
"""
import threading
import time
from datetime import timedelta
from functools import wraps

from flask import abort, g, redirect, request, session, url_for

from core.db import Session
from team.models import User

PUBLIC_PREFIXES = ("/login", "/setup", "/invite/", "/unsubscribe/", "/o/", "/static/")
MIN_PASSWORD = 10

# ---------------------------------------------------------------- brute-force protection

_fails: dict[str, list[float]] = {}
_fails_lock = threading.Lock()
MAX_FAILS, WINDOW = 10, 15 * 60  # 10 wrong passwords per 15 minutes per IP


def too_many_attempts(ip: str) -> bool:
    with _fails_lock:
        recent = [t for t in _fails.get(ip, []) if t > time.time() - WINDOW]
        _fails[ip] = recent
        return len(recent) >= MAX_FAILS


def record_failure(ip: str):
    with _fails_lock:
        _fails.setdefault(ip, []).append(time.time())


# ---------------------------------------------------------------- sessions

def login_user(user: User):
    session.clear()
    session.permanent = True
    session["uid"] = user.id
    # Changing the password (or disabling the user) invalidates old sessions.
    session["pw"] = (user.password_hash or "")[-16:]


def logout_user():
    session.clear()


def require_admin():
    """Use as blueprint.before_request: the whole blueprint is admin-only."""
    if not g.user or not g.user.is_admin:
        abort(403)


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not g.user or not g.user.is_admin:
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def init_app(app):
    app.config.update(
        PERMANENT_SESSION_LIFETIME=timedelta(days=14),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )

    @app.before_request
    def load_user():
        g.user = None
        uid = session.get("uid")
        if uid:
            user = Session().get(User, uid)
            if user and user.active and user.password_hash and session.get("pw") == user.password_hash[-16:]:
                g.user = user
            else:
                session.clear()
        if request.path.startswith(PUBLIC_PREFIXES):
            return None
        if not g.user:
            if request.method == "GET":
                return redirect(url_for("team.login", next=request.full_path.rstrip("?")))
            abort(401)
        return None

    @app.context_processor
    def inject_user():
        def nav_members():
            """Members (not deleted) for the header's Work history menu; admins only."""
            from sqlalchemy import select

            from core.db import Session
            from team.models import User
            return Session().scalars(select(User).where(User.deleted_at.is_(None))
                                     .order_by(User.role, User.name, User.email)).all()
        return {"current_user": g.get("user"), "nav_members": nav_members}
