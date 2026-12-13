"""Scraper page (/scraper) and fetch-job controls (/fetch-jobs ...)."""
import json

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import select

from core.db import Session
from core.web import form_int, form_list
from fetcher import contactout
from fetcher.models import FetchJob, SearchRun
from team.auth import require_admin
from team.models import User
from team.service import current_user_id, log_activity

bp = Blueprint("fetcher", __name__)
bp.before_request(require_admin)  # Scraper is for admins only


@bp.get("/scraper")
def scraper():
    db = Session()
    usage, usage_error = None, ""
    try:
        usage = contactout.get_usage()
    except contactout.ContactOutError as e:
        usage_error = str(e)
    jobs = db.scalars(select(FetchJob).order_by(FetchJob.id.desc()).limit(20)).all()
    return render_template(
        "fetcher/scraper.html",
        usage=usage, usage_error=usage_error, jobs=jobs,
        any_running=any(j.status == "running" for j in jobs),
        users={u.id: u for u in db.scalars(select(User))},
        runs=db.scalars(select(SearchRun).order_by(SearchRun.id.desc()).limit(5)).all(),
        seniorities=contactout.SENIORITIES, job_functions=contactout.JOB_FUNCTIONS,
        company_sizes=contactout.COMPANY_SIZES,
    )


@bp.post("/fetch-jobs")
def start_fetch():
    page_size, max_pages = form_int("page_size", 1, 25), form_int("max_pages", 1, 500)
    if page_size is None or max_pages is None:
        flash("Profiles per page must be 1–25 and max pages 1–500.", "error")
        return redirect(url_for("fetcher.scraper"))
    allowed_sizes = {v for v, _ in contactout.COMPANY_SIZES}
    filters = {
        "job_titles": form_list("job_titles")[:50],
        "locations": form_list("locations")[:50] or ["United States"],
        "industries": form_list("industries")[:50],
        "seniority": [s for s in request.form.getlist("seniority") if s in contactout.SENIORITIES],
        "job_functions": [s for s in request.form.getlist("job_functions") if s in contactout.JOB_FUNCTIONS],
        "company_sizes": [s for s in request.form.getlist("company_sizes") if s in allowed_sizes],
        "keyword": request.form.get("keyword", "").strip()[:200] or None,
        "include_related_titles": request.form.get("include_related_titles") == "on",
        "gmail_only": request.form.get("gmail_only") == "on",
    }
    if not (filters["job_titles"] or filters["industries"] or filters["keyword"] or filters["job_functions"]):
        flash("Enter at least a job title, industry, job function or keyword.", "error")
        return redirect(url_for("fetcher.scraper"))

    name = request.form.get("name", "").strip()[:100] or ", ".join(filters["job_titles"]) or filters["keyword"] or "Fetch"
    db = Session()
    db.add(FetchJob(name=name, filters=json.dumps(filters), page_size=page_size, max_pages=max_pages,
                    user_id=current_user_id()))
    db.commit()
    log_activity("fetch_started", f"{name} ({page_size} × {max_pages} pages)")
    flash("Fetch started. It runs in the background; this page refreshes every 10 seconds.", "ok")
    return redirect(url_for("fetcher.scraper"))


JOB_OPS = {
    "pause": (["running"], "paused", "Fetch paused."),
    "resume": (["paused", "failed"], "running", "Fetch resumed."),
    "stop": (["running", "paused", "failed"], "stopped", "Fetch stopped."),
}


@bp.post("/fetch-jobs/<int:job_id>/<op>")
def change_job(job_id, op):
    if op not in JOB_OPS:
        abort(404)
    allowed, new_status, msg = JOB_OPS[op]
    db = Session()
    job = db.get(FetchJob, job_id)
    if job and job.status in allowed:
        job.status, job.error = new_status, None
        db.commit()
        log_activity("fetch_changed", f"{op}: {job.name}")
        flash(msg, "ok")
    else:
        flash("That fetch can't be changed right now.", "error")
    return redirect(url_for("fetcher.scraper"))
