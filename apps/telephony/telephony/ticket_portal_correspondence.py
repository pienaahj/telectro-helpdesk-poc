"""Private, controlled establishment and publication scope for Portal correspondence.

The service derives the channel and business context from the locked Ticket and
the existing Customer Portal identity model. It never accepts a recipient,
Customer or channel from the caller. It is intentionally not whitelisted; the
Customer communication actions consume it server-side.

Authorization is evaluated once as a cheap preliminary decision and again with
current locking actor, role and identity reads after the authority root and
Ticket lock are held. Publication must happen inside the returned scope so the
authority root remains held through the communication write.
"""

from contextlib import contextmanager

import frappe

from telephony import ticket_correspondence as correspondence
from telephony.authority_state import _authority_root, _require_root
from telephony.customer_communication_privacy import get_current_actor_access
from telephony.telectro_ticket_edit_guard import validate_ticket_assignment_rights
from telephony.ticket_intake_method import FIELD as INTAKE_FIELD
from telephony.ticket_intake_method import customer_portal_identity


CHANNEL = "Portal"


def _denied(message):
    raise frappe.PermissionError(message)


def _require_internal_actor(ticket, *, for_update=False):
    access = get_current_actor_access(ticket, for_update=for_update)
    if not (access["actor_kind"] == "internal" and access["ticket_read_allowed"]):
        _denied("Internal Customer communication access is required.")

    if not frappe.has_permission("HD Ticket", "write", doc=ticket):
        raise frappe.PermissionError("Ticket write permission is required.")

    return access


def _require_portal_identity(ticket, *, for_update=False):
    """Verify the current requester and Customer mapping from the Ticket."""
    if (ticket.get(INTAKE_FIELD) or "") != CHANNEL:
        _denied("Portal correspondence requires server-controlled Portal intake provenance.")

    identity = customer_portal_identity(ticket.get("raised_by"), for_update=for_update)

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


def portal_correspondence_state(ticket):
    """Return private, non-document relationship state for controlled callers."""
    ticket = str(ticket or "").strip()
    if not ticket:
        raise frappe.ValidationError("Ticket is required.")

    row = frappe.db.get_value(
        correspondence.RELATIONSHIP,
        {"ticket": ticket},
        ["name", "channel", "revision", "is_invalidated"],
        as_dict=True,
    )
    if not row:
        return {
            "exists": False,
            "name": "",
            "ticket": ticket,
            "channel": "",
            "revision": 0,
            "is_invalidated": 0,
        }

    return {
        "exists": True,
        "name": str(row.name),
        "ticket": ticket,
        "channel": row.channel,
        "revision": int(row.revision),
        "is_invalidated": int(row.is_invalidated),
    }


@contextmanager
def portal_correspondence_scope(ticket, *, operation="establish", expected_revision=0):
    """Hold the authority root until the caller's Portal publication completes."""
    ticket = str(ticket or "").strip()
    if not ticket:
        raise frappe.ValidationError("Ticket is required.")
    if type(expected_revision) is not int or expected_revision < 0:
        raise frappe.ValidationError("Expected correspondence revision must be a non-negative integer.")

    _require_internal_actor(ticket)

    # The authority root always precedes the Ticket lock. The complete actor and
    # requester decisions are repeated here with current locking reads.
    with _authority_root():
        parent = frappe.get_doc("HD Ticket", ticket, for_update=True)
        ticket = str(parent.name)

        access = _require_internal_actor(ticket, for_update=True)
        validate_ticket_assignment_rights(parent, roles=access.get("roles"), for_update=True)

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

        _require_portal_identity(parent, for_update=True)

        document = correspondence._transition_locked(
            ticket,
            document,
            correspondence._ticket_context(parent),
            expected_revision,
            operation,
            channel=CHANNEL,
        )

        yield {
            "relationship": _result(document),
            "ticket": parent,
            "access": access,
            "material_context": correspondence._ticket_context(parent),
            "requester": (parent.get("raised_by"), parent.get("contact")),
        }


def require_current_portal_publication(context):
    """Re-read the persisted authority for exactly the publication authorized above."""
    _require_root()
    authorized = context["relationship"]
    ticket = frappe.get_doc("HD Ticket", authorized["ticket"], for_update=True)
    if (
        (ticket.get("raised_by"), ticket.get("contact")) != context["requester"]
        or correspondence._ticket_context(ticket) != context["material_context"]
    ):
        raise frappe.ValidationError("Ticket context changed during Portal publication. Refresh and retry.")

    _require_portal_identity(ticket, for_update=True)
    relationship = correspondence._locked_relationship(authorized["ticket"])
    if relationship is None or relationship.channel != CHANNEL or relationship.is_invalidated or (
        _result(relationship) != authorized
    ):
        raise frappe.ValidationError("Portal correspondence changed during publication. Refresh and retry.")
    _require_root()
    return ticket


def _transition(ticket, operation, expected_revision):
    with portal_correspondence_scope(
        ticket, operation=operation, expected_revision=expected_revision,
    ) as state:
        return state["relationship"]


def establish_portal_correspondence(ticket, *, expected_revision=0):
    """Establish Portal correspondence once, without duplicating a valid state."""
    return _transition(ticket, "establish", expected_revision)


def reestablish_portal_correspondence(ticket, *, expected_revision):
    """Explicitly restore invalidated Portal correspondence after fresh verification."""
    return _transition(ticket, "reestablish", expected_revision)
