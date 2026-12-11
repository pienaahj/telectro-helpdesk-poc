"""Bind held managed intents to native queues and prove controlled send outcomes."""

import json
from collections.abc import Callable
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate
from hashlib import sha256
from uuid import uuid4

import frappe
from frappe.email.doctype.email_queue.email_queue import EmailQueue

from telephony.authority_state import _authority_root, _require_new_authority_operation
from telephony.customer_communication_privacy import managed_acknowledgement_scope
from telephony.email01_validation import _evaluate_entitlement
from telephony.email02_clarification import INTENT_DOCTYPE as CLARIFICATION, is_single_address
from telephony.email03_acknowledgement import INTENT_DOCTYPE as ACKNOWLEDGEMENT
from telephony.email_authority import current_authority
from telephony.email_intake_receipts import RECEIPT, message_id
from telephony.pending_email_replies import PENDING_INTAKE, prior_payload
from telephony.time_booking_assignment_history import _matches_ticket_identity

DELIVERY = "TELECTRO Managed Email Delivery"
INTENTS = (CLARIFICATION, ACKNOWLEDGEMENT)
creating_delivery = ContextVar("managed_delivery_insert", default=None)
synthetic_delivery = ContextVar("synthetic_managed_delivery", default=None)


@dataclass(frozen=True)
class SyntheticDelivery:
    receiving: tuple[str, str]
    sender: str
    reply_to: str
    transmit: Callable[[str, str, bytes], "TransportResult"]


@dataclass(frozen=True)
class TransportResult:
    state: str
    message_id: str | None = None
    fingerprint: str | None = None


def _scope():
    scope = synthetic_delivery.get()
    if scope is None or frappe.session.user != "Administrator":
        raise frappe.PermissionError("Controlled email delivery is disabled.")
    if not all(is_single_address(address) and address.endswith(".invalid") for address in (scope.sender, scope.reply_to)):
        raise frappe.PermissionError("Synthetic delivery requires fictional sending and reply addresses.")
    return scope


def _key(kind, name):
    if kind not in INTENTS or not isinstance(name, str) or not name:
        raise ValueError("Invalid managed email intent identity.")
    return sha256(f"{kind}:{name}".encode()).hexdigest()


def _identity(authority):
    row = authority.relationship
    return (row.contact, row.hd_customer, row.erp_customer) if row else None


def _still_entitled(authority, area, campus):
    if campus and campus not in {location.campus for location in authority.locations}:
        return False
    if not area:
        return authority.allows_support(campus)
    decision, _ = _evaluate_entitlement(authority.entitlements, authority.relationship.erp_customer, area, campus)
    return decision.decision == "allowed"


def _eligible(scope, kind, name, pending):
    if kind not in INTENTS:
        raise frappe.PermissionError("Managed email intent type conflicts with its binding.")
    payload = prior_payload(pending)
    established = payload.get("established_authority") or {}
    receiving = (pending.email_account, pending.receiving_folder)
    campus = established.get("campus")
    if receiving != scope.receiving or established.get("source") != "receiver":
        raise frappe.PermissionError("Managed email intent lacks approved receiving authority.")

    original = current_authority(established.get("sender"))
    expected = (established.get("contact"), established.get("hd_customer"), established.get("erp_customer"))
    if _identity(original) != expected or original.sender.authorized_campus not in (None, campus):
        raise frappe.PermissionError("Current requester authority is unavailable.")

    # The caller holds Pending and the root across both participant reads.
    # Recipient identity is immutable and rechecked on the locked intent.
    address = frappe.db.get_value(kind, name, "recipient")
    recipient = original if address == original.sender.address else current_authority(address)
    if _identity(recipient) != expected:
        raise frappe.PermissionError("Current recipient representation is unavailable.")

    ticket = None
    if kind == ACKNOWLEDGEMENT:
        if pending.processing_state != "Promoted" or not pending.promoted_ticket:
            raise frappe.PermissionError("Managed acknowledgement has no promoted Ticket.")
        ticket = frappe.get_doc("HD Ticket", pending.promoted_ticket, for_update=True)
        campus = ticket.custom_site_group or None
        if (
            (ticket.customer, ticket.custom_customer, ticket.custom_fulfilment_party) != (*expected[1:], "Telectro")
            or original.sender.authorized_campus not in (None, campus)
            or not _still_entitled(recipient, ticket.custom_service_area, campus)
        ):
            raise frappe.PermissionError("Current Ticket route is outside the recipient’s authority.")
    else:
        if pending.processing_state != "Awaiting Clarification" or pending.promoted_ticket:
            raise frappe.PermissionError("Managed clarification is obsolete.")
        mode = payload.get("clarification_mode")
        area = payload.get("accepted_values", {}).get("service_area")
        if not (
            (mode == "standard" and area and _still_entitled(recipient, area, campus))
            or (mode == "restricted_service_area" and not area and not recipient.allows_support(campus))
        ):
            raise frappe.PermissionError("Managed clarification is outside current service authority.")

    intent = frappe.get_doc(kind, name, for_update=True)
    if (
        intent.pending_intake != pending.name or intent.status != "Held" or intent.recipient != address
        or not is_single_address(address) or not address.endswith(".invalid")
        or not recipient.allows_disclosure(campus)
        or (ticket and not _matches_ticket_identity(ticket.name, intent.ticket))
        or (not ticket and intent.thread_revision != payload.get("revision"))
    ):
        raise frappe.PermissionError("Managed email intent is no longer eligible.")

    source = frappe.db.get_value(
        RECEIPT, intent.inbound_receipt or "", ["pending_intake", "thread_revision", "identity", "disposition"],
        as_dict=True,
    )
    if not source or source.pending_intake != pending.name or source.disposition not in {"Submission", "Authorized Reply"}:
        raise frappe.PermissionError("Managed email intent lacks a committed triggering receipt.")
    evidence = json.loads(source.identity)
    if (
        (evidence.get("account"), evidence.get("folder"), evidence.get("authenticated_address"))
        != (*receiving, intent.recipient)
        or source.thread_revision != payload.get("revision")
    ):
        raise frappe.PermissionError("Managed email receipt and current intent scope conflict.")
    return intent, ticket, source.thread_revision


def _wire(scope, intent):
    mime = EmailMessage(policy=policy.SMTP)
    mime["From"] = scope.sender
    mime["To"] = intent.recipient
    mime["Reply-To"] = scope.reply_to
    mime["Message-ID"] = f"<{uuid4().hex}@{scope.sender.rsplit('@', 1)[1]}>"
    mime["Date"] = formatdate(usegmt=True)
    mime["Subject"] = intent.rendered_subject
    mime.set_content(intent.rendered_body, cte="quoted-printable")
    return mime


def _locked_delivery(key):
    return frappe.get_doc(DELIVERY, key, for_update=True)


def bind_queue(kind, name):
    """Create one parked native queue binding. The caller owns the commit."""
    scope = _scope()
    key = _key(kind, name)
    _require_new_authority_operation()
    # The pending lock serializes creation. Check for an existing binding
    # before enforcing current eligibility, so replay can inspect stale work.
    anchor = frappe.db.get_value(kind, name, "pending_intake")
    if not anchor:
        raise frappe.DoesNotExistError("Managed email intent is missing.")
    pending = frappe.get_doc(PENDING_INTAKE, anchor, for_update=True)
    with _authority_root():
        existing = frappe.db.get_value(DELIVERY, key, "queue_name", for_update=True)
        if existing:
            return existing

        intent, ticket, revision = _eligible(scope, kind, name, pending)
        mime = _wire(scope, intent)
        wire = mime.as_bytes()
        mid = message_id(str(mime["Message-ID"]))
        token = creating_delivery.set(key)
        try:
            queue = EmailQueue.new({
                "reference_doctype": DELIVERY, "reference_name": key, "recipients": [intent.recipient],
                "sender": scope.sender, "message": wire.decode("ascii"), "message_id": mid,
                "status": "Error", "attachments": "[]", "add_unsubscribe_link": 0,
            }, ignore_permissions=True)
            frappe.get_doc({
                "doctype": DELIVERY, "event_key": key, "intent_doctype": kind, "intent_name": name,
                "pending_intake": pending.name, "ticket": str(ticket.name) if ticket else None,
                "queue_name": queue.name, "recipient": intent.recipient, "thread_revision": revision,
                "message_id": mid, "mime_fingerprint": sha256(wire).hexdigest(), "state": "Queued",
            }).insert(ignore_permissions=True)
        finally:
            creating_delivery.reset(token)
        return queue.name


def _verified_wire(queue, delivery, intent, scope):
    wire = queue.message.encode("ascii")
    mime = BytesParser(policy=policy.default).parsebytes(wire)
    expected_body = intent.rendered_body.replace("\r\n", "\n")
    if not expected_body.endswith("\n"):
        expected_body += "\n"
    if (
        queue.reference_doctype != DELIVERY or queue.reference_name != delivery.name
        or queue.message_id != delivery.message_id or queue.sender != scope.sender
        or queue.status != "Error" or queue.communication or queue.email_account
        or queue.retry or queue.show_as_cc or queue.attachments_list
        or [(row.recipient, row.status) for row in queue.recipients] != [(delivery.recipient, "Not Sent")]
        or any(mime.get_all(key) != [value] for key, value in (
            ("Message-ID", f"<{delivery.message_id}>"), ("From", scope.sender),
            ("To", delivery.recipient), ("Reply-To", scope.reply_to),
        ))
        or mime.get_all("Cc") or mime.get_all("Bcc") or mime.get_content_type() != "text/plain"
        or str(mime["Subject"]) != intent.rendered_subject
        or mime.get_content().replace("\r\n", "\n") != expected_body
        or sha256(wire).hexdigest() != delivery.mime_fingerprint
        or frappe.db.exists("Communication", {"message_id": delivery.message_id})
    ):
        raise frappe.PermissionError("Managed queue identity or frozen MIME has changed.")
    return wire


def _clean_worker_transaction():
    db = frappe.db
    return not (db.transaction_writes or db.before_commit._functions or db.after_commit._functions
                or db.before_rollback._functions or db.after_rollback._functions)


def deliver(queue_name, *, retry_definite=False):
    """Private worker entry point. An in-flight record is held indefinitely."""
    scope = _scope()
    _require_new_authority_operation()
    if not _clean_worker_transaction():
        raise frappe.PermissionError("Managed email delivery requires a clean worker transaction.")
    try:
        candidate = frappe.db.get_value(
            DELIVERY, {"queue_name": queue_name}, ["name", "intent_doctype", "intent_name", "pending_intake"],
            as_dict=True,
        )
        if not candidate:
            raise frappe.PermissionError("Managed queue binding is unavailable.")
        pending = frappe.get_doc(PENDING_INTAKE, candidate.pending_intake, for_update=True)
        with _authority_root():
            state = frappe.db.get_value(DELIVERY, candidate.name, "state", for_update=True)
            if state != "Queued" and not (state == "Failed" and retry_definite is True):
                frappe.db.rollback()
                return state

            intent, ticket, revision = _eligible(scope, candidate.intent_doctype, candidate.intent_name, pending)
            binding = _locked_delivery(candidate.name)
            if (
                (binding.queue_name, binding.pending_intake, binding.recipient, binding.thread_revision)
                != (queue_name, pending.name, intent.recipient, revision)
                or (binding.ticket or None) != (str(ticket.name) if ticket else None)
            ):
                raise frappe.PermissionError("Managed delivery binding conflicts with current intent.")
            queue = frappe.get_doc("Email Queue", queue_name, for_update=True)
            wire = _verified_wire(queue, binding, intent, scope)
            token = uuid4().hex
            frappe.db.set_value(DELIVERY, binding.name, {
                "state": "In Flight", "attempt_token": token, "attempt_count": (binding.attempt_count or 0) + 1,
                "attempted_at": frappe.utils.now_datetime(), "resolved_at": None,
            })
            # Authorization linearizes here. No authority, pending, intent or
            # queue locks are held while the bounded transport call runs.
            frappe.db.commit()
    except Exception:
        frappe.db.rollback()
        raise

    try:
        outcome = scope.transmit(scope.sender, binding.recipient, wire)
    except Exception:
        outcome = None
    if type(outcome) is TransportResult and outcome.state == "Failed":
        state = "Failed"
    elif (
        type(outcome) is TransportResult and outcome.state == "Accepted"
        and outcome.message_id == binding.message_id and outcome.fingerprint == binding.mime_fingerprint
    ):
        state = "Accepted"
    else:
        state = "Ambiguous"
    try:
        _record_outcome(binding.name, token, state, intent, scope)
        frappe.db.commit()
    except Exception:
        frappe.db.rollback()
        # An earlier durable In Flight record now represents an unresolved
        # attempt even if the transport accepted the message.
        raise
    return state


def _record_outcome(key, token, state, intent, scope):
    target = frappe.db.get_value(DELIVERY, key, ["pending_intake", "ticket"], as_dict=True)
    frappe.get_doc(PENDING_INTAKE, target.pending_intake, for_update=True)
    if target.ticket:
        frappe.get_doc("HD Ticket", target.ticket, for_update=True)
    binding = _locked_delivery(key)
    if binding.state != "In Flight" or binding.attempt_token != token:
        raise frappe.PermissionError("Managed delivery attempt identity changed.")
    values = {"state": state, "resolved_at": frappe.utils.now_datetime()}
    if state == "Accepted":
        comm = _confirmed_communication(binding, intent, scope)
        values.update(
            communication=comm, actual_message_id=binding.message_id, actual_fingerprint=binding.mime_fingerprint,
        )
        frappe.db.set_value("Email Queue", binding.queue_name, {"status": "Sent", "communication": comm})
        frappe.db.set_value("Email Queue Recipient", {"parent": binding.queue_name}, "status", "Sent")
    frappe.db.set_value(DELIVERY, binding.name, values)


def _confirmed_communication(binding, intent, scope):
    if frappe.db.exists("Communication", {"message_id": binding.message_id}):
        raise frappe.PermissionError("Actual sent Message-ID conflicts with a Communication.")
    document = frappe.get_doc({
        "doctype": "Communication", "sent_or_received": "Sent", "communication_type": "Communication",
        "communication_medium": "Email", "message_id": binding.message_id, "sender": scope.sender,
        "recipients": binding.recipient, "subject": intent.rendered_subject,
        "content": frappe.utils.escape_html(intent.rendered_body).replace("\n", "<br>"),
        "reference_doctype": "HD Ticket" if binding.ticket else PENDING_INTAKE,
        "reference_name": binding.ticket or binding.pending_intake,
    })
    document.flags.skip_add_signature = True
    with managed_acknowledgement_scope(document) if binding.ticket else nullcontext():
        document.insert(ignore_permissions=True)
    return document.name
