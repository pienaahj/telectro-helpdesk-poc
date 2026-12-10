"""Protect HD Ticket assignment periods at the native ToDo mutation boundary."""

import frappe
from frappe.desk.doctype.todo.todo import ToDo
from frappe.utils import cint


TICKET = "HD Ticket"
_FIELDS = ["reference_type", "reference_name", "allocated_to", "status"]
_HISTORICAL = {"Closed", "Cancelled"}


def _read(name, *, for_update=False):
    return frappe.db.get_value("ToDo", name, _FIELDS, as_dict=True, for_update=for_update) if name else None


def _link(row):
    return (row.get("reference_type"), str(row.get("reference_name") or "")) if row else (None, "")


def _reject_history():
    raise frappe.ValidationError("You cannot reactivate a past assignment or change its history.")


def _lock_existing(name, proposed=None, *, check_permission=False):
    """Discover the immutable parent, then verify the current child under lock."""
    snapshot = _read(name)
    reference_type, ticket = _link(snapshot)
    if proposed is not None and (_link(proposed) != (reference_type, ticket)):
        if reference_type == TICKET or proposed.get("reference_type") == TICKET:
            raise frappe.ValidationError("An existing ToDo cannot be relinked to or from an HD Ticket.")
    if reference_type != TICKET:
        return
    if check_permission:
        frappe.get_doc("ToDo", name).check_permission("write")

    if not ticket or not frappe.db.get_value(TICKET, ticket, "name", for_update=True):
        raise frappe.ValidationError("The assignment's HD Ticket is unavailable.")
    current = _read(name, for_update=True)
    if _link(current) != (reference_type, ticket):
        raise frappe.ValidationError("The assignment link changed. Refresh and retry.")
    if current.status in _HISTORICAL:
        _reject_history()
    if proposed is not None and current.allocated_to != proposed.get("allocated_to"):
        raise frappe.ValidationError("Use a fresh assignment ToDo for a different owner.")


def prepare_rest_todo_update():
    """Take the parent lock before REST update dispatch loads the ToDo FOR UPDATE."""
    from werkzeug.exceptions import HTTPException

    from frappe.api import API_URL_MAP, v1, v2

    request = getattr(frappe.local, "request", None)
    if (
        not request or not request.path.startswith("/api/") or frappe.form_dict.get("cmd")
        or frappe.session.user == "Guest"
    ):
        return
    try:
        endpoint, values = API_URL_MAP.bind_to_environ(request.environ).match()
    except HTTPException:
        return
    if endpoint in (v1.update_doc, v2.update_doc) and values.get("doctype") == "ToDo":
        _lock_existing(values["name"], check_permission=True)


def reject_assignment_delete(doctype, names):
    """Ordinary deletion must not erase linked assignment periods."""
    if doctype != "ToDo":
        return
    for name in names if isinstance(names, (list, tuple)) else (names,):
        row = _read(name)
        if row and row.reference_type == TICKET:
            raise frappe.ValidationError("Retire the HD Ticket assignment instead of deleting its ToDo.")


def protect_ticket_assignment_history(doc, method, old=None, new=None, merge=False):
    """Keep ordinary parent rename and delete from rewriting dependent history."""
    names = (old, new) if old is not None and merge else (old or doc.name,)
    for name in sorted(set(names), key=lambda value: (cint(value), str(value))):
        frappe.db.get_value(TICKET, name, "name", for_update=True)
    for name in names:
        if frappe.db.get_value("ToDo", {
            "reference_type": TICKET, "reference_name": str(name),
            "status": ("in", sorted(_HISTORICAL)),
        }, "name", for_update=True):
            raise frappe.ValidationError("A Ticket with historical assignments requires governed maintenance.")


class HDTicketToDo(ToDo):
    def check_if_latest(self):
        if not self.is_new():
            _lock_existing(self.name, self)
        return super().check_if_latest()

    def db_update(self):
        if not self.is_new():
            _lock_existing(self.name, self)
        return super().db_update()

    def db_set(self, fieldname, value=None, update_modified=True, notify=False, commit=False):
        current = _read(self.name)
        values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
        if (
            self.get("reference_type") == TICKET or values.get("reference_type") == TICKET
            or (current and current.reference_type == TICKET)
        ):
            raise frappe.ValidationError("Save or retire the HD Ticket assignment through its supported workflow.")
        return super().db_set(fieldname, value, update_modified, notify, commit)

    def before_rename(self, old, new, merge=False):
        reject_assignment_delete(self.doctype, [old, new] if merge else old)

    def on_trash(self):
        # Native delete already holds the ToDo lock here. Reject without
        # acquiring a parent lock if an older callable bypassed the wrapper.
        current = _read(self.name, for_update=True)
        if current and current.reference_type == TICKET:
            raise frappe.ValidationError("Retire the HD Ticket assignment instead of deleting its ToDo.")
        return super().on_trash()
