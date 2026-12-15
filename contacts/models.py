import secrets
from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base, now


class Contact(Base):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    full_name: Mapped[str | None] = mapped_column(String(200))
    title: Mapped[str | None] = mapped_column(String(300))
    company: Mapped[str | None] = mapped_column(String(300))
    location: Mapped[str | None] = mapped_column(String(300))
    linkedin_url: Mapped[str | None] = mapped_column(String(500))
    # Other ways to reach the person (typed in, imported from CSV, or phone from ContactOut)
    phone: Mapped[str | None] = mapped_column(String(50))
    whatsapp: Mapped[str | None] = mapped_column(String(50))
    telegram: Mapped[str | None] = mapped_column(String(100))
    discord: Mapped[str | None] = mapped_column(String(100))
    twitter: Mapped[str | None] = mapped_column(String(100))
    website: Mapped[str | None] = mapped_column(String(500))
    notes: Mapped[str | None] = mapped_column(Text)
    headline: Mapped[str | None] = mapped_column(Text)
    industry: Mapped[str | None] = mapped_column(String(300))
    seniority: Mapped[str | None] = mapped_column(String(100))
    job_function: Mapped[str | None] = mapped_column(String(100))
    summary: Mapped[str | None] = mapped_column(Text)
    picture_url: Mapped[str | None] = mapped_column(String(1000))
    skills: Mapped[str | None] = mapped_column(Text)        # JSON list
    experience: Mapped[str | None] = mapped_column(Text)    # JSON list (detailed work history)
    education: Mapped[str | None] = mapped_column(Text)     # JSON list
    profile_json: Mapped[str | None] = mapped_column(Text)  # full profile as ContactOut returned it
    fetch_job_id: Mapped[int | None] = mapped_column(Integer, index=True)
    added_by: Mapped[int | None] = mapped_column(Integer, index=True)  # member who added it (fetch, CSV, manual)
    # "shared": the whole team can see and email it. "private": only the member who added it (and admins,
    # who see everything but don't get it in their recipient pickers).
    visibility: Mapped[str] = mapped_column(String(10), default="shared", index=True)
    source: Mapped[str] = mapped_column(String(30), default="contactout")  # contactout | csv-import | manual
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)  # active | unsubscribed | bounced
    unsubscribe_token: Mapped[str] = mapped_column(String(64), unique=True, default=lambda: secrets.token_urlsafe(24))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Suppression(Base):
    """Permanent opt-out list; survives even if the contact is deleted and re-imported."""
    __tablename__ = "suppressions"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    reason: Mapped[str] = mapped_column(String(30))  # unsubscribed | bounced | invalid | manual
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
