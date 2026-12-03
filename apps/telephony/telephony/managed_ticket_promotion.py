"""Private promotion and provenance for managed inbound Tickets."""

from contextlib import contextmanager
from contextvars import ContextVar
from html import escape

import frappe

from telephony.data_request_intake import DATA_REQUEST
from telephony.email01_validation import ticket_candidate
from telephony.pending_email_replies import PENDING_INTAKE, actionability, resolve_submission, unresolved_service_authority
from telephony.telectro_ticket_routing import AREA_TO_TEAM, DEFAULT_TEAM
from telephony.ticket_intake_method import ticket_creation

_inserting = ContextVar("telectro_managed_ticket_insert", default=None)
_linking = ContextVar("telectro_managed_ticket_link", default=None)


@contextmanager
def _bound(scope, value):
    token = scope.set(value)
    try:
        yield
    finally:
        scope.reset(token)


def inserting_managed_ticket(ticket):
    return _inserting.get() is ticket


def promoted_pending(ticket, *, for_update=False):
    if not ticket:
        return None
    return frappe.db.get_value(PENDING_INTAKE, {
        "promoted_ticket": str(ticket), "processing_state": "Promoted",
    }, "name", ignore=not for_update, for_update=for_update)


def is_managed_ticket(ticket):
    return inserting_managed_ticket(ticket) or (
        ticket.get("custom_intake_method") == "Email" and bool(promoted_pending(ticket.name))
    )


def may_establish_promotion(pending):
    operation = _linking.get()
    return operation is not None and operation[0] is pending and operation[1] == pending.promoted_ticket


def promote_pending(pending, parsed, facts, sender, previous, subject):
    """Use the receipt owner's transaction and the caller's pending row lock."""
    from telephony.structured_email_intake import _require_receiving_scope

    scope = _require_receiving_scope()
    if (
        not scope.allow_promotion or not facts.allow_promotion
        or (pending.email_account, pending.receiving_folder or None) != scope.receiving
        or facts.receiving != scope.receiving or facts.enrollment != scope.enrollment
    ):
        return None
    if pending.promoted_ticket:
        return pending.promoted_ticket

    result = resolve_submission(parsed, facts, sender)
    if unresolved_service_authority(parsed, result, previous) or not actionability(parsed, result, facts):
        return None
    area = result.accepted_values.get("service_area")
    team = AREA_TO_TEAM.get(area) if area else DEFAULT_TEAM
    if area == DATA_REQUEST or not team or not frappe.db.exists("HD Team", team):
        return None

    fields = ticket_candidate(result)
    fields.update(
        subject=(subject or "Email support request")[:140],
        description=escape(result.accepted_values["description"]).replace("\n", "<br>"),
        raised_by=sender.address,
        email_account=pending.email_account,
        custom_request_source="Customer",
        custom_fulfilment_party="Telectro",
        custom_contextual_assignment_hold=1,
        agent_group=team,
        _assign="[]",
    )
    ticket = frappe.get_doc({"doctype": "HD Ticket", **fields})
    with _bound(_inserting, ticket), ticket_creation("Email", ticket):
        ticket.insert(ignore_permissions=True)
    return ticket.name


def record_promotion(pending, ticket):
    """The sole application write path for the durable association."""
    with _bound(_linking, (pending, ticket)):
        pending.promoted_ticket = ticket
        pending.processing_state = "Promoted"
        pending.save(ignore_permissions=True)
