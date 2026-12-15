"""Background send worker: sends queued emails of campaigns that are "sending".

Pace, per sender address (shared by every member who sends from it):
  - a random gap after every email (SEND_GAP_MIN_SECONDS..SEND_GAP_MAX_SECONDS), now and then a longer break
  - recipients in random order
  - warm-up: a new address starts small and gets a little more each day (deliverability.warmup_limit)
  - the day's emails are spread over SEND_SPREAD_HOURS hours (an hourly cap), never sent in one burst
  - an address can be paused (Gmail limit, spam rejection, too many bounces): all its campaigns wait
SEND_RATE_PER_MINUTE still caps all senders together.

Every SMTP problem is written to the delivery log with the full server reply."""
import logging
import os
import random
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from contacts.service import is_suppressed, suppress_email
from core.db import Session
from sender import deliverability as dlv
from sender import providers
from sender.models import Campaign, EmailMessage, Sender
from sender import tracking
from sender.service import already_emailed, check_can_send, compliance_settings, daily_used, render_email

log = logging.getLogger("outreach.sender")
_lock = threading.Lock()
_next_at: dict[str, float] = {}  # sender address -> time.time() when it may send its next email
BREAK_CHANCE = 0.12              # after this share of emails, add a longer break
BREAK_SECONDS = (5 * 60, 15 * 60)


def gap_settings() -> tuple[int, int]:
    """(min, max) seconds between two emails from the same sender address."""
    def num(name, default):
        try:
            return max(0, int(os.environ.get(name) or default))
        except ValueError:
            return default
    lo = num("SEND_GAP_MIN_SECONDS", 60)
    return lo, max(lo, num("SEND_GAP_MAX_SECONDS", 240))


def gap_text() -> str:
    """e.g. "1–4 minutes" or "20–90 seconds"."""
    lo, hi = gap_settings()
    if hi >= 120:
        fmt = lambda s: f"{s / 60:.1f}".rstrip("0").rstrip(".")  # noqa: E731
        return f"{fmt(lo)}–{fmt(hi)} minutes"
    return f"{lo}–{hi} seconds"


def _random_gap() -> float:
    lo, hi = gap_settings()
    gap = random.uniform(lo, hi)
    if hi and random.random() < BREAK_CHANCE:  # like a person getting coffee
        gap += random.uniform(*BREAK_SECONDS)
    return gap


def _due_at(db, address: str) -> float:
    """When this address may send next. After a restart, start from its last sent email."""
    if address not in _next_at:
        last = db.scalar(select(func.max(EmailMessage.sent_at)).join(Sender, Sender.id == EmailMessage.sender_id)
                         .where(func.lower(Sender.email) == address))
        if last is not None:
            last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
            _next_at[address] = last.timestamp() + random.uniform(*gap_settings())
        else:
            _next_at[address] = 0.0
    return _next_at[address]


def seconds_until_next(address: str) -> int:
    """For the campaign page: about how long until this address sends again (0 = any moment)."""
    return max(0, int(_next_at.get((address or "").lower(), 0) - time.time()))


def run_send_step() -> bool:
    """Send ONE queued email from a campaign that is sending. Returns False if there was nothing to send."""
    if not _lock.acquire(blocking=False):
        return False
    db = Session()
    try:
        for campaign in db.scalars(select(Campaign).where(Campaign.status == "sending").order_by(Campaign.id)).all():
            msg = db.scalars(select(EmailMessage).where(
                EmailMessage.campaign_id == campaign.id, EmailMessage.status == "queued"
            ).order_by(func.random())).first()  # random order, not the order they were added
            if not msg:
                campaign.status, campaign.error = "done", None
                db.commit()
                continue
            try:
                check_can_send(campaign)
            except ValueError as e:
                campaign.status, campaign.error = "paused", str(e)
                db.commit()
                continue
            sender = campaign.sender
            address = sender.email.lower()
            paused = dlv.pause_reason(db, address)
            if paused:
                _note(db, campaign, f"Sending from {sender.email} is paused: {paused}")
                continue
            if time.time() < _due_at(db, address):
                continue  # this sender is still in its random pause
            wait = _pace_wait(db, sender)
            if wait:
                _note(db, campaign, wait)
                continue
            if _send_one(db, campaign, sender, msg):
                _next_at[address] = time.time() + _random_gap()
            return True
        return False
    finally:
        db.close()
        Session.remove()
        _lock.release()


def _note(db, campaign: Campaign, text: str):
    """Show why a sending campaign is waiting (shown on its page)."""
    if campaign.error != text:
        campaign.error = text
        db.commit()


def _pace_wait(db, sender: Sender) -> str | None:
    """Why this address must wait (daily limit, warm-up, hourly spread), or None."""
    limit, warming = dlv.warmup_limit(db, sender)
    if daily_used(db, sender.id) >= limit:
        why = warming or f"daily limit {sender.daily_limit} per 24 hours"
        return (f"{sender.email} has sent its {limit} emails for the last 24 hours ({why}). "
                "Sending continues automatically when there is room again.")
    cap = dlv.hourly_cap(limit)
    if cap and dlv.used_since(db, sender.email, dlv.utcnow() - timedelta(hours=1)) >= cap:
        return (f"{sender.email} sent {cap} emails in the last hour. The day's emails are spread over "
                "several hours instead of going out in one burst; sending continues shortly.")
    return None


def _send_one(db, campaign: Campaign, sender: Sender, msg: EmailMessage) -> bool:
    """Returns True if an email was really handed to the provider (so the sender should pause)."""
    c = msg.contact
    if c is None:  # contact deleted after it was queued
        msg.status, msg.error = "skipped", "Contact was deleted"
        db.commit()
        return False
    email = c.email.lower()
    msg.to_email = msg.to_email or email
    if c.status != "active" or is_suppressed(db, email):
        msg.status = "skipped"
        db.commit()
        return False
    other = already_emailed(db, email, msg.id)
    if other:  # another member's campaign got there first
        msg.status, msg.error = "skipped", f'Already emailed in campaign "{other}"'
        db.commit()
        return False
    if not providers.test_mode() and os.environ.get("CHECK_RECIPIENT_DOMAINS", "on").lower() != "off":
        problem = dlv.recipient_domain_problem(email)
        if problem:  # would bounce: don't send, don't email this address again
            msg.status, msg.error = "invalid", f"Not sent: {problem}."
            dlv.log_event(db, "invalid_domain", sender.email, recipient=email, campaign_id=campaign.id,
                          message_id=msg.id, detail=problem, action="not sent; address opted out")
            db.commit()
            suppress_email(db, email, "invalid")
            return False
    text, html, unsub = render_email(campaign.body, campaign.design, c.full_name, c.company, c.unsubscribe_token,
                                     sender.from_name, sender.reply_to or sender.email, campaign.subject,
                                     postal_address=sender.postal_address)
    if campaign.track_opens:
        msg.track_token = msg.track_token or tracking.new_token()
        html = tracking.add_pixel(html, text, tracking.pixel_url(compliance_settings()["app_url"], msg.track_token))
    r = providers.send(providers.Email(
        to=c.email, to_name=c.full_name, from_name=sender.from_name, from_address=sender.email,
        reply_to=sender.reply_to, subject=campaign.subject, text=text, unsubscribe_url=unsub,
        tag=f"campaign-{campaign.id}", html=html), sender)

    db.refresh(campaign)
    if r.ok:
        msg.status = "sent" if r.delivered else "logged"
        msg.sent_at = datetime.now(timezone.utc)
        msg.provider_id, msg.sender_id, msg.error = r.provider_id, sender.id, None
        campaign.error = None
        log.info("campaign %s: %s -> %s", campaign.id, msg.status, email)
        db.commit()
        return True
    _handle_failure(db, campaign, sender, msg, email, r)
    db.commit()
    return True


# What each kind of failure means for the address: (pause minutes or None = until resumed, explanation)
_ADDRESS_PAUSE = {
    "limit": (24 * 60, "Gmail's sending limit for this account was reached."),
    "rejected_spam": (None, "Gmail refused an email as spam or against its policy. Check the delivery log and "
                            "the message content before sending more."),
    "temporary": (30, "Gmail asked to try again later."),
    "network": (5, "Couldn't reach Gmail."),
    "smtp_error": (30, "Gmail returned an unexpected error."),
}


def _handle_failure(db, campaign, sender, msg, email, r):
    """Log the full SMTP reply and react to it."""
    kind = r.kind or ("smtp_error" if r.pause else "failed")
    common = dict(recipient=email, campaign_id=campaign.id, message_id=msg.id, smtp_code=r.code,
                  status_code=r.status_code, detail=r.detail or r.error)
    if kind == "bounce":  # the address doesn't exist: never email it again
        msg.status, msg.error, msg.sender_id, msg.sent_at = "bounced", r.error, sender.id, dlv.utcnow()
        dlv.log_event(db, "bounce", sender.email, action="address opted out (bounced)", **common)
        db.commit()
        suppress_email(db, email, "bounced")
        dlv.protect_reputation(db, sender.email)
    elif kind == "failed":  # something about this one address
        msg.status, msg.error = "failed", r.error
        dlv.log_event(db, "smtp_error", sender.email, action="this email marked failed", **common)
    elif kind == "auth":  # wrong App Password: only this sender row is affected
        campaign.status, campaign.error = "paused", r.error
        dlv.log_event(db, "auth", sender.email, action="campaign paused; email kept in the queue", **common)
    else:  # account-level: keep the email queued, pause the address for every campaign
        minutes, why = _ADDRESS_PAUSE.get(kind, _ADDRESS_PAUSE["smtp_error"])
        dlv.log_event(db, kind, sender.email, action="email kept in the queue; address paused", **common)
        dlv.pause_address(db, sender.email, f"{why} ({r.error})", minutes)
        campaign.error = f"Sending from {sender.email} is paused: {why}"
    log.warning("campaign %s: %s for %s: %s", campaign.id, kind, email, r.detail or r.error)


def start_worker():
    """Background thread that keeps sending while any campaign is "sending"."""
    delay = 60 / max(1, int(os.environ.get("SEND_RATE_PER_MINUTE") or 5))  # cap for all senders together

    def loop():
        while True:
            try:
                busy = run_send_step()
            except Exception:  # keep the worker alive no matter what
                log.exception("send worker error")
                busy = False
            time.sleep(delay + random.uniform(0, 3) if busy else random.uniform(2, 6))

    threading.Thread(target=loop, name="send-worker", daemon=True).start()
    lo, hi = gap_settings()
    log.info("send worker started: each sender waits %d-%d s (random) between emails, "
             "max %.1f emails/minute in total", lo, hi, 60 / delay)
