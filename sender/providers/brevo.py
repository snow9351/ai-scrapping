"""Brevo transactional email API. Needs BREVO_API_KEY in .env and a sender verified in Brevo."""
import os

import requests

from sender.providers.base import Email, SendResult, unsubscribe_headers

BASE_URL = "https://api.brevo.com/v3"


def _headers() -> dict:
    key = os.environ.get("BREVO_API_KEY", "").strip()
    if not key:
        raise ValueError("Set BREVO_API_KEY in .env (Brevo > SMTP & API > API keys).")
    return {"api-key": key, "accept": "application/json"}


def _error(r: requests.Response) -> str:
    try:
        msg = r.json().get("message") or r.text
    except ValueError:
        msg = r.text
    return f"Brevo {r.status_code}: {str(msg)[:300]}"


def send(m: Email, sender=None) -> SendResult:
    payload = {
        "sender": {"name": m.from_name, "email": m.from_address},
        "to": [{"email": m.to, **({"name": m.to_name} if m.to_name else {})}],
        "subject": m.subject,
        "textContent": m.text,
        **({"htmlContent": m.html} if m.html else {}),
        "headers": unsubscribe_headers(m.unsubscribe_url),
    }
    if m.reply_to:
        payload["replyTo"] = {"email": m.reply_to, "name": m.from_name}
    if m.tag:
        payload["tags"] = [m.tag]
    try:
        r = requests.post(f"{BASE_URL}/smtp/email", json=payload, headers=_headers(), timeout=30)
    except ValueError as e:
        return SendResult(ok=False, error=str(e), pause=True)
    except requests.RequestException as e:
        return SendResult(ok=False, error=f"Could not reach Brevo: {e}", pause=True)
    if r.status_code in (200, 201, 202):
        return SendResult(ok=True, delivered=True, provider_id=(r.json() or {}).get("messageId"))
    error = _error(r)
    # 401/403 (bad key, account not activated), 429 (rate limit), invalid sender: account-level.
    account_problem = r.status_code in (401, 402, 403, 429) or r.status_code >= 500 or "sender" in error.lower()
    return SendResult(ok=False, error=error, pause=account_problem)


def list_senders() -> list[dict]:
    """Sender addresses set up in your Brevo account: [{email, name, active}]."""
    r = requests.get(f"{BASE_URL}/senders", headers=_headers(), timeout=20)
    if r.status_code != 200:
        raise ValueError(_error(r))
    return r.json().get("senders") or []
