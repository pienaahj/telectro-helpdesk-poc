"""Server-owned provenance for trusted HD Ticket creation operations."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import frappe
from helpdesk.helpdesk.doctype.hd_ticket.api import new as native_create
from helpdesk.utils import get_customer, is_agent

from telephony.customer_communication_privacy import classify_actor_roles, current_roles

FIELD = "custom_intake_method"


@dataclass
class _CreationIntent:
    method: str
    ticket: object | None
    portal_identity: dict | None = None
    active: bool = True
    consumed: bool = False


_intent = ContextVar("telectro_ticket_intake_method", default=None)


@contextmanager
def ticket_creation(method, ticket=None, *, portal_identity=None):
    """Limit provenance to one Ticket and revoke it on every exit path."""
    if method == "Portal" and portal_identity is None:
        frappe.throw("Customer Portal creation requires an authorized identity.", frappe.PermissionError)
    intent = _CreationIntent(method, ticket, portal_identity)
    token = _intent.set(intent)
    try:
        yield intent
    finally:
        intent.active = False
        intent.ticket = None
        intent.portal_identity = None
        _intent.reset(token)


def bind_native_ticket(ticket, method=None):
    """Bind the first insert before custom callbacks can create other Tickets."""
    intent = _intent.get()
    if intent is not None and intent.active and intent.ticket is None:
        intent.ticket = ticket


def enforce_method(ticket, method=None):
    if not ticket.meta.has_field(FIELD):
        return

    if ticket.flags.in_insert:
        intent = _intent.get()
        value = ""
        if intent is not None and intent.active and intent.ticket is ticket and not intent.consumed:
            intent.consumed = True
            value = intent.method
        ticket.set(FIELD, value)
        return

    previous = ticket.get_doc_before_save()
    if previous is None:
        frappe.throw("Could not verify Ticket Intake Method.", frappe.ValidationError)
    ticket.set(FIELD, previous.get(FIELD))


def validate_portal_creation(ticket, method=None):
    """Verify the bound identity after native Ticket validation and before the write."""
    intent = _intent.get()
    if (
        intent is None
        or not intent.active
        or intent.ticket is not ticket
        or intent.portal_identity is None
    ):
        return
    identity = intent.portal_identity
    if (
        not intent.consumed
        or ticket.get(FIELD) != "Portal"
        or ticket.get("via_customer_portal") != 1
        or frappe.session.user != identity["raised_by"]
        or ticket.owner != identity["raised_by"]
        or any((ticket.get(field) or "") != value for field, value in identity.items())
    ):
        frappe.throw("Ticket identity does not match the authorized Customer Portal context.", frappe.PermissionError)


def protect_direct_change(ticket, method=None):
    if not ticket.meta.has_field(FIELD):
        return

    persisted = frappe.db.get_value("HD Ticket", ticket.name, FIELD, as_dict=True, for_update=True)
    if persisted is None or ticket.get(FIELD) != persisted.get(FIELD):
        frappe.throw("Ticket Intake Method is server-managed.", frappe.PermissionError)


def _require_authenticated_user():
    if not frappe.session.user or frappe.session.user == "Guest":
        frappe.throw("Ticket creation requires an authenticated user.", frappe.PermissionError)


def _deny_partner_ticket_creation():
    user = str(frappe.session.user or "").strip()

    if user == "Administrator":
        return

    from telephony.partner_create import _is_partner_user

    if _is_partner_user(user):
        frappe.throw(
            "Partner users must create Tickets through the dedicated Partner workflow.",
            frappe.PermissionError,
        )


@frappe.whitelist(methods=["POST"])
def create_agent_ticket(doc, attachments=None):
    _require_authenticated_user()
    _deny_partner_ticket_creation()
    if not (is_agent() or "System Manager" in frappe.get_roles()):
        frappe.throw("Agent Ticket creation requires Helpdesk Agent access.", frappe.PermissionError)

    with ticket_creation("Manual"):
        return native_create(doc, [] if attachments is None else attachments)


def _portal_customers(user, *, for_update=False):
    """Resolve the HD Customer links with an optional current locking read."""
    if not for_update:
        return get_customer(user)
    return frappe.db.sql("""
        SELECT link.link_name
        FROM `tabDynamic Link` link
        JOIN `tabContact` contact ON contact.name = link.parent
        WHERE link.parentfield = 'links'
          AND link.parenttype = 'Contact'
          AND link.link_doctype = 'HD Customer'
          AND (link.parent = %s OR contact.email_id = %s)
        FOR UPDATE
    """, (user, user), pluck=True)


def _is_agent(user, roles, *, for_update=False):
    if user == "Administrator" or roles.intersection({"Agent", "Agent Manager"}):
        return True
    return bool(frappe.db.get_value(
        "HD Agent", user, "name", for_update=for_update,
    ))


def customer_portal_identity(user, *, for_update=False):
    """Resolve one existing, enabled Customer Portal identity for an exact user.

    This is the same identity model used for Portal creation. It is also used
    when establishing correspondence for an already-recorded Portal Ticket.
    Locking reads defeat an older REPEATABLE READ snapshot at the decision point.
    """
    user = str(user or "").strip()
    account = frappe.db.get_value(
        "User", user, ["enabled", "user_type"], as_dict=True, for_update=for_update,
    )
    roles = current_roles(user, for_update=for_update)
    if (
        user == "Administrator"
        or not account
        or not account.enabled
        or account.user_type != "Website User"
        or not roles
        or _is_agent(user, roles, for_update=for_update)
    ):
        frappe.throw("Customer Portal Ticket creation requires an enabled Customer Portal account.", frappe.PermissionError)

    customers = _portal_customers(user, for_update=for_update)
    if len(customers) != 1 or classify_actor_roles(roles, linked_hd_customers=customers) != "customer":
        frappe.throw("Customer Portal Ticket creation requires a single authorized Customer.", frappe.PermissionError)

    customer = customers[0]
    erp_customer = frappe.db.get_value(
        "HD Customer", customer, "custom_erp_customer", for_update=for_update,
    )
    contacts = frappe.db.get_values(
        "Contact", {"email_id": user}, "name", pluck=True, limit=2, for_update=for_update,
    )
    if (
        not erp_customer
        or len(contacts) > 1
        or (contacts and _portal_customers(contacts[0], for_update=for_update) != customers)
    ):
        frappe.throw("Could not establish the Customer Portal Ticket identity.", frappe.PermissionError)

    return {
        "raised_by": user,
        "contact": contacts[0] if contacts else "",
        "customer": customer,
        "custom_customer": erp_customer,
    }


@contextmanager
def _portal_creation_writes():
    from telephony.authority_state import _authority_savepoint

    # Frappe clears its realtime queue on a full rollback. A savepoint
    # rollback must also discard events queued by the rejected creation.
    queued = len(getattr(frappe.local, "_realtime_log", ()))
    try:
        with _authority_savepoint():
            yield
    except BaseException:
        realtime_log = getattr(frappe.local, "_realtime_log", None)
        if realtime_log is not None:
            del realtime_log[queued:]
        raise


@frappe.whitelist(methods=["POST"])
def create_portal_ticket(doc, attachments=None):
    _require_authenticated_user()
    from telephony.authority_state import _authority_root
    from telephony.initial_portal_arrival import _capture_initial_arrival

    with _authority_root(), _portal_creation_writes():
        _deny_partner_ticket_creation()
        identity = customer_portal_identity(frappe.session.user, for_update=True)
        for field, value in identity.items():
            if doc.get(field) not in (None, "", value):
                frappe.throw("Ticket identity does not match the authorized Customer Portal context.", frappe.PermissionError)

        # Native creation completes the Communication and auto-assignment callbacks.
        with ticket_creation("Portal", portal_identity=identity) as intent:
            result = native_create({**doc, **identity}, [] if attachments is None else attachments)
            if not intent.consumed or not intent.ticket or str(intent.ticket.name) != str(result.name):
                frappe.throw("Could not verify the newly created Portal Ticket.", frappe.ValidationError)
            _capture_initial_arrival(intent.ticket, identity["raised_by"])
        return result
