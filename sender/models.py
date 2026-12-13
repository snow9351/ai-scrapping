from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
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
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)  # queued|sent|logged|failed|skipped
    error: Mapped[str | None] = mapped_column(Text)
    provider_id: Mapped[str | None] = mapped_column(String(200))  # e.g. Brevo messageId / Message-ID
    sender_id: Mapped[int | None] = mapped_column(Integer, index=True)  # who actually sent it (daily limits)
    user_id: Mapped[int | None] = mapped_column(Integer, index=True)  # member who added this recipient
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    campaign: Mapped[Campaign] = relationship(back_populates="messages")
    contact: Mapped[Contact] = relationship()
