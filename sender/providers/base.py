"""What every email provider receives and returns."""
from dataclasses import dataclass


@dataclass
class Email:
    to: str
    to_name: str | None
    from_name: str
    from_address: str
    reply_to: str | None
    subject: str
    text: str
    unsubscribe_url: str
    tag: str | None = None
    html: str | None = None  # designed emails; `text` is always sent too, for apps without HTML


@dataclass
class SendResult:
    ok: bool
    delivered: bool = False     # False in test mode
    error: str | None = None
    provider_id: str | None = None
    pause: bool = False         # account-level problem: stop the campaign, keep the email queued
    # Details of a failure (Gmail): SMTP reply code, enhanced status (e.g. "5.1.1") and what kind of
    # problem it is: bounce | failed | limit | rejected_spam | auth | temporary | network | smtp_error
    code: int | None = None
    status_code: str | None = None
    kind: str | None = None
    detail: str | None = None   # the full server response, for the delivery log


def unsubscribe_headers(url: str) -> dict:
    """One-click unsubscribe (RFC 8058), required by Gmail/Yahoo for bulk mail.
    A mailto: address (UNSUBSCRIBE_BY=reply) gets a plain List-Unsubscribe; one-click needs a web link."""
    if url.startswith("mailto:"):
        return {"List-Unsubscribe": f"<{url}>"}
    return {"List-Unsubscribe": f"<{url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
