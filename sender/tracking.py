"""Open and reply tracking.

Opens (only for campaigns with "Track opens" ticked):
  Each email gets a 1x1 invisible image whose address is unique to that email:
  APP_URL/o/<token>.gif. When the recipient's mail app loads it, the email is marked opened.
  Plain-text campaigns get a plain-looking HTML version so the image has somewhere to go.

  Opens are only a hint. Apple Mail loads every image as soon as the email arrives (whether or not
  anyone reads it), Gmail loads images through its own proxy, Outlook and company mail often block
  images. An image loaded within AUTO_SECONDS of sending, or by a known scanner, is counted as an
  "automatic" open, not a real one.

Replies (every campaign, no image needed):
  The inbox reader (sender/mailbox.py) looks at incoming emails in each sender's inbox. A reply
  carries the ID of the email it answers (In-Reply-To / References headers); that ID is saved on
  each sent email (EmailMessage.provider_id). If the headers are missing, an email from an address
  this sender emailed counts as a reply too.
"""
import re
import secrets
from datetime import datetime, timedelta, timezone
from html import escape

from sqlalchemy import func, select

from sender.models import EmailMessage

# The smallest transparent GIF.
PIXEL = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00"
         b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")
AUTO_SECONDS = 60  # loaded this soon after sending: a scanner or Apple Mail, not a person
# Security scanners and link checkers that fetch every image in an email.
_SCANNERS = re.compile(r"bot|crawl|spider|scan|preview|barracuda|mimecast|proofpoint|symantec|"
                       r"forcepoint|trendmicro|fireeye|python-requests|curl|wget", re.I)


def new_token() -> str:
    return secrets.token_urlsafe(16)


def pixel_url(app_url: str, token: str) -> str:
    return f"{app_url.rstrip('/')}/o/{token}.gif"


def _pixel_tag(url: str) -> str:
    return (f'<img src="{escape(url)}" width="1" height="1" alt="" '
            'style="display:block;width:1px;height:1px;border:0;opacity:0" aria-hidden="true">')


def plain_html(text: str) -> str:
    """A plain-text email as HTML that still looks like plain text (default font, no styling)."""
    out = escape(text)
    out = re.sub(r"(https?://[^\s<>&]+)", r'<a href="\1">\1</a>', out)
    return f"<!DOCTYPE html><html><body><div>{out.replace(chr(10), '<br>')}</div></body></html>"


def add_pixel(html: str | None, text: str, url: str) -> str:
    """The email's HTML with the tracking image at the very end."""
    html = html or plain_html(text)
    tag = _pixel_tag(url)
    i = html.lower().rfind("</body>")
    return html[:i] + tag + html[i:] if i >= 0 else html + tag


def _aware(t: datetime | None) -> datetime | None:
    return t.replace(tzinfo=timezone.utc) if t is not None and t.tzinfo is None else t


def is_automatic(msg: EmailMessage, user_agent: str, now: datetime) -> bool:
    sent = _aware(msg.sent_at)
    if sent is not None and now - sent < timedelta(seconds=AUTO_SECONDS):
        return True
    return bool(_SCANNERS.search(user_agent or ""))


def record_open(db, token: str, user_agent: str = "") -> None:
    """Called when the image is loaded. Unknown tokens are ignored."""
    if not token or len(token) > 64:
        return
    msg = db.scalar(select(EmailMessage).where(EmailMessage.track_token == token))
    if msg is None or msg.status not in ("sent", "logged"):
        return
    now = datetime.now(timezone.utc)
    if is_automatic(msg, user_agent, now):
        msg.auto_opened_at = msg.auto_opened_at or now
    else:
        msg.opened_at = msg.opened_at or now
        msg.open_count = (msg.open_count or 0) + 1
    db.commit()


# ---------------------------------------------------------------- replies

_ID = re.compile(r"<[^<>\s]+>")


def referenced_ids(headers) -> list[str]:
    """Message-IDs a reply points to (In-Reply-To first, then References), lower-cased."""
    ids = []
    for name in ("In-Reply-To", "References"):
        for value in headers.get_all(name) or []:
            ids += [m.lower() for m in _ID.findall(str(value))]
    return ids


def find_replied(db, sender_ids: list[int], from_email: str, ref_ids: list[str]) -> EmailMessage | None:
    """The sent email this incoming message answers, or None."""
    base = select(EmailMessage).where(EmailMessage.sender_id.in_(sender_ids),
                                      EmailMessage.status.in_(("sent", "logged")))
    for ref in ref_ids:  # some providers save the id without the angle brackets
        for form in (ref, ref.strip("<>")):
            m = db.scalar(base.where(func.lower(EmailMessage.provider_id) == form))
            if m is not None:
                return m
    if from_email:  # no usable headers: an email from someone this address wrote to
        return db.scalars(base.where(EmailMessage.to_email == from_email.lower())
                          .order_by(EmailMessage.id.desc())).first()
    return None


def mark_replied(msg: EmailMessage, when: datetime | None) -> bool:
    if msg.replied_at:
        return False
    msg.replied_at = _aware(when) or datetime.now(timezone.utc)
    return True


def summary(db, campaign_id: int | None = None, user_id: int | None = None) -> dict:
    """Counts for the pages: sent, tracked, opened, auto-only opens, replied."""
    sent = select(func.count(EmailMessage.id)).where(EmailMessage.status.in_(("sent", "logged")))
    if campaign_id is not None:
        sent = sent.where(EmailMessage.campaign_id == campaign_id)
    if user_id is not None:
        sent = sent.where(EmailMessage.user_id == user_id)
    tracked = sent.where(EmailMessage.track_token.is_not(None))
    out = {
        "sent": db.scalar(sent) or 0,
        "tracked": db.scalar(tracked) or 0,
        "opened": db.scalar(tracked.where(EmailMessage.opened_at.is_not(None))) or 0,
        "auto_only": db.scalar(tracked.where(EmailMessage.opened_at.is_(None),
                                             EmailMessage.auto_opened_at.is_not(None))) or 0,
        "replied": db.scalar(sent.where(EmailMessage.replied_at.is_not(None))) or 0,
    }
    out["open_rate"] = round(100 * out["opened"] / out["tracked"]) if out["tracked"] else None
    out["reply_rate"] = round(100 * out["replied"] / out["sent"]) if out["sent"] else None
    return out
