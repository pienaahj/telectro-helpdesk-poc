"""Private, controlled establishment of Portal correspondence relationships.

The service derives the channel and business context from the locked Ticket and
the existing Customer Portal identity model. It never accepts a recipient,
Customer or channel from the caller. It is intentionally not whitelisted; the
subsequent Customer communication actions consume it server-side.
"""

import frappe

from telephony import ticket_correspondence as correspondence
from telephony.authority_state import _authority_root
from telephony.customer_communication_privacy import get_current_actor_access
from telephony.telectro_ticket_edit_guard import validate_ticket_edit_rights
from telephony.ticket_intake_method import FIELD as INTAKE_FIELD
from telephony.ticket_intake_method import customer_portal_identity


CHANNEL = "Portal"


def _denied(message):
    raise frappe.PermissionError(message)


def _require_internal_actor(ticket):
    access = get_current_actor_access(ticket)
    if not (access["actor_kind"] == "internal" and access["ticket_read_allowed"]):
        _denied("Internal Customer communication access is required.")

    if not frappe.has_permission("HD Ticket", "write", doc=ticket):
        raise frappe.PermissionError("Ticket write permission is required.")


def _require_portal_identity(ticket):
    """Verify the current requester and Customer mapping from the locked Ticket."""
    if (ticket.get(INTAKE_FIELD) or "") != CHANNEL:
        _denied("Portal correspondence requires server-controlled Portal intake provenance.")

    identity = customer_portal_identity(ticket.get("raised_by"), for_update=True)

    if (ticket.get("customer") or "") != identity["customer"]:
        _denied("The Ticket Customer does not match the requester's Portal Customer.")

    if (ticket.get("custom_customer") or "") != identity["custom_customer"]:
        _denied("The Ticket ERP Customer does not match the Portal Customer mapping.")

    # Contact remains optional for the existing Portal identity model. A
    # recorded Contact must still be the one resolved for the requester.
    contact = str(ticket.get("contact") or "").strip()
    if contact and contact != identity["contact"]:
        _denied("The Ticket Contact does not match the requester's Portal identity.")

    return identity


def _result(document):
    return {
        "name": str(document.name),
        "ticket": str(document.ticket),
        "channel": document.channel,
        "revision": int(document.revision),
        "is_invalidated": int(document.is_invalidated),
    }


def _transition(ticket, operation, expected_revision):
    ticket = str(ticket or "").strip()
    if not ticket:
        raise frappe.ValidationError("Ticket is required.")
    if type(expected_revision) is not int or expected_revision < 0:
        raise frappe.ValidationError("Expected correspondence revision must be a non-negative integer.")

    _require_internal_actor(ticket)

    # The authority root always precedes the Ticket lock. Identity reads and the
    # correspondence transition then share one serialized, current transaction.
    with _authority_root():
        parent = frappe.get_doc("HD Ticket", ticket, for_update=True)
        ticket = str(parent.name)
        validate_ticket_edit_rights(parent)
        document = correspondence._locked_relationship(ticket)

        if document is not None and document.channel != CHANNEL:
            _denied("An existing Email correspondence relationship cannot be converted to Portal.")

        if operation == "establish" and document is not None and document.is_invalidated:
            raise frappe.ValidationError("Invalidated Portal correspondence requires explicit re-establishment.")

        if operation == "reestablish":
            if document is None:
                raise frappe.ValidationError("Portal correspondence has not been established.")
            if not document.is_invalidated:
                raise frappe.ValidationError("Portal correspondence is not invalidated.")

        _require_portal_identity(parent)

        document = correspondence._transition_locked(
            ticket,
            document,
            correspondence._ticket_context(parent),
            expected_revision,
            operation,
            channel=CHANNEL,
        )

    return _result(document)


def establish_portal_correspondence(ticket, *, expected_revision=0):
    """Establish Portal correspondence once, without duplicating a valid state."""
    return _transition(ticket, "establish", expected_revision)


def reestablish_portal_correspondence(ticket, *, expected_revision):
    """Explicitly restore invalidated Portal correspondence after fresh verification."""
    return _transition(ticket, "reestablish", expected_revision)
