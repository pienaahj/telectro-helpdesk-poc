"""Server-owned provenance for trusted HD Ticket creation operations."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import frappe
from helpdesk.helpdesk.doctype.hd_ticket.api import new as native_create
from helpdesk.utils import is_agent

FIELD = "custom_intake_method"


@dataclass
class _CreationIntent:
    method: str
    ticket: object | None
    active: bool = True
    consumed: bool = False


_intent = ContextVar("telectro_ticket_intake_method", default=None)


@contextmanager
def ticket_creation(method, ticket=None):
    """Limit provenance to one Ticket and revoke it on every exit path."""
    intent = _CreationIntent(method, ticket)
    token = _intent.set(intent)
    try:
        yield
    finally:
        intent.active = False
        intent.ticket = None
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


@frappe.whitelist(methods=["POST"])
def create_portal_ticket(doc, attachments=None):
    # The public Helpdesk route requires login. Native insert then enforces
    # Ticket create permission and applies the existing Portal validation.
    _require_authenticated_user()
    _deny_partner_ticket_creation()
    with ticket_creation("Portal"):
        return native_create(doc, [] if attachments is None else attachments)
