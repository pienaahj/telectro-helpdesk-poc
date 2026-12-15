"""Contain native Assignment Rule and Assign To operations for HD Tickets."""

from functools import wraps

import frappe
from frappe.utils import cint

from telephony.telectro_assign_sync import TERMINAL_TICKET_STATUSES, sync_ticket_assignments


TICKET = "HD Ticket"


def _contained(doctype):
    return doctype == TICKET and "telephony" in frappe.get_installed_apps()


def _open_assignments(ticket, fields, **filters):
    return frappe.db.get_values(
        "ToDo",
        {"reference_type": TICKET, "reference_name": str(ticket), "status": "Open", **filters},
        fields, as_dict=True, for_update=True, order_by="creation asc, name asc",
    )


def _lock_ticket(ticket):
    return frappe.db.get_value(TICKET, ticket, "status", for_update=True)


def lock_assignment_parent_before_insert(doc, method=None):
    """Guard native add, including aliases imported before patch installation."""
    if doc.reference_type != TICKET:
        return
    status = _lock_ticket(doc.reference_name) if doc.reference_name else None
    if not status:
        raise frappe.ValidationError("The assignment's HD Ticket is unavailable.")
    if doc.status == "Open" and status in TERMINAL_TICKET_STATUSES:
        raise frappe.ValidationError("A terminal Ticket cannot acquire an Open assignment.")


def _apply_ticket_rules(doc, name):
    from frappe.automation.doctype.assignment_rule import assignment_rule
    from frappe.desk.form import assign_to

    from telephony.customer_ticket_followup import active_reopening

    if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_setup_wizard:
        return
    if doc is None:
        doc = frappe.get_doc(TICKET, name, for_update=True)
    if active_reopening(doc):
        return
    status = _lock_ticket(doc.name)
    if status in TERMINAL_TICKET_STATUSES:
        sync_ticket_assignments(frappe._dict(name=doc.name, status=status))
        return

    # Use native rule priority, schedules, conditions and assignee selection.
    # The stock apply loop treats Closed rows as assignment candidates.
    rules = [
        frappe.get_cached_doc("Assignment Rule", row["name"])
        for row in assignment_rule.get_doctype_map(
            "Assignment Rule", TICKET, filters={"document_type": TICKET, "disabled": 0},
            order_by="priority desc",
        )
    ]
    if not rules:
        return
    rules = [rule for rule in rules if not rule.is_rule_not_applicable_today()]
    values = doc.as_dict()
    assignments = _open_assignments(doc.name, ["name", "assignment_rule"])
    if not assignments or any(rule.apply_unassign(values, assignments) for rule in rules):
        for rule in rules:
            if rule.apply_assign(values):
                break

    if _open_assignments(doc.name, "name") and any(rule.safe_eval("close_condition", values) for rule in rules):
        assign_to.close_all_assignments(TICKET, doc.name, ignore_permissions=True)


def _retire(ticket, status, ignore_permissions):
    from frappe.desk.form import assign_to

    _lock_ticket(ticket)
    assignments = _open_assignments(ticket, ["name", "allocated_to"])
    for assignment in assignments:
        assign_to.set_status(
            TICKET, ticket, todo=assignment.name, assign_to=assignment.allocated_to,
            status=status, ignore_permissions=ignore_permissions,
        )
    return bool(assignments)


def reject_legacy_ticket_assignment_job(method, kwargs):
    """Stop legacy job payloads before RQ can invoke a captured stock callable."""
    native_apply = "frappe.automation.doctype.assignment_rule.assignment_rule.apply"
    if method != native_apply:
        return
    doctype = kwargs.get("doctype") or getattr(kwargs.get("doc"), "doctype", None)
    if doctype == TICKET:
        raise frappe.ValidationError("Resubmit this HD Ticket Assignment Rule job through Bulk Apply.")


def _lock_bulk_assignment_targets(names, actor, *, expected_creation=None):
    from telephony.customer_communication_privacy import classify_actor_roles, current_roles
    from telephony.managed_ticket_promotion import promoted_pending
    from telephony.overrides.assign_to import _get_hd_ticket_assignment_state, _is_operational_intervention_user

    denied = "Bulk Apply requires assignment authority over an unowned internal Ticket."
    if not actor or actor == "Guest" or actor != frappe.session.user:
        raise frappe.PermissionError(denied)

    tickets = []
    for name in names:
        # The snapshot that sees the Ticket also sees its immutable promotion link.
        previous = frappe.get_doc(TICKET, name)
        if promoted_pending(name):
            raise frappe.PermissionError(denied)
        state = _get_hd_ticket_assignment_state(name)
        ticket = state["doc"]
        creation = str(ticket.creation)
        if (
            ticket.creation != previous.creation
            or (expected_creation is not None and creation != expected_creation)
            or ticket.status != "Open"
            or state["fulfilment_party"] != "Telectro"
            or not state["is_pool"]
        ):
            raise frappe.PermissionError(denied)
        tickets.append(ticket)

    identity = frappe.db.get_value("User", actor, ["enabled", "user_type"], for_update=True)
    if identity != (1, "System User"):
        raise frappe.PermissionError(denied)
    # Frappe grants Administrator effective roles independently of persisted Has Role rows.
    if actor != "Administrator":
        roles = current_roles(actor, for_update=True)
        if classify_actor_roles(roles) != "internal" or not _is_operational_intervention_user(actor, roles=roles):
            raise frappe.PermissionError(denied)
    for ticket in tickets:
        if not ticket.has_permission("write", user=actor):
            raise frappe.PermissionError(denied)
    return tickets


def apply_queued_ticket_assignment(name, actor=None, creation=None):
    """Reauthorize the submitting actor on the worker's current locked Ticket."""
    if not actor or not creation:
        raise frappe.PermissionError("Resubmit this HD Ticket Assignment Rule job through Bulk Apply.")
    install()
    ticket, = _lock_bulk_assignment_targets((name,), actor, expected_creation=creation)
    return _apply_ticket_rules(ticket, ticket.name)


def _bulk_ticket_assignments(docnames):
    names = sorted({str(name) for name in frappe.parse_json(docnames)}, key=lambda name: (cint(name), name))
    if not names:
        return
    actor = frappe.session.user
    tickets = _lock_bulk_assignment_targets(names, actor)
    if len(tickets) > 5:
        for ticket in tickets:
            frappe.enqueue(
                "telephony.monkey_patches.hd_ticket_assignment.apply_queued_ticket_assignment",
                name=ticket.name,
                actor=actor,
                creation=str(ticket.creation),
                enqueue_after_commit=True,
            )
        return
    for ticket in tickets:
        _apply_ticket_rules(ticket, ticket.name)


@frappe.whitelist()
def bulk_apply(doctype, docnames):
    from frappe.automation.doctype.assignment_rule import assignment_rule

    if _contained(doctype):
        install()
        return _bulk_ticket_assignments(docnames)
    return assignment_rule.bulk_apply(doctype, docnames)


def _update_ticket_due_date(doc):
    from frappe.automation.doctype.assignment_rule import assignment_rule

    if (
        frappe.flags.in_migrate or frappe.flags.in_patch or frappe.flags.in_import
        or frappe.flags.in_setup_wizard or frappe.flags.in_install
    ):
        return
    if _lock_ticket(doc.name) in TERMINAL_TICKET_STATUSES:
        return
    rules = assignment_rule.get_doctype_map(
        doctype="Assignment Rule", name="due_date_rules_for_HD Ticket",
        filters={"due_date_based_on": ["is", "set"], "document_type": TICKET, "disabled": 0},
    )
    for rule in rules:
        rule_doc = frappe.get_cached_doc("Assignment Rule", rule.get("name"))
        field = rule_doc.due_date_based_on
        if not (doc.meta.has_field(field) and doc.has_value_changed(field) and rule.get("name")):
            continue
        for row in _open_assignments(doc.name, "name", assignment_rule=rule.get("name")):
            todo = frappe.get_doc("ToDo", row.name, for_update=True)
            if todo.status != "Open":
                continue
            todo.date = doc.get(field)
            todo.flags.updater_reference = {
                "doctype": "Assignment Rule", "docname": rule.get("name"),
                "label": frappe._("via Assignment Rule"),
            }
            todo.save(ignore_permissions=True)


def install(doc=None, method=None):
    """Install once per process for request, job and native save entry points."""
    from frappe.automation.doctype.assignment_rule import assignment_rule
    from frappe.desk.form import assign_to
    from frappe.model import delete_doc as deletion

    from telephony.overrides.hd_ticket_todo import reject_assignment_delete

    native_apply = assignment_rule.apply
    if getattr(native_apply, "_telectro_hd_ticket_guard", False) is True:
        return
    native_reopen = assignment_rule.reopen_closed_assignment
    native_bulk_apply = assignment_rule.bulk_apply
    native_due_date = assignment_rule.update_due_date
    native_delete = deletion.delete_doc
    native_clear = assign_to.clear
    native_close = assign_to.close_all_assignments
    native_set_status = assign_to.set_status

    @wraps(native_apply)
    def apply(doc=None, method=None, doctype=None, name=None):
        if _contained(doctype or getattr(doc, "doctype", None)):
            return _apply_ticket_rules(doc, name)
        return native_apply(doc, method, doctype, name)

    @wraps(native_reopen)
    def reopen_closed_assignment(doc):
        if _contained(doc.get("doctype")):
            return False
        return native_reopen(doc)

    @wraps(native_clear)
    def clear(doctype, name, ignore_permissions=False):
        if _contained(doctype):
            return _retire(name, "Cancelled", ignore_permissions)
        return native_clear(doctype, name, ignore_permissions)

    @wraps(native_close)
    def close_all_assignments(doctype, name, ignore_permissions=False):
        if _contained(doctype):
            return _retire(name, "Closed", ignore_permissions)
        return native_close(doctype, name, ignore_permissions)

    @wraps(native_set_status)
    def set_status(doctype, name, todo=None, assign_to=None, status="Cancelled", ignore_permissions=False):
        if not _contained(doctype):
            return native_set_status(doctype, name, todo, assign_to, status, ignore_permissions)
        if not ignore_permissions:
            frappe.get_doc(TICKET, name).check_permission()
        if status in ("Closed", "Cancelled"):
            _lock_ticket(name)
            filters = {"name": todo} if todo else {"allocated_to": assign_to}
            assignments = _open_assignments(name, "name", **filters)
            if assignments:
                return native_set_status(TICKET, name, assignments[0].name, assign_to, status, True)
        # Older callers may hold a pre-patch reference to clear or close-all.
        # Their explicit requests for historical rows are harmless here.
        from frappe.desk.form.assign_to import get

        return get({"doctype": TICKET, "name": name})

    @wraps(native_bulk_apply)
    def apply_bulk(doctype, docnames):
        if _contained(doctype):
            return _bulk_ticket_assignments(docnames)
        return native_bulk_apply(doctype, docnames)

    @wraps(native_due_date)
    def update_due_date(doc, state=None):
        if _contained(doc.doctype):
            return _update_ticket_due_date(doc)
        return native_due_date(doc, state)

    @wraps(native_delete)
    def delete_doc(doctype=None, name=None, *args, **kwargs):
        target = doctype or frappe.form_dict.get("dt")
        if target == "ToDo" and "telephony" in frappe.get_installed_apps():
            reject_assignment_delete(target, name if doctype else frappe.form_dict.get("dn"))
        return native_delete(doctype, name, *args, **kwargs)

    assignment_rule.bulk_apply = apply_bulk
    assignment_rule.update_due_date = update_due_date
    deletion.delete_doc = delete_doc
    assignment_rule.reopen_closed_assignment = reopen_closed_assignment
    assign_to.clear = clear
    assign_to.close_all_assignments = close_all_assignments
    assign_to.set_status = set_status
    apply._telectro_hd_ticket_guard = True
    assignment_rule.apply = apply
