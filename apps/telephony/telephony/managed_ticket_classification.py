"""Controlled classification of an already claimed managed Ticket."""

import json
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass

import frappe

from telephony.authority_state import _authority_root, _require_new_authority_operation
from telephony.data_request_intake import DATA_REQUEST
from telephony.email_authority import current_service_entitlements
from telephony.email01_validation import _evaluate_entitlement
from telephony.managed_ticket_access import technician_eligible
from telephony.managed_ticket_promotion import is_managed_ticket, promoted_pending
from telephony.pending_email_replies import PENDING_INTAKE, prior_payload
from telephony.telectro_ticket_routing import AREA_TO_TEAM

_IDENTITY_FIELDS = (
    "email_account", "customer", "custom_customer", "contact", "raised_by",
    "custom_fulfilment_party", "custom_fulfilment_partner", "custom_request_source",
)
_ROUTE_FIELDS = ("custom_service_area", "agent_group", "custom_site_group")


_native_save = ContextVar("telectro_managed_classification_save", default=None)
_preflight = ContextVar("telectro_managed_classification_preflight", default=None)


class ClassificationConflict(frappe.ValidationError):
    """The candidate changed and the enclosing transaction must be discarded."""


@dataclass
class _ClassificationPreflight:
    ticket: object
    db: object
    actor: str
    facts: object
    previous: tuple
    route: tuple
    pending_name: str
    pending: object
    provenance: dict
    entitlements: tuple
    active: bool = True

    def revoke(self):
        self.active = False


def _ticket_context(ticket):
    fields = ("creation", "modified", "custom_intake_method", *_IDENTITY_FIELDS, *_ROUTE_FIELDS)
    return (str(ticket.name), *(ticket.get(field) for field in fields))


def _proposed_route(ticket, area):
    return (area, ticket.agent_group, ticket.custom_site_group)


def _pending_matches(pending, name, ticket):
    return (
        pending.name == name and pending.processing_state == "Promoted"
        and str(pending.promoted_ticket) == str(ticket.name)
    )


def _destination_team(facts, pending, area):
    team = AREA_TO_TEAM.get(area)
    if (
        not facts or not facts.allow_promotion or not team or area == DATA_REQUEST
        or area not in facts.enrollment.service_areas
        or facts.enrollment.dedicated_service_area not in (None, area)
        or facts.receiving != (pending.email_account, pending.receiving_folder or None)
    ):
        return None
    return team


@contextmanager
def _classification_preflight(previous, pending_name, route, *, document=None):
    """Prepare one route in the caller's transaction before its first Ticket lock."""
    from telephony.structured_email_intake import _synthetic_intake

    facts = _synthetic_intake.get()
    actor = frappe.session.user
    if not facts or not actor or actor == "Guest" or not previous or not pending_name:
        yield
        return

    _require_new_authority_operation()
    pending = frappe.get_doc(PENDING_INTAKE, pending_name, for_update=True)
    if not _pending_matches(pending, pending_name, previous):
        raise ClassificationConflict("Managed Ticket promotion changed. Refresh and retry.")
    provenance = prior_payload(pending).get("established_authority") or {}
    area, _, campus = route
    receiver_policy = provenance.get("source") == "receiver" and _destination_team(facts, pending, area)
    with _authority_root() if receiver_policy else nullcontext():
        entitlements = facts.entitlements
        if receiver_policy:
            entitlements = current_service_entitlements(previous.custom_customer, campus or None)

        db = frappe.local.db
        evidence = _ClassificationPreflight(
            document, db, actor, facts, _ticket_context(previous), route,
            pending_name, pending, provenance, entitlements,
        )
        db.before_commit.add(evidence.revoke)
        db.before_rollback.add(evidence.revoke)
        token = _preflight.set(evidence)
        try:
            yield
        finally:
            evidence.revoke()
            _preflight.reset(token)


@contextmanager
def _native_classification_save(ticket):
    with ExitStack() as scope:
        token = _native_save.set((ticket, scope))
        try:
            yield
        finally:
            _native_save.reset(token)


def _prepare_native_classification(ticket):
    """Called after native write permission and before the native latest-row lock."""
    from telephony.structured_email_intake import _receive_owner, _synthetic_intake

    entry = _native_save.get()
    if (
        not entry or entry[0] is not ticket or not _synthetic_intake.get()
        or _preflight.get() is not None or ticket.is_new()
        # REST resource updates load this instance FOR UPDATE. Document-method
        # dispatch can already have run check_if_latest on this instance.
        or ticket.flags.for_update or ticket.get_doc_before_save() is not None
        or _receive_owner.get() is not None
    ):
        return
    previous = frappe.get_doc("HD Ticket", ticket.name)
    if previous.custom_intake_method != "Email":
        return
    route = _proposed_route(ticket, ticket.custom_service_area)
    if route == _proposed_route(previous, previous.custom_service_area):
        return
    pending_name = promoted_pending(previous.name)
    if pending_name:
        entry[1].enter_context(_classification_preflight(previous, pending_name, route, document=ticket))


def _checked_preflight(ticket, previous, area, *, bind_handoff=False):
    from telephony.structured_email_intake import _synthetic_intake

    evidence = _preflight.get()
    if (
        evidence is None or not evidence.active or evidence.db is not frappe.local.db
        or evidence.actor != frappe.session.user or evidence.facts is not _synthetic_intake.get()
        or evidence.ticket is not (None if bind_handoff else ticket)
    ):
        frappe.throw("Managed classification requires an authorized preflight.", frappe.PermissionError)
    if (
        str(ticket.name) != evidence.previous[0]
        or evidence.previous != _ticket_context(previous)
        or evidence.route != _proposed_route(ticket, area)
        or not _pending_matches(evidence.pending, evidence.pending_name, previous)
        or evidence.provenance != (prior_payload(evidence.pending).get("established_authority") or {})
    ):
        raise ClassificationConflict("Managed Ticket classification changed. Refresh and retry.")
    if bind_handoff:
        evidence.ticket = ticket
    return evidence


def _recheck_native_classification(ticket):
    evidence = _preflight.get()
    if evidence is not None and evidence.ticket is ticket:
        _checked_preflight(ticket, ticket.get_doc_before_save(), ticket.custom_service_area)


def eligible_destination(ticket, area, technician, *, previous):
    from telephony.structured_email_intake import _synthetic_intake

    if not _synthetic_intake.get():
        return None
    evidence = _checked_preflight(ticket, previous, area)
    team = _destination_team(evidence.facts, evidence.pending, area)
    if not team:
        return None
    decision, _ = _evaluate_entitlement(
        evidence.entitlements, previous.custom_customer, area, ticket.custom_site_group or None,
    )
    if decision.decision != "allowed":
        return None
    destination = frappe._dict(ticket.as_dict())
    destination.update(agent_group=team, custom_service_area=area)
    return team if technician_eligible(destination, technician) else None


def _authorize_handoff_classification(ticket, area, recipient):
    from telephony.structured_email_intake import _synthetic_intake

    if not _synthetic_intake.get():
        return None
    _checked_preflight(ticket, ticket, area, bind_handoff=True)
    return eligible_destination(ticket, area, recipient, previous=ticket)


def _current_open_todos(ticket):
    return frappe.db.sql(
        """SELECT name, allocated_to FROM `tabToDo`
           WHERE reference_type = 'HD Ticket' AND reference_name = %s AND status = 'Open'
           LIMIT 2 FOR UPDATE""",
        ticket, as_dict=True,
    )


def validate_classification(ticket):
    from telephony.telectro_claim import _is_operational_intervention_user

    previous = ticket.get_doc_before_save()
    if previous is None:
        return
    if any(ticket.get(field) != previous.get(field) for field in _IDENTITY_FIELDS):
        frappe.throw("Managed intake identity cannot be changed by editing the Ticket.", frappe.PermissionError)
    previous_assign = previous.get("_assign")
    if ticket.get("_assign") not in (None, previous_assign):
        frappe.throw("Use Claim, Release or Controlled Handoff to change ownership.", frappe.PermissionError)
    ticket.set("_assign", previous_assign)
    _recheck_native_classification(ticket)
    if all(ticket.get(field) == previous.get(field) for field in _ROUTE_FIELDS):
        return
    owners = [row.allocated_to for row in _current_open_todos(ticket.name)]
    user = frappe.session.user
    if len(owners) != 1 or (user != owners[0] and not _is_operational_intervention_user(user)):
        frappe.throw("Claim the managed Ticket before classifying it.", frappe.PermissionError)
    if previous_assign != json.dumps(owners):
        frappe.throw("Managed Ticket ownership changed. Refresh and retry.", frappe.PermissionError)
    team = eligible_destination(ticket, ticket.custom_service_area, owners[0], previous=previous)
    if not team or ticket.agent_group not in (previous.agent_group, team):
        frappe.throw("The proposed classification or owner is outside the authorized route.", frappe.PermissionError)
    ticket.agent_group = team


def protect_direct_routing_change(ticket, method=None):
    if not is_managed_ticket(ticket):
        return
    previous = ticket.get_doc_before_save()
    if previous and any(
        ticket.get(field) != previous.get(field)
        for field in (*_IDENTITY_FIELDS, *_ROUTE_FIELDS, "_assign", "custom_contextual_assignment_hold")
    ):
        frappe.throw("Managed Ticket routing changes require a validated save.", frappe.PermissionError)
