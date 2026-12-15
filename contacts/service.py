"""Saving, searching and opting out contacts. Used by the fetcher, the sender and the pages."""
import csv
import io
import json
import re

from sqlalchemy import or_, select

from contacts.models import Contact, Suppression

DETAIL_FIELDS = ["headline", "industry", "seniority", "job_function", "summary", "picture_url"]
JSON_FIELDS = ["skills", "experience", "education"]

# Other ways to reach a contact: (field, label, example). Also the CSV column names.
REACH_FIELDS = [
    ("phone", "Phone", "+1 555 123 4567"),
    ("whatsapp", "WhatsApp", "+1 555 123 4567"),
    ("telegram", "Telegram", "@username"),
    ("discord", "Discord", "username"),
    ("twitter", "X / Twitter", "@handle"),
    ("website", "Website", "https://example.com"),
]
REACH_KEYS = [k for k, _, _ in REACH_FIELDS]
_MAX = {"phone": 50, "whatsapp": 50, "telegram": 100, "discord": 100, "twitter": 100, "website": 500}
# Other column names people use in spreadsheets
CSV_ALIASES = {"phone_number": "phone", "mobile": "phone", "telephone": "phone", "x": "twitter",
               "twitter_handle": "twitter", "telegram_username": "telegram", "discord_username": "discord",
               "url": "website", "site": "website", "note": "notes"}


def clean_reach(field: str, value) -> str | None:
    """Tidy one contact-detail value; None if empty or not usable."""
    v = (value or "").strip() if isinstance(value, str) else ""
    if not v:
        return None
    if field in ("phone", "whatsapp"):
        v = re.sub(r"[^\d+()\-. ]", "", v).strip()
        return v[:50] if re.search(r"\d{5,}", re.sub(r"\D", "", v)) else None
    if field in ("telegram", "twitter"):  # keep the handle, even if a link was pasted
        v = re.sub(r"^(https?://)?(www\.)?(t\.me|telegram\.me|twitter\.com|x\.com)/", "", v, flags=re.I)
        v = v.split("?")[0].strip("/ ")
        v = v if v.startswith("@") else "@" + v
        return v[:100] if re.fullmatch(r"@[A-Za-z0-9_]{1,64}", v) else None
    if field == "website":
        v = v if re.match(r"^https?://", v, re.I) else "https://" + v
        return v[:500] if re.fullmatch(r"https?://[^\s\"'<>]+\.[^\s\"'<>]+", v) else None
    return v[:_MAX.get(field, 200)]


def reach_links(c) -> list[dict]:
    """[{label, text, href or None}] for the contact details a contact has, for the pages."""
    out = []
    for key, label, _ in REACH_FIELDS:
        v = getattr(c, key, None)
        if not v:
            continue
        digits = re.sub(r"[^\d+]", "", v)
        href = {"phone": f"tel:{digits}", "whatsapp": f"https://wa.me/{digits.lstrip('+')}",
                "telegram": f"https://t.me/{v.lstrip('@')}", "twitter": f"https://x.com/{v.lstrip('@')}",
                "website": v}.get(key)
        out.append({"key": key, "label": label, "text": v, "href": href})
    return out


VISIBILITIES = ("private", "shared")


def save_contacts(db, contacts: list[dict], source="contactout", fetch_job_id=None, added_by=None,
                  visibility: str | None = None) -> dict:
    """Add new contacts; skip opted-out emails.

    Each address belongs to the member who added it first. Adding it again (CSV, by hand or a fetch):
    - by the same member refreshes its details (and sets visibility, if given);
    - by anyone else is refused, private or shared ("skipped_taken").
    visibility: "private" | "shared"; None keeps an existing contact's setting and makes new ones shared."""
    if visibility not in VISIBILITIES:
        visibility = None
    added = skipped_existing = skipped_suppressed = skipped_taken = 0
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
        details.update({f: v for f in REACH_KEYS if (v := clean_reach(f, c.get(f)))})
        if c.get("notes"):
            details["notes"] = str(c["notes"]).strip()[:5000]
        details.update({f: json.dumps(c[f]) for f in JSON_FIELDS if c.get(f)})
        if c.get("profile"):
            details["profile_json"] = json.dumps(c["profile"])

        existing = db.scalar(select(Contact).where(Contact.email == email))
        if existing and existing.added_by != added_by:
            skipped_taken += 1  # someone else already added it: leave their contact untouched
            continue
        if existing:
            if visibility:
                existing.visibility = visibility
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
                source=source, fetch_job_id=fetch_job_id, added_by=added_by,
                visibility=visibility or "shared", **details,
            ))
            added += 1
    db.commit()
    return {"added": added, "skipped_existing": skipped_existing, "skipped_suppressed": skipped_suppressed,
            "skipped_taken": skipped_taken}


def import_message(r: dict) -> str:
    """One line describing a save_contacts() result for the pages."""
    parts = [f"{r['skipped_existing']} you already had (details updated)"] if r["skipped_existing"] else []
    if r["skipped_taken"]:
        parts.append(f"{r['skipped_taken']} already added by another member (not added again)")
    if r["skipped_suppressed"]:
        parts.append(f"{r['skipped_suppressed']} opted out")
    return f"Imported {r['added']} new contacts" + (f" ({'; '.join(parts)})." if parts else ".")


def visible_to(stmt, user):
    """Contacts a member may see: shared ones and their own private ones. Admins see all."""
    if user is not None and user.is_admin:
        return stmt
    return sendable_by(stmt, user.id if user is not None else None)


def sendable_by(stmt, user_id):
    """Contacts a member may email: shared ones and their own private ones (admins included, so an admin
    never uses up a member's private leads by accident)."""
    return stmt.where(or_(Contact.visibility == "shared", Contact.added_by == user_id))


def can_see(user, c) -> bool:
    return user.is_admin or c.visibility == "shared" or c.added_by == user.id


def can_manage(user, c) -> bool:
    """Edit, delete or change visibility: the member who added it, or an admin."""
    return user.is_admin or c.added_by == user.id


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


def contact_filter(stmt, q: str = "", job: int | None = None, owner: int | None = None, visibility: str = ""):
    """Search by text, the fetch job a contact came from, who added it and/or private/shared."""
    if owner:
        stmt = stmt.where(Contact.added_by == owner)
    if visibility in VISIBILITIES:
        stmt = stmt.where(Contact.visibility == visibility)
    if job:
        stmt = stmt.where(Contact.fetch_job_id == job)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Contact.email.ilike(like), Contact.full_name.ilike(like), Contact.company.ilike(like),
                              Contact.title.ilike(like), Contact.location.ilike(like), Contact.industry.ilike(like),
                              Contact.phone.ilike(like), Contact.telegram.ilike(like), Contact.discord.ilike(like),
                              Contact.twitter.ilike(like), Contact.notes.ilike(like)))
    return stmt


def parse_csv(raw: bytes) -> list[dict]:
    text = raw.decode("utf-8-sig", errors="replace")
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        r = {CSV_ALIASES.get(k.strip().lower(), k.strip().lower()): v for k, v in r.items() if k}
        email = (r.get("email") or "").strip()
        if "@" in email and "." in email.split("@")[-1]:
            rows.append({
                "email": email, "full_name": r.get("full_name") or None, "title": r.get("title") or None,
                "company": r.get("company") or None, "location": r.get("location") or None,
                "linkedin_url": r.get("linkedin_url") or None, "notes": r.get("notes") or None,
                **{k: r.get(k) or None for k in REACH_KEYS},
            })
    return rows
