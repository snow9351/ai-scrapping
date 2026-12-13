"""Background send worker: sends queued emails of campaigns that are "sending",
SEND_RATE_PER_MINUTE in total, within each sender's daily limit."""
import logging
import os
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import select

from contacts.service import is_suppressed
from core.db import Session
from sender import providers
from sender.models import Campaign, EmailMessage, Sender
from sender.service import already_emailed, check_can_send, daily_used, render_email

log = logging.getLogger("outreach.sender")
_lock = threading.Lock()


def run_send_step() -> bool:
    """Send ONE queued email from a campaign that is sending. Returns False if there was nothing to send."""
    if not _lock.acquire(blocking=False):
        return False
    db = Session()
    try:
        for campaign in db.scalars(select(Campaign).where(Campaign.status == "sending").order_by(Campaign.id)).all():
            msg = db.scalars(select(EmailMessage).where(
                EmailMessage.campaign_id == campaign.id, EmailMessage.status == "queued"
            ).order_by(EmailMessage.id)).first()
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
            if daily_used(db, sender.id) >= sender.daily_limit:
                wait = (f"Daily limit reached for {sender.email} ({sender.daily_limit} per 24 hours). "
                        "Sending continues automatically when there is room again.")
                if campaign.error != wait:
                    campaign.error = wait
                    db.commit()
                continue
            _send_one(db, campaign, sender, msg)
            return True
        return False
    finally:
        db.close()
        Session.remove()
        _lock.release()


def _send_one(db, campaign: Campaign, sender: Sender, msg: EmailMessage):
    c = msg.contact
    if c.status != "active" or is_suppressed(db, c.email):
        msg.status = "skipped"
        db.commit()
        return
    other = already_emailed(db, c.id, msg.id)
    if other:  # another member's campaign got there first
        msg.status, msg.error = "skipped", f'Already emailed in campaign "{other}"'
        db.commit()
        return
    text, html, unsub = render_email(campaign.body, campaign.design, c.full_name, c.company, c.unsubscribe_token,
                                     sender.from_name, sender.reply_to or sender.email, campaign.subject)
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
        log.info("campaign %s: %s -> %s", campaign.id, msg.status, c.email)
    elif r.pause:  # account problem: keep this email queued, stop the campaign
        campaign.status, campaign.error = "paused", r.error
        log.warning("campaign %s paused: %s", campaign.id, r.error)
    else:          # problem with this one address
        msg.status, msg.error = "failed", r.error
        log.warning("campaign %s: failed %s: %s", campaign.id, c.email, r.error)
    db.commit()


def start_worker():
    """Background thread that keeps sending while any campaign is "sending"."""
    delay = 60 / max(1, int(os.environ.get("SEND_RATE_PER_MINUTE") or 5))

    def loop():
        while True:
            try:
                busy = run_send_step()
            except Exception:  # keep the worker alive no matter what
                log.exception("send worker error")
                busy = False
            time.sleep(delay if busy else 5)

    threading.Thread(target=loop, name="send-worker", daemon=True).start()
    log.info("send worker started, max %.1f emails/minute", 60 / delay)
