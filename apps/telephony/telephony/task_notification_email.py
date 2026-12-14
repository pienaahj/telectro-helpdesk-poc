"""Opt-in worker for the email channel of the Portal Task Notification Intent."""

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import frappe
from frappe.utils import get_datetime, now_datetime

from telephony.authority_state import _authority_root, _require_new_authority_operation
from telephony.email02_clarification import is_single_address
from telephony.managed_email_delivery import TransportResult, _clean_worker_transaction
from telephony.task_notification_email_authority import ACTIONS, FOLLOWUP_ACTIONS, authorized_address
from telephony.task_notification_email_transport import make_message, site_url, transmit
from telephony.task_notification_outbox import INTENT_DOCTYPE
from telephony.task_notification_policy import INITIAL_ARRIVAL

_ATTEMPT_LIMIT = 3
_LEASE = timedelta(minutes=5)


def _require_worker():
    if frappe.session.user != "Administrator" or not _clean_worker_transaction():
        raise frappe.PermissionError("Task email requires a clean Administrator worker transaction.")
    _require_new_authority_operation()
    # Discard an earlier repeatable-read snapshot before taking worker locks.
    frappe.db.rollback()


def _config():
    config = frappe.conf.get("task_notification_email") or {}
    if not isinstance(config, dict):
        raise frappe.ValidationError("Invalid dedicated task notification email configuration.")
    if config.get("enabled") is not True or frappe.conf.get("mute_emails"):
        return None
    try:
        since = datetime.fromisoformat(config["eligible_since"])
        sender = config["sender"]
        host = config["relay_host"]
        port = config.get("relay_port", 465)
        if (
            since.tzinfo is not None or not is_single_address(sender)
            or not isinstance(host, str) or not host or any(c.isspace() for c in host)
            or type(port) is not int or not 1 <= port <= 65535
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise frappe.ValidationError("Invalid dedicated task notification email configuration.") from None
    return {
        "since": since, "initial_arrival_since": _initial_arrival_since(config, since),
        "sender": sender, "relay_host": host, "relay_port": port, "site_url": site_url(),
    }


def _initial_arrival_since(config, since):
    rule = config.get(INITIAL_ARRIVAL)
    if not isinstance(rule, dict) or rule.get("enabled") is not True:
        return None
    try:
        cutoff = datetime.fromisoformat(rule["eligible_since"])
    except (KeyError, TypeError, ValueError):
        return None
    return max(cutoff, since) if cutoff.tzinfo is None else None


def _initial_arrival_enabled(intent, cutoff):
    return intent.action != INITIAL_ARRIVAL or (
        cutoff is not None and get_datetime(intent.creation) >= cutoff
    )


def _locked_intent(name):
    if frappe.db.get_value(INTENT_DOCTYPE, name, "name", for_update=True):
        return frappe.get_doc(INTENT_DOCTYPE, name, for_update=True)
    return None


def _update(intent, **values):
    frappe.db.set_value(INTENT_DOCTYPE, intent.name, values)


def _failed_attempt(intent, reason):
    retry = intent.attempt_count < _ATTEMPT_LIMIT
    _update(
        intent, status="Retry" if retry else "Failed", email_status="Retry" if retry else "Failed",
        next_attempt_at=now_datetime() + timedelta(minutes=2 ** intent.attempt_count) if retry else None,
        last_error=reason,
    )
    return "Retry" if retry else "Failed"


def _ambiguous(intent, reason):
    _update(intent, status="Failed", email_status="Ambiguous", next_attempt_at=None, last_error=reason)
    return "Ambiguous"


@contextmanager
def _worker_transaction():
    try:
        yield
        if frappe.db.transaction_writes:
            frappe.db.commit()
        else:
            frappe.db.rollback()
    except Exception:
        frappe.db.rollback()
        raise


def _reserve(name, since, *, initial_arrival_since=None):
    # Release the Intent before beginning a transaction that locks the Ticket.
    with _worker_transaction():
        intent = _locked_intent(name)
        now = now_datetime()
        if (
            not intent or intent.action not in ACTIONS or not intent.email_context
            or get_datetime(intent.creation) < since or intent.email_queue
        ):
            return None, "Skipped"

        due = intent.next_attempt_at and get_datetime(intent.next_attempt_at) <= now
        if intent.status == "Processing" and due:
            if intent.email_status == "InFlight":
                return None, _ambiguous(intent, "Transmission outcome missing after lease expiry")
        if not _initial_arrival_enabled(intent, initial_arrival_since):
            return None, "Skipped"
        if intent.status == "Processing" and due:
            if intent.email_status in {"Pending", "Retry"}:
                return None, _failed_attempt(intent, "Reservation expired before transmission")
        if not (
            (intent.status, intent.email_status) == ("Pending", "Pending")
            or (intent.status, intent.email_status) == ("Retry", "Retry") and due
        ):
            return None, "Skipped"
        if intent.attempt_count >= _ATTEMPT_LIMIT:
            return None, _failed_attempt(intent, "Attempt limit reached")
        token = uuid4().hex
        _update(
            intent, status="Processing", email_attempt_token=token, last_attempt_at=now,
            next_attempt_at=now + _LEASE, attempt_count=intent.attempt_count + 1,
        )
        return (intent.ticket, token), "Reserved"


def _prepare(name, ticket_name, token, config):
    with _worker_transaction(), _authority_root():
        locked_ticket = frappe.db.get_value("HD Ticket", ticket_name, "name", for_update=True)
        ticket = frappe.get_doc("HD Ticket", locked_ticket, for_update=True) if locked_ticket is not None else None
        intent = _locked_intent(name)
        if (
            not intent or intent.ticket != ticket_name or intent.status != "Processing"
            or intent.email_status not in {"Pending", "Retry"} or intent.email_attempt_token != token
            or not intent.next_attempt_at or get_datetime(intent.next_attempt_at) <= now_datetime()
            or not _initial_arrival_enabled(intent, config.get("initial_arrival_since"))
        ):
            return None, "Skipped"
        address = authorized_address(intent, ticket)
        if not address:
            _update(
                intent, status="Completed", email_status="Suppressed",
                next_attempt_at=None, last_error="Current recipient, event or Ticket authority unavailable",
            )
            return None, "Suppressed"
        message_id, wire = make_message(config, intent, address)
        _update(
            intent, email_status="InFlight", next_attempt_at=now_datetime() + _LEASE,
            email_message_id=message_id, email_wire_sha256=sha256(wire).hexdigest(),
        )
        # Current authority and the exact submission are fixed here. The
        # external call runs after this commit releases every database lock.
        return (address, message_id, wire), "InFlight"


def _finish(name, token, outcome, message_id, fingerprint):
    with _worker_transaction():
        intent = _locked_intent(name)
        if not intent or intent.email_status != "InFlight" or intent.email_attempt_token != token:
            return "NeedsReconciliation"
        if type(outcome) is TransportResult and outcome.state == "Failed":
            return _failed_attempt(intent, "Relay definitively did not accept submission")
        if (
            type(outcome) is TransportResult and outcome.state == "Accepted"
            and outcome.message_id == message_id and outcome.fingerprint == fingerprint
        ):
            _update(
                intent, status="Completed", email_status="TransportAccepted", last_error=None,
                next_attempt_at=None, email_transport_accepted_at=now_datetime(),
            )
            return "TransportAccepted"
        return _ambiguous(intent, "Relay acceptance could not be established")


def _process(name, config):
    reservation, state = _reserve(name, config["since"], initial_arrival_since=config.get("initial_arrival_since"))
    if not reservation:
        return state
    ticket, token = reservation
    message, state = _prepare(name, ticket, token, config)
    if not message:
        return state

    address, message_id, wire = message
    # Frappe's commit and rollback each start a fresh, empty transaction.
    # End it too, before any external I/O.
    frappe.db.sql("rollback")
    try:
        result = transmit(config, address, message_id, wire)
    except Exception:
        result = None
    return _finish(name, token, result, message_id, sha256(wire).hexdigest())


def dispatch(limit=25):
    """Explicit bench invocation. Processing never runs on startup or migration."""
    _require_worker()
    config = _config()
    if config is None:
        return {"state": "Disabled"}
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Task email batch size must be between 1 and 100.")

    candidates = frappe.db.sql(
        """
        SELECT name
        FROM `tabTELECTRO Task Notification Intent`
        WHERE creation >= %(since)s AND COALESCE(email_context, '') <> ''
          AND (
            action IN %(actions)s
            OR (action = %(arrival)s AND (
                creation >= %(arrival_since)s OR (status = 'Processing' AND email_status = 'InFlight')
            ))
          )
          AND COALESCE(email_queue, '') = ''
          AND (
            (status = 'Pending' AND email_status = 'Pending')
            OR (status = 'Retry' AND email_status = 'Retry' AND next_attempt_at <= %(now)s)
            OR (status = 'Processing' AND next_attempt_at <= %(now)s)
          )
        ORDER BY creation, name
        LIMIT %(limit)s
        """,
        {
            "actions": tuple(sorted(FOLLOWUP_ACTIONS)), "arrival": INITIAL_ARRIVAL,
            "arrival_since": config["initial_arrival_since"], "since": config["since"],
            "now": now_datetime(), "limit": limit,
        },
        pluck=True,
    )
    frappe.db.rollback()
    states = {}
    for name in candidates:
        try:
            state = _process(name, config)
        except Exception:
            # An unfinished reservation stays recoverable. Log unexpected
            # infrastructure failures without persisting transport secrets.
            frappe.logger("telephony").error("Task notification email processing error for %s", name)
            state = "WorkerError"
        states[name] = state
    return states


def reconcile(name, attempt_token, decision, evidence):
    """Record an operator's relay evidence for one ambiguous attempt.

    Run after quiescing dispatchers. No reconciliation decision re-arms email.
    """
    _require_worker()
    if decision not in {"accepted", "not_accepted", "closed_unknown"} or not isinstance(evidence, str):
        raise ValueError("A supported decision and relay evidence reference are required.")
    evidence = evidence.strip()
    if not 1 <= len(evidence) <= 240 or any(ord(char) < 32 for char in evidence):
        raise ValueError("Supply a short relay evidence reference.")
    with _worker_transaction():
        intent = _locked_intent(name)
        if (
            not intent or intent.action not in ACTIONS or not intent.email_context
            or intent.email_status != "Ambiguous" or not attempt_token or intent.email_attempt_token != attempt_token
        ):
            raise frappe.ValidationError("The ambiguous attempt identity did not match.")
        now = now_datetime()
        record = json.dumps({
            "attempt": attempt_token, "decision": decision, "reference": evidence,
            "by": frappe.session.user, "at": str(now),
        }, sort_keys=True)
        accepted = decision == "accepted"
        _update(
            intent, email_reconciliation=record, status="Completed" if accepted else "Failed",
            email_status="TransportAccepted" if accepted else "Failed",
            email_transport_accepted_at=now if accepted else None, last_error=None if accepted else decision,
        )
        return "TransportAccepted" if accepted else "Failed"
