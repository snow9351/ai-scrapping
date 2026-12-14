"""Campaign rules: compliance checks, email body, recipients, daily limits."""
import logging
import os
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import urlsplit

import requests
from sqlalchemy import func, select

from contacts.models import Contact, Suppression
from contacts.service import contact_filter
from core.db import Session
from sender import design, providers
from sender.models import Campaign, EmailMessage, Sender
from sender.providers import brevo

log = logging.getLogger("outreach.sender")


def compliance_settings() -> dict:
    s = {
        "postal_address": os.environ.get("SENDER_POSTAL_ADDRESS", "").strip(),
        "app_url": os.environ.get("APP_URL", "http://localhost:5000").rstrip("/"),
        "driver": providers.driver_name(),
        # What is added to the end of every email:
        #   full  = "--", the From name, the postal address and an unsubscribe link (CAN-SPAM style)
        #   short = only one unsubscribe line
        #   off   = nothing visible (the List-Unsubscribe header is still sent, so Gmail/Outlook
        #           show their own Unsubscribe button and opt-outs keep working)
        "footer": os.environ.get("EMAIL_FOOTER", "full").strip().lower(),
    }
    if s["footer"] not in ("full", "short", "off"):
        s["footer"] = "full"
    # How people opt out:
    #   link  = an unsubscribe link to this site (shows APP_URL, e.g. your IP address)
    #   reply = "reply unsubscribe" to the sender's Reply-To; no web address in the email at all
    s["unsubscribe_by"] = "reply" if os.environ.get("UNSUBSCRIBE_BY", "link").strip().lower() == "reply" else "link"
    s["missing"] = ["SENDER_POSTAL_ADDRESS"] if s["footer"] == "full" and not s["postal_address"] else []
    host = (urlsplit(s["app_url"]).hostname or "").lower()
    # Real recipients can't open an unsubscribe link that points at your own computer.
    s["local_url"] = s["unsubscribe_by"] == "link" and (
        host in ("localhost", "127.0.0.1", "0.0.0.0") or host.endswith(".local"))
    return s


def render_email(template: str, design_json, full_name, company, token, from_name, reply_to=None,
                 subject: str = "") -> tuple[str, str | None, str]:
    """Personalised email + the footer chosen by EMAIL_FOOTER / UNSUBSCRIBE_BY.
    Returns (text, html or None for plain emails, unsubscribe_url).
    The url is a mailto: address when UNSUBSCRIBE_BY=reply."""
    s = compliance_settings()
    first = (full_name or "").split(" ")[0] or "there"

    def fill(t):
        return t.replace("{{name}}", first).replace("{{company}}", company or "your company")

    body = fill(template)
    if s["unsubscribe_by"] == "reply":
        unsubscribe_url = f"mailto:{reply_to or 'reply-address@example.com'}?subject=unsubscribe"
        opt_out = 'Don\'t want these emails? Just reply "unsubscribe".'
        opt_out_html = escape(opt_out)
    else:
        unsubscribe_url = f"{s['app_url']}/unsubscribe/{token}"
        opt_out = f"Don't want these emails? Unsubscribe: {unsubscribe_url}"
        opt_out_html = (f'Don\'t want these emails? <a href="{escape(unsubscribe_url)}" '
                        f'style="color:inherit;text-decoration:underline">Unsubscribe</a>')
    if s["footer"] == "off":
        footer, footer_html = "", ""
    elif s["footer"] == "short":
        footer, footer_html = f"\n\n{opt_out}", opt_out_html
    else:
        footer = f"\n\n--\n{from_name}\n{s['postal_address']}\n{opt_out}"
        footer_html = f"{escape(from_name)}<br>{escape(s['postal_address'])}<br>{opt_out_html}"
    d = design.loads(design_json) if isinstance(design_json, (str, type(None))) else design_json
    html = design.render_html(d, body, footer_html, fill, subject) if d else None
    return body + footer, html, unsubscribe_url


def render_body(template: str, full_name, company, token, from_name, reply_to=None) -> tuple[str, str]:
    """Plain-text version only. Returns (text, unsubscribe_url)."""
    text, _, url = render_email(template, None, full_name, company, token, from_name, reply_to)
    return text, url


def check_can_send(campaign: Campaign) -> None:
    """Raise ValueError with a readable reason if this campaign can't be sent yet."""
    s = compliance_settings()
    if s["missing"]:
        raise ValueError(f"Set {', '.join(s['missing'])} in .env before sending (CAN-SPAM).")
    sender = campaign.sender
    if not sender:
        raise ValueError("Choose a sender (From account) for this campaign first.")
    if providers.test_mode():
        return
    if s["local_url"]:
        raise ValueError(f"APP_URL is {s['app_url']}, so unsubscribe links would point to your own computer "
                         "and recipients couldn't open them. Put the site on a public address and set APP_URL.")
    if sender.method == "gmail" and not sender.app_password:
        raise ValueError(f"Sender {sender.email} has no Gmail App Password. Add it on the Senders page.")


# ---------------------------------------------------------------- senders

def seed_sender_from_env():
    """First run: turn the old MAIL_FROM_NAME / MAIL_FROM_ADDRESS settings into a sender."""
    name = os.environ.get("MAIL_FROM_NAME", "").strip()
    email = os.environ.get("MAIL_FROM_ADDRESS", "").strip().lower()
    if not (name and email):
        return
    db = Session()
    try:
        if not db.scalar(select(func.count()).select_from(Sender)):
            db.add(Sender(from_name=name, email=email))
            db.commit()
    finally:
        db.close()
        Session.remove()


def brevo_sender_status(senders) -> dict:
    """{email: active?} for addresses verified in Brevo. {} if no sender uses Brevo or on error."""
    if not any(s.method == "brevo" for s in senders) or not os.environ.get("BREVO_API_KEY"):
        return {}
    try:
        return {s["email"].lower(): bool(s.get("active")) for s in brevo.list_senders() if s.get("email")}
    except (ValueError, requests.RequestException) as e:
        log.warning("could not list Brevo senders: %s", e)
        return {}


def daily_used(db, sender_id: int) -> int:
    """Emails sent from this sender's address in the last 24 hours, counting every member who
    uses the same address (Gmail's limit is per account, not per person)."""
    sender = db.get(Sender, sender_id)
    if not sender:
        return 0
    same_account = select(Sender.id).where(Sender.email == sender.email)
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    return db.scalar(select(func.count()).select_from(EmailMessage).where(
        EmailMessage.sender_id.in_(same_account), EmailMessage.status.in_(["sent", "logged", "bounced"]),
        EmailMessage.sent_at >= since)) or 0


# ---------------------------------------------------------------- recipients

# An address is emailed at most once by the whole team: an address that is already
# waiting in any campaign's queue, or was really sent to, can't be added anywhere else.
# Checked by email address, so deleting and re-importing a contact doesn't make it new again.
# (Test-mode "logged" emails don't count, so testing never uses up real contacts.)
TAKEN_STATUSES = ("queued", "sent", "bounced", "invalid")


def taken_addresses():
    return select(EmailMessage.to_email).where(EmailMessage.status.in_(TAKEN_STATUSES),
                                               EmailMessage.to_email.is_not(None))


def available_contacts(q: str = "", job: int | None = None):
    """Query of contacts nobody on the team has emailed or queued yet (active, not opted out)."""
    stmt = select(Contact).where(Contact.status == "active", Contact.email.not_in(select(Suppression.email)),
                                 func.lower(Contact.email).not_in(taken_addresses()))
    return contact_filter(stmt, q, job)


def addable_contacts(campaign_id: int, q: str = "", job: int | None = None):
    """Available contacts that aren't in this campaign yet."""
    in_campaign = select(EmailMessage.contact_id).where(EmailMessage.campaign_id == campaign_id)
    return available_contacts(q, job).where(Contact.id.not_in(in_campaign))


def already_emailed(db, email: str, except_message_id: int):
    """The campaign name if this address was already really emailed in another message, else None."""
    row = db.execute(select(Campaign.name).join(EmailMessage, EmailMessage.campaign_id == Campaign.id).where(
        EmailMessage.to_email == email.lower(), EmailMessage.status.in_(("sent", "bounced")),
        EmailMessage.id != except_message_id)).first()
    return row[0] if row else None


def add_recipients(db, campaign_id: int, contact_ids=None, q: str = "", job: int | None = None,
                   user_id=None) -> int:
    """Queue the chosen contacts (or every available contact matching q/job when contact_ids is None).
    Contacts the team already emailed or queued are left out. Does not start sending."""
    if contact_ids is not None:
        if not contact_ids:
            return 0
        stmt = addable_contacts(campaign_id).where(Contact.id.in_(contact_ids))
    else:
        stmt = addable_contacts(campaign_id, q, job)
    rows = db.execute(stmt.with_only_columns(Contact.id, Contact.email)).all()
    seen = set()
    for cid, email in rows:
        if email.lower() in seen:
            continue
        seen.add(email.lower())
        db.add(EmailMessage(campaign_id=campaign_id, contact_id=cid, user_id=user_id, to_email=email.lower()))
    db.commit()
    return len(seen)


def remove_queued(db, campaign_id: int, message_ids) -> int:
    """Take recipients out of the queue (only ones not sent yet)."""
    msgs = db.scalars(select(EmailMessage).where(
        EmailMessage.campaign_id == campaign_id, EmailMessage.status == "queued",
        EmailMessage.id.in_(message_ids))).all()
    for m in msgs:
        db.delete(m)
    db.commit()
    return len(msgs)
