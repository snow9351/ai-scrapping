"""Background fetch worker: one ContactOut page per step, for the running fetch job that waited longest."""
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import select

from contacts.service import save_contacts
from core.db import Session
from fetcher.contactout import ContactOutError, search_people
from fetcher.models import FetchJob, SearchRun

log = logging.getLogger("outreach.fetcher")
_lock = threading.Lock()


def run_fetch_step() -> bool:
    """Fetch ONE page for the running job that waited longest. Returns False if idle."""
    if not _lock.acquire(blocking=False):
        return True
    db = Session()
    try:
        job = db.scalars(
            select(FetchJob).where(FetchJob.status == "running")
            .order_by(FetchJob.last_run_at.is_not(None), FetchJob.last_run_at)
        ).first()
        if not job:
            return False
        _step(db, job)
        return True
    finally:
        db.close()
        Session.remove()
        _lock.release()


def _step(db, job: FetchJob):
    last_page = -(-job.total_results // job.page_size) if job.total_results is not None else None
    if job.pages_done >= job.max_pages or (last_page is not None and job.next_page > last_page):
        job.status = "done"
        db.commit()
        return

    filters = json.loads(job.filters)
    params = json.dumps({"job": job.name, "page": job.next_page, **filters})
    try:
        res = search_people(filters, job.next_page, job.page_size)
        saved = save_contacts(db, res["contacts"], "contactout", job.id, added_by=job.user_id)
        db.add(SearchRun(params=params, profiles=res["profile_count"],
                         emails_found=len(res["contacts"]), added=saved["added"]))
        db.refresh(job)
        if job.status != "running":  # paused/stopped by a user while we were fetching
            db.commit()
            return
        total = res["total_results"] if res["total_results"] is not None else job.total_results
        job.pages_done += 1
        job.profiles += res["profile_count"]
        job.emails_found += len(res["contacts"])
        job.added += saved["added"]
        job.total_results = total
        job.error = None
        job.last_run_at = datetime.now(timezone.utc)
        no_more = res["profile_count"] == 0 or (total is not None and job.next_page * job.page_size >= total)
        job.next_page += 1
        if no_more or job.pages_done >= job.max_pages:
            job.status = "done"
        db.commit()
        log.info("fetch job %s: page %s done (+%s new)", job.id, job.next_page - 1, saved["added"])
    except ContactOutError as e:
        db.rollback()
        db.add(SearchRun(params=params, error=str(e)))
        job.error = str(e)
        job.last_run_at = datetime.now(timezone.utc)
        # 429: stay running and retry later. 401/403 (bad key / no credits): pause.
        job.status = "running" if e.status == 429 else "paused" if e.status in (401, 403) else "failed"
        db.commit()
        log.warning("fetch job %s: %s", job.id, e)


def start_worker():
    """Background thread: one fetch step every FETCH_INTERVAL_SECONDS."""
    seconds = max(5, int(os.environ.get("FETCH_INTERVAL_SECONDS") or 10))

    def loop():
        while True:
            try:
                run_fetch_step()
            except Exception:  # keep the worker alive no matter what
                log.exception("fetch worker error")
            time.sleep(seconds)

    threading.Thread(target=loop, name="fetch-worker", daemon=True).start()
    log.info("fetch worker started, checking every %ss", seconds)
