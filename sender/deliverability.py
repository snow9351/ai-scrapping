"""Deliverability: what keeps emails out of Spam as far as this app can influence it.

Nothing here can guarantee the Inbox: Gmail decides that from the sender's reputation, the content
and how recipients react. What the app does:
  - checks SPF / DKIM / DMARC for the sender's domain (DNS) and, through test emails, what Gmail saw
  - classifies every SMTP error, logs it in full and reacts (bounce -> opt out, limit -> pause the address)
  - warms new addresses up slowly and spreads each day's emails over several hours
  - refuses recipients whose domain has no mail server (they would bounce)
  - keeps per-address health numbers (bounces, opt-outs, errors, test results) and pauses bad ones
  - warns about content that looks like bulk marketing
"""
import json
import logging
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone

import dns.exception
import dns.resolver
from sqlalchemy import func, select

from contacts.models import Suppression
from sender import design as design_mod
from sender.models import DeliveryEvent, EmailMessage, Sender, SenderState, TestEmail

log = logging.getLogger("outreach.deliverability")

PERSONAL_GMAIL = ("gmail.com", "googlemail.com")
BOUNCE_WATCH = 0.02          # 2 % hard bounces: warn
BOUNCE_PAUSE = 0.05          # 5 % hard bounces (with at least BOUNCE_MIN_SENT sent in 7 days): pause the address
BOUNCE_MIN_SENT = 20
OPTOUT_WATCH = 0.02          # 2 % opt-outs: warn

EVENT_LABELS = {
    "smtp_error": "SMTP error",
    "bounce": "Bounced (address doesn't exist)",
    "soft_bounce": "Delivery delayed",
    "invalid_domain": "No mail server",
    "rejected_spam": "Rejected as spam / policy",
    "limit": "Gmail sending limit",
    "auth": "Login refused",
    "temporary": "Temporary error",
    "network": "Connection problem",
    "optout_reply": "Opted out by reply",
    "paused": "Address paused",
    "resumed": "Address resumed",
    "test": "Test email",
    "mailbox": "Mailbox check",
}

ACTIVE_STATUSES = ("sent", "logged", "bounced")  # emails that count toward an address's daily use


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(t: datetime | None) -> datetime | None:
    return t if t is None or t.tzinfo else t.replace(tzinfo=timezone.utc)


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name) or default))
    except ValueError:
        return default


# ---------------------------------------------------------------- SMTP errors

_ENHANCED = re.compile(r"\b([245]\.\d{1,3}\.\d{1,3})\b")


def classify_smtp(code: int | None, text: str) -> tuple[str, str | None]:
    """(kind, enhanced status code) for a Gmail SMTP error.
    kind: bounce | limit | rejected_spam | auth | temporary | smtp_error"""
    m = _ENHANCED.search(text or "")
    status = m.group(1) if m else None
    low = (text or "").lower()
    if code in (530, 534, 535) or (status or "").startswith("5.7.8") or "username and password not accepted" in low:
        return "auth", status
    if status == "5.4.5" or "sending limit" in low or "daily user sending" in low or "quota" in low:
        return "limit", status
    if status in ("5.1.1", "5.1.2", "5.1.3", "5.1.10", "5.2.1") or "does not exist" in low \
            or "no such user" in low or "user unknown" in low:
        return "bounce", status
    if status and status.startswith("5.7") or "spam" in low or "unsolicited" in low or "blocked" in low:
        return "rejected_spam", status
    if (code and 400 <= code < 500) or (status or "").startswith("4."):
        return "temporary", status
    return "smtp_error", status


def log_event(db, kind: str, sender_email: str | None = None, **kw) -> DeliveryEvent:
    """Add one line to the delivery log (the caller commits)."""
    ev = DeliveryEvent(kind=kind, sender_email=(sender_email or "").lower() or None, **kw)
    db.add(ev)
    log.info("delivery event %s %s %s %s", kind, sender_email or "", kw.get("recipient") or "",
             (kw.get("detail") or "")[:200])
    return ev


# ---------------------------------------------------------------- pausing an address

def state(db, address: str) -> SenderState:
    address = address.lower()
    st = db.get(SenderState, address)
    if not st:
        st = SenderState(email=address)
        db.add(st)
        db.flush()
    return st


def pause_address(db, address: str, reason: str, minutes: int | None = None):
    """Stop every campaign sending from this address: for `minutes`, or until someone resumes it."""
    st = state(db, address)
    st.pause_reason = reason
    st.paused_until = utcnow() + timedelta(minutes=minutes) if minutes else None
    log_event(db, "paused", address, detail=reason,
              action=f"paused for {minutes} minutes" if minutes else "paused until resumed")


def resume_address(db, address: str, who: str = ""):
    st = state(db, address)
    if st.pause_reason:
        log_event(db, "resumed", address, detail=f"was: {st.pause_reason}", action=f"resumed {who}".strip())
    st.pause_reason, st.paused_until = None, None


def pause_reason(db, address: str) -> str | None:
    """Why this address may not send right now, or None. Timed pauses end by themselves."""
    st = db.get(SenderState, address.lower())
    if not st or not st.pause_reason:
        return None
    until = _aware(st.paused_until)
    if until and until <= utcnow():
        st.pause_reason, st.paused_until = None, None
        db.commit()
        return None
    when = f" Sending resumes automatically at {until.astimezone():%H:%M}." if until else \
        " Fix the cause, then click Resume on the Senders page."
    return st.pause_reason + when


# ---------------------------------------------------------------- sending pace

def same_address_ids(address: str):
    return select(Sender.id).where(func.lower(Sender.email) == address.lower())


def warmup_limit(db, sender: Sender) -> tuple[int, str | None]:
    """Today's allowance for this address. A new address starts at WARMUP_START emails a day and
    gets WARMUP_STEP more each day since its first real email, up to the sender's daily limit."""
    start, step = _env_int("WARMUP_START", 10), _env_int("WARMUP_STEP", 5)
    if not start:
        return sender.daily_limit, None
    first = _aware(db.scalar(select(func.min(EmailMessage.sent_at)).where(
        EmailMessage.sender_id.in_(same_address_ids(sender.email)), EmailMessage.status.in_(("sent", "bounced")))))
    days = (utcnow() - first).days if first else 0
    allowed = start + step * days
    if allowed >= sender.daily_limit:
        return sender.daily_limit, None
    return allowed, f"warming up: day {days + 1}, {allowed} emails allowed today (rises by {step} a day)"


def hourly_cap(limit: int) -> int | None:
    """Spread a day's emails over SEND_SPREAD_HOURS hours instead of sending them in one burst."""
    hours = _env_int("SEND_SPREAD_HOURS", 8)
    return max(1, math.ceil(limit / hours)) if hours else None


def used_since(db, address: str, since: datetime) -> int:
    return db.scalar(select(func.count()).select_from(EmailMessage).where(
        EmailMessage.sender_id.in_(same_address_ids(address)), EmailMessage.status.in_(ACTIVE_STATUSES),
        EmailMessage.sent_at >= since)) or 0


# ---------------------------------------------------------------- recipient domains

_mx_cache: dict[str, tuple[float, str | None]] = {}

# Common misspellings of the big mail providers. Such domains may exist (often parked) but the
# person can't read mail there, so the email would bounce or go to a stranger.
_REAL = {"gmail.com": ("gmial", "gmai", "gmal", "gmaill", "gamil", "gnail", "gmali", "gmil", "gmaik", "gemail"),
         "hotmail.com": ("hotmial", "hotmal", "hotmai", "hotmil", "hotmaill", "hormail"),
         "outlook.com": ("outlok", "outloo", "outllok", "otlook", "outlook.co"),
         "yahoo.com": ("yahooo", "yaho", "yhoo", "yahho", "yaoo"),
         "icloud.com": ("iclod", "icloud.co", "icould")}
TYPO_DOMAINS = {f"{t}.com" if "." not in t else t: real for real, typos in _REAL.items() for t in typos}
TYPO_DOMAINS.update({"gmail.co": "gmail.com", "gmail.con": "gmail.com", "gmail.cm": "gmail.com",
                     "gmail.om": "gmail.com", "hotmail.co": "hotmail.com", "yahoo.co": "yahoo.com"})


def _resolve(name: str, rtype: str):
    """DNS lookup (tests replace this)."""
    return dns.resolver.resolve(name, rtype, lifetime=6)


def recipient_domain_problem(email: str) -> str | None:
    """Why this address can't receive email (its domain doesn't exist or has no mail server), else None.
    A failed lookup (timeout) is not treated as a problem."""
    domain = email.rsplit("@", 1)[-1].lower().strip(".")
    if domain in TYPO_DOMAINS:
        return f"{domain} looks like a typo of {TYPO_DOMAINS[domain]}"
    hit = _mx_cache.get(domain)
    if hit and hit[0] > time.time():
        return hit[1]
    problem = None
    try:
        mx = list(_resolve(domain, "MX"))
        if len(mx) == 1 and str(mx[0].exchange) in (".", ""):
            problem = f"{domain} says it accepts no email (null MX)"
    except dns.resolver.NXDOMAIN:
        problem = f"the domain {domain} doesn't exist"
    except dns.resolver.NoAnswer:
        try:  # no MX: mail goes to the domain's own address, if it has one
            _resolve(domain, "A")
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            problem = f"{domain} has no mail server"
        except dns.exception.DNSException:
            pass
    except dns.exception.DNSException:
        return None  # couldn't check now: don't block, don't cache
    _mx_cache[domain] = (time.time() + 6 * 3600, problem)
    return problem


# ---------------------------------------------------------------- SPF / DKIM / DMARC (DNS)

def _txt(name: str) -> list[str]:
    try:
        return [b"".join(r.strings).decode(errors="replace") for r in _resolve(name, "TXT")]
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []


def _spf_has_google(domain: str, depth: int = 0) -> bool:
    if depth > 4:
        return False
    for rec in (r for r in _txt(domain) if r.lower().startswith("v=spf1")):
        for term in rec.split():
            t = term.lower().lstrip("+")
            if t.startswith(("include:", "redirect=")):
                target = t.split(":", 1)[-1] if t.startswith("include:") else t.split("=", 1)[1]
                if target in ("_spf.google.com", "_netblocks.google.com") or _spf_has_google(target, depth + 1):
                    return True
    return False


def check_domain_auth(address: str) -> dict:
    """DNS check of the sender's domain. Each check: {"name", "status": pass|warn|fail|unknown, "text"}."""
    domain = address.rsplit("@", 1)[-1].lower()
    out = {"domain": domain, "checked": utcnow().isoformat(), "checks": []}
    add = lambda name, status, text: out["checks"].append({"name": name, "status": status, "text": text})  # noqa
    if domain in PERSONAL_GMAIL:
        out["kind"] = "gmail"
        add("SPF", "pass", "Google publishes SPF for gmail.com; nothing to set up.")
        add("DKIM", "pass", "Gmail signs every email as gmail.com; nothing to set up.")
        add("DMARC", "pass", "gmail.com has a DMARC policy; your emails pass it when sent through Gmail.")
        return out
    out["kind"] = "workspace"
    try:
        mx = [str(r.exchange).lower().rstrip(".") for r in _resolve(domain, "MX")]
        if any(h.endswith(("google.com", "googlemail.com")) for h in mx):
            add("Mail hosting", "pass", "Google Workspace (the domain's MX records point to Google).")
        else:
            add("Mail hosting", "fail", f"The domain's mail goes to {', '.join(mx[:2]) or 'nowhere'}, not Google. "
                "This app sends through Gmail, so the address must be a Google Workspace account.")
    except dns.exception.DNSException as e:
        add("Mail hosting", "fail" if isinstance(e, (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer)) else "unknown",
            f"No MX records found for {domain} ({e.__class__.__name__}).")
    try:
        spf = [r for r in _txt(domain) if r.lower().startswith("v=spf1")]
        if not spf:
            add("SPF", "fail", f'No SPF record. Add a TXT record on {domain}: "v=spf1 include:_spf.google.com ~all".')
        elif len(spf) > 1:
            add("SPF", "fail", "There are several SPF records; receivers then treat SPF as broken. Merge them into one.")
        elif not _spf_has_google(domain):
            add("SPF", "fail", f'The SPF record doesn\'t allow Google to send ("{spf[0]}"). Add include:_spf.google.com.')
        elif spf[0].lower().rstrip().endswith("+all"):
            add("SPF", "warn", "The SPF record ends in +all, which lets anyone send as you. Use ~all or -all.")
        else:
            add("SPF", "pass", f'Allows Google to send: "{spf[0]}"')
    except dns.exception.DNSException as e:
        add("SPF", "unknown", f"Couldn't look it up now ({e.__class__.__name__}).")
    selectors = [s.strip() for s in (os.environ.get("DKIM_SELECTORS") or "google").split(",") if s.strip()]
    try:
        found = next((s for s in selectors if any("p=" in r and not re.search(r"p=\s*(;|$)", r)
                                                  for r in _txt(f"{s}._domainkey.{domain}"))), None)
        if found:
            add("DKIM", "pass", f"DKIM key published ({found}._domainkey.{domain}).")
        else:
            add("DKIM", "fail", f"No DKIM key at {selectors[0]}._domainkey.{domain}. Without it Gmail signs as "
                f"{domain.split('.')[0]}-com.gappssmtp.com, which doesn't match your domain. Turn it on: Google Admin "
                "console > Apps > Google Workspace > Gmail > Authenticate email > Generate new record, add the TXT "
                "record to DNS, then click Start authentication. (Custom selector? Set DKIM_SELECTORS in .env.)")
    except dns.exception.DNSException as e:
        add("DKIM", "unknown", f"Couldn't look it up now ({e.__class__.__name__}).")
    try:
        dmarc = [r for r in _txt(f"_dmarc.{domain}") if r.lower().startswith("v=dmarc1")]
        if not dmarc and domain.count(".") > 1:  # a subdomain falls back to its parent's policy
            dmarc = [r for r in _txt("_dmarc." + domain.split(".", 1)[1]) if r.lower().startswith("v=dmarc1")]
        policy = (re.search(r"\bp=\s*(\w+)", dmarc[0], re.I).group(1).lower()
                  if dmarc and re.search(r"\bp=\s*(\w+)", dmarc[0], re.I) else None)
        if not dmarc:
            add("DMARC", "fail", f'No DMARC record. Add a TXT record at _dmarc.{domain}: '
                f'"v=DMARC1; p=none; rua=mailto:dmarc@{domain}" (start with p=none, tighten later).')
        elif policy == "none":
            add("DMARC", "pass", f'Present, monitoring only (p=none): "{dmarc[0]}". Fine to start with.')
        else:
            add("DMARC", "pass", f'Present (p={policy}): "{dmarc[0]}"')
    except dns.exception.DNSException as e:
        add("DMARC", "unknown", f"Couldn't look it up now ({e.__class__.__name__}).")
    return out


def stored_auth(db, address: str, refresh_after_hours: int | None = 6, force: bool = False) -> dict | None:
    """The saved DNS check for this address, refreshed when older than `refresh_after_hours`."""
    st = state(db, address)
    fresh = st.dns_checked_at and _aware(st.dns_checked_at) > utcnow() - timedelta(hours=refresh_after_hours or 0)
    if force or (refresh_after_hours is not None and not fresh):
        try:
            result = check_domain_auth(address)
        except Exception as e:  # DNS trouble must never break the page
            log.warning("DNS check for %s failed: %s", address, e)
            result = None
        if result:
            st.dns_json, st.dns_checked_at = json.dumps(result), utcnow()
        db.commit()
    return json.loads(st.dns_json) if st.dns_json else None


def auth_summary(result: dict | None) -> str:
    """pass | warn | fail | unknown for the whole DNS check."""
    if not result:
        return "unknown"
    statuses = {c["status"] for c in result["checks"]}
    for s in ("fail", "warn", "unknown"):
        if s in statuses:
            return s
    return "pass"


# ---------------------------------------------------------------- health / reputation

def health(db, address: str, reply_to: str | None = None) -> dict:
    """Numbers for the last 7 days and a verdict: ok | watch | paused."""
    since = utcnow() - timedelta(days=7)
    ids = same_address_ids(address)
    counts = dict(db.execute(select(EmailMessage.status, func.count()).where(
        EmailMessage.sender_id.in_(ids), EmailMessage.sent_at >= since).group_by(EmailMessage.status)).all())
    sent = counts.get("sent", 0) + counts.get("bounced", 0)
    bounced = counts.get("bounced", 0)
    optouts = db.scalar(select(func.count(func.distinct(Suppression.email))).where(
        Suppression.reason == "unsubscribed", Suppression.created_at >= since,
        Suppression.email.in_(select(EmailMessage.to_email).where(EmailMessage.sender_id.in_(ids),
                                                                  EmailMessage.status.in_(("sent", "bounced")))))) or 0
    errors = db.scalar(select(func.count()).select_from(DeliveryEvent).where(
        DeliveryEvent.sender_email == address.lower(), DeliveryEvent.created_at >= since,
        DeliveryEvent.kind.in_(("smtp_error", "rejected_spam", "limit", "temporary", "auth")))) or 0
    spam_rejects = db.scalar(select(func.count()).select_from(DeliveryEvent).where(
        DeliveryEvent.sender_email == address.lower(), DeliveryEvent.created_at >= since,
        DeliveryEvent.kind == "rejected_spam")) or 0
    last_test = db.scalars(select(TestEmail).where(func.lower(TestEmail.from_email) == address.lower(),
                                                   TestEmail.status.in_(("inbox", "spam")))
                           .order_by(TestEmail.id.desc())).first()
    h = {
        "sent": sent, "bounced": bounced, "bounce_rate": bounced / sent if sent else 0.0,
        "optouts": optouts, "optout_rate": optouts / sent if sent else 0.0,
        "failed": counts.get("failed", 0), "invalid": counts.get("invalid", 0),
        "errors": errors, "spam_rejects": spam_rejects, "last_test": last_test,
        "pause": pause_reason(db, address), "notes": [],
    }
    notes = h["notes"]
    if h["bounce_rate"] >= BOUNCE_WATCH and bounced:
        notes.append(f"{bounced} of {sent} emails bounced in 7 days ({h['bounce_rate']:.0%}). Keep it under 2%: "
                     "use fresher, verified contact data.")
    if h["optout_rate"] >= OPTOUT_WATCH and optouts:
        notes.append(f"{optouts} people opted out in 7 days ({h['optout_rate']:.0%} of emails). The message may "
                     "not fit these recipients.")
    if spam_rejects:
        notes.append(f"Gmail refused {spam_rejects} email(s) as spam or policy in 7 days. Check the delivery log.")
    if last_test and last_test.status == "spam":
        notes.append(f"The last test email ({last_test.created_at.astimezone():%Y-%m-%d %H:%M}) went to Spam.")
    if reply_to and reply_to.lower() != address.lower():
        notes.append(f"Replies go to {reply_to}, not the From address. A different Reply-To is a common phishing "
                     "signal; use the same address when you can.")
    h["level"] = "paused" if h["pause"] else ("watch" if notes else "ok")
    return h


def protect_reputation(db, address: str):
    """Pause an address whose hard-bounce rate shows bad contact data, before Gmail punishes it."""
    h = health(db, address)
    if not h["pause"] and h["sent"] >= BOUNCE_MIN_SENT and h["bounce_rate"] >= BOUNCE_PAUSE:
        pause_address(db, address, f"{h['bounced']} of the last {h['sent']} emails bounced ({h['bounce_rate']:.0%}). "
                      "That many invalid addresses hurts this account's reputation; clean the contact list first.")
        db.commit()


# ---------------------------------------------------------------- content

_SPAMMY = ("act now", "100% free", "risk-free", "risk free", "guarantee", "winner", "cash bonus", "earn money",
           "make money", "double your", "no obligation", "limited time", "click here", "buy now", "urgent",
           "$$$", "!!!", "free money", "100% satisfied", "lowest price", "once in a lifetime")
_SHORTENERS = ("bit.ly", "tinyurl.com", "goo.gl", "t.co/", "ow.ly", "is.gd", "buff.ly", "rebrand.ly", "cutt.ly")
_LINK_RE = re.compile(r"https?://[^\s)\"'<>\]]+", re.I)


def content_warnings(subject: str, body: str, design_json) -> list[str]:
    """Things in this campaign's content that make spam filters suspicious."""
    w = []
    d = design_mod.loads(design_json) if isinstance(design_json, (str, type(None))) else design_json
    if d:
        images = sum(1 for k in ("logo_url", "banner_url", "sig_photo") if d.get(k))
        w.append("Designed (newsletter-style HTML) email" + (f" with {images} image(s)" if images else "") +
                 ". For cold outreach from Gmail, a short plain-text email that reads like a personal note "
                 "usually lands better; designs look like marketing.")
    text = f"{subject}\n{body}"
    links = _LINK_RE.findall(body) + ([d["button_url"]] if d and d.get("button_url") else [])
    if len(set(links)) > 2:
        w.append(f"{len(set(links))} different links. Use at most one or two in a first email.")
    if any(re.match(r"https?://\d+\.\d+\.\d+\.\d+", u) for u in links):
        w.append("A link points to a bare IP address. Filters treat that as a strong spam sign; use a domain name.")
    if any(s in u.lower() for u in links for s in _SHORTENERS):
        w.append("A link uses a URL shortener (bit.ly etc.). Spammers hide links that way; use the full address.")
    if any(u.lower().startswith("http://") for u in links):
        w.append("A link uses http:// instead of https://.")
    low = text.lower()
    found = sorted({s for s in _SPAMMY if s in low})
    if found:
        w.append("Phrases spam filters dislike: " + ", ".join(f'"{s}"' for s in found) + ".")
    letters = [ch for ch in subject if ch.isalpha()]
    if len(letters) >= 8 and sum(ch.isupper() for ch in letters) / len(letters) > 0.6:
        w.append("The subject is mostly CAPITAL LETTERS.")
    if "{{name}}" not in body and "{{company}}" not in body:
        w.append("The message isn't personalised: add {{name}} or {{company}} so each email is different.")
    words = len(re.findall(r"\w+", body))
    if words < 25:
        w.append(f"The message is very short ({words} words). Vague, very short emails look like probes; say "
                 "who you are and why you're writing to this person.")
    if not subject.strip():
        w.append("The subject is empty.")
    return w
