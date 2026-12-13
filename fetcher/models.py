from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base, now


class FetchJob(Base):
    """A background fetch: one page per worker step until max_pages, no results, or no credits."""
    __tablename__ = "fetch_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    filters: Mapped[str] = mapped_column(Text)  # JSON
    status: Mapped[str] = mapped_column(String(20), default="running", index=True)  # running|paused|stopped|done|failed
    page_size: Mapped[int] = mapped_column(Integer, default=10)
    max_pages: Mapped[int] = mapped_column(Integer, default=1)
    next_page: Mapped[int] = mapped_column(Integer, default=1)
    pages_done: Mapped[int] = mapped_column(Integer, default=0)
    profiles: Mapped[int] = mapped_column(Integer, default=0)
    emails_found: Mapped[int] = mapped_column(Integer, default=0)
    added: Mapped[int] = mapped_column(Integer, default=0)
    total_results: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user_id: Mapped[int | None] = mapped_column(Integer, index=True)  # member who started it
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class SearchRun(Base):
    """One row per ContactOut API call, for auditing credit use."""
    __tablename__ = "search_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    params: Mapped[str] = mapped_column(Text)
    profiles: Mapped[int] = mapped_column(Integer, default=0)
    emails_found: Mapped[int] = mapped_column(Integer, default=0)
    added: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
