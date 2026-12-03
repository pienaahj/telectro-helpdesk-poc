"""Team and contextual coverage for promoted structured-email Tickets."""

import frappe

from telephony.customer_communication_privacy import PARTNER_ROLES
from telephony.managed_ticket_promotion import is_managed_ticket
from telephony.permissions import INTERNAL_BYPASS_ROLES
from telephony.service_coverage import get_matching_coverage_rows_for_ticket

TECHNICIAN = "TELECTRO-POC Role - Tech"


def _actor(user):
    roles = set(frappe.get_roles(user))
    if user == "Guest" or roles & PARTNER_ROLES:
        return "denied"
    if "Customer" in roles:
        return "customer"
    if user == "Administrator" or roles & INTERNAL_BYPASS_ROLES:
        return "intervention"
    identity = frappe.db.get_value("User", user, ("enabled", "user_type"))
    if TECHNICIAN in roles and identity == (1, "System User"):
        return "technician"
    return "denied"


def technician_eligible(ticket, user, *, for_update=False):
    if _actor(user) not in {"technician", "intervention"} or TECHNICIAN not in frappe.get_roles(user):
        return False
    if frappe.db.get_value("User", user, ("enabled", "user_type")) != (1, "System User"):
        return False
    if not frappe.db.exists("HD Team Member", {
        "parent": ticket.agent_group, "parenttype": "HD Team", "user": user,
    }):
        return False
    coverage = get_matching_coverage_rows_for_ticket(ticket, for_update=for_update)
    return not coverage or any(row.user == user for row in coverage)


def managed_ticket_has_permission(doc, ptype=None, user=None, debug=False):
    """Additional denial only. Helpdesk and DocPerm retain their existing checks."""
    if not is_managed_ticket(doc):
        return None
    user = user or frappe.session.user
    actor = _actor(user)
    if actor in {"intervention", "customer"}:
        return None
    if actor == "technician" and technician_eligible(doc, user):
        return None
    return False


def managed_ticket_query(user=None):
    user = user or frappe.session.user
    actor = _actor(user)
    if actor in {"intervention", "customer"}:
        return None
    ticket = "`tabHD Ticket`"
    unmanaged = f"""NOT EXISTS (
        SELECT 1 FROM `tabTELECTRO Pending Email Intake` p
        WHERE p.promoted_ticket = CAST({ticket}.name AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci
            AND p.processing_state = 'Promoted'
    )"""
    if actor != "technician":
        return unmanaged
    employee = frappe.db.escape(user)
    return f"""({unmanaged} OR (
        EXISTS (
            SELECT 1 FROM `tabHD Team Member` member
            WHERE member.parent = {ticket}.agent_group
              AND member.parenttype = 'HD Team' AND member.user = {employee}
        )
        AND COALESCE((
            SELECT coverage.user = {employee}
            FROM `tabTELECTRO Service Coverage` coverage
            WHERE coverage.enabled = 1
              AND coverage.service_area = {ticket}.custom_service_area
              AND COALESCE({ticket}.custom_service_area, '') != ''
              AND (
                    (coverage.coverage_scope = 'Customer/Campus'
                        AND coverage.customer = {ticket}.custom_customer AND coverage.campus = {ticket}.custom_site_group)
                 OR (coverage.coverage_scope = 'Campus' AND coverage.campus = {ticket}.custom_site_group)
                 OR (coverage.coverage_scope = 'Customer' AND coverage.customer = {ticket}.custom_customer)
                 OR coverage.coverage_scope = 'Default'
              )
            ORDER BY FIELD(coverage.coverage_scope, 'Customer/Campus', 'Campus', 'Customer', 'Default'),
                     (coverage.user = {employee}) DESC
            LIMIT 1
        ), 1)
    ))"""

@frappe.whitelist()
def search_legacy_helpdesk(query, only_articles=False, qtype="and"):
    from helpdesk.search import search
    from telephony.managed_ticket_promotion import promoted_pending

    groups = search(query, only_articles=only_articles, qtype=qtype)
    for group in groups:
        if group["title"] == "Tickets":
            group["items"] = [
                row for row in group["items"] if (
                    not row or not promoted_pending(row["name"])
                    or frappe.has_permission("HD Ticket", "read", doc=str(row["name"]))
                )
            ]
    return groups
