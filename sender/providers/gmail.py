"""Gmail / Google Workspace over SMTP, logging in with a Google App Password.

Every failure comes back with its SMTP code, enhanced status code and a kind (see
deliverability.classify_smtp), so the worker can react: a bounce opts the address out, Gmail's
sending limit pauses the address for a day, a spam rejection pauses it until someone looks.
"""
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from sender.deliverability import classify_smtp
from sender.providers.base import Email, SendResult, unsubscribe_headers

HOST, PORT = "smtp.gmail.com", 587
AUTH_HELP = ("Gmail refused the login. Use a Google App Password (not your normal password): "
             "Google Account > Security > 2-Step Verification must be on, then create one at "
             "myaccount.google.com/apppasswords.")


def _login(sender) -> smtplib.SMTP:
    if not sender.app_password:
        raise smtplib.SMTPAuthenticationError(535, b"No App Password saved for this sender.")
    smtp = smtplib.SMTP(HOST, PORT, timeout=30)
    smtp.starttls(context=ssl.create_default_context())
    smtp.login(sender.email, sender.app_password)
    return smtp


def check_login(sender) -> str | None:
    """Try to log in. Returns None if OK, else a readable error."""
    try:
        _login(sender).quit()
        return None
    except smtplib.SMTPAuthenticationError:
        return AUTH_HELP
    except (smtplib.SMTPException, OSError) as e:
        return f"Could not connect to Gmail: {e}"


def build_message(m: Email) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((m.from_name, m.from_address))
    msg["To"] = formataddr((m.to_name, m.to)) if m.to_name else m.to
    msg["Subject"] = m.subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=m.from_address.split("@")[-1])
    if m.reply_to:
        msg["Reply-To"] = m.reply_to
    for k, v in unsubscribe_headers(m.unsubscribe_url).items():
        msg[k] = v
    msg.set_content(m.text)
    if m.html:
        msg.add_alternative(m.html, subtype="html")
    return msg


def _text(raw) -> str:
    return raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)


def _failure(code: int | None, text: str, stage: str) -> SendResult:
    """Turn an SMTP error into a SendResult the worker knows how to handle."""
    kind, status = classify_smtp(code, text)
    detail = f"{stage}: {code or ''} {text}".strip()
    short = " ".join(text.split())[:250]
    if stage == "recipient" and kind not in ("temporary", "limit", "auth"):
        kind = "bounce" if kind == "bounce" else "failed"  # a problem with this one address only
    messages = {
        "auth": AUTH_HELP,
        "bounce": f"Address doesn't exist ({code} {status or ''}): {short}",
        "failed": f"Address refused ({code} {status or ''}): {short}",
        "limit": f"Gmail's sending limit was reached for this account ({code} {status or ''}): {short}",
        "rejected_spam": f"Gmail refused the email as spam / against policy ({code} {status or ''}): {short}",
        "temporary": f"Gmail asked to try again later ({code} {status or ''}): {short}",
    }
    return SendResult(ok=False, error=messages.get(kind, f"Gmail said ({code} {status or ''}): {short}"),
                      pause=kind in ("auth", "limit", "rejected_spam", "temporary", "smtp_error"),
                      code=code, status_code=status, kind=kind, detail=detail)


def send(m: Email, sender) -> SendResult:
    msg = build_message(m)
    try:
        smtp = _login(sender)
        try:
            smtp.send_message(msg)
        finally:
            try:
                smtp.quit()
            except smtplib.SMTPException:
                pass
    except smtplib.SMTPAuthenticationError as e:
        return SendResult(ok=False, error=AUTH_HELP, pause=True, code=e.smtp_code, kind="auth",
                          detail=f"login: {e.smtp_code} {_text(e.smtp_error)}")
    except smtplib.SMTPRecipientsRefused as e:
        code, text = next(iter(e.recipients.values()))
        return _failure(code, _text(text), "recipient")
    except smtplib.SMTPSenderRefused as e:
        return _failure(e.smtp_code, _text(e.smtp_error), "sender")
    except smtplib.SMTPDataError as e:  # refused after reading the message: content, spam, limits
        return _failure(e.smtp_code, _text(e.smtp_error), "message")
    except smtplib.SMTPResponseException as e:
        return _failure(e.smtp_code, _text(e.smtp_error), "smtp")
    except (smtplib.SMTPException, OSError) as e:
        return SendResult(ok=False, error=f"Could not reach Gmail: {e}", pause=True, kind="network",
                          detail=f"connection: {e.__class__.__name__}: {e}")
    return SendResult(ok=True, delivered=True, provider_id=msg["Message-ID"])
