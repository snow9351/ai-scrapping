"""Email providers.

MAIL_DRIVER in .env:  log  = test mode, nothing is sent (emails are printed in the terminal)
                      live = really send. Each sender's "method" decides how (see METHODS).

To add a provider (Amazon SES, Mailgun, Outlook SMTP...): create a module here with
send(m: Email, sender) -> SendResult that also sends unsubscribe_headers(), and add it to METHODS.
Return pause=True for account-level problems so the campaign pauses instead of failing every email.
"""
import os

from sender.providers import brevo, gmail, log
from sender.providers.base import Email, SendResult  # noqa: F401  (re-exported)

METHODS = {"gmail": gmail.send, "brevo": brevo.send}


def test_mode() -> bool:
    return (os.environ.get("MAIL_DRIVER", "log") or "log").strip().lower() == "log"


def driver_name() -> str:
    return "log" if test_mode() else "live"


def send(m: Email, sender) -> SendResult:
    if test_mode():
        return log.send(m, sender)
    method = METHODS.get(sender.method)
    if not method:
        return SendResult(ok=False, error=f'Unknown send method "{sender.method}".', pause=True)
    return method(m, sender)
