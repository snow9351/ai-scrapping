"""Activity log and per-member statistics."""
import logging
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from flask import g, has_request_context
from sqlalchemy import func, select

from contacts.models import Contact
from core.db import Session
from fetcher.models import FetchJob
from sender.models import Campaign, EmailMessage
from team.models import Activity

log = logging.getLogger("outreach.team")

ACTION_LABELS = {
    "login": "Logged in", "setup": "Created the admin account", "joined": "Accepted the invite",
    "member_invited": "Invited a member", "member_disabled": "Disabled a member",
    "member_deleted": "Deleted a member",
    "member_enabled": "Re-enabled a member", "member_reinvited": "Made a new invite link",
    "fetch_started": "Started a fetch", "fetch_changed": "Changed a fetch",
    "contact_added": "Added a contact", "csv_imported": "Imported a CSV", "contact_changed": "Changed a contact",
    "campaign_created": "Created a campaign", "campaign_edited": "Edited a campaign", "recipients_added": "Added recipients",
    "recipients_removed": "Removed recipients", "sending_started": "Started sending",
    "sending_paused": "Paused sending", "sender_saved": "Saved a sender", "sender_deleted": "Deleted a sender",
}


def current_user_id():
    return getattr(g, "user", None) and g.user.id if has_request_context() else None


def log_activity(action: str, detail: str = "", user_id=None):
    """Record an action by the logged-in member (or user_id). Never breaks the page that calls it."""
    db = Session()
    try:
        db.add(Activity(user_id=user_id or current_user_id(), action=action, detail=(detail or "")[:1000]))
        db.commit()
    except Exception:  # noqa: BLE001  logging must not break the real work
        db.rollback()
        log.exception("could not log activity %s", action)


# ---------------------------------------------------------------- statistics

def _count(db, stmt) -> int:
    return db.scalar(select(func.count()).select_from(stmt.subquery())) or 0


def emails_per_day(db, days: int = 30, user_id=None) -> list[tuple[date, int]]:
    """Emails sent (including test-mode "logged" ones) per local day, oldest first, zero-filled."""
    start = date.today() - timedelta(days=days - 1)
    since = datetime.combine(start, datetime.min.time()).astimezone().astimezone(timezone.utc)
    stmt = select(EmailMessage.sent_at).where(EmailMessage.status.in_(["sent", "logged"]),
                                              EmailMessage.sent_at >= since)
    if user_id is not None:
        stmt = stmt.where(EmailMessage.user_id == user_id)
    counts = Counter(_local_day(t) for t in db.scalars(stmt))
    return [(start + timedelta(days=i), counts.get(start + timedelta(days=i), 0)) for i in range(days)]


def _local_day(t: datetime) -> date:
    if t.tzinfo is None:  # SQLite returns naive datetimes; they are stored in UTC
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone().date()


def member_stats(db, user_id: int) -> dict:
    since = datetime.now(timezone.utc) - timedelta(days=30)
    sent = select(EmailMessage.id).where(EmailMessage.user_id == user_id, EmailMessage.status == "sent")
    return {
        "Emails sent": _count(db, sent),
        "Sent, last 30 days": _count(db, sent.where(EmailMessage.sent_at >= since)),
        "Test emails (logged)": _count(db, select(EmailMessage.id).where(
            EmailMessage.user_id == user_id, EmailMessage.status == "logged")),
        "Waiting in queue": _count(db, select(EmailMessage.id).where(
            EmailMessage.user_id == user_id, EmailMessage.status == "queued")),
        "Campaigns": _count(db, select(Campaign.id).where(Campaign.user_id == user_id)),
        "Fetches": _count(db, select(FetchJob.id).where(FetchJob.user_id == user_id)),
        "Contacts added": _count(db, select(Contact.id).where(Contact.added_by == user_id)),
    }


def recent_activity(db, limit: int = 50, user_id=None):
    stmt = select(Activity).order_by(Activity.id.desc()).limit(limit)
    if user_id is not None:
        stmt = stmt.where(Activity.user_id == user_id)
    return db.scalars(stmt).all()


SENT_STATUSES = ("sent", "logged", "failed", "skipped")


def sent_messages(db, user_id=None, limit: int = 50, offset: int = 0):
    """Messages a member sent (or tried to), newest first, each with the exact text the recipient got.
    Returns (rows, total). user_id=None means everyone."""
    from sender.models import Sender
    from sender.service import render_body

    stmt = select(EmailMessage).where(EmailMessage.status.in_(SENT_STATUSES))
    if user_id is not None:
        stmt = stmt.where(EmailMessage.user_id == user_id)
    total = _count(db, stmt)
    msgs = db.scalars(stmt.order_by(EmailMessage.sent_at.is_(None), EmailMessage.sent_at.desc(),
                                    EmailMessage.id.desc()).offset(offset).limit(limit)).all()
    senders = {s.id: s for s in db.scalars(select(Sender))}
    rows = []
    for m in msgs:
        c, camp = m.contact, m.campaign
        sender = senders.get(m.sender_id) or camp.sender
        from_name = sender.from_name if sender else ""
        text, _ = render_body(camp.body, c.full_name, c.company, c.unsubscribe_token, from_name,
                              (sender.reply_to or sender.email) if sender else None)
        rows.append({"msg": m, "contact": c, "campaign": camp, "subject": camp.subject, "text": text,
                     "from": f"{from_name} <{sender.email}>" if sender else "(deleted sender)"})
    return rows, total
