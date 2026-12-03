"""Controlled classification of an already claimed managed Ticket."""

import frappe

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


def eligible_destination(ticket, area, technician):
    from telephony.structured_email_intake import _synthetic_intake

    pending = frappe.get_doc(PENDING_INTAKE, promoted_pending(ticket.name))
    facts = _synthetic_intake.get()
    team = AREA_TO_TEAM.get(area)
    if (
        not facts or not facts.allow_promotion or not team or area == DATA_REQUEST
        or area not in facts.enrollment.service_areas
        or facts.enrollment.dedicated_service_area not in (None, area)
        or facts.receiving != (pending.email_account, pending.receiving_folder or None)
    ):
        return None
    authority = prior_payload(pending).get("established_authority") or {}
    campus = ticket.custom_site_group or None
    entitlements = (
        current_service_entitlements(ticket.custom_customer, campus)
        if authority.get("source") == "receiver" else facts.entitlements
    )
    decision, _ = _evaluate_entitlement(entitlements, ticket.custom_customer, area, campus)
    if decision.decision != "allowed":
        return None
    destination = frappe._dict(ticket.as_dict())
    destination.update(agent_group=team, custom_service_area=area)
    return team if technician_eligible(destination, technician) else None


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
    if all(ticket.get(field) == previous.get(field) for field in _ROUTE_FIELDS):
        return
    owners = frappe.db.sql(
        """SELECT allocated_to FROM `tabToDo`
           WHERE reference_type = 'HD Ticket' AND reference_name = %s AND status = 'Open'
           LIMIT 2 FOR UPDATE""",
        ticket.name, pluck=True,
    )
    user = frappe.session.user
    if len(owners) != 1 or (user != owners[0] and not _is_operational_intervention_user(user)):
        frappe.throw("Claim the managed Ticket before classifying it.", frappe.PermissionError)
    team = eligible_destination(ticket, ticket.custom_service_area, owners[0])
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
