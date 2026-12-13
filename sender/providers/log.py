"""Test mode: print the email in the terminal, send nothing."""
import logging

from sender.providers.base import Email, SendResult

log = logging.getLogger("outreach.mail")


def send(m: Email, sender=None) -> SendResult:
    log.info("[mail:log] From: %s <%s> | Reply-To: %s | To: %s | Subject: %s\n%s\n---",
             m.from_name, m.from_address, m.reply_to or "-", m.to, m.subject,
             m.text + ("\n[+ designed HTML version, %d characters]" % len(m.html) if m.html else ""))
    return SendResult(ok=True, delivered=False)
