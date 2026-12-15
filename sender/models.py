from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from contacts.models import Contact
from core.db import Base, now


class Sender(Base):
    """A From account.
    method "gmail": sent through smtp.gmail.com with a Google App Password (Gmail or Google Workspace).
    method "brevo": sent through the Brevo API; the email must be verified in Brevo.

    Each sender belongs to one member (owner). Several members may send from the same
    address, each with their own sender row and their own Reply-To."""
    __tablename__ = "senders"
    __table_args__ = (UniqueConstraint("owner_id", "email"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    from_name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(254))
    owner_id: Mapped[int | None] = mapped_column(Integer, index=True)  # member who uses this sender
    reply_to: Mapped[str | None] = mapped_column(String(254))  # replies go here (the member's own email)
    postal_address: Mapped[str | None] = mapped_column(String(300))  # shown in the footer (EMAIL_FOOTER=full)
    method: Mapped[str] = mapped_column(String(20), default="gmail")  # gmail | brevo
    app_password: Mapped[str | None] = mapped_column(String(200))  # Google App Password (gmail only)
    daily_limit: Mapped[int] = mapped_column(Integer, default=100)  # max emails per rolling 24 hours
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Campaign(Base):
    __tablename__ = "campaigns"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    subject: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)  # {{name}} and {{company}} replaced per contact
    design: Mapped[str | None] = mapped_column(Text)  # JSON look (sender/design.py); None = plain text
    template_name: Mapped[str | None] = mapped_column(String(200))  # template it was started from, if any
    track_opens: Mapped[bool] = mapped_column(Boolean, default=False)  # add the open-tracking image (tracking.py)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | sending | paused | done
    error: Mapped[str | None] = mapped_column(Text)  # why sending paused
    user_id: Mapped[int | None] = mapped_column(Integer, index=True)  # member who created it
    sender_id: Mapped[int | None] = mapped_column(ForeignKey("senders.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    messages: Mapped[list["EmailMessage"]] = relationship(back_populates="campaign", cascade="all, delete-orphan")
    sender: Mapped[Sender | None] = relationship()


class CampaignTemplate(Base):
    """A member's saved campaign text (name, From, subject, message) to start new campaigns from.
    Private to the member who saved it."""
    __tablename__ = "campaign_templates"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(Integer, index=True)
    name: Mapped[str] = mapped_column(String(200))
    sender_id: Mapped[int | None] = mapped_column(Integer)  # only used if the member can still use it
    subject: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    design: Mapped[str | None] = mapped_column(Text)  # JSON look; None = plain text
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class EmailMessage(Base):
    __tablename__ = "email_messages"
    __table_args__ = (UniqueConstraint("campaign_id", "contact_id"),)  # never email someone twice per campaign
    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"))
    # The address itself, so "never email twice" still works if the contact is deleted and re-imported.
    to_email: Mapped[str | None] = mapped_column(String(254), index=True)
    # queued | sent | logged (test mode) | failed | skipped | bounced (address doesn't exist) | invalid (no mail server)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    error: Mapped[str | None] = mapped_column(Text)
    provider_id: Mapped[str | None] = mapped_column(String(200))  # e.g. Brevo messageId / Message-ID
    sender_id: Mapped[int | None] = mapped_column(Integer, index=True)  # who actually sent it (daily limits)
    user_id: Mapped[int | None] = mapped_column(Integer, index=True)  # member who added this recipient
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Tracking (sender/tracking.py). track_token is set only when the open-tracking image was added.
    track_token: Mapped[str | None] = mapped_column(String(64), index=True)
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))       # first real open
    open_count: Mapped[int] = mapped_column(Integer, default=0)                          # real opens
    auto_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # scanner / Apple Mail
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    campaign: Mapped[Campaign] = relationship(back_populates="messages")
    contact: Mapped[Contact] = relationship()


class SenderState(Base):
    """Per From address (shared by every member who sends from it): pauses and the latest checks."""
    __tablename__ = "sender_states"
    email: Mapped[str] = mapped_column(String(254), primary_key=True)  # lower case
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # None + reason = until resumed
    pause_reason: Mapped[str | None] = mapped_column(Text)
    dns_json: Mapped[str | None] = mapped_column(Text)  # SPF / DKIM / DMARC check result
    dns_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mailbox_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mailbox_error: Mapped[str | None] = mapped_column(Text)


class DeliveryEvent(Base):
    """Delivery log: SMTP errors, bounces, opt-out replies, pauses, test emails."""
    __tablename__ = "delivery_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    sender_email: Mapped[str | None] = mapped_column(String(254), index=True)
    kind: Mapped[str] = mapped_column(String(30), index=True)  # see deliverability.EVENT_LABELS
    recipient: Mapped[str | None] = mapped_column(String(254))
    campaign_id: Mapped[int | None] = mapped_column(Integer)
    message_id: Mapped[int | None] = mapped_column(Integer)
    smtp_code: Mapped[int | None] = mapped_column(Integer)
    status_code: Mapped[str | None] = mapped_column(String(20))  # enhanced code, e.g. 5.1.1
    detail: Mapped[str | None] = mapped_column(Text)  # full server response / what happened
    action: Mapped[str | None] = mapped_column(String(300))  # what the app did about it
    ref: Mapped[str | None] = mapped_column(String(300), index=True)  # e.g. bounce Message-ID, so it's handled once
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class TestEmail(Base):
    """A test email and, when the app can read the receiving mailbox, where it landed."""
    __tablename__ = "test_emails"
    id: Mapped[int] = mapped_column(primary_key=True)
    sender_id: Mapped[int | None] = mapped_column(Integer, index=True)
    from_email: Mapped[str] = mapped_column(String(254))
    to_email: Mapped[str] = mapped_column(String(254))
    campaign_id: Mapped[int | None] = mapped_column(Integer)
    subject: Mapped[str] = mapped_column(String(300))
    message_id: Mapped[str | None] = mapped_column(String(300))
    user_id: Mapped[int | None] = mapped_column(Integer)
    # sent | checking | inbox | spam | not_found | error | unchecked (can't read that mailbox)
    status: Mapped[str] = mapped_column(String(20), default="sent")
    placement: Mapped[str | None] = mapped_column(String(100))  # e.g. "Inbox · Primary"
    auth: Mapped[str | None] = mapped_column(Text)  # JSON {"spf": "pass", "dkim": "pass", "dmarc": "pass"}
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
