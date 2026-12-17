"""Telectro Communication audience policy.

This module defines visibility decisions only. It does not grant
ticket permissions, modify Communications, or publish API responses.
"""

import frappe
from helpdesk.utils import get_customer
from contextlib import contextmanager
from contextvars import ContextVar
from telephony.authority_state import _require_root
from telephony.telectro_ticket_edit_guard import (
    validate_ticket_assignment_rights,
)

INTERNAL_ROLES = frozenset({
    "System Manager",
    "Pilot Admin",
    "TELECTRO-POC Role - Tech",
    "TELECTRO-POC Role - Coordinator Ops",
    "TELECTRO-POC Role - Supervisor Governance",
})

PARTNER_ROLES = frozenset({
    "TELECTRO-POC Role - Partner",
    "TELECTRO-POC Role - Partner Creator",
})

_customer_outbound_intent = ContextVar(
    "telectro_customer_outbound_intent",
    default=None,
)
_managed_acknowledgement = ContextVar("confirmed_managed_acknowledgement", default=None)
_customer_portal_publication = ContextVar(
    "telectro_customer_portal_publication",
    default=None,
)
_portal_initial_communication = ContextVar("telectro_portal_initial_communication", default=None)


@contextmanager
def managed_acknowledgement_scope(document):
    """Classify an exact, confirmed system-generated acknowledgement."""
    token = _managed_acknowledgement.set(document)
    try:
        yield
    finally:
        _managed_acknowledgement.reset(token)


@contextmanager
def customer_portal_communication_scope(document, ticket_name, actor):
    """Allow one verified Portal publication for the exact ticket and actor.

    The caller must already have validated Portal provenance and
    correspondence authority. This scope only authorises the audience
    classification of the resulting Portal Communication.
    """
    ticket_name = str(ticket_name or "").strip()
    actor = str(actor or "").strip()

    if not ticket_name or not actor:
        frappe.throw(
            "Portal publication requires a ticket and actor.",
            frappe.PermissionError,
        )

    token = _customer_portal_publication.set((document, ticket_name, actor))
    try:
        yield
    finally:
        _customer_portal_publication.reset(token)


def is_controlled_customer_publication(document, ticket_name):
    """Recognise the exact Communication currently being published by this actor."""
    if document.get("custom_telectro_audience") != "Customer":
        return False
    ticket_name = str(ticket_name)
    actor = frappe.session.user
    portal = _customer_portal_publication.get()
    outbound = _customer_outbound_intent.get()
    return bool(
        (portal and portal[0] is document and portal[1:] == (ticket_name, actor))
        or (outbound and outbound[3] is document and outbound[0] == ticket_name and outbound[2] == actor)
    )


@contextmanager
def portal_initial_communication_scope(ticket):
    """Permit only the requester Communication made by native Portal intake."""
    token = _portal_initial_communication.set((str(ticket), frappe.session.user))
    try:
        yield
    finally:
        _portal_initial_communication.reset(token)


def portal_ticket_reference(doctype, name):
    """Find Portal provenance for a Ticket or a native Communication chain."""
    seen = set()
    pending = [(doctype, name)]
    while pending:
        doctype, name = pending.pop()
        if not name or (doctype, name) in seen:
            continue
        seen.add((doctype, name))
        if doctype == "HD Ticket":
            if frappe.db.get_value(doctype, name, "custom_intake_method") == "Portal":
                return str(name)
        elif doctype == "Communication":
            row = frappe.db.get_value(
                doctype, name, ["reference_doctype", "reference_name", "in_reply_to"], as_dict=True,
            )
            if row:
                pending.extend((
                    (row.reference_doctype, row.reference_name), ("Communication", row.in_reply_to),
                ))
    return None


def _portal_communication_reference(doc):
    return (
        portal_ticket_reference(doc.get("reference_doctype"), doc.get("reference_name"))
        or portal_ticket_reference("Communication", doc.get("in_reply_to"))
    )


def classify_actor_roles(roles, *, linked_hd_customers=()):
    """Classify an actor without treating System User as internal."""

    assigned = set(roles or ())

    customers = {
        str(name).strip()
        for name in (linked_hd_customers or ())
        if str(name).strip()
    }

    internal = bool(assigned & INTERNAL_ROLES)
    partner = bool(assigned & PARTNER_ROLES)
    customer_role = "Customer" in assigned

    # Mixed audience roles are security-sensitive.
    if sum((internal, partner, customer_role)) != 1:
        return "unknown"

    if internal:
        return "internal"

    if partner:
        return "partner"

    if len(customers) == 1:
        return "customer"

    return "unknown"


def can_view_communication(
    *,
    ticket_read_allowed,
    actor_kind,
    audience,
    is_ticket_customer=False,
):
    """Apply audience containment after ticket authorisation."""

    if not ticket_read_allowed:
        return False

    if actor_kind == "internal":
        return True

    if actor_kind == "customer":
        return (
            bool(is_ticket_customer)
            and audience == "Customer"
        )

    # Partner Communication access belongs to a future,
    # separately authorised Partner workflow.
    return False

def get_current_actor_access(ticket_name, *, for_update=False, ticket_doc=None):
    """Resolve Communication access from the authenticated session.

    Never accept an actor identity, ticket ownership decision,
    or permission result from a client request.
    """

    ticket_name = str(ticket_name or "").strip()

    user = frappe.session.user or "Guest"
    roles = current_roles(user, for_update=for_update)

    if for_update:
        account = frappe.db.get_value(
            "User", user, ["enabled", "user_type"], as_dict=True, for_update=True,
        )
        if not roles or not account or not account.enabled:
            return {
                "actor_kind": "unknown",
                "ticket_read_allowed": False,
                "is_ticket_customer": False,
                "roles": frozenset(),
            }

    linked_hd_customers = []

    if "Customer" in roles:
        linked_hd_customers = list(get_customer(user))

    actor_kind = classify_actor_roles(
        roles,
        linked_hd_customers=linked_hd_customers,
    )

    ticket_read_allowed = bool(
        ticket_name
        and frappe.has_permission(
            "HD Ticket",
            "read",
            doc=ticket_name if ticket_doc is None else ticket_doc,
        )
    )

    is_ticket_customer = False

    if ticket_read_allowed and actor_kind == "customer":
        ticket_hd_customer = frappe.db.get_value(
            "HD Ticket",
            ticket_name,
            "customer",
        )

        is_ticket_customer = bool(
            ticket_hd_customer
            and len(linked_hd_customers) == 1
            and linked_hd_customers[0] == ticket_hd_customer
        )

    return {
        "actor_kind": actor_kind,
        "ticket_read_allowed": ticket_read_allowed,
        "is_ticket_customer": is_ticket_customer,
        "roles": frozenset(roles),
    }


def current_roles(user, *, for_update=False, wait=True):
    """Return the role set, or a fail-closed empty set on stale authority."""

    roles = set(frappe.get_roles(user) or ())

    if not for_update:
        return roles

    from frappe.permissions import AUTOMATIC_ROLES

    persisted = set(frappe.db.get_values(
        "Has Role",
        {"parent": user, "parenttype": "User", "parentfield": "roles"},
        "role",
        pluck=True,
        for_update=True,
        wait=wait,
    ))

    if roles.difference(AUTOMATIC_ROLES) != persisted.difference(AUTOMATIC_ROLES):
        return set()

    return persisted.union(roles.intersection(AUTOMATIC_ROLES))

def classify_new_customer_communication(doc, method=None):
    """Classify a new, authenticated Customer-originated message.

    This function is intended for the Communication before_insert
    lifecycle hook.

    A caller cannot request an audience classification through
    a Communication field. Classification is derived exclusively
    from the authenticated session and saved ticket identity.
    """

    from telephony.customer_ticket_followup import ATTACHMENT_MANIFEST_FIELD, classify_followup_communication

    if doc.get(ATTACHMENT_MANIFEST_FIELD) is not None:
        frappe.throw("Customer follow-up attachment evidence cannot be supplied directly.", frappe.PermissionError)

    supplied_audience = str(
        doc.get("custom_telectro_audience") or ""
    ).strip()

    if supplied_audience:
        frappe.throw(
            "Communication audience cannot be supplied directly.",
            frappe.PermissionError,
        )

    portal_publication = _customer_portal_publication.get()

    if portal_publication is not None:
        expected_document, expected_ticket, expected_actor = portal_publication

        current_actor = str(
            getattr(frappe.session, "user", "") or ""
        ).strip()

        valid_publication = all((
            doc is expected_document,
            doc.get("reference_doctype") == "HD Ticket",
            str(doc.get("reference_name") or "") == expected_ticket,
            doc.get("sent_or_received") == "Sent",
            doc.get("communication_type") == "Communication",
            doc.get("communication_medium") == "Other",
            str(doc.get("sender") or "").strip() == expected_actor,
            current_actor == expected_actor,
            not doc.get("recipients"),
            not doc.get("cc"),
            not doc.get("bcc"),
            not doc.get("email_account"),
            not doc.get("in_reply_to"),
            not doc.get("message_id"),
        ))

        if not valid_publication:
            frappe.throw(
                "Portal Communication does not match the authorised publication.",
                frappe.PermissionError,
            )

        doc.custom_telectro_audience = "Customer"
        return

    if classify_followup_communication(doc):
        return

    portal_ticket = _portal_communication_reference(doc)
    if portal_ticket:
        actor = frappe.session.user
        if not (
            _portal_initial_communication.get() == (portal_ticket, actor)
            and doc.get("reference_doctype") == "HD Ticket"
            and doc.get("sent_or_received") == "Received"
            and doc.get("communication_medium") == "Email"
            and doc.get("sender") == actor
            and not any(doc.get(field) for field in ("recipients", "cc", "bcc", "in_reply_to"))
        ):
            frappe.throw("Use controlled Portal publication for this Ticket.", frappe.PermissionError)

    if _managed_acknowledgement.get() is doc:
        if not (
            doc.reference_doctype == "HD Ticket" and doc.reference_name
            and doc.sent_or_received == "Sent" and doc.communication_type == "Communication"
            and doc.communication_medium == "Email" and doc.message_id and doc.recipients
            and not doc.cc and not doc.bcc
        ):
            frappe.throw("Invalid confirmed Ticket acknowledgement.", frappe.PermissionError)
        doc.custom_telectro_audience = "Customer"
        return

    # Explicit Customer-directed outbound operations are authorised
    # by a temporary server-side scope, never by client fields.
    outbound_intent = _customer_outbound_intent.get()

    if outbound_intent is not None:
        expected_ticket, expected_recipient, expected_actor, expected_document = (
            outbound_intent
        )

        current_actor = str(
            getattr(frappe.session, "user", "") or ""
        ).strip()

        valid_outbound = all((
            doc is expected_document,
            doc.get("reference_doctype") == "HD Ticket",
            str(doc.get("reference_name") or "") == expected_ticket,
            doc.get("sent_or_received") == "Sent",
            doc.get("communication_type") == "Communication",
            doc.get("communication_medium") == "Email",
            str(doc.get("sender") or "").strip() == expected_actor,
            str(doc.get("recipients") or "").strip()
                == expected_recipient,
            current_actor == expected_actor,
            not doc.get("cc"),
            not doc.get("bcc"),
        ))

        if not valid_outbound:
            frappe.throw(
                "Customer-directed Communication does not match "
                "the authorised outbound operation.",
                frappe.PermissionError,
            )

        doc.custom_telectro_audience = "Customer"
        return

    if doc.get("reference_doctype") != "HD Ticket":
        return

    if doc.get("sent_or_received") != "Received":
        return

    ticket_name = str(
        doc.get("reference_name") or ""
    ).strip()

    user = str(
        getattr(frappe.session, "user", "") or ""
    ).strip()

    sender = str(
        doc.get("sender") or ""
    ).strip()

    if not ticket_name or not user or user == "Guest":
        return

    if sender != user:
        return

    context = get_current_actor_access(ticket_name)

    if (
        context["actor_kind"] == "customer"
        and context["ticket_read_allowed"]
        and context["is_ticket_customer"]
    ):
        doc.custom_telectro_audience = "Customer"

def validate_communication_audience_integrity(doc, method=None):
    """Protect the audience and provenance of saved ticket messages.

    This validation is for the normal Document save lifecycle.
    Controlled historical classification requires a separate,
    explicitly authorised workflow.
    """

    from telephony.customer_ticket_followup import ATTACHMENT_MANIFEST_FIELD

    previous = doc.get_doc_before_save()

    if previous is None:
        return

    if doc.get(ATTACHMENT_MANIFEST_FIELD) != previous.get(ATTACHMENT_MANIFEST_FIELD):
        frappe.throw("Customer follow-up attachment evidence cannot be changed.", frappe.PermissionError)

    if _portal_communication_reference(doc) or _portal_communication_reference(previous):
        if any(
            (doc.get(field) or "") != (previous.get(field) or "")
            for field in (
                "reference_doctype", "reference_name", "sent_or_received", "communication_medium",
                "communication_type", "email_account", "in_reply_to", "message_id",
                "sender", "recipients", "cc", "bcc", "content", "subject",
            )
        ):
            frappe.throw("Portal Communication provenance and content cannot be changed.", frappe.PermissionError)

    if (
        previous.get("reference_doctype") != "HD Ticket"
        and doc.get("reference_doctype") != "HD Ticket"
    ):
        return

    old_audience = previous.get("custom_telectro_audience") or ""
    new_audience = doc.get("custom_telectro_audience") or ""

    if old_audience != new_audience:
        frappe.throw(
            "Communication audience cannot be changed after creation.",
            frappe.PermissionError,
        )

    if not old_audience:
        return

    protected_fields = (
        "reference_doctype",
        "reference_name",
        "sender",
        "sent_or_received",
        "recipients",
        "cc",
        "bcc",
    )

    changed = [
        field
        for field in protected_fields
        if (previous.get(field) or "") != (doc.get(field) or "")
    ]

    if changed:
        frappe.throw(
            "Classified Communication provenance cannot be changed.",
            frappe.PermissionError,
        )

def require_customer_update_authority(ticket_name, recipient):
    """Verify current Email publication authority in the caller's transaction."""
    from telephony.ticket_intake_method import _portal_customers

    _require_root()
    ticket_name = str(ticket_name or "").strip()
    recipient = str(recipient or "").strip()

    if not ticket_name or not recipient:
        raise frappe.PermissionError(
            "Customer ticket and recipient are required."
        )

    # A Ticket lock does not refresh a REPEATABLE READ snapshot. Use current
    # reads for publication-specific authority, including revalidation before insert.
    try:
        ticket = frappe.get_doc("HD Ticket", ticket_name, for_update=True)
    except frappe.DoesNotExistError as exc:
        raise frappe.PermissionError("Ticket Customer identity is required.") from exc
    actor = get_current_actor_access(ticket_name, for_update=True, ticket_doc=ticket)

    if not (actor["actor_kind"] == "internal" and actor["ticket_read_allowed"]):
        raise frappe.PermissionError("Internal ticket access is required.")

    if not frappe.has_permission("HD Ticket", "write", doc=ticket):
        raise frappe.PermissionError("Ticket write permission is required.")

    if (ticket.get("custom_intake_method") or "").strip() == "Portal":
        raise frappe.PermissionError("Use controlled Portal publication for this Ticket.")
    if not ticket.get("customer"):
        raise frappe.PermissionError("Ticket Customer identity is required.")

    customer_initiated = (
        bool(ticket.get("via_customer_portal"))
        or (ticket.get("custom_request_source") or "").strip() == "Customer"
    )
    if customer_initiated and recipient != str(ticket.get("raised_by") or "").strip():
        raise frappe.PermissionError("Recipient must match the ticket raiser.")

    recipient_roles = current_roles(recipient, for_update=True)
    if not frappe.db.get_value("User", recipient, "enabled", for_update=True):
        raise frappe.PermissionError("Customer recipient account must be enabled.")

    linked_customers = list(_portal_customers(recipient, for_update=True))
    recipient_kind = classify_actor_roles(recipient_roles, linked_hd_customers=linked_customers)
    if recipient_kind != "customer" or linked_customers != [ticket.get("customer")]:
        raise frappe.PermissionError("Recipient does not belong to the ticket Customer.")

    validate_ticket_assignment_rights(ticket, roles=actor["roles"], for_update=True)
    return recipient


@contextmanager
def customer_outbound_communication_scope(ticket_name, recipient, *, document):
    """Allow one trusted Customer-directed Communication operation.

    The scope is server-side, request-local and cannot be supplied
    through a Communication field or HTTP request parameter.
    """

    ticket_name = str(ticket_name or "").strip()

    verified_recipient = require_customer_update_authority(
        ticket_name,
        recipient,
    )

    actor = str(
        getattr(frappe.session, "user", "") or ""
    ).strip()

    intent = (
        ticket_name,
        verified_recipient,
        actor,
        document,
    )

    token = _customer_outbound_intent.set(intent)

    try:
        yield
    finally:
        _customer_outbound_intent.reset(token)
