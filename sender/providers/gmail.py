"""Gmail / Google Workspace over SMTP, logging in with a Google App Password."""
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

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


def send(m: Email, sender) -> SendResult:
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
    try:
        smtp = _login(sender)
        try:
            smtp.send_message(msg)
        finally:
            try:
                smtp.quit()
            except smtplib.SMTPException:
                pass
    except smtplib.SMTPAuthenticationError:
        return SendResult(ok=False, error=AUTH_HELP, pause=True)
    except smtplib.SMTPRecipientsRefused as e:
        code, text = next(iter(e.recipients.values()))
        return SendResult(ok=False, error=f"Address refused ({code}): {text.decode(errors='replace')[:200]}")
    except smtplib.SMTPResponseException as e:
        text = e.smtp_error.decode(errors="replace") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
        # e.g. 550 5.4.5 "Daily user sending limit exceeded", 421 "try again later"
        return SendResult(ok=False, error=f"Gmail said ({e.smtp_code}): {text[:250]}", pause=True)
    except (smtplib.SMTPException, OSError) as e:
        return SendResult(ok=False, error=f"Could not reach Gmail: {e}", pause=True)
    return SendResult(ok=True, delivered=True, provider_id=msg["Message-ID"])
