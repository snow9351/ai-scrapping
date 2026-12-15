"""Contacts pages: /contacts ..."""
import json

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import func, select

from contacts import service
from contacts.models import Contact
from core.db import Session
from core.web import EMAIL_RE
from fetcher.models import FetchJob
from team.models import User
from team.service import current_user_id, log_activity

# Every member can use Contacts. Members see shared contacts and their own private ones;
# admins see everything. Only the member who added a contact (or an admin) can change it.
bp = Blueprint("contacts", __name__, url_prefix="/contacts")
PAGE_SIZE = 50


def _visibility_choice():
    v = request.form.get("visibility")
    return v if v in service.VISIBILITIES else "private"


def _get_contact(db, contact_id, manage=False) -> Contact:
    c = db.get(Contact, contact_id)
    if not c or not service.can_see(g.user, c):
        abort(404)
    if manage and not service.can_manage(g.user, c):
        abort(403)
    return c


@bp.get("")
def contacts():
    db = Session()
    q = request.args.get("q", "").strip()
    job = request.args.get("job", type=int)
    owner = request.args.get("owner", type=int)
    vis = request.args.get("vis", "")
    page = max(1, request.args.get("page", 1, type=int))
    stmt = service.contact_filter(service.visible_to(select(Contact), g.user), q, job, owner, vis)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(stmt.order_by(Contact.id.desc()).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)).all()
    fetch_job = db.get(FetchJob, job) if job else None
    users = {u.id: u for u in db.scalars(select(User))}
    return render_template("contacts/contacts.html", contacts=rows, total=total, q=q, page=page,
                           pages=max(1, -(-total // PAGE_SIZE)), job=job, owner=owner, vis=vis, users=users,
                           members=[u for u in users.values() if not u.deleted_at], can_manage=service.can_manage,
                           job_name=fetch_job.name if fetch_job else None,
                           reach_fields=service.REACH_FIELDS, reach_links=service.reach_links)


@bp.get("/<int:contact_id>")
def contact_detail(contact_id):
    db = Session()
    c = _get_contact(db, contact_id)
    owner = db.get(User, c.added_by) if c.added_by else None

    def load(s):
        try:
            return json.loads(s) if s else []
        except ValueError:
            return []
    profile = load(c.profile_json) if c.profile_json else None
    return render_template("contacts/contact.html", c=c, experience=load(c.experience),
                           reach=service.reach_links(c), reach_fields=service.REACH_FIELDS,
                           owner=owner, can_manage=service.can_manage(g.user, c),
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
    vis = _visibility_choice()
    r = service.save_contacts(Session(), rows, "csv-import", added_by=current_user_id(), visibility=vis)
    log_activity("csv_imported", f"{f.filename}: {r['added']} new, {vis}"
                 + (f", {r['skipped_taken']} already added by others" if r["skipped_taken"] else ""))
    flash(service.import_message(r) + (" Only you can see them." if vis == "private" else " Shared with the team."),
          "ok")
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
    r = service.save_contacts(Session(), [row], "manual", added_by=current_user_id(),
                              visibility=_visibility_choice())
    if r["added"]:
        log_activity("contact_added", email)
        flash(f"{email} added.", "ok")
    elif r["skipped_suppressed"]:
        flash(f"{email} is on the opt-out list, so it can't be added.", "error")
    elif r["skipped_taken"]:
        flash(f"{email} was already added by another member, so you can't add it again.", "error")
    else:
        flash(f"{email} was already saved (details updated).", "ok")
    return redirect(url_for("contacts.contacts"))


@bp.post("/<int:contact_id>/details")
def save_details(contact_id):
    """Edit a contact's name, job and contact details (phone, WhatsApp, Telegram, Discord, X, website, notes)."""
    db = Session()
    c = _get_contact(db, contact_id, manage=True)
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
    if not c or not service.can_see(g.user, c):
        flash("Contact not found.", "error")
    elif op == "optout":  # anyone who can see it may opt it out (it's a safety action)
        service.suppress_email(db, c.email, "manual")
        log_activity("contact_changed", f"opted out {c.email}")
        flash(f"{c.email} opted out.", "ok")
    elif not service.can_manage(g.user, c):
        abort(403)
    elif op in service.VISIBILITIES:  # "private" / "shared"
        c.visibility = op
        db.commit()
        log_activity("contact_changed", f"made {c.email} {op}")
        flash(f"{c.email} is now {'private (only you)' if op == 'private' else 'shared with the team'}.", "ok")
    elif op == "delete":
        db.delete(c)  # an existing opt-out stays in the suppression list
        db.commit()
        log_activity("contact_changed", f"deleted {c.email}")
        flash(f"{c.email} deleted.", "ok")
    else:
        abort(404)
    return redirect(back)
