"""Reading the senders' own Gmail inboxes over IMAP (same App Password), strictly read-only:

  - bounce reports ("Mail Delivery Subsystem")  -> the email is marked bounced, the address opted out
  - "unsubscribe" replies (also what Gmail's own Unsubscribe button sends when UNSUBSCRIBE_BY=reply)
                                                -> the person is opted out
  - replies to campaign emails                  -> the email is marked replied (sender/tracking.py)
  - test emails sent to a team mailbox          -> did it land in Inbox or Spam, and what SPF/DKIM/DMARC said

Gmail accepts almost every email at sending time and reports a non-existent address minutes later
in such a bounce message, so without this the app would keep emailing dead addresses.
Nothing is marked read, moved or deleted. MAILBOX_CHECKS=off in .env turns the inbox scan off.
"""
import email
import imaplib
import json
import logging
import os
import re
import threading
import time
from datetime import timedelta
from email.utils import parseaddr, parsedate_to_datetime

from sqlalchemy import select

from contacts.service import is_suppressed, suppress_email
from core.db import Session
from sender import deliverability as dlv
from sender import providers, tracking
from sender.models import DeliveryEvent, EmailMessage, Sender, TestEmail

log = logging.getLogger("outreach.mailbox")
IMAP_HOST = "imap.gmail.com"
LOOKBACK_DAYS = 14
_OPTOUT_LINE = re.compile(r"^\s*(please\s+)?(unsubscribe|remove me|take me off|opt[\s-]?out|stop emailing)\b", re.I)
_lock = threading.Lock()


def enabled() -> bool:
    return os.environ.get("MAILBOX_CHECKS", "on").strip().lower() != "off"


def connect(address: str, password: str) -> imaplib.IMAP4_SSL:
    imap = imaplib.IMAP4_SSL(IMAP_HOST, 993, timeout=30)
    imap.login(address, password)
    return imap


def _q(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def spam_folder(imap) -> str | None:
    """Gmail's Spam folder, found by its \\Junk flag (the name depends on the account's language)."""
    typ, data = imap.list()
    for raw in data or []:
        line = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
        m = re.match(r'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', line)
        if m and "\\junk" in m.group("flags").lower():
            return m.group("name").strip().strip('"')
    return None


def _uids(imap, folder: str, *criteria) -> list[bytes]:
    typ, _ = imap.select(_q(folder), readonly=True)
    if typ != "OK":
        return []
    typ, data = imap.uid("SEARCH", None, *criteria)
    return data[0].split() if typ == "OK" and data and data[0] else []


def _fetch(imap, uid: bytes, what: str = "(BODY.PEEK[])") -> email.message.Message | None:
    typ, data = imap.uid("FETCH", uid, what)
    for item in data or []:
        if isinstance(item, tuple):
            return email.message_from_bytes(item[1])
    return None


def _imap_date(days_ago: int) -> str:
    return (dlv.utcnow() - timedelta(days=days_ago)).strftime("%d-%b-%Y")


def mailboxes(db) -> dict[str, str]:
    """{address: App Password} for every Gmail sender the app can log in to."""
    out = {}
    for s in db.scalars(select(Sender).where(Sender.method == "gmail", Sender.app_password.is_not(None))):
        out.setdefault(s.email.lower(), s.app_password)
    return out


# ---------------------------------------------------------------- bounces

def parse_bounce(msg) -> list[dict]:
    """Failed recipients in a bounce report: [{"email", "status", "action", "diagnostic"}]."""
    found = []
    for part in msg.walk():
        if part.get_content_type() != "message/delivery-status":
            continue
        blocks = part.get_payload()
        for b in blocks if isinstance(blocks, list) else []:
            rcpt = b.get("Final-Recipient") or b.get("Original-Recipient")
            if not rcpt:
                continue
            found.append({"email": rcpt.split(";", 1)[-1].strip().strip("<>").lower(),
                          "status": (b.get("Status") or "").strip(),
                          "action": (b.get("Action") or "").strip().lower(),
                          "diagnostic": " ".join(str(b.get("Diagnostic-Code") or "").split())})
    if not found:
        for value in msg.get_all("X-Failed-Recipients") or []:
            for a in str(value).split(","):
                if "@" in a:
                    found.append({"email": a.strip().lower(), "status": "", "action": "failed", "diagnostic": ""})
    return found


def _bounce_text(msg) -> str:
    for part in msg.walk():
        if part.get_content_type() == "text/plain":
            try:
                return " ".join((part.get_payload(decode=True) or b"").decode(errors="replace").split())[:600]
            except (LookupError, ValueError):
                return ""
    return ""


def handle_bounce(db, address: str, msg) -> int:
    """Apply one bounce report found in `address`'s inbox. Returns how many emails it marked bounced."""
    ref_base = (msg.get("Message-ID") or "").strip() or f"{msg.get('Date')}|{msg.get('Subject')}"
    marked = 0
    for b in parse_bounce(msg):
        ref = f"bounce:{ref_base}:{b['email']}"[:300]
        if db.scalar(select(DeliveryEvent.id).where(DeliveryEvent.ref == ref)):
            continue  # already handled on an earlier scan
        sent = db.scalars(select(EmailMessage).where(
            EmailMessage.to_email == b["email"], EmailMessage.status.in_(("sent", "bounced")),
            EmailMessage.sender_id.in_(dlv.same_address_ids(address))).order_by(EmailMessage.id.desc())).first()
        if not sent:
            continue  # not one of the app's emails
        hard = b["action"] == "failed" or b["status"].startswith("5")
        detail = b["diagnostic"] or _bounce_text(msg)
        code = re.match(r"smtp;\s*(\d{3})", b["diagnostic"], re.I)
        common = dict(recipient=b["email"], campaign_id=sent.campaign_id, message_id=sent.id, ref=ref,
                      status_code=b["status"] or None, smtp_code=int(code.group(1)) if code else None,
                      detail=f"Bounce report: {detail}"[:2000])
        if hard:
            sent.status = "bounced"
            sent.error = f"Bounced ({b['status'] or 'failed'}): {detail[:250]}"
            dlv.log_event(db, "bounce", address, action="email marked bounced; address opted out", **common)
            db.commit()
            suppress_email(db, b["email"], "bounced")
            marked += 1
        else:
            dlv.log_event(db, "soft_bounce", address, action="none yet: Gmail keeps retrying", **common)
            db.commit()
    if marked:
        dlv.protect_reputation(db, address)
    return marked


# ---------------------------------------------------------------- opt-out replies

def _first_lines(msg) -> str:
    """The reply's own text: the first lines before the quoted original."""
    for part in msg.walk():
        if part.get_content_type() == "text/plain":
            try:
                text = (part.get_payload(decode=True) or b"").decode(part.get_content_charset() or "utf-8",
                                                                     errors="replace")
            except LookupError:
                text = (part.get_payload(decode=True) or b"").decode(errors="replace")
            lines = []
            for line in text.splitlines():
                if line.startswith(">") or re.match(r"^\s*On .+wrote:\s*$", line) or line.strip() == "--":
                    break
                if line.strip():
                    lines.append(line.strip())
                if len(lines) >= 3:
                    break
            return "\n".join(lines)
    return ""


def is_optout(msg) -> bool:
    subject = (msg.get("Subject") or "").strip()
    if re.search(r"\bunsubscribe\b", subject, re.I):
        return True
    return any(_OPTOUT_LINE.match(line) for line in _first_lines(msg).splitlines()[:2])


def handle_reply(db, address: str, msg) -> bool:
    """Opt the sender of this reply out if it asks to stop and comes from someone the team emailed."""
    who = parseaddr(msg.get("From") or "")[1].lower()
    if not who or who == address or not is_optout(msg) or is_suppressed(db, who):
        return False
    emailed = db.scalar(select(EmailMessage.id).where(EmailMessage.to_email == who,
                                                      EmailMessage.status.in_(("sent", "bounced"))))
    if not emailed:
        return False
    suppress_email(db, who, "unsubscribed")
    dlv.log_event(db, "optout_reply", address, recipient=who, detail=f"Reply: {(msg.get('Subject') or '')[:200]}",
                  action="opted out", ref=f"optout:{(msg.get('Message-ID') or '').strip()}"[:300])
    db.commit()
    return True


# ---------------------------------------------------------------- replies

MAX_REPLY_SCAN = 500  # newest emails looked at per inbox and scan
_REPLY_FIELDS = "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE IN-REPLY-TO REFERENCES AUTO-SUBMITTED " \
                "X-AUTOREPLY X-AUTORESPOND PRECEDENCE)])"
_AUTO_SUBJECT = re.compile(r"^(automatic reply|auto[- ]?reply|out of (the )?office|autoreply|"
                           r"delivery status notification|undeliverable|returned mail)", re.I)


def is_auto_reply(h) -> bool:
    """Out-of-office and other machine-written answers don't count as replies."""
    if (h.get("Auto-Submitted") or "no").strip().lower() != "no":
        return True
    if h.get("X-Autoreply") or h.get("X-Autorespond"):
        return True
    if (h.get("Precedence") or "").strip().lower() in ("auto_reply", "bulk", "junk", "list"):
        return True
    return bool(_AUTO_SUBJECT.match((h.get("Subject") or "").strip()))


def handle_incoming(db, address: str, h) -> bool:
    """Mark the campaign email this incoming email answers as replied. True if one was newly marked."""
    who = parseaddr(h.get("From") or "")[1].lower()
    if not who or who == address or who.split("@")[0] in ("mailer-daemon", "postmaster") or is_auto_reply(h):
        return False
    sent = tracking.find_replied(db, dlv.same_address_ids(address), who, tracking.referenced_ids(h))
    if sent is None:
        return False
    try:
        when = parsedate_to_datetime(h.get("Date")) if h.get("Date") else None
    except (TypeError, ValueError):
        when = None
    if tracking.mark_replied(sent, when):
        db.commit()
        return True
    return False


def scan_replies(imap, db, address: str, since: str) -> int:
    uids = _uids(imap, "INBOX", "SINCE", since)[-MAX_REPLY_SCAN:]
    found = 0
    for i in range(0, len(uids), 100):
        typ, data = imap.uid("FETCH", b",".join(uids[i:i + 100]), _REPLY_FIELDS)
        for item in data or []:
            if isinstance(item, tuple) and handle_incoming(db, address, email.message_from_bytes(item[1])):
                found += 1
    return found


# ---------------------------------------------------------------- scanning

def scan_mailbox(db, address: str, password: str) -> dict:
    """Look through one inbox (read-only). Returns {"bounces": n, "optouts": n, "replies": n}."""
    result = {"bounces": 0, "optouts": 0, "replies": 0}
    st = dlv.state(db, address)
    try:
        imap = connect(address, password)
    except (imaplib.IMAP4.error, OSError) as e:
        st.mailbox_error = (f"Couldn't read this inbox ({e}). Bounces and opt-out replies aren't picked up. "
                            "For Google Workspace, IMAP must be allowed in the Admin console.")
        st.mailbox_checked_at = dlv.utcnow()
        db.commit()
        return result
    try:
        since = _imap_date(LOOKBACK_DAYS)
        for uid in _uids(imap, "INBOX", "SINCE", since, "OR", "FROM", "mailer-daemon", "FROM", "postmaster"):
            msg = _fetch(imap, uid)
            if msg:
                result["bounces"] += handle_bounce(db, address, msg)
        for uid in _uids(imap, "INBOX", "SINCE", since, "OR", "SUBJECT", "unsubscribe",
                         "OR", "BODY", "unsubscribe", "OR", "BODY", "remove me", "BODY", "opt out"):
            msg = _fetch(imap, uid)
            if msg and handle_reply(db, address, msg):
                result["optouts"] += 1
        result["replies"] = scan_replies(imap, db, address, since)
        st.mailbox_error = None
    except (imaplib.IMAP4.error, OSError) as e:
        st.mailbox_error = f"Inbox check stopped early: {e}"
    finally:
        try:
            imap.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    st.mailbox_checked_at = dlv.utcnow()
    db.commit()
    if any(result.values()):
        log.info("inbox %s: %d bounces, %d opt-out replies, %d new replies", address, result["bounces"],
                 result["optouts"], result["replies"])
    return result


def scan_all() -> None:
    if not _lock.acquire(blocking=False):
        return
    db = Session()
    try:
        for address, password in mailboxes(db).items():
            scan_mailbox(db, address, password)
    finally:
        db.close()
        Session.remove()
        _lock.release()


# ---------------------------------------------------------------- test emails: where did it land?

def parse_auth_results(value: str) -> dict:
    """{"spf": "pass", "dkim": "pass", "dmarc": "pass"} from an Authentication-Results header."""
    out = {}
    for key in ("spf", "dkim", "dmarc"):
        m = re.search(rf"\b{key}=(\w+)", value or "", re.I)
        if m:
            out[key] = m.group(1).lower()
    return out


def check_placement(db, test: TestEmail, password: str) -> None:
    """Find the test email in the receiving mailbox: Inbox (which tab) or Spam."""
    imap = connect(test.to_email, password)
    try:
        token = re.search(r"\[Test ([A-Z0-9]+)\]", test.subject)
        crit = ("SUBJECT", token.group(1)) if token else ("HEADER", "Message-ID", test.message_id or "")
        found_in, uid = None, None
        for label, folder in (("inbox", "INBOX"), ("spam", spam_folder(imap))):
            if folder:
                hits = _uids(imap, folder, *crit)
                if hits:
                    found_in, uid = label, hits[-1]
                    break
        if not found_in:
            test.status, test.detail = "not_found", "Not in the Inbox or Spam yet."
            return
        head = _fetch(imap, uid, "(BODY.PEEK[HEADER])")
        auth = parse_auth_results(" ".join(head.get_all("Authentication-Results") or [])) if head else {}
        test.auth = json.dumps(auth) if auth else None
        test.status = found_in
        test.placement = "Spam" if found_in == "spam" else "Inbox"
        if found_in == "inbox":
            for tab in ("promotions", "updates", "social", "forums"):
                try:
                    if _uids(imap, "INBOX", "X-GM-RAW", f'"category:{tab}"', *crit):
                        test.placement = f"Inbox · {tab.capitalize()} tab"
                        break
                except imaplib.IMAP4.error:
                    break
            else:
                test.placement = "Inbox · Primary"
        bad = [k.upper() for k, v in auth.items() if v != "pass"]
        test.detail = (f"{', '.join(bad)} did not pass." if bad else
                       "SPF, DKIM and DMARC passed." if len(auth) == 3 else
                       "Gmail didn't add authentication results (sending to your own address skips the checks).")
    finally:
        test.checked_at = dlv.utcnow()
        db.commit()
        try:
            imap.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


def watch_test(test_id: int, tries: int = 8, wait: float = 20) -> None:
    """In the background: look for the test email a few times (delivery can take a minute)."""
    def run():
        for _ in range(tries):
            time.sleep(wait)
            db = Session()
            try:
                test = db.get(TestEmail, test_id)
                password = mailboxes(db).get(test.to_email.lower()) if test else None
                if not test or not password:
                    return
                try:
                    check_placement(db, test, password)
                except (imaplib.IMAP4.error, OSError) as e:
                    test.status, test.detail, test.checked_at = "error", f"Couldn't read {test.to_email}: {e}", dlv.utcnow()
                    db.commit()
                    return
                if test.status in ("inbox", "spam"):
                    return
                test.status = "checking"
                db.commit()
            finally:
                db.close()
                Session.remove()
        db = Session()
        try:
            test = db.get(TestEmail, test_id)
            if test and test.status == "checking":
                test.status, test.detail = "not_found", "Didn't arrive within a few minutes (look in the mailbox yourself)."
                db.commit()
        finally:
            db.close()
            Session.remove()

    threading.Thread(target=run, name=f"test-email-{test_id}", daemon=True).start()


def start_worker():
    """Scan every sender inbox every MAILBOX_CHECK_MINUTES (default 15) while really sending."""
    def loop():
        time.sleep(30)
        while True:
            try:
                if enabled() and not providers.test_mode():
                    scan_all()
            except Exception:
                log.exception("mailbox worker error")
            time.sleep(60 * max(5, int(os.environ.get("MAILBOX_CHECK_MINUTES") or 15)))

    threading.Thread(target=loop, name="mailbox-worker", daemon=True).start()


def can_read(db, address: str) -> bool:
    return address.lower() in mailboxes(db)

