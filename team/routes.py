"""Login, first-time setup, invite links, the admin Dashboard (/) and member pages."""
import os
import secrets
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import func, select
from werkzeug.security import check_password_hash, generate_password_hash

from contacts.models import Contact, Suppression
from core.db import Session
from core.web import EMAIL_RE
from sender.models import Campaign, EmailMessage
from team import auth, chart, service
from team.models import User

bp = Blueprint("team", __name__)
INVITE_DAYS = 7


def _utc(t):
    return t.replace(tzinfo=timezone.utc) if t and t.tzinfo is None else t


def _app_url() -> str:
    return os.environ.get("APP_URL", "").rstrip("/") or request.host_url.rstrip("/")


def _new_invite(user: User):
    user.invite_token = secrets.token_urlsafe(32)
    user.invite_expires_at = datetime.now(timezone.utc) + timedelta(days=INVITE_DAYS)


def _password_error(pw: str, pw2: str):
    if len(pw) < auth.MIN_PASSWORD:
        return f"Use at least {auth.MIN_PASSWORD} characters."
    if pw != pw2:
        return "The two passwords don't match."
    return None


# ---------------------------------------------------------------- login / logout / setup

@bp.route("/login", methods=["GET", "POST"])
def login():
    db = Session()
    if not db.scalar(select(func.count()).select_from(User)):
        return redirect(url_for("team.setup"))
    nxt = request.values.get("next", "")
    nxt = nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("team.home")
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if auth.too_many_attempts(ip):
            flash("Too many wrong attempts. Wait 15 minutes and try again.", "error")
            return render_template("team/login.html", next=nxt, public=True), 429
        email = request.form.get("email", "").strip().lower()
        user = db.scalar(select(User).where(User.email == email))
        if (user and user.active and user.password_hash
                and check_password_hash(user.password_hash, request.form.get("password", ""))):
            user.last_login_at = datetime.now(timezone.utc)
            db.commit()
            auth.login_user(user)
            service.log_activity("login", user_id=user.id)
            return redirect(nxt)
        auth.record_failure(ip)
        flash("Wrong email or password.", "error")
    return render_template("team/login.html", next=nxt, public=True)


# ---------------------------------------------------------------- my account (every member)

@bp.get("/account")
def account():
    return render_template("team/account.html", min_password=auth.MIN_PASSWORD)


@bp.post("/account/<what>")
def account_save(what):
    """Change your own name, login email or password. Email and password need the current password."""
    db = Session()
    me = db.get(User, g.user.id)
    back = redirect(url_for("team.account"))
    if what == "name":
        name = " ".join(request.form.get("name", "").split())[:200]
        if not name:
            flash("Enter a name.", "error")
            return back
        old = me.name or me.email
        me.name = name
        db.commit()
        service.log_activity("account_updated", f"name: {old} -> {name}")
        flash("Name saved.", "ok")
        return back
    if what not in ("email", "password"):
        abort(404)
    ip = request.remote_addr or "?"
    if auth.too_many_attempts(ip):
        flash("Too many wrong passwords. Wait 15 minutes and try again.", "error")
        return back
    if not check_password_hash(me.password_hash or "", request.form.get("current_password", "")):
        auth.record_failure(ip)
        flash("Your current password is wrong.", "error")
        return back
    if what == "email":
        email = request.form.get("email", "").strip().lower()[:254]
        if not EMAIL_RE.match(email):
            flash("Enter a valid email.", "error")
        elif email == me.email:
            flash("That is already your login email.", "error")
        elif db.scalar(select(User.id).where(func.lower(User.email) == email)):
            flash("Another account already uses that email.", "error")
        else:
            old = me.email
            me.email = email
            db.commit()
            service.log_activity("account_updated", f"login email: {old} -> {email}")
            flash(f"Login email changed. Log in with {email} from now on.", "ok")
        return back
    pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
    error = _password_error(pw, pw2)
    if error:
        flash(error, "error")
        return back
    me.password_hash = generate_password_hash(pw)
    db.commit()
    auth.login_user(me)  # other sessions (other browsers) are logged out; this one stays in
    service.log_activity("account_updated", "password changed")
    flash("Password changed. You're still logged in here; other browsers were logged out.", "ok")
    return back


@bp.post("/logout")
def logout():
    auth.logout_user()
    return redirect(url_for("team.login"))


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    """First start only: create the admin account. Needs ADMIN_PASSWORD from .env as proof."""
    db = Session()
    if db.scalar(select(func.count()).select_from(User)):
        return redirect(url_for("team.login"))
    if request.method == "POST":
        ip = request.remote_addr or "?"
        f = request.form
        email, name = f.get("email", "").strip().lower(), f.get("name", "").strip()[:200]
        pw, pw2 = f.get("password", ""), f.get("password2", "")
        setup_pw = os.environ.get("ADMIN_PASSWORD", "")
        if auth.too_many_attempts(ip):
            flash("Too many wrong attempts. Wait 15 minutes and try again.", "error")
        elif not setup_pw or not secrets.compare_digest(f.get("setup_password", ""), setup_pw):
            auth.record_failure(ip)
            flash("The setup password doesn't match ADMIN_PASSWORD in .env.", "error")
        elif not EMAIL_RE.match(email):
            flash("Enter a valid email.", "error")
        elif error := _password_error(pw, pw2):
            flash(error, "error")
        else:
            user = User(email=email, name=name or None, role="admin", password_hash=generate_password_hash(pw),
                        last_login_at=datetime.now(timezone.utc))
            db.add(user)
            db.commit()
            auth.login_user(user)
            service.log_activity("setup", user_id=user.id)
            flash("Admin account created. Add your team members below.", "ok")
            return redirect(url_for("team.home"))
    return render_template("team/setup.html", public=True)


@bp.route("/invite/<token>", methods=["GET", "POST"])
def accept_invite(token):
    db = Session()
    user = db.scalar(select(User).where(User.invite_token == token))
    if not user or not user.active or _utc(user.invite_expires_at) < datetime.now(timezone.utc):
        return render_template("team/invite.html", user=None, public=True), 404
    if request.method == "POST":
        pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
        if error := _password_error(pw, pw2):
            flash(error, "error")
        else:
            user.password_hash = generate_password_hash(pw)
            user.name = request.form.get("name", "").strip()[:200] or user.name
            user.invite_token = user.invite_expires_at = None
            user.last_login_at = datetime.now(timezone.utc)
            db.commit()
            auth.login_user(user)
            service.log_activity("joined", user_id=user.id)
            flash("Welcome! Your account is ready.", "ok")
            return redirect(url_for("team.home"))
    return render_template("team/invite.html", user=user, public=True)


# ---------------------------------------------------------------- dashboard (admins)

MSG_PAGE_SIZE = 50


def _page() -> int:
    return max(1, request.args.get("page", 1, type=int))


@bp.get("/")
def home():
    if not g.user.is_admin:
        return redirect(url_for("team.my_history"))
    return dashboard()


@auth.admin_required
def dashboard():
    db = Session()
    everyone = db.scalars(select(User).order_by(User.role, User.created_at)).all()
    members = [u for u in everyone if not u.deleted_at]
    # "Messages sent" panel: pick a member (or everyone) from the dropdown.
    picked = request.args.get("member", type=int)
    picked = picked if picked in {u.id for u in everyone} else None
    page = _page()
    messages, msg_total = service.sent_messages(db, picked, MSG_PAGE_SIZE, (page - 1) * MSG_PAGE_SIZE)
    count = lambda stmt: db.scalar(select(func.count()).select_from(stmt.subquery())) or 0  # noqa: E731
    return render_template(
        "team/dashboard.html",
        members=[(m, service.member_stats(db, m.id)) for m in members],
        chart=chart.daily_bars(service.emails_per_day(db, 30)),
        tiles={
            "Team members": sum(1 for m in members if m.state == "active"),
            "Active contacts": count(select(Contact.id).where(Contact.status == "active")),
            "Emails sent": count(select(EmailMessage.id).where(EmailMessage.status == "sent")),
            "Opted out": count(select(Suppression.id)),
        },
        activity=service.recent_activity(db, 50),
        users={u.id: u for u in everyone}, labels=service.ACTION_LABELS,
        invite_base=_app_url() + "/invite/",
        picked=picked, messages=messages, msg_total=msg_total, page=page,
        pages=max(1, -(-msg_total // MSG_PAGE_SIZE)),
    )


def _history(m: User, own: bool):
    """A member's numbers, chart, campaigns, sent messages and activity."""
    db = Session()
    page = _page()
    campaigns = db.scalars(select(Campaign).where(Campaign.user_id == m.id).order_by(Campaign.id.desc()).limit(50)).all()
    sent_by_campaign = dict(db.execute(
        select(EmailMessage.campaign_id, func.count()).where(EmailMessage.user_id == m.id, EmailMessage.status == "sent")
        .group_by(EmailMessage.campaign_id)).all())

    def per_campaign(cond):
        return dict(db.execute(select(EmailMessage.campaign_id, func.count()).where(
            EmailMessage.user_id == m.id, cond).group_by(EmailMessage.campaign_id)).all())
    opened_by_campaign = per_campaign(EmailMessage.opened_at.is_not(None))
    replied_by_campaign = per_campaign(EmailMessage.replied_at.is_not(None))
    messages, msg_total = service.sent_messages(db, m.id, MSG_PAGE_SIZE, (page - 1) * MSG_PAGE_SIZE)
    return render_template(
        "team/member.html", m=m, own=own, stats=service.member_stats(db, m.id),
        chart=chart.daily_bars(service.emails_per_day(db, 30, m.id)),
        campaigns=campaigns, sent_by_campaign=sent_by_campaign,
        opened_by_campaign=opened_by_campaign, replied_by_campaign=replied_by_campaign,
        messages=messages, msg_total=msg_total, page=page, pages=max(1, -(-msg_total // MSG_PAGE_SIZE)),
        activity=service.recent_activity(db, 200, m.id), labels=service.ACTION_LABELS,
        work=service.work_days(db, m.id, 30), templates=service.member_templates(db, m.id),
        invite_base=_app_url() + "/invite/",
    )


@bp.get("/me")
def my_history():
    """Every member's own history: what they sent and did."""
    return _history(g.user, own=True)


@bp.get("/members/<int:user_id>")
@auth.admin_required
def member_detail(user_id):
    return _history(Session().get(User, user_id) or abort(404), own=False)


@bp.post("/members")
@auth.admin_required
def add_member():
    email = request.form.get("email", "").strip().lower()[:254]
    name = request.form.get("name", "").strip()[:200] or None
    role = "admin" if request.form.get("role") == "admin" else "member"
    if not EMAIL_RE.match(email):
        flash("Enter a valid email.", "error")
        return redirect(url_for("team.home"))
    db = Session()
    if db.scalar(select(User).where(User.email == email)):
        flash(f"{email} is already a member.", "error")
        return redirect(url_for("team.home"))
    user = User(email=email, name=name, role=role)
    _new_invite(user)
    db.add(user)
    db.commit()
    service.log_activity("member_invited", email)
    flash(f"{email} added. Send them the invite link below; it works for {INVITE_DAYS} days.", "ok")
    return redirect(url_for("team.member_detail", user_id=user.id))


def _delete_member(db, m: User):
    """Remove a member's login and senders. Their campaigns and sent emails stay (shown as
    "Name (deleted)"), so the team-wide "email each address once" rule keeps working."""
    from sender.models import Sender

    for c in db.scalars(select(Campaign).where(Campaign.user_id == m.id, Campaign.status == "sending")):
        c.status, c.error = "paused", "Paused because the member who owned it was deleted."
    sender_ids = [s.id for s in db.scalars(select(Sender).where(Sender.owner_id == m.id))]
    if sender_ids:  # their senders may hold App Passwords: remove them
        for c in db.scalars(select(Campaign).where(Campaign.sender_id.in_(sender_ids))):
            c.sender_id = None
        for s in db.scalars(select(Sender).where(Sender.id.in_(sender_ids))):
            db.delete(s)
    email = m.email
    m.name = m.name or email
    m.email = f"deleted-{m.id}@deleted.invalid"  # frees the real address for a future invite
    m.active, m.password_hash, m.invite_token, m.invite_expires_at = False, None, None, None
    m.deleted_at = datetime.now(timezone.utc)
    db.commit()
    service.log_activity("member_deleted", email)


@bp.post("/members/<int:user_id>/<op>")
@auth.admin_required
def member_op(user_id, op):
    db = Session()
    m = db.get(User, user_id) or abort(404)
    if m.deleted_at:
        abort(404)
    if op in ("disable", "make-member", "delete") and m.id == g.user.id:
        flash("You can't do that to your own account.", "error")
    elif op == "delete":
        _delete_member(db, m)
        flash(f"{m.email} was deleted. The emails they sent are kept, so those addresses still won't be "
              "emailed twice.", "ok")
        return redirect(url_for("team.home"))
    elif op == "disable":
        m.active = False
        db.commit()
        service.log_activity("member_disabled", m.email)
        flash(f"{m.email} can no longer log in. Their history is kept.", "ok")
    elif op == "enable":
        m.active = True
        db.commit()
        service.log_activity("member_enabled", m.email)
        flash(f"{m.email} can log in again.", "ok")
    elif op == "reinvite":  # new link: for a lost invite or a forgotten password
        _new_invite(m)
        m.password_hash = None  # old password and sessions stop working
        db.commit()
        service.log_activity("member_reinvited", m.email)
        flash(f"New invite link for {m.email} below. Their old password no longer works.", "ok")
    elif op in ("make-admin", "make-member"):
        m.role = "admin" if op == "make-admin" else "member"
        db.commit()
        flash(f"{m.email} is now {'an admin' if m.is_admin else 'a member'}.", "ok")
    else:
        abort(404)
    return redirect(url_for("team.member_detail", user_id=m.id))
