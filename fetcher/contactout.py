"""ContactOut API client. Docs: https://api.contactout.com/"""
import os
import re

import requests

BASE_URL = "https://api.contactout.com"
GMAIL_RE = re.compile(r"^[a-z0-9._%+-]+@(gmail\.com|googlemail\.com)$", re.I)

# Accepted filter values, from ContactOut's API docs.
SENIORITIES = ["owner / founder", "cxo", "partner", "vp", "head", "director", "manager", "senior", "entry", "intern"]
JOB_FUNCTIONS = [
    "accounting", "administrative", "arts and design", "business development", "community and social services",
    "consulting", "customer success and support", "education", "engineering", "entrepreneurship", "finance",
    "healthcare services", "human resources", "information technology", "leadership", "legal", "marketing",
    "media and communication", "military and protective services", "operations", "product management",
    "program and project management", "purchasing", "quality assurance", "real estate", "research", "sales",
]
COMPANY_SIZES = [
    ("1_10", "1–10"), ("11_50", "11–50"), ("51_200", "51–200"), ("201_500", "201–500"),
    ("501_1000", "501–1,000"), ("1001_5000", "1,001–5,000"), ("5001_10000", "5,001–10,000"), ("10001", "10,001+"),
]

HINTS = {
    401: "API key rejected. Check CONTACTOUT_API_KEY in .env.",
    403: "Out of credits, or your plan has no access to this endpoint.",
    429: "Rate limited by ContactOut. It will retry shortly.",
}


class ContactOutError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _request(method: str, path: str, **kwargs) -> dict:
    key = os.environ.get("CONTACTOUT_API_KEY", "").strip().strip('"').strip("'")
    if not key:
        raise ContactOutError(0, "CONTACTOUT_API_KEY is not set in .env")
    try:
        r = requests.request(
            method, BASE_URL + path, timeout=60,
            headers={"token": key, "Content-Type": "application/json", "Accept": "application/json"},
            **kwargs,
        )
    except requests.RequestException as e:
        raise ContactOutError(0, f"Could not reach ContactOut ({e.__class__.__name__})") from e
    if r.status_code >= 400:
        hint = HINTS.get(r.status_code, "ContactOut API error")
        raise ContactOutError(r.status_code, f"{hint} ({r.status_code}: {r.text[:300]})")
    data = r.json()
    # Demo/limited keys get ContactOut's documentation sample instead of real data.
    # Treat that as an error so fake people are never saved and the fetch pauses.
    message = str(data.get("message") or "")
    if "sample response" in message.lower():
        raise ContactOutError(403, "This API key only gets ContactOut's SAMPLE data, not real results. "
                                   f"ContactOut says: {message[:200]}")
    return data


def get_usage() -> dict:
    """Remaining credits for the current month."""
    return _request("GET", "/v1/stats")


def _s(v):
    return v.strip() if isinstance(v, str) and v.strip() else None


def _pick_email(profile: dict, gmail_only: bool) -> str | None:
    """ONE email per person (so nobody is saved or emailed twice).

    Preference: Gmail > other personal email > (if not Gmail-only) any other email.
    """
    info = profile.get("contact_info") or {}

    def clean(values):
        return [e.strip().lower() for e in (values or []) if isinstance(e, str) and "@" in e]

    personal = clean(info.get("personal_emails"))
    everything = personal + clean(info.get("emails"))
    gmail = [e for e in everything if GMAIL_RE.match(e)]
    if gmail:
        return gmail[0]
    if gmail_only:
        return None
    return (personal or everything or [None])[0]


def search_people(filters: dict, page: int, page_size: int) -> dict:
    """Fetch one page of matching people, with full work history and education.

    Uses credits: one search credit per profile returned, plus one per revealed email.
    Returns {"profile_count", "total_results", "contacts": [dict, ...]}.
    """
    body = {
        "page": page,
        "page_size": page_size,
        "location": filters.get("locations") or ["United States"],
        "reveal_info": True,
        "data_types": ["personal_email"],
        "detailed_experience": True,
        "detailed_education": True,
    }
    mapping = {"job_titles": "job_title", "industries": "industry", "seniority": "seniority",
               "job_functions": "job_function", "company_sizes": "company_size"}
    for ours, theirs in mapping.items():
        if filters.get(ours):
            body[theirs] = filters[ours]
    if filters.get("keyword"):
        body["keyword"] = filters["keyword"]
    if filters.get("include_related_titles"):
        body["include_related_job_titles"] = True

    data = _request("POST", "/v1/people/search", json=body)
    profiles = data.get("profiles") or {}
    entries = (list(profiles.items()) if isinstance(profiles, dict)
               else [(p.get("linkedin_url") or p.get("url") or "", p) for p in profiles])

    contacts = []
    for url, p in entries:
        company = p.get("company")
        company = _s(company.get("name")) if isinstance(company, dict) else _s(company)
        email = _pick_email(p, filters.get("gmail_only", True))
        if email:
            contacts.append({
                "email": email,
                "full_name": _s(p.get("full_name")),
                "title": _s(p.get("title")),
                "company": company,
                "location": _s(p.get("location")),
                "linkedin_url": url or None,
                "phone": next((_s(x) for x in ((p.get("contact_info") or {}).get("phones") or [])
                              if _s(x)), None),  # only if ContactOut included one
                "headline": _s(p.get("headline")),
                "industry": _s(p.get("industry")),
                "seniority": _s(p.get("seniority")),
                "job_function": _s(p.get("job_function")),
                "summary": _s(p.get("summary")),
                "picture_url": _s(p.get("profile_picture_url")),
                "skills": p.get("skills"),
                "experience": p.get("experience"),
                "education": p.get("education"),
                "profile": p,
            })
    return {
        "profile_count": len(entries),
        "total_results": (data.get("metadata") or {}).get("total_results"),
        "contacts": contacts,
    }
