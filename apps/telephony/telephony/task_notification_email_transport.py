"""Single-recipient SMTP submission over an explicitly configured TLS relay."""

from email import policy
from email.message import EmailMessage
from email.utils import formatdate
from hashlib import sha256
from smtplib import (
    SMTP_SSL,
    SMTPDataError,
    SMTPHeloError,
    SMTPNotSupportedError,
    SMTPRecipientsRefused,
    SMTPSenderRefused,
)
from ssl import create_default_context
from urllib.parse import quote, urlsplit

import frappe

from telephony.customer_followup_notifications import ESCALATION, POOL
from telephony.managed_email_delivery import TransportResult
from telephony.task_notification_policy import INITIAL_ARRIVAL

_SUBJECTS = {
    "customer_followup": "Review a Ticket update",
    "customer_reopen": "Review a reopened Ticket",
    POOL: "A reopened Ticket is ready to claim",
    ESCALATION: "A reopened Ticket needs coordination",
    INITIAL_ARRIVAL: "A new Ticket is ready to claim",
}


def site_url():
    if not (frappe.conf.host_name or frappe.conf.hostname):
        raise frappe.ValidationError("A configured HTTPS site URL is required.")
    base = frappe.utils.get_url(allow_header_override=False).rstrip("/")
    parsed = urlsplit(base)
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
        or parsed.path or parsed.query or parsed.fragment
        or any(char.isspace() for char in base) or "\\" in base
    ):
        raise frappe.ValidationError("A configured HTTPS site origin is required.")
    return base


def make_message(config, intent, address):
    sender = config["sender"]
    message_id = intent.email_message_id or f'<task-{intent.event_key}@{sender.rsplit("@", 1)[1].lower()}>'
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = sender
    message["To"] = address
    message["Message-ID"] = message_id
    message["Date"] = formatdate(usegmt=True)
    message["Subject"] = _SUBJECTS[intent.action]
    link = f'{config["site_url"]}/app/hd-ticket/{quote(str(intent.ticket), safe="")}'
    message.set_content(f'{message["Subject"]}.\n\nOpen internal Helpdesk Ticket:\n{link}\n')
    return message_id, message.as_bytes()


def transmit(config, address, message_id, wire):
    """A disconnect without a final DATA reply is ambiguous.

    Explicit protocol rejections and connection failures before submission
    establish that the relay did not accept the message. Once a positive reply
    arrives, a subsequent socket close cannot change the outcome.
    """
    try:
        smtp = SMTP_SSL(config["relay_host"], config["relay_port"], timeout=15, context=create_default_context())
    except Exception:
        return TransportResult("Failed")

    try:
        refused = smtp.sendmail(config["sender"], [address], wire)
    except (
        SMTPHeloError,
        SMTPNotSupportedError,
        SMTPRecipientsRefused,
        SMTPSenderRefused,
        SMTPDataError,
    ):
        return TransportResult("Failed")
    except Exception:
        return TransportResult("Ambiguous")
    else:
        if refused:
            return TransportResult("Failed")
        return TransportResult("Accepted", message_id, sha256(wire).hexdigest())
    finally:
        try:
            smtp.close()
        except Exception:
            # The transport outcome is already established. Ordinary cleanup
            # failures, including a non-OSError close exception, must not
            # replace it. Process-control exceptions still propagate.
            pass
