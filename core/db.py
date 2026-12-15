"""Database connection (SQLAlchemy). SQLite by default; set DATABASE_URL for PostgreSQL later.

Each feature package keeps its own tables in its models.py; they all share this Base.
"""
import os
from datetime import datetime, timezone

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, scoped_session, sessionmaker

from core import config  # noqa: F401  (loads .env before DATABASE_URL is read)


def now():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///outreach.db")
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30} if DATABASE_URL.startswith("sqlite") else {},
)
Session = scoped_session(sessionmaker(bind=engine, expire_on_commit=False))


# Columns added after the first release: (table, column, SQL type). create_all() won't add them
# to existing tables, so they are added here.
_ADDED_COLUMNS = [
    ("campaigns", "sender_id", "INTEGER REFERENCES senders(id) ON DELETE SET NULL"),
    ("email_messages", "provider_id", "VARCHAR(200)"),
    ("email_messages", "sender_id", "INTEGER"),
    ("campaigns", "error", "TEXT"),
    ("senders", "method", "VARCHAR(20) NOT NULL DEFAULT 'gmail'"),
    ("senders", "app_password", "VARCHAR(200)"),
    ("senders", "daily_limit", "INTEGER NOT NULL DEFAULT 100"),
    ("fetch_jobs", "user_id", "INTEGER"),
    ("contacts", "added_by", "INTEGER"),
    ("campaigns", "user_id", "INTEGER"),
    ("email_messages", "user_id", "INTEGER"),
    ("senders", "owner_id", "INTEGER"),
    ("users", "deleted_at", "DATETIME"),
    ("campaigns", "design", "TEXT"),
    ("campaign_templates", "design", "TEXT"),
    ("email_messages", "to_email", "VARCHAR(254)"),
    ("contacts", "phone", "VARCHAR(50)"),
    ("contacts", "whatsapp", "VARCHAR(50)"),
    ("contacts", "telegram", "VARCHAR(100)"),
    ("contacts", "discord", "VARCHAR(100)"),
    ("contacts", "twitter", "VARCHAR(100)"),
    ("contacts", "website", "VARCHAR(500)"),
    ("contacts", "notes", "TEXT"),
    ("senders", "postal_address", "VARCHAR(300)"),
    ("contacts", "visibility", "VARCHAR(10) NOT NULL DEFAULT 'shared'"),
    ("campaigns", "template_name", "VARCHAR(200)"),
    ("campaigns", "track_opens", "BOOLEAN NOT NULL DEFAULT 0"),
    ("email_messages", "track_token", "VARCHAR(64)"),
    ("email_messages", "opened_at", "DATETIME"),
    ("email_messages", "open_count", "INTEGER NOT NULL DEFAULT 0"),
    ("email_messages", "auto_opened_at", "DATETIME"),
    ("email_messages", "replied_at", "DATETIME"),
]


def _senders_email_unique(conn) -> bool:
    """True if the old schema still forces each From email to be unique across the whole team."""
    if not DATABASE_URL.startswith("sqlite"):
        return False
    for idx in conn.execute(text("PRAGMA index_list(senders)")).mappings():
        cols = [r["name"] for r in conn.execute(text(f"PRAGMA index_info('{idx['name']}')")).mappings()]
        if idx["unique"] and cols == ["email"]:
            return True
    return False


def _rebuild_senders(conn):
    """SQLite can't drop a UNIQUE constraint: copy the table into the new shape (unique per owner)."""
    conn.execute(text("""CREATE TABLE senders_new (
        id INTEGER NOT NULL PRIMARY KEY, from_name VARCHAR(200) NOT NULL, email VARCHAR(254) NOT NULL,
        owner_id INTEGER, reply_to VARCHAR(254), method VARCHAR(20) NOT NULL DEFAULT 'gmail',
        app_password VARCHAR(200), daily_limit INTEGER NOT NULL DEFAULT 100, created_at DATETIME NOT NULL,
        UNIQUE (owner_id, email))"""))
    conn.execute(text("""INSERT INTO senders_new (id, from_name, email, owner_id, reply_to, method, app_password,
        daily_limit, created_at) SELECT id, from_name, email, owner_id, reply_to, method, app_password,
        daily_limit, created_at FROM senders"""))
    conn.execute(text("DROP TABLE senders"))
    conn.execute(text("ALTER TABLE senders_new RENAME TO senders"))
    conn.execute(text("CREATE INDEX ix_senders_owner_id ON senders (owner_id)"))


def init_db():
    # Import every package's models so their tables are registered on Base.
    import contacts.models  # noqa: F401
    import fetcher.models  # noqa: F401
    import sender.models  # noqa: F401
    import team.models  # noqa: F401

    Base.metadata.create_all(engine)
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, column, sql_type in _ADDED_COLUMNS:
            if column not in {c["name"] for c in insp.get_columns(table)}:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))
                if (table, column) == ("campaigns", "error"):
                    # Upgrade to automatic sending: "sending" used to just mean "has a queue".
                    # Don't let old campaigns start sending by themselves.
                    conn.execute(text("UPDATE campaigns SET status = 'paused' WHERE status = 'sending'"))
        # Remember each recipient's address on the message (older rows only had the contact id).
        conn.execute(text("UPDATE email_messages SET to_email = (SELECT lower(email) FROM contacts "
                          "WHERE contacts.id = email_messages.contact_id) WHERE to_email IS NULL"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_email_messages_track_token "
                          "ON email_messages (track_token)"))
        if _senders_email_unique(conn):
            _rebuild_senders(conn)
        # Senders made before member accounts existed belong to the first admin.
        conn.execute(text("UPDATE senders SET owner_id = (SELECT MIN(id) FROM users WHERE role = 'admin') "
                          "WHERE owner_id IS NULL"))
