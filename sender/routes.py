"""Pages: /campaigns ..., /senders ..., and the public /unsubscribe/<token>."""
import json
import logging
import os
import secrets
from datetime import timedelta

from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from contacts.models import Contact
from contacts.service import save_contacts, suppress_email
from core.db import Session
from core.web import EMAIL_RE, form_int
from fetcher.models import FetchJob
from sender import deliverability as dlv
from sender import design, mailbox, providers, service, tracking
from sender.models import Campaign, CampaignTemplate, DeliveryEvent, EmailMessage, Sender, TestEmail
from sender import worker as send_worker
from sender.providers import gmail
from team.models import User
from team.service import current_user_id, log_activity

log = logging.getLogger("outreach.sender")

bp = Blueprint("sender", __name__)
PICK_PAGE_SIZE = 50


# ---------------------------------------------------------------- campaigns

def _own_campaigns(stmt):
    """Admins see every campaign; members only their own."""
    return stmt if g.user.is_admin else stmt.where(Campaign.user_id == g.user.id)


def _get_campaign(db, campaign_id) -> Campaign:
    c = db.get(Campaign, campaign_id) or abort(404)
    if not g.user.is_admin and c.user_id != g.user.id:
        abort(403)
    return c


@bp.get("/campaigns")
def campaigns():
    db = Session()
    rows = db.execute(_own_campaigns(
        select(Campaign, func.count(EmailMessage.id)).outerjoin(EmailMessage)
        .group_by(Campaign.id).order_by(Campaign.id.desc())
    )).all()
    senders = usable_senders(db)
    templates = _my_templates(db)

    # Every address the team can still send to (never emailed, not queued anywhere, not opted out).
    q = request.args.get("q", "").strip()
    job = request.args.get("job", type=int)
    mine = bool(request.args.get("mine"))
    page = max(1, request.args.get("page", 1, type=int))
    avail = service.available_contacts(g.user.id, q, job, owner=g.user.id if mine else None)
    avail_total = db.scalar(select(func.count()).select_from(avail.subquery()))
    available = db.scalars(avail.order_by(Contact.id.desc())
                           .offset((page - 1) * PICK_PAGE_SIZE).limit(PICK_PAGE_SIZE)).all()
    emailed = db.scalar(select(func.count(func.distinct(EmailMessage.to_email))).where(
        EmailMessage.status.in_(service.TAKEN_STATUSES)))
    return render_template(
        "sender/campaigns.html", campaigns=rows, senders=senders,
        available=available, avail_total=avail_total, emailed=emailed, q=q, job=job, mine=mine, page=page,
        pages=max(1, -(-avail_total // PICK_PAGE_SIZE)),
        jobs=db.scalars(select(FetchJob).order_by(FetchJob.id.desc()).limit(50)).all(),
        users={u.id: u for u in db.scalars(select(User))},
        compliance=service.compliance_settings(), test_mode=providers.test_mode(),
        templates=templates, template_owners={t.id: _owner_label(db, t) for t in templates},
    )


DEFAULT_BODY = "Hi {{name}},\n\n"


def _editor_context(db, **values):
    """Everything sender/_editor.html needs. values: name, subject, body, sender_id, design (dict or None)."""
    v = {"name": "", "subject": "", "body": DEFAULT_BODY, "sender_id": None, "track_opens": False, **values}
    v["design"] = design.form_values(v.get("design"))
    return {"v": v, "senders": usable_senders(db), "fonts": list(design.FONTS), "presets": design.PRESETS}


def _message_fields():
    """name, subject, body from the form, or None (with a flash) if they're not usable."""
    name, subject, body = (request.form.get(k, "").strip() for k in ("name", "subject", "body"))
    if not (name and subject and body) or len(name) > 200 or len(subject) > 200 or len(body) > 20000:
        flash("Name, subject and message are required.", "error")
        return None
    return name, subject, body


@bp.get("/campaigns/new")
def new_campaign():
    db = Session()
    templates = _my_templates(db)
    return render_template(
        "sender/new_campaign.html", **_editor_context(db),
        templates=templates, template_owners={t.id: _owner_label(db, t) for t in templates},
        templates_data={t.id: {"name": t.name, "subject": t.subject, "body": t.body, "sender_id": t.sender_id,
                               "design": design.form_values(design.loads(t.design))} for t in templates},
        start_template=request.args.get("template", type=int),
        compliance=service.compliance_settings(),
    )


@bp.post("/campaigns/preview")
def preview_email():
    """Live preview for the editor: the email as a sample contact would get it."""
    db = Session()
    sid = _sender_id(db)
    sender = db.get(Sender, sid) if sid else None
    d = design.clean(request.form)
    text, html, _ = service.render_email(
        request.form.get("body", "")[:20000], d, "Alex Example", "Example Co", "preview",
        sender.from_name if sender else "(your name)", (sender.reply_to or sender.email) if sender else None,
        request.form.get("subject", "")[:200], postal_address=sender.postal_address if sender else None)
    return {"html": html or _plain_preview(text)}


def _plain_preview(text: str) -> str:
    from html import escape
    return ('<!DOCTYPE html><html><body style="margin:0;padding:20px;font:14px/1.6 Arial,sans-serif;color:#222">'
            f'<div style="white-space:pre-wrap">{escape(text)}</div></body></html>')


def _sender_id(db):
    """The chosen sender, only if this member may use it."""
    sid = request.form.get("sender_id", type=int)
    return sid if sid and sid in {s.id for s in usable_senders(db)} else None


@bp.post("/campaigns")
def create_campaign():
    fields = _message_fields()
    if not fields:
        return redirect(url_for("sender.new_campaign"))
    name, subject, body = fields
    look = design.dumps(design.clean(request.form))
    db = Session()
    tid = request.form.get("template_id", type=int)
    started_from = next((t.name for t in _my_templates(db) if t.id == tid), None) if tid else None
    c = Campaign(name=name, subject=subject, body=body, design=look, sender_id=_sender_id(db),
                 user_id=current_user_id(), template_name=started_from,
                 track_opens=bool(request.form.get("track_opens")))
    db.add(c)
    saved = ""
    if request.form.get("save_template"):
        # Same name as one of your templates: update it, so re-saving doesn't make copies.
        t = db.scalar(select(CampaignTemplate).where(CampaignTemplate.user_id == g.user.id,
                                                     CampaignTemplate.name == name))
        if not t:
            t = CampaignTemplate(user_id=g.user.id, name=name)
            db.add(t)
        t.subject, t.body, t.sender_id, t.design = subject, body, c.sender_id, look
        saved = " Saved as a template."
    db.commit()
    log_activity("campaign_created", name)
    if saved:
        log_activity("template_saved", name)
    flash("Campaign created." + saved + " Check the preview, choose recipients, then send.", "ok")
    return redirect(url_for("sender.campaign_detail", campaign_id=c.id, created=1))


@bp.post("/campaigns/add")
def add_to_campaign():
    """From the Campaigns page: add the ticked addresses to one of your campaigns."""
    db = Session()
    campaign = _get_campaign(db, request.form.get("campaign_id", type=int) or 0)
    ids = [int(i) for i in request.form.getlist("contact_ids") if i.isdigit()]
    if not ids:
        flash("Tick at least one address.", "error")
        return redirect(url_for("sender.campaigns"))
    n = service.add_recipients(db, campaign.id, contact_ids=ids, user_id=current_user_id())
    log_activity("recipients_added", f"{n} to {campaign.name}")
    skipped = len(ids) - n
    flash(f"{n} recipients added to {campaign.name}." + (f" {skipped} were skipped: someone already emailed or "
                                                         "queued them." if skipped else "")
          + " Check the preview, then click Start sending.", "ok")
    return redirect(url_for("sender.campaign_detail", campaign_id=campaign.id))


@bp.post("/campaigns/new-address")
def add_address():
    """Members can type in an email address (e.g. their own, for testing) and, if a campaign is
    given, put it straight into that campaign. The same team-wide rules apply: opted-out
    addresses are refused and nobody is emailed twice."""
    db = Session()
    campaign_id = request.form.get("campaign_id", type=int)
    campaign = _get_campaign(db, campaign_id) if campaign_id else None
    back = url_for("sender.campaign_detail", campaign_id=campaign.id) if campaign else url_for("sender.campaigns")
    email = request.form.get("email", "").strip().lower()[:254]
    if not EMAIL_RE.match(email):
        flash("Enter a valid email address.", "error")
        return redirect(back)
    row = {"email": email, **{k: request.form.get(k, "").strip()[:200] or None for k in ("full_name", "company")}}
    r = save_contacts(db, [row], "manual", added_by=current_user_id(),
                      visibility=request.form.get("visibility"))
    if r["skipped_suppressed"]:
        flash(f"{email} unsubscribed or is on the opt-out list, so it can't be emailed.", "error")
        return redirect(back)
    contact = db.scalar(select(Contact).where(Contact.email == email))
    if r["skipped_taken"] and not (contact.visibility == "shared" or contact.added_by == g.user.id):
        flash(f"{email} was already added by another member, so you can't add it again.", "error")
        return redirect(back)
    if r["added"]:
        log_activity("contact_added", email)
    if not campaign:
        flash(f"{email} {'added' if r['added'] else 'is already saved'}. Tick it below to add it to a campaign.", "ok")
        return redirect(back)
    n = service.add_recipients(db, campaign.id, contact_ids=[contact.id], user_id=current_user_id())
    if n:
        log_activity("recipients_added", f"{email} to {campaign.name}")
        flash(f"{email} added to this campaign.", "ok")
    else:
        flash(f"{email} is saved, but it's already in this campaign or someone on the team already "
              "emailed or queued it, so it wasn't added again.", "error")
    return redirect(back)


@bp.get("/campaigns/<int:campaign_id>")
def campaign_detail(campaign_id):
    db = Session()
    c = _get_campaign(db, campaign_id)
    counts = dict(db.execute(select(EmailMessage.status, func.count()).where(EmailMessage.campaign_id == c.id)
                             .group_by(EmailMessage.status)).all())
    messages = db.scalars(select(EmailMessage).where(EmailMessage.campaign_id == c.id)
                          .order_by(EmailMessage.id.desc()).limit(200)).all()
    preview, preview_html, _ = service.render_email(
        c.body, c.design, "Alex Example", "Example Co", "preview", c.sender.from_name if c.sender else "(your name)",
        (c.sender.reply_to or c.sender.email) if c.sender else None, c.subject,
        postal_address=c.sender.postal_address if c.sender else None)

    # Recipient picker: contacts that can still be added to this campaign.
    q = request.args.get("q", "").strip()
    job = request.args.get("job", type=int)
    mine = bool(request.args.get("mine"))
    page = max(1, request.args.get("page", 1, type=int))
    pick = service.addable_contacts(c.id, g.user.id, q, job, owner=g.user.id if mine else None)
    pick_total = db.scalar(select(func.count()).select_from(pick.subquery()))
    candidates = db.scalars(pick.order_by(Contact.id.desc())
                            .offset((page - 1) * PICK_PAGE_SIZE).limit(PICK_PAGE_SIZE)).all()
    can_send_error = None
    try:
        service.check_can_send(c)
    except ValueError as e:
        can_send_error = str(e)
    return render_template(
        "sender/campaign.html", c=c, counts=counts, track=tracking.summary(db, campaign_id=c.id), messages=messages, preview=preview, preview_html=preview_html,
        senders=usable_senders(db),
        candidates=candidates, pick_total=pick_total, q=q, job=job, mine=mine, page=page,
        pages=max(1, -(-pick_total // PICK_PAGE_SIZE)), can_send_error=can_send_error,
        users={u.id: u for u in db.scalars(select(User))},
        test_mode=providers.test_mode(), used=service.daily_used(db, c.sender_id) if c.sender_id else 0,
        gap=send_worker.gap_text(),
        next_in=send_worker.seconds_until_next(c.sender.email) if c.sender else 0,
        content_warnings=dlv.content_warnings(c.subject, c.body, c.design),
        allowance=dlv.warmup_limit(db, c.sender) if c.sender else None,
        address_pause=dlv.pause_reason(db, c.sender.email) if c.sender else None,
        jobs=db.scalars(select(FetchJob).order_by(FetchJob.id.desc()).limit(50)).all(),
    )


@bp.get("/campaigns/<int:campaign_id>/edit")
def campaign_edit(campaign_id):
    db = Session()
    c = _get_campaign(db, campaign_id)
    return render_template("sender/campaign_edit.html", c=c, **_editor_context(
        db, name=c.name, subject=c.subject, body=c.body, sender_id=c.sender_id, design=design.loads(c.design),
        track_opens=c.track_opens))


@bp.post("/campaigns/<int:campaign_id>/edit")
def campaign_save(campaign_id):
    db = Session()
    c = _get_campaign(db, campaign_id)
    if c.status == "sending":
        flash("Pause sending before changing the message.", "error")
        return redirect(url_for("sender.campaign_detail", campaign_id=c.id))
    fields = _message_fields()
    if not fields:
        return redirect(url_for("sender.campaign_edit", campaign_id=c.id))
    c.name, c.subject, c.body = fields
    c.design = design.dumps(design.clean(request.form))
    c.sender_id = _sender_id(db)
    c.track_opens = bool(request.form.get("track_opens"))
    db.commit()
    log_activity("campaign_edited", c.name)
    flash("Message saved. Emails not sent yet will use the new version.", "ok")
    return redirect(url_for("sender.campaign_detail", campaign_id=c.id))


@bp.post("/campaigns/<int:campaign_id>/<op>")
def campaign_op(campaign_id, op):
    db = Session()
    campaign = _get_campaign(db, campaign_id)
    back = url_for("sender.campaign_detail", campaign_id=campaign_id,
                   q=request.form.get("q") or None, job=request.form.get("job", type=int),
                   mine=request.form.get("mine") or None)
    if op == "add":  # ticked contacts
        ids = [int(i) for i in request.form.getlist("contact_ids") if i.isdigit()]
        if not ids:
            flash("Tick at least one contact.", "error")
        else:
            n = service.add_recipients(db, campaign_id, contact_ids=ids, user_id=current_user_id())
            log_activity("recipients_added", f"{n} to {campaign.name}")
            skipped = len(ids) - n
            flash(f"{n} recipients added." + (f" {skipped} were skipped: another member already emailed or "
                                              "queued them." if skipped else ""), "ok")
    elif op == "add-all":  # everyone matching the current search
        n = service.add_recipients(db, campaign_id, q=request.form.get("q", "").strip(),
                                   job=request.form.get("job", type=int), user_id=current_user_id(),
                                   owner=current_user_id() if request.form.get("mine") else None)
        log_activity("recipients_added", f"{n} to {campaign.name}")
        flash(f"{n} recipients added.", "ok")
    elif op == "remove":
        ids = [int(i) for i in request.form.getlist("message_ids") if i.isdigit()]
        n = service.remove_queued(db, campaign_id, ids)
        log_activity("recipients_removed", f"{n} from {campaign.name}")
        flash(f"{n} recipients removed.", "ok")
    elif op == "retry":  # put failed emails back in the queue
        failed = db.scalars(select(EmailMessage).where(EmailMessage.campaign_id == campaign_id,
                                                       EmailMessage.status == "failed")).all()
        for m in failed:
            m.status, m.error = "queued", None
        db.commit()
        flash(f"{len(failed)} failed emails put back in the queue. Click Start sending to send them.", "ok")
    elif op == "sender":
        campaign.sender_id = _sender_id(db)
        db.commit()
        flash("Sender updated." if campaign.sender_id else "Sender cleared.", "ok")
    elif op == "start":
        try:
            service.check_can_send(campaign)
        except ValueError as e:
            flash(str(e), "error")
            return redirect(back)
        queued = db.scalar(select(func.count()).select_from(EmailMessage).where(
            EmailMessage.campaign_id == campaign_id, EmailMessage.status == "queued"))
        if not queued:
            flash("Nobody is waiting to be sent. Add recipients first.", "error")
        else:
            campaign.status, campaign.error = "sending", None
            db.commit()
            log_activity("sending_started", f"{campaign.name} ({queued} queued)")
            flash(f"Sending started: {queued} emails will go out automatically in the background.", "ok")
    elif op == "pause":
        if campaign.status == "sending":
            campaign.status, campaign.error = "paused", None
            db.commit()
            log_activity("sending_paused", campaign.name)
            flash("Sending paused. Click Start sending to continue.", "ok")
    else:
        abort(404)
    return redirect(back)


# ---------------------------------------------------------------- templates

def _my_templates(db):
    """Members see their own templates; admins see everyone's (their own first)."""
    stmt = select(CampaignTemplate)
    if not g.user.is_admin:
        stmt = stmt.where(CampaignTemplate.user_id == g.user.id)
    rows = db.scalars(stmt.order_by(CampaignTemplate.name)).all()
    return sorted(rows, key=lambda t: t.user_id != g.user.id)


def _get_template(db, template_id) -> CampaignTemplate:
    t = db.get(CampaignTemplate, template_id) or abort(404)
    if not g.user.is_admin and t.user_id != g.user.id:  # members: only their own
        abort(404)
    return t


def _owner_label(db, t):
    if t.user_id == g.user.id:
        return ""
    u = db.get(User, t.user_id) if t.user_id else None
    return u.label if u else "unknown member"


@bp.get("/campaign-templates/<int:template_id>")
def template_edit(template_id):
    db = Session()
    t = _get_template(db, template_id)
    return render_template("sender/template.html", t=t, owner=_owner_label(db, t), **_editor_context(
        db, name=t.name, subject=t.subject, body=t.body, sender_id=t.sender_id, design=design.loads(t.design)))


@bp.post("/campaign-templates/<int:template_id>")
def template_save(template_id):
    db = Session()
    t = _get_template(db, template_id)
    fields = _message_fields()
    if not fields:
        return redirect(url_for("sender.template_edit", template_id=t.id))
    name, subject, body = fields
    clash = db.scalar(select(CampaignTemplate).where(CampaignTemplate.user_id == t.user_id,
                                                     CampaignTemplate.name == name, CampaignTemplate.id != t.id))
    if clash:
        flash(f"{'You already have' if t.user_id == g.user.id else 'This member already has'} "
              f"a template called {name}.", "error")
        return redirect(url_for("sender.template_edit", template_id=t.id))
    t.name, t.subject, t.body, t.sender_id = name, subject, body, _sender_id(db)
    t.design = design.dumps(design.clean(request.form))
    db.commit()
    log_activity("template_saved", name)
    flash(f"Template {name} saved.", "ok")
    return redirect(url_for("sender.campaigns"))


@bp.post("/campaign-templates/<int:template_id>/delete")
def template_delete(template_id):
    db = Session()
    t = _get_template(db, template_id)
    db.delete(t)
    db.commit()
    log_activity("template_deleted", t.name)
    flash(f"Template {t.name} deleted.", "ok")
    return redirect(url_for("sender.campaigns"))


# ---------------------------------------------------------------- senders (From accounts)
# Members see and use only their own senders; admins see all and can make senders for members.

def _my_senders(stmt):
    return stmt if g.user.is_admin else stmt.where(Sender.owner_id == g.user.id)


def usable_senders(db):
    return db.scalars(_my_senders(select(Sender)).order_by(Sender.from_name, Sender.email)).all()


def _get_sender(db, sender_id) -> Sender:
    s = db.get(Sender, sender_id) or abort(404)
    if not g.user.is_admin and s.owner_id != g.user.id:
        abort(403)
    return s


@bp.get("/senders")
def senders():
    db = Session()
    rows = db.execute(_my_senders(
        select(Sender, func.count(Campaign.id)).outerjoin(Campaign, Campaign.sender_id == Sender.id)
        .group_by(Sender.id).order_by(Sender.from_name, Sender.email)
    )).all()
    edit_id = request.args.get("edit", type=int)
    edit = _get_sender(db, edit_id) if edit_id else None
    users = {u.id: u for u in db.scalars(select(User))}
    health = {s.id: dlv.health(db, s.email, s.reply_to) for s, _ in rows}
    auth = {s.id: dlv.auth_summary(dlv.stored_auth(db, s.email, refresh_after_hours=None)) for s, _ in rows}
    return render_template("sender/senders.html", senders=rows, edit=edit, users=users, health=health, auth=auth,
                           members=[u for u in users.values() if u.active],
                           used={s.id: service.daily_used(db, s.id) for s, _ in rows},
                           brevo=service.brevo_sender_status([s for s, _ in rows]),
                           footer=service.compliance_settings()["footer"],
                           test_mode=providers.test_mode())


def _sender_form(db):
    """Read and validate the sender form. Returns (values, error)."""
    f = request.form
    owner_id = g.user.id
    if g.user.is_admin and f.get("owner_id", type=int):  # admins can make a sender for a member
        owner_id = f.get("owner_id", type=int)
    owner = db.get(User, owner_id)
    v = {
        "owner_id": owner_id,
        "from_name": f.get("from_name", "").strip()[:200],
        "email": f.get("email", "").strip().lower()[:254],
        # Replies go to the member's own email unless they choose another address.
        "reply_to": f.get("reply_to", "").strip().lower()[:254] or (owner.email if owner else None),
        "method": f.get("method") if f.get("method") in providers.METHODS else "gmail",
        "daily_limit": form_int("daily_limit", 1, 2000),
        # Google shows App Passwords as "abcd efgh ijkl mnop"; spaces don't matter.
        "app_password": "".join(f.get("app_password", "").split())[:200] or None,
        # One line, e.g. "21A Main St, Queens, NY 11373, USA" (CAN-SPAM wants a real postal address)
        "postal_address": " ".join(f.get("postal_address", "").split())[:300] or None,
    }
    if not owner or not owner.active:
        return v, "Choose an active member."
    if not v["from_name"] or not EMAIL_RE.match(v["email"]) or (v["reply_to"] and not EMAIL_RE.match(v["reply_to"])):
        return v, "Enter a name and a valid From email (and a valid Reply-To, if you set one)."
    if v["daily_limit"] is None:
        return v, "Daily limit must be between 1 and 2000."
    return v, None


def _reuse_password(db, v):
    """Admins may leave the App Password empty when the address already has one saved for someone else,
    so members can share the team Gmail without ever seeing its password."""
    if v["app_password"] or not g.user.is_admin:
        return
    other = db.scalar(select(Sender).where(Sender.email == v["email"], Sender.app_password.is_not(None)))
    if other:
        v["app_password"] = other.app_password


@bp.post("/senders")
def create_sender():
    db = Session()
    v, error = _sender_form(db)
    if error:
        flash(error, "error")
        return redirect(url_for("sender.senders"))
    _reuse_password(db, v)
    if v["method"] == "gmail" and not v["app_password"]:
        flash("Gmail senders need an App Password.", "error")
        return redirect(url_for("sender.senders"))
    existing = db.scalar(select(Sender).where(Sender.email == v["email"], Sender.owner_id == v["owner_id"]))
    owner = db.get(User, v["owner_id"])
    if existing:  # this member already has this address: update it instead of refusing
        for k, val in v.items():
            setattr(existing, k, val)
        db.commit()
        log_activity("sender_saved", f"{v['email']} for {owner.label}")
        flash(f"{owner.label} already had {v['email']} as a sender, so it was updated.", "ok")
        return redirect(url_for("sender.senders"))
    try:
        db.add(Sender(**v))
        db.commit()
    except IntegrityError:
        db.rollback()
        flash(f"{v['email']} is already a sender for {owner.label}.", "error")
        return redirect(url_for("sender.senders"))
    log_activity("sender_saved", f"{v['email']} for {owner.label}")
    flash(f"Sender {v['email']} added for {owner.label}; replies go to {v['reply_to']}. "
          "Click \"Test login\" to check the password.", "ok")
    return redirect(url_for("sender.senders"))


@bp.post("/senders/<int:sender_id>/update")
def update_sender(sender_id):
    db = Session()
    s = _get_sender(db, sender_id)
    v, error = _sender_form(db)
    if error:
        flash(error, "error")
        return redirect(url_for("sender.senders", edit=sender_id))
    if not g.user.is_admin:
        v["owner_id"] = s.owner_id
    _reuse_password(db, v)
    if not v["app_password"]:
        v.pop("app_password")  # empty field = keep the saved password
    try:
        for k, val in v.items():
            setattr(s, k, val)
        db.commit()
    except IntegrityError:
        db.rollback()
        flash(f"That member already has {v['email']} as a sender.", "error")
        return redirect(url_for("sender.senders", edit=sender_id))
    log_activity("sender_saved", s.email)
    flash(f"Sender {s.email} saved.", "ok")
    return redirect(url_for("sender.senders"))


@bp.post("/senders/<int:sender_id>/test")
def test_sender(sender_id):
    s = _get_sender(Session(), sender_id)
    if s.method != "gmail":
        flash("Test login is for Gmail senders.", "error")
    else:
        error = gmail.check_login(s)
        flash(error or f"Gmail login OK for {s.email}.", "error" if error else "ok")
    return redirect(url_for("sender.senders"))


# ---------------------------------------------------------------- sender health, tests, delivery log

@bp.get("/senders/<int:sender_id>")
def sender_detail(sender_id):
    db = Session()
    s = _get_sender(db, sender_id)
    auth = dlv.stored_auth(db, s.email)  # looked up again when older than 6 hours
    st = dlv.state(db, s.email)
    db.commit()
    tests = db.scalars(select(TestEmail).where(func.lower(TestEmail.from_email) == s.email.lower())
                       .order_by(TestEmail.id.desc()).limit(10)).all()
    events = db.scalars(select(DeliveryEvent).where(DeliveryEvent.sender_email == s.email.lower())
                        .order_by(DeliveryEvent.id.desc()).limit(100)).all()
    team_boxes = sorted(mailbox.mailboxes(db))
    reply_to = (s.reply_to or s.email).lower()
    return render_template(
        "sender/sender.html", s=s, auth=auth, auth_level=dlv.auth_summary(auth), st=st,
        health=dlv.health(db, s.email, s.reply_to), allowance=dlv.warmup_limit(db, s),
        used=service.daily_used(db, s.id), cap=dlv.hourly_cap(dlv.warmup_limit(db, s)[0]),
        tests=tests, events=events, labels=dlv.EVENT_LABELS, team_boxes=team_boxes,
        reply_readable=reply_to in team_boxes, reply_to=reply_to,
        campaigns=db.scalars(_own_campaigns(select(Campaign)).order_by(Campaign.id.desc()).limit(50)).all(),
        test_mode=providers.test_mode(), mailbox_on=mailbox.enabled(),
        auth_json={t.id: json.loads(t.auth) for t in tests if t.auth},
    )


@bp.post("/senders/<int:sender_id>/check-dns")
def sender_check_dns(sender_id):
    db = Session()
    s = _get_sender(db, sender_id)
    result = dlv.stored_auth(db, s.email, force=True)
    flash(f"DNS checked for {s.email.split('@')[-1]}: {dlv.auth_summary(result)}.", "ok")
    return redirect(url_for("sender.sender_detail", sender_id=s.id))


@bp.post("/senders/<int:sender_id>/resume")
def sender_resume(sender_id):
    db = Session()
    s = _get_sender(db, sender_id)
    dlv.resume_address(db, s.email, f"by {g.user.label}")
    db.commit()
    log_activity("sender_saved", f"resumed {s.email}")
    flash(f"{s.email} can send again.", "ok")
    return redirect(url_for("sender.sender_detail", sender_id=s.id))


@bp.post("/senders/<int:sender_id>/scan")
def sender_scan(sender_id):
    db = Session()
    s = _get_sender(db, sender_id)
    password = mailbox.mailboxes(db).get(s.email.lower())
    if not password:
        flash("This sender has no App Password, so its inbox can't be read.", "error")
    else:
        r = mailbox.scan_mailbox(db, s.email.lower(), password)
        st = dlv.state(db, s.email)
        flash(st.mailbox_error or f"Inbox checked: {r['bounces']} new bounce(s), {r['optouts']} new opt-out reply(ies).",
              "error" if st.mailbox_error else "ok")
    return redirect(url_for("sender.sender_detail", sender_id=s.id))


@bp.post("/senders/<int:sender_id>/test-email")
def sender_test_email(sender_id):
    """Send one email now (not counted in the daily limit) and, when the receiving inbox belongs to
    the team, find out whether it landed in Inbox or Spam and what SPF/DKIM/DMARC said."""
    db = Session()
    s = _get_sender(db, sender_id)
    back = redirect(url_for("sender.sender_detail", sender_id=s.id))
    to = request.form.get("to", "").strip().lower()
    if not EMAIL_RE.match(to):
        flash("Enter the address to send the test to.", "error")
        return back
    last = db.scalar(select(func.max(TestEmail.created_at)).where(func.lower(TestEmail.from_email) == s.email.lower()))
    if last and dlv._aware(last) > dlv.utcnow() - timedelta(seconds=60):
        flash("Wait a minute between test emails from the same address.", "error")
        return back
    token = secrets.token_hex(3).upper()
    campaign = None
    cid = request.form.get("campaign_id", type=int)
    if cid:
        campaign = _get_campaign(db, cid)
        text, html, unsub = service.render_email(campaign.body, campaign.design, None, None, "test",
                                                  s.from_name, s.reply_to or s.email, campaign.subject,
                                                  postal_address=s.postal_address)
        subject = f"{campaign.subject} [Test {token}]"
    else:
        text, html, unsub = service.render_email(
            "Hi,\n\nThis is a test email from Outreach, to check that sending from this address works "
            "and where it lands.\n\nThanks!", None, None, None, "test", s.from_name, s.reply_to or s.email,
            postal_address=s.postal_address)
        subject = f"Checking in [Test {token}]"
    r = providers.send(providers.Email(
        to=to, to_name=None, from_name=s.from_name, from_address=s.email, reply_to=s.reply_to, subject=subject,
        text=text, unsubscribe_url=unsub, tag="test", html=html), s)
    test = TestEmail(sender_id=s.id, from_email=s.email.lower(), to_email=to, campaign_id=cid, subject=subject,
                     message_id=r.provider_id, user_id=g.user.id)
    readable = to in mailbox.mailboxes(db)
    if not r.ok:
        test.status, test.detail = "error", r.detail or r.error
        dlv.log_event(db, "test", s.email, recipient=to, smtp_code=r.code, status_code=r.status_code,
                      detail=r.detail or r.error, action="test email not sent")
        flash(f"Test email failed: {r.error}", "error")
    elif not r.delivered:
        test.status, test.detail = "unchecked", "Test mode: printed in the terminal, not sent."
        flash("Test mode (MAIL_DRIVER=log): the test email was printed in the terminal, not sent.", "ok")
    else:
        dlv.log_event(db, "test", s.email, recipient=to, detail=subject, action="test email sent")
        if to == s.email.lower():
            test.status, test.detail = "unchecked", ("Sent to its own address: Gmail doesn't filter that, so it "
                                                     "says nothing about Spam. Send to another address.")
        elif readable and mailbox.enabled():
            test.status = "checking"
        else:
            test.status, test.detail = "unchecked", ("The app can't read that inbox. Look for it yourself; in "
                                                     "Gmail open it, then More (⋮) > Show original for SPF/DKIM/DMARC.")
        flash(f"Test email sent to {to}." + (" Checking where it landed; this page shows the result in a "
                                              "minute or two." if test.status == "checking" else ""), "ok")
    db.add(test)
    db.commit()
    if test.status == "checking":
        mailbox.watch_test(test.id)
    return back


@bp.post("/senders/<int:sender_id>/delete")
def delete_sender(sender_id):
    db = Session()
    s = _get_sender(db, sender_id)
    for c in db.scalars(select(Campaign).where(Campaign.sender_id == s.id)):
        c.sender_id = None
    db.delete(s)
    db.commit()
    log_activity("sender_deleted", s.email)
    flash(f"Sender {s.email} deleted.", "ok")
    return redirect(url_for("sender.senders"))


# ---------------------------------------------------------------- public open-tracking image (no password)

@bp.get("/o/<token>.gif")
def open_pixel(token):
    try:
        tracking.record_open(Session(), token, request.headers.get("User-Agent", ""))
    except Exception:  # never show an error inside someone's email
        log.exception("open tracking failed")
    return Response(tracking.PIXEL, mimetype="image/gif", headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0", "Pragma": "no-cache"})


# ---------------------------------------------------------------- public unsubscribe (no password)

@bp.get("/unsubscribe/<token>")
def unsubscribe_page(token):
    c = Session().scalar(select(Contact).where(Contact.unsubscribe_token == token))
    return render_template("sender/unsubscribe.html", c=c, token=token, public=True)


@bp.post("/unsubscribe/<token>")
def unsubscribe(token):
    """Button on the page (from=page) or one-click unsubscribe from mail clients (RFC 8058)."""
    db = Session()
    c = db.scalar(select(Contact).where(Contact.unsubscribe_token == token))
    if c:
        suppress_email(db, c.email, "unsubscribed")
    if request.form.get("from") == "page":
        return redirect(url_for("sender.unsubscribe_page", token=token))
    return Response(status=200)
