"""Read the minimum Location context needed by the Desk HD Ticket form."""

import frappe

from telephony.telectro_site_guard import _is_ticket_selectable_terminal_campus


def _visible_row(doctype, filters, fields):
    if not frappe.has_permission(doctype, "read"):
        return None
    rows = frappe.get_list(doctype, filters=filters, fields=fields, limit_page_length=1)
    return rows[0] if rows else None


@frappe.whitelist()
def get_context(campus: str, customer: str | None = None, hd_customer: str | None = None):
    """Return a Campus classification and a permitted default, without Location data."""
    user = frappe.session.user
    if (
        user == "Guest"
        or frappe.db.get_value("User", user, "user_type") != "System User"
        or not frappe.has_permission("HD Ticket", "read")
    ):
        raise frappe.PermissionError("Desk Ticket access is required.")

    campus = (campus or "").strip()
    if not campus:
        return None

    customer = (customer or "").strip()
    hd_customer = (hd_customer or "").strip()
    if hd_customer:
        bridge = _visible_row("HD Customer", {"name": hd_customer}, ["custom_erp_customer"])
        if not bridge or not bridge.custom_erp_customer:
            return None
        if customer and customer != bridge.custom_erp_customer:
            return None
        customer = bridge.custom_erp_customer

    if customer and not _visible_row("Customer", {"name": customer}, ["name"]):
        return None

    filters = {"name": campus, "is_group": 1, "parent_location": "Pilot Sites"}
    if customer:
        filters["custom_customer"] = customer
    if not _visible_row("Location", filters, ["name"]):
        return None

    terminal = _is_ticket_selectable_terminal_campus({"custom_site_group": campus})
    buildings = None
    if not terminal:
        buildings = _visible_row("Location", {
            "name": f"{campus} - Buildings", "parent_location": campus, "is_group": 1,
        }, ["name"])
    return {"terminal": terminal, "default_category": "Buildings" if buildings else None}
