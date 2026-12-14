"""Contacts pages: /contacts ..."""
import json

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import func, select

from contacts import service
from contacts.models import Contact
from core.db import Session
from core.web import EMAIL_RE
from fetcher.models import FetchJob
from team.auth import require_admin
from team.service import current_user_id, log_activity

bp = Blueprint("contacts", __name__, url_prefix="/contacts")
bp.before_request(require_admin)  # Contacts are for admins only
PAGE_SIZE = 50


@bp.get("")
def contacts():
    db = Session()
    q = request.args.get("q", "").strip()
    job = request.args.get("job", type=int)
    page = max(1, request.args.get("page", 1, type=int))
    stmt = service.contact_filter(select(Contact), q, job)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(stmt.order_by(Contact.id.desc()).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)).all()
    fetch_job = db.get(FetchJob, job) if job else None
    return render_template("contacts/contacts.html", contacts=rows, total=total, q=q, page=page,
                           pages=max(1, -(-total // PAGE_SIZE)), job=job,
                           job_name=fetch_job.name if fetch_job else None,
                           reach_fields=service.REACH_FIELDS, reach_links=service.reach_links)


@bp.get("/<int:contact_id>")
def contact_detail(contact_id):
    c = Session().get(Contact, contact_id) or abort(404)

    def load(s):
        try:
            return json.loads(s) if s else []
        except ValueError:
            return []
    profile = load(c.profile_json) if c.profile_json else None
    return render_template("contacts/contact.html", c=c, experience=load(c.experience),
                           reach=service.reach_links(c), reach_fields=service.REACH_FIELDS,
                           education=load(c.education), skills=load(c.skills),
                           profile_pretty=json.dumps(profile, indent=2) if profile else None)


@bp.post("/import")
def import_csv():
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Choose a CSV file.", "error")
        return redirect(url_for("contacts.contacts"))
    rows = service.parse_csv(f.read(5_000_001))
    if not rows:
        flash('No rows with a valid "email" column found.', "error")
        return redirect(url_for("contacts.contacts"))
    r = service.save_contacts(Session(), rows, "csv-import", added_by=current_user_id())
    log_activity("csv_imported", f"{f.filename}: {r['added']} new")
    flash(f"Imported {r['added']} new contacts ({r['skipped_existing']} already saved, "
          f"{r['skipped_suppressed']} opted out).", "ok")
    return redirect(url_for("contacts.contacts"))


@bp.post("/add")
def add_contact():
    email = request.form.get("email", "").strip().lower()[:254]
    if not EMAIL_RE.match(email):
        flash("Enter a valid email.", "error")
        return redirect(url_for("contacts.contacts"))
    row = {"email": email, **{k: request.form.get(k, "").strip()[:200] or None
                             for k in ("full_name", "title", "company", "location")},
           **{k: request.form.get(k) for k in service.REACH_KEYS}, "notes": request.form.get("notes")}
    r = service.save_contacts(Session(), [row], "manual", added_by=current_user_id())
    if r["added"]:
        log_activity("contact_added", email)
        flash(f"{email} added.", "ok")
    elif r["skipped_suppressed"]:
        flash(f"{email} is on the opt-out list, so it can't be added.", "error")
    else:
        flash(f"{email} was already saved (details updated).", "ok")
    return redirect(url_for("contacts.contacts"))


@bp.post("/<int:contact_id>/details")
def save_details(contact_id):
    """Edit a contact's name, job and contact details (phone, WhatsApp, Telegram, Discord, X, website, notes)."""
    db = Session()
    c = db.get(Contact, contact_id) or abort(404)
    f = request.form
    for k in ("full_name", "title", "company", "location"):
        setattr(c, k, f.get(k, "").strip()[:200] or None)
    linkedin = f.get("linkedin_url", "").strip()
    c.linkedin_url = linkedin[:500] if linkedin.lower().startswith(("https://", "http://")) else None
    bad = []
    for k, label, _ in service.REACH_FIELDS:
        raw = f.get(k, "").strip()
        value = service.clean_reach(k, raw)
        if raw and not value:
            bad.append(label)
            continue  # keep the old value rather than saving something unusable
        setattr(c, k, value)
    c.notes = f.get("notes", "").strip()[:5000] or None
    db.commit()
    log_activity("contact_changed", f"edited details of {c.email}")
    flash("Details saved." + (f" Not saved (doesn't look valid): {', '.join(bad)}." if bad else ""),
          "error" if bad else "ok")
    return redirect(url_for("contacts.contact_detail", contact_id=c.id))


@bp.post("/<int:contact_id>/<op>")
def change_contact(contact_id, op):
    db = Session()
    c = db.get(Contact, contact_id)
    back = request.form.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("contacts.contacts")
    if not c:
        flash("Contact not found.", "error")
    elif op == "optout":
        service.suppress_email(db, c.email, "manual")
        log_activity("contact_changed", f"opted out {c.email}")
        flash(f"{c.email} opted out.", "ok")
    elif op == "delete":
        db.delete(c)  # an existing opt-out stays in the suppression list
        db.commit()
        log_activity("contact_changed", f"deleted {c.email}")
        flash(f"{c.email} deleted.", "ok")
    else:
        abort(404)
    return redirect(back)
