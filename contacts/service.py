"""Saving, searching and opting out contacts. Used by the fetcher, the sender and the pages."""
import csv
import io
import json

from sqlalchemy import or_, select

from contacts.models import Contact, Suppression

DETAIL_FIELDS = ["headline", "industry", "seniority", "job_function", "summary", "picture_url"]
JSON_FIELDS = ["skills", "experience", "education"]


def save_contacts(db, contacts: list[dict], source="contactout", fetch_job_id=None, added_by=None) -> dict:
    """Add new contacts; refresh details of existing ones; skip opted-out emails."""
    added = skipped_existing = skipped_suppressed = 0
    seen = set()
    for c in contacts:
        email = (c.get("email") or "").strip().lower()
        if not email or email in seen:
            continue
        seen.add(email)
        if db.scalar(select(Suppression.id).where(Suppression.email == email)):
            skipped_suppressed += 1
            continue

        details = {f: c.get(f) for f in DETAIL_FIELDS if c.get(f)}
        details.update({f: json.dumps(c[f]) for f in JSON_FIELDS if c.get(f)})
        if c.get("profile"):
            details["profile_json"] = json.dumps(c["profile"])

        existing = db.scalar(select(Contact).where(Contact.email == email))
        if existing:
            # Refresh profile info, never touch status/opt-outs.
            for k, v in details.items():
                setattr(existing, k, v)
            for k in ("full_name", "title", "company", "location"):
                if c.get(k):
                    setattr(existing, k, c[k])
            skipped_existing += 1
        else:
            db.add(Contact(
                email=email, full_name=c.get("full_name"), title=c.get("title"), company=c.get("company"),
                location=c.get("location"), linkedin_url=c.get("linkedin_url") or None,
                source=source, fetch_job_id=fetch_job_id, added_by=added_by, **details,
            ))
            added += 1
    db.commit()
    return {"added": added, "skipped_existing": skipped_existing, "skipped_suppressed": skipped_suppressed}


def suppress_email(db, email: str, reason: str):
    """Opt an email out permanently."""
    email = email.strip().lower()
    row = db.scalar(select(Suppression).where(Suppression.email == email))
    if row:
        row.reason = reason
    else:
        db.add(Suppression(email=email, reason=reason))
    contact = db.scalar(select(Contact).where(Contact.email == email))
    if contact:
        contact.status = "bounced" if reason in ("bounced", "invalid") else "unsubscribed"
    db.commit()


def is_suppressed(db, email: str) -> bool:
    return db.scalar(select(Suppression.id).where(Suppression.email == email.strip().lower())) is not None


def contact_filter(stmt, q: str = "", job: int | None = None):
    """Search by text and/or the fetch job a contact came from."""
    if job:
        stmt = stmt.where(Contact.fetch_job_id == job)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Contact.email.ilike(like), Contact.full_name.ilike(like), Contact.company.ilike(like),
                              Contact.title.ilike(like), Contact.location.ilike(like), Contact.industry.ilike(like)))
    return stmt


def parse_csv(raw: bytes) -> list[dict]:
    text = raw.decode("utf-8-sig", errors="replace")
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        email = (r.get("email") or "").strip()
        if "@" in email and "." in email.split("@")[-1]:
            rows.append({
                "email": email, "full_name": r.get("full_name") or None, "title": r.get("title") or None,
                "company": r.get("company") or None, "location": r.get("location") or None,
                "linkedin_url": r.get("linkedin_url") or None,
            })
    return rows
