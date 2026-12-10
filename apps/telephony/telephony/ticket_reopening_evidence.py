"""Private transition evidence for native Portal resolution and Customer reopening."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime

from telephony.authority_state import _require_root
from telephony.customer_communication_privacy import classify_actor_roles
from telephony.telectro_ticket_edit_guard import TECH_ROLE
from telephony.ticket_correspondence import _atomic_writes


RESOLUTION = "TELECTRO Ticket Resolution Evidence"
REOPENING = "TELECTRO Ticket Reopening Event"
_pending_insert = ContextVar("telectro_ticket_evidence_insert", default=None)


def _deny(*args, **kwargs):
    raise frappe.PermissionError("Ticket resolution and reopening evidence is private and immutable.")


class PrivateTicketEvidence(Document):
    """Allow exactly one ORM insert of the server-owned evidence document."""

    def db_insert(self, *args, **kwargs):
        if _pending_insert.get() is not self:
            _deny()
        _pending_insert.set(None)
        return super().db_insert(*args, **kwargs)

    db_update = before_change = before_rename = on_trash = _deny


def _insert(doctype, **values):
    document = frappe.get_doc({"doctype": doctype, **values})
    token = _pending_insert.set(document)
    try:
        document.insert(ignore_permissions=True)
        if _pending_insert.get() is not None:
            _deny()
    finally:
        _pending_insert.reset(token)
    return document.name


def _is_portal_resolution(ticket, values):
    if values.get("status") != "Resolved":
        return False
    previous = frappe.db.get_value(
        "HD Ticket", ticket, ["status", "custom_intake_method"], as_dict=True, for_update=True,
    )
    return bool(previous and previous.custom_intake_method == "Portal" and previous.status != "Resolved")


def reject_direct_portal_resolution(ticket, values):
    if _is_portal_resolution(ticket, values):
        raise frappe.ValidationError("Resolve Portal Tickets through the native Ticket save lifecycle.")


def _accountability(ticket):
    # Assignment sync treats Open ToDos as canonical. Never pick a winner from
    # several rows or read a cancelled/closed assignment to fill a gap.
    assignments = frappe.db.get_values(
        "ToDo", {"reference_type": "HD Ticket", "reference_name": ticket, "status": "Open"},
        ["name", "allocated_to"], as_dict=True, for_update=True, wait=False, order_by=None,
    )
    if not assignments:
        return "Unassigned", None, None
    if len(assignments) != 1 or not assignments[0].allocated_to:
        return "Unknown", None, None

    assignment = assignments[0]
    user = assignment.allocated_to
    # These are current reads, not new Ticket permissions. Do not wait on
    # identity writes while holding a Ticket and its assignment rows.
    account = frappe.db.get_value("User", user, ["enabled", "user_type"], for_update=True, wait=False)
    roles = set(frappe.db.get_values(
        "Has Role", {"parent": user, "parenttype": "User", "parentfield": "roles"},
        "role", pluck=True, for_update=True, wait=False, order_by=None,
    ))
    if account != (1, "System User") or TECH_ROLE not in roles or classify_actor_roles(roles) != "internal":
        return "Unknown", None, None
    return "Assigned", user, assignment.name


@contextmanager
def capture_resolution_write(ticket, values):
    """Snapshot the owner before the persisted transition and its cleanup hooks."""
    if not _is_portal_resolution(ticket, values):
        yield
        return

    with _atomic_writes():
        accountability, technician, todo = _accountability(ticket)
        actor = frappe.session.user
        yield
        persisted = frappe.db.get_value(
            "HD Ticket", ticket, ["status", "custom_intake_method"], for_update=True,
        )
        if persisted != ("Resolved", "Portal"):
            raise frappe.ValidationError("The Portal Ticket resolution did not persist.")
        _insert(
            RESOLUTION, ticket=str(ticket), resolved_by=actor, resolved_at=now_datetime(),
            accountability=accountability, accountable_technician=technician, assignment_todo=todo,
        )


def resolution_for_reopening(ticket):
    """Find evidence for this Resolved episode while follow-up holds the Ticket."""
    _require_root()
    if ticket.status != "Resolved":
        raise frappe.ValidationError("Reopening evidence requires a Resolved Ticket.")

    # Numeric naming follows transition order under the Ticket row lock.
    resolution = frappe.db.get_value(
        RESOLUTION, {"ticket": str(ticket.name)}, ["name", "accountability", "accountable_technician"],
        as_dict=True, for_update=True, order_by="name desc",
    )
    if resolution and not frappe.db.get_value(
        REOPENING, {"resolution_evidence": str(resolution.name)}, "name", for_update=True,
    ):
        return resolution
    return None


@dataclass
class _ReopeningNotificationEvidence:
    empty_pool: bool = False


@contextmanager
def record_reopening(ticket, communication, actor, snapshot, resolution):
    """Append to the protected follow-up transaction after verifying the native write."""
    _require_root()
    if actor != frappe.session.user or ticket.status != "Open":
        _deny()
    event = _insert(
        REOPENING, ticket=str(ticket.name), communication=communication,
        reopened_by=actor, reopened_at=now_datetime(),
        accountability=resolution.accountability if resolution else "Unknown",
        previous_accountable_technician=resolution.accountable_technician if resolution else None,
        resolution_evidence=str(resolution.name) if resolution else None,
        previous_resolution_date=snapshot["resolution_date"],
        previous_resolution_time=snapshot["resolution_time"],
        previous_resolution_deadline=snapshot["resolution_by"],
    )

    notification = _ReopeningNotificationEvidence()
    yield notification
    if notification.empty_pool:
        _require_root()
        # Only the newly inserted event can acquire the marker. Historical
        # evidence retains its normal controller and document-write guards.
        frappe.db.set_value(REOPENING, event, "empty_notification_pool", 1, update_modified=False)


def reopening_summary(ticket):
    """Private server-side classification derived from persisted reopening events."""
    count = frappe.db.count(REOPENING, {"ticket": str(ticket)})
    return {"classification": "Reopened" if count else None, "reopen_count": count}


def prevent_private_share(doc, method=None):
    if doc.share_doctype in (RESOLUTION, REOPENING):
        _deny()


def _protect_anchors(doctype, names, references):
    for name in sorted({str(name) for name in names if name}):
        if not frappe.db.get_value(doctype, name, "name", for_update=True):
            continue
        for evidence, field in references:
            if frappe.db.table_exists(evidence) and frappe.db.get_value(
                evidence, {field: name}, "name", for_update=True,
            ):
                _deny()


def protect_ticket_evidence_anchor(doc, method, old=None, new=None, merge=False):
    _protect_anchors(
        "HD Ticket", (old, new) if old is not None else (doc.name,),
        ((RESOLUTION, "ticket"), (REOPENING, "ticket")),
    )


def protect_communication_evidence_anchor(doc, method, old=None, new=None, merge=False):
    _protect_anchors(
        "Communication", (old, new) if old is not None else (doc.name,),
        ((REOPENING, "communication"),),
    )
