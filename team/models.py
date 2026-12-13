from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base, now


class User(Base):
    """A team member. Added by an admin with an invite link; sets their own password."""
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20), default="member")  # admin | member
    password_hash: Mapped[str | None] = mapped_column(String(300))  # None until the invite is accepted
    invite_token: Mapped[str | None] = mapped_column(String(64), unique=True)
    invite_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Deleted members are kept as a hidden record so their sent emails stay attributed and their
    # id is never reused by a new member. Their real email is freed for a future invite.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def state(self) -> str:
        if self.deleted_at:
            return "deleted"
        if not self.active:
            return "disabled"
        return "active" if self.password_hash else "invited"

    @property
    def label(self) -> str:
        return f"{self.name} (deleted)" if self.deleted_at else (self.name or self.email)


class Activity(Base):
    """What a member did: one row per action (login, fetch started, campaign created...)."""
    __tablename__ = "activities"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    action: Mapped[str] = mapped_column(String(50), index=True)
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
