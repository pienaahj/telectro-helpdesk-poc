import json
import frappe
from frappe.utils import now_datetime
from telephony.telectro_notifications import notify_ticket_action_required
from telephony.task_notification_transition import (
    capture_verified_task_ownership_transition,
)


def _notify_controlled_handoff_receiver(
    ticket: str,
    to_user: str,
    from_user: str | None,
    reason: str,
    changed_by: str,
):
    """
    Notify the receiving user after a Controlled Handoff.

    V1 behaviour:
      - create an in-app Notification Log
      - send a mobile-friendly email alert
      - never allow email failure to break the handoff workflow
    """
    ticket = (ticket or "").strip()
    to_user = (to_user or "").strip()
    from_user = (from_user or "").strip()
    reason = (reason or "").strip()
    changed_by = (changed_by or "").strip() or frappe.session.user

    if not ticket or not to_user:
        return None

    note = (
        f"From: {from_user or 'Pool'}\n"
        f"To: {to_user}\n"
        f"Reason: {reason}"
    )

    return notify_ticket_action_required(
        ticket_name=ticket,
        for_user=to_user,
        actor_user=changed_by,
        action_text="handed off",
        email_intro="You have received a controlled handoff for",
        note=note,
        note_label="Handoff",
    )
    
def _insert_handoff_audit_log(
    *,
    ticket: str,
    ticket_subject: str | None,
    changed_by: str,
    from_user: str | None,
    to_user: str,
    reason: str,
    source: str = "Controlled Handoff",
) -> None:
    """
    Durable audit log for accountable-owner transfer.

    This is intentionally separate from timeline comments:
    - comments are useful for humans on the ticket
    - this DocType is useful for reports, governance, and demo proof
    """
    ticket = (ticket or "").strip()
    changed_by = (changed_by or "").strip()
    from_user = (from_user or "").strip()
    to_user = (to_user or "").strip()
    reason = (reason or "").strip()
    source = (source or "").strip() or "Controlled Handoff"

    if not ticket or not changed_by or not to_user or not reason:
        return

    frappe.get_doc(
        {
            "doctype": "TELECTRO Assignment Handoff Log",
            "ticket": ticket,
            "ticket_subject": ticket_subject or "",
            "changed_on": now_datetime(),
            "changed_by": changed_by,
            "from_user": from_user or None,
            "to_user": to_user,
            "reason": reason,
            "source": source,
        }
    ).insert(ignore_permissions=True)
    
def _first_assignee(assign_val: str | None):
    if not assign_val:
        return None
    try:
        parsed = json.loads(assign_val) if assign_val else []
        if isinstance(parsed, list) and parsed:
            return parsed[0]
    except Exception:
        return None
    return None


def _assignment_history_capture_enabled():
    """Explicit site gate; schema absence must fail once capture is enabled."""
    value = frappe.conf.get("telectro_assignment_history_capture", 0)
    if value in (0, None, False, "0"):
        return False
    if value not in (1, True, "1"):
        raise RuntimeError("Invalid assignment history capture setting")
    if not frappe.db.table_exists("TELECTRO Ticket Assignment History", cached=False):
        raise RuntimeError("Assignment history schema is unavailable")
    return True


def _history_active_episode(ticket, user):
    from telephony.time_booking_assignment_history import _active
    row = _active(ticket, user)
    if not row:
        raise RuntimeError("Active assignment history is unavailable")
    return row["name"]


def _record_assignment_start(ticket, user, actor, source, reason, event_id, at):
    from telephony.time_booking_assignment_history import start_assignment
    return start_assignment(ticket=ticket, user=user, actor=actor,
                            source=source, reason=reason, event_id=event_id,
                            effective_start=at)


def _record_assignment_end(ticket, user, episode, actor, source, reason, event_id, at):
    from telephony.time_booking_assignment_history import end_assignment
    return end_assignment(ticket=ticket, user=user, episode=episode, actor=actor,
                          source=source, reason=reason, event_id=event_id,
                          effective_end=at)


def _normalize_assignment(ticket: str, owner_email: str, note: str | None = None,
                          *, comment_name: str | None = None, locked_todos=None):
    """
    Enforce pilot invariant:
      - HD Ticket._assign = JSON list with exactly one user
      - Exactly ONE Open ToDo exists for this ticket (allocated_to = owner_email)
      - Any other Open ToDos for the ticket are Cancelled
      - Optionally writes a timeline comment (Info)
    """
    ticket = (ticket or "").strip()
    owner_email = (owner_email or "").strip()
    if not ticket or not owner_email:
        return

    assign_json = json.dumps([owner_email])
    frappe.db.sql(
        """
        UPDATE `tabHD Ticket`
           SET `_assign` = %s
         WHERE `name` = %s
        """,
        (assign_json, ticket),
    )

    todos = locked_todos
    if todos is None:
        todos = frappe.get_all(
            "ToDo",
            filters={
                "reference_type": "HD Ticket",
                "reference_name": ticket,
                "status": "Open",
            },
            fields=["name", "allocated_to", "creation"],
            order_by="creation asc",
            ignore_permissions=True,
            limit_page_length=200,
        )
    kept_open = 0

    for t in todos:
        allocated = (t.get("allocated_to") or "").strip()
        if allocated == owner_email and kept_open == 0:
            kept_open = 1
            continue

        # Removal is Cancelled in Frappe. Closed means completed and the
        # assignment rules can reopen it on a subsequent Ticket save.
        frappe.db.set_value("ToDo", t["name"], "status", "Cancelled", update_modified=False)

    if kept_open == 0:
        frappe.get_doc(
            {
                "doctype": "ToDo",
                "allocated_to": owner_email,
                "reference_type": "HD Ticket",
                "reference_name": ticket,
                "status": "Open",
                "description": "Assigned via TELECTRO pilot action",
            }
        ).insert(ignore_permissions=True)

    if note:
        comment = frappe.get_doc(
            {
                "doctype": "Comment",
                "comment_type": "Info",
                "reference_doctype": "HD Ticket",
                "reference_name": ticket,
                "content": f"{note} | Assigned via TELECTRO pilot action",
            }
        )
        if comment_name is None:
            comment.insert(ignore_permissions=True)
        else:
            # Claim reserves a random server event identity before capture begins.
            # Frappe still enforces uniqueness; a collision aborts the operation.
            comment.insert(ignore_permissions=True, set_name=comment_name)
        return comment.name


def _normalize_to_pool(ticket: str, note: str | None = None, *, retire_for_release: bool = False):
    """
    True pool invariant:
      - HD Ticket._assign = []
      - NO Open ToDo exists for this ticket
      - Optionally writes a timeline comment (Info)
    """
    ticket = (ticket or "").strip()
    if not ticket:
        return

    if retire_for_release:
        # Native Assignment Rules can reopen any Closed ToDo on this ticket,
        # including rows from earlier assignments, even when the hold is set.
        frappe.db.set_value(
            "ToDo",
            {
                "reference_type": "HD Ticket",
                "reference_name": ticket,
                "status": ("!=", "Cancelled"),
            },
            "status",
            "Cancelled",
            update_modified=False,
        )
        # Advance the ticket version so a pre-Release document cannot save
        # its stale hold or ownership after waiting for the Release lock.
        frappe.db.set_value(
            "HD Ticket",
            ticket,
            {"_assign": json.dumps([]), "custom_contextual_assignment_hold": 1},
        )
    else:
        todos = frappe.get_all(
            "ToDo",
            filters={
                "reference_type": "HD Ticket",
                "reference_name": ticket,
                "status": "Open",
            },
            fields=["name"],
            order_by="creation asc",
            ignore_permissions=True,
            limit_page_length=200,
        )

        for t in todos:
            frappe.db.set_value("ToDo", t["name"], "status", "Closed", update_modified=False)

        frappe.db.set_value("HD Ticket", ticket, "_assign", json.dumps([]), update_modified=False)

    if note:
        comment = frappe.get_doc(
            {
                "doctype": "Comment",
                "comment_type": "Info",
                "reference_doctype": "HD Ticket",
                "reference_name": ticket,
                "content": f"{note} | Released to TELECTRO pool",
            }
        )
        comment.insert(ignore_permissions=True)
        return comment.name


def _lock_claim_pending(preliminary):
    """Lock the discovered promotion by name before any Claim Ticket lock."""
    pending_name = preliminary["pending_name"]
    if not pending_name:
        return True

    from telephony.managed_ticket_promotion import PENDING_INTAKE

    pending = frappe.db.get_value(
        PENDING_INTAKE, pending_name, ["name", "promoted_ticket", "processing_state"],
        as_dict=True, for_update=True,
    )
    return bool(
        pending
        and pending.get("name") == pending_name
        and pending.get("processing_state") == "Promoted"
        and str(pending.get("promoted_ticket")) == preliminary["ticket_identity"][0]
    )


def _require_claim_authorization(ticket, user, *, for_update=False, preliminary=None):
    """Check Claim eligibility, using current reads for the locked decision."""
    user = str(user or "").strip()
    if not user or user == "Guest":
        return None

    fields = ["name", "creation", "status", "agent_group", "custom_fulfilment_party"]
    if for_update:
        # In REPEATABLE READ a regular SELECT after taking the Ticket lock can
        # still see the preliminary snapshot. Read the current row first and
        # use current reads for the mutable Claim authority below.
        row = frappe.db.get_value("HD Ticket", ticket, fields, as_dict=True, for_update=True)
    identity = frappe.db.get_value(
        "User", user, ["enabled", "user_type"], as_dict=True, for_update=for_update,
    )
    if not identity or not identity.get("enabled") or identity.get("user_type") != "System User":
        return None

    roles = set(frappe.get_roles(user) or [])
    if for_update and user != "Administrator":
        from frappe.permissions import AUTOMATIC_ROLES

        current_roles = set(frappe.db.get_values(
            "Has Role", {"parent": user, "parenttype": "User", "parentfield": "roles"},
            "role", pluck=True, for_update=True,
        ))
        # The standard permission check below uses Frappe's role cache. A
        # disagreement with persisted roles must fail closed for this request.
        if roles.difference(AUTOMATIC_ROLES) != current_roles.difference(AUTOMATIC_ROLES):
            return None
    if roles & {
        "TELECTRO-POC Role - Partner",
        "TELECTRO-POC Role- Partner Creator",
        "TELECTRO-POC Role - Partner Creator",
        "Customer",
    }:
        return None

    privileged = user == "Administrator" or bool(roles & {
        "System Manager",
        "Pilot Admin",
        "TELECTRO-POC Role - Supervisor Governance",
        "TELECTRO-POC Role - Coordinator Ops",
    })
    if not privileged and "TELECTRO-POC Role - Tech" not in roles:
        return None

    if not for_update:
        row = frappe.db.get_value("HD Ticket", ticket, fields, as_dict=True)
    if not row:
        return None
    ticket_identity = (str(row.get("name")), row.get("creation"))
    if for_update and (not preliminary or ticket_identity != preliminary["ticket_identity"]):
        return None
    team = str(row.get("agent_group") or "").strip()
    if row.get("status") != "Open" or row.get("custom_fulfilment_party") != "Telectro":
        return None
    if not team:
        return None

    def exists(doctype, filters):
        if for_update:
            return frappe.db.get_value(doctype, filters, for_update=True)
        return frappe.db.exists(doctype, filters)

    if not exists("HD Team", team):
        return None
    if exists("ToDo", {
        "reference_type": "HD Ticket",
        "reference_name": ticket,
        "status": "Open",
    }):
        return None
    if not privileged and not exists("HD Team Member", {
        "parent": team,
        "parenttype": "HD Team",
        "user": user,
    }):
        return None

    if for_update:
        # A discovered Pending row was checked and locked before the Ticket.
        # No Pending row lock (including a missing-key lock) is taken here.
        pending_name = preliminary["pending_name"]
    else:
        from telephony.managed_ticket_promotion import promoted_pending

        # Read the Ticket before its association. Managed promotion inserts a
        # new Ticket and its unique, immutable link in one transaction. A
        # snapshot that already sees this Ticket cannot miss a later link to
        # that same Ticket through the protected promotion path.
        pending_name = promoted_pending(ticket_identity[0])

    managed = bool(pending_name)
    # Supply the current document to the native permission hooks rather than
    # making them load the Ticket again from the preliminary snapshot.
    doc = frappe.get_doc("HD Ticket", ticket, for_update=True) if for_update else ticket
    if not frappe.has_permission("HD Ticket", ptype="read", doc=doc, user=user):
        return None

    if managed and not privileged:
        from telephony.managed_ticket_access import technician_eligible

        if not for_update:
            doc = frappe.get_doc("HD Ticket", ticket)
        if not technician_eligible(doc, user, for_update=for_update):
            return None

    return {
        "agent_group": team, "privileged": privileged,
        "ticket_identity": ticket_identity, "pending_name": pending_name,
    }


def _atomic_claim(ticket, user, eligibility):
    """Keep one conditional first-claim-wins mutation for both capture modes."""
    assign_json = json.dumps([user])

    # Atomic first-claim-wins from TRUE POOL only
    frappe.db.sql(
        """
        UPDATE `tabHD Ticket`
           SET `_assign` = %s
         WHERE `name` = %s
           AND `status` = 'Open'
           AND `custom_fulfilment_party` = 'Telectro'
           AND `agent_group` = %s
           AND (
             IFNULL(`_assign`, '') = '' OR `_assign` = '[]'
           )
           AND NOT EXISTS (
             SELECT 1 FROM `tabToDo` AS claim_todo
              WHERE claim_todo.reference_type = 'HD Ticket'
                AND claim_todo.reference_name =
                    CAST(`tabHD Ticket`.`name` AS CHAR CHARACTER SET utf8mb4)
                    COLLATE utf8mb4_unicode_ci
                AND claim_todo.status = 'Open'
           )
           AND (
             %s = 1 OR EXISTS (
               SELECT 1 FROM `tabHD Team Member` AS claim_member
                WHERE claim_member.parent = `tabHD Ticket`.`agent_group`
                  AND claim_member.parenttype = 'HD Team'
                  AND claim_member.user = %s
             )
           )
        """,
        (
            assign_json, ticket, eligibility["agent_group"],
            int(eligibility["privileged"]), user,
        ),
    )

    # ROW_COUNT() must be read immediately after the conditional
    # UPDATE. The later ownership readback cannot prove that this
    # request actually acquired responsibility.
    claimed_rows = frappe.db.sql(
        "SELECT ROW_COUNT()", as_list=True
    )[0][0]

    current = frappe.db.get_value("HD Ticket", ticket, "_assign") or ""
    return claimed_rows, current


class _ClaimCaptureRejected(Exception):
    def __init__(self, response):
        self.response = response


def _claim_with_assignment_capture(ticket):
    """Capture only a verified first acquisition; no public request-id contract.

    Each HTTP invocation reserves its own random Comment/event identity. Recorder
    retries of that exact internal operation reuse its ID, timestamp and payload;
    a repeated HTTP Claim is NOT a replay of the earlier successful request.
    """
    from uuid import uuid4
    from telephony.time_booking_assignment_capture import (
        _assignment_capture_operation, _record_assignment_history,
    )
    from telephony.time_booking_assignment_history import AssignmentHistoryError, _matches_ticket_identity
    from telephony.time_booking_cooption import _require_recipient_identity

    user = frappe.session.user
    preliminary = _require_claim_authorization(ticket, user)
    if preliminary is None:
        return {"ok": 0, "reason": "not_authorized"}
    if not frappe.db.table_exists("TELECTRO Task Notification Intent", cached=False):
        return {"ok": 0, "ticket": ticket, "reason": "notification_schema_unavailable"}
    eligibility = None

    def authorize(locked_ticket, actor):
        nonlocal eligibility
        eligibility = _require_claim_authorization(
            locked_ticket, actor, for_update=True, preliminary=preliminary,
        )
        if eligibility is None:
            raise _ClaimCaptureRejected({"ok": 0, "reason": "not_authorized"})
        return True

    def assignment_state():
        # Locking reads of canonical Open ToDos; _assign must agree, never repair
        # missing evidence from its mirror or infer authority from ToDo dates.
        todos = frappe.db.sql(
            "SELECT name, allocated_to FROM `tabToDo` WHERE reference_type='HD Ticket' "
            "AND reference_name=%s AND status='Open' FOR UPDATE", ticket, as_dict=True)
        rows = frappe.db.sql("SELECT name, _assign FROM `tabHD Ticket` WHERE name=%s FOR UPDATE",
                             ticket, as_dict=True)
        if len(rows) != 1 or not _matches_ticket_identity(rows[0].get("name"), ticket):
            raise AssignmentHistoryError()
        return todos, rows[0].get("_assign") or ""

    try:
        if not _lock_claim_pending(preliminary):
            return {"ok": 0, "reason": "not_authorized"}
        with _assignment_capture_operation(ticket=ticket, authorize=authorize) as operation:
            event_id = uuid4().hex
            at = now_datetime()

            def claim_transition():
                todos, mirror = assignment_state()
                if todos or mirror not in ("", "[]"):
                    raise _ClaimCaptureRejected({"ok": 0, "ticket": ticket,
                        "assigned_to": mirror, "reason": "already_claimed"})
                identity = _require_recipient_identity(user)
                claimed_rows, current = _atomic_claim(ticket, user, eligibility)
                if claimed_rows != 1 or current != json.dumps([user]):
                    raise _ClaimCaptureRejected({"ok": 0, "ticket": ticket,
                        "assigned_to": current, "reason": "already_claimed"})
                comment = _normalize_assignment(ticket, user, note="Claim", comment_name=event_id)
                todos, mirror = assignment_state()
                if (comment != event_id or len(todos) != 1 or not todos[0].get("name")
                        or todos[0].get("allocated_to") != user or mirror != json.dumps([user])):
                    raise AssignmentHistoryError()
                capture_verified_task_ownership_transition(
                    ticket=ticket, action="claim", previous_owner="", recipient=user,
                    event_id=event_id, transition_confirmed=True, actor_user=user, note="Claim")
                return None, identity, True

            _record_assignment_history(
                operation, event_id=event_id, source="Claim", reason="Claim", at=at,
                request_payload={"action": "claim", "ticket": ticket, "recipient": user},
                resolve_transition=claim_transition)
        # Scope has checked for capture failures; commit all effects only now.
        frappe.db.commit()
        return {"ok": 1, "ticket": ticket, "assigned_to": user}
    except _ClaimCaptureRejected as rejected:
        return rejected.response


@frappe.whitelist(methods=["POST"])
def telectro_claim_ticket(ticket: str):
    ticket = (ticket or "").strip()
    if not ticket:
        return {"ok": 0, "reason": "missing_ticket"}

    if _assignment_history_capture_enabled():
        return _claim_with_assignment_capture(ticket)

    user = frappe.session.user
    preliminary = _require_claim_authorization(ticket, user)
    if preliminary is None:
        return {"ok": 0, "reason": "not_authorized"}

    # The new runtime can become active before site migration.
    # Never acquire task ownership when the durable notification
    # outbox schema is unavailable.
    #
    # Bypass the table-list cache so a completed migration becomes
    # visible without requiring a backend process restart.
    if not frappe.db.table_exists(
        "TELECTRO Task Notification Intent",
        cached=False,
    ):
        return {
            "ok": 0,
            "ticket": ticket,
            "reason": "notification_schema_unavailable",
        }

    if not _lock_claim_pending(preliminary):
        return {"ok": 0, "reason": "not_authorized"}
    eligibility = _require_claim_authorization(ticket, user, for_update=True, preliminary=preliminary)
    if eligibility is None:
        return {"ok": 0, "reason": "not_authorized"}

    claimed_rows, current = _atomic_claim(ticket, user, eligibility)
    assign_json = json.dumps([user])
    if claimed_rows == 1 and current == assign_json:
        claim_event_id = _normalize_assignment(
            ticket, user, note="Claim"
        )

        # Capture only after a confirmed first acquisition.
        # The durable Claim Comment identifies this event.
        # The safe outbox preserves the caller's transaction.
        capture_verified_task_ownership_transition(
            ticket=ticket,
            action="claim",
            previous_owner="",
            recipient=user,
            event_id=claim_event_id,
            transition_confirmed=True,
            actor_user=user,
            note="Claim",
        )

        frappe.db.commit()
        return {"ok": 1, "ticket": ticket, "assigned_to": user}

    return {"ok": 0, "ticket": ticket, "assigned_to": current, "reason": "already_claimed"}


@frappe.whitelist(methods=["POST"])
def telectro_release_ticket(ticket: str, reason: str = ""):
    ticket = (ticket or "").strip()
    reason = (reason or "").strip()

    if not ticket:
        return {"ok": 0, "reason": "missing_ticket"}
    if not reason:
        return {"ok": 0, "reason": "missing_release_reason"}

    history_enabled = _assignment_history_capture_enabled()
    if history_enabled:
        from telephony.time_booking_assignment_history import _lock_ticket
        _lock_ticket(ticket)
    current = frappe.db.get_value("HD Ticket", ticket, "_assign", for_update=True) or ""
    from_user = _first_assignee(current)

    user = frappe.session.user

    if not from_user:
        return {"ok": 0, "reason": "not_assigned"}
    if from_user != user:
        return {"ok": 0, "reason": "not_owner", "from": from_user, "user": user}

    msg = f"Release: {from_user} -> Pool | Reason: {reason}"
    try:
        if history_enabled:
            episode = _history_active_episode(ticket, from_user)
            at = now_datetime()
        event_id = _normalize_to_pool(ticket, note=msg, retire_for_release=True)
        if history_enabled:
            _record_assignment_end(ticket, from_user, episode, user, "Release",
                                   reason, event_id, at)
        frappe.db.commit()
    except BaseException:
        frappe.db.rollback()
        raise

    return {"ok": 1, "ticket": ticket, "from": from_user, "to": "Pool"}


def _roles_for(user: str) -> set[str]:
    try:
        return set(frappe.get_roles(user))
    except Exception:
        return set()


def _is_operational_intervention_user(user: str) -> bool:
    if not user or user == "Administrator":
        return True

    roles = _roles_for(user)

    allowed = {
        "System Manager",
        "Pilot Admin",
        "TELECTRO-POC Role - Supervisor Governance",
        "TELECTRO-POC Role - Coordinator Ops",
    }
    return bool(roles & allowed)


@frappe.whitelist(methods=["POST"])
def telectro_handoff_ticket(ticket: str, to_user: str, reason: str = "", service_area: str | None = None):
    """
    Controlled pilot reassignment / handoff.

    Pilot rule:
      - HD Ticket assignment represents the accountable owner.
      - Handoff transfers accountability.
      - It does not add a second assignee.
    """
    ticket = (ticket or "").strip()
    to_user = (to_user or "").strip()
    reason = (reason or "").strip()

    if not ticket:
        return {"ok": 0, "reason": "missing_ticket"}

    if not to_user:
        return {"ok": 0, "reason": "missing_to_user"}

    if not reason:
        return {"ok": 0, "reason": "missing_handoff_reason"}

    user = frappe.session.user

    if not _is_operational_intervention_user(user):
        return {"ok": 0, "reason": "not_permitted"}

    if not frappe.db.exists("HD Ticket", ticket):
        return {"ok": 0, "reason": "invalid_ticket", "ticket": ticket}

    target = frappe.db.get_value(
        "User",
        to_user,
        ["name", "enabled", "user_type"],
        as_dict=True,
    )

    if not target:
        return {"ok": 0, "reason": "invalid_user", "to_user": to_user}

    if not int(target.enabled or 0):
        return {"ok": 0, "reason": "disabled_user", "to_user": to_user}

    from telephony.managed_ticket_promotion import promoted_pending

    if service_area is None:
        return _handoff(ticket, to_user, reason, user, bool(promoted_pending(ticket)))

    from telephony.managed_ticket_classification import _classification_preflight

    previous = frappe.get_doc("HD Ticket", ticket)
    pending_name = promoted_pending(previous.name)
    if not pending_name:
        return {"ok": 0, "reason": "classification_requires_managed_ticket"}

    service_area = service_area.strip()
    route = (service_area, previous.agent_group, previous.custom_site_group)
    with _classification_preflight(previous, pending_name, route):
        return _handoff(ticket, to_user, reason, user, True, service_area)


def _handoff(ticket, to_user, reason, user, managed, service_area=None):
    doc = frappe.get_doc("HD Ticket", ticket, for_update=True) if managed else frappe.get_doc("HD Ticket", ticket)
    if managed:
        from telephony.managed_ticket_access import technician_eligible
        from telephony.managed_ticket_classification import _authorize_handoff_classification

        if service_area is None:
            eligible = technician_eligible(doc, to_user)
        else:
            eligible = _authorize_handoff_classification(doc, service_area, to_user)
        if not eligible:
            return {"ok": 0, "reason": "destination_not_eligible"}

    if doc.status in ("Resolved", "Closed", "Archived"):
        return {
            "ok": 0,
            "reason": "terminal_ticket",
            "ticket": ticket,
            "status": doc.status,
        }

    fulfilment_party = (doc.get("custom_fulfilment_party") or "").strip()
    if fulfilment_party == "Partner":
        return {
            "ok": 0,
            "reason": "partner_fulfilment_ticket",
            "ticket": ticket,
        }

    history_enabled = _assignment_history_capture_enabled()
    if history_enabled:
        from telephony.time_booking_assignment_history import _lock_ticket
        _lock_ticket(ticket)
    locked_todos = None
    if service_area is not None:
        from telephony.managed_ticket_classification import _current_open_todos

        current = doc.get("_assign") or ""
        locked_todos = _current_open_todos(ticket)
    else:
        current = frappe.db.get_value("HD Ticket", ticket, "_assign") or ""
    from_user = _first_assignee(current)
    if locked_todos is not None and (
        [row.allocated_to for row in locked_todos] != ([from_user] if from_user else [])
        or current not in (("", "[]") if not from_user else (json.dumps([from_user]),))
    ):
        return {"ok": 0, "reason": "ownership_changed"}

    if from_user == to_user:
        return {
            "ok": 0,
            "reason": "already_assigned_to_user",
            "ticket": ticket,
            "to_user": to_user,
        }

    msg = "Controlled handoff: {0} -> {1} | Reason: {2} | By: {3}".format(
        from_user or "Pool",
        to_user,
        reason,
        user,
    )

    assignment_options = {"locked_todos": locked_todos} if locked_todos is not None else {}
    try:
        if history_enabled:
            from frappe.utils import now_datetime
            episode = _history_active_episode(ticket, from_user) if from_user else None
            at = now_datetime()
            transition_id = _normalize_assignment(ticket, to_user, note=msg, **assignment_options)
            if from_user:
                _record_assignment_end(ticket, from_user, episode, user,
                                       "Controlled Handoff", reason, transition_id, at)
            _record_assignment_start(ticket, to_user, user,
                                     "Controlled Handoff", reason, transition_id, at)
        else:
            _normalize_assignment(ticket, to_user, note=msg, **assignment_options)

        if service_area is not None:
            doc._assign = frappe.db.get_value("HD Ticket", ticket, "_assign", for_update=True)
            doc.custom_service_area = service_area
            doc.save(ignore_permissions=True)

        if managed:
            # Verify after native save callbacks and before the audit/notification.
            owners = frappe.db.get_values("ToDo", {
                "reference_type": "HD Ticket", "reference_name": ticket, "status": "Open",
            }, "allocated_to", pluck=True, for_update=True)
            mirror = frappe.db.get_value("HD Ticket", ticket, "_assign", for_update=True)
            if owners != [to_user] or mirror != json.dumps([to_user]):
                frappe.throw("Controlled Handoff could not establish one accountable owner.")

        _insert_handoff_audit_log(
            ticket=ticket, ticket_subject=doc.get("subject"), changed_by=user,
            from_user=from_user, to_user=to_user, reason=reason,
            source="Controlled Handoff",
        )
        _notify_controlled_handoff_receiver(
            ticket=ticket, to_user=to_user, from_user=from_user,
            reason=reason, changed_by=user,
        )
    except BaseException:
        if history_enabled or managed:
            frappe.db.rollback()
        raise

    frappe.db.commit()

    return {
        "ok": 1,
        "ticket": ticket,
        "from": from_user,
        "to": to_user,
        "by": user,
    }
    
@frappe.whitelist()
def telectro_ticket_assignment_state(ticket: str):
    """
    Return current pilot assignment state for an HD Ticket.

    Canonical source:
      - Open ToDo rows

    Mirror/cache:
      - HD Ticket._assign

    Used by the Controlled Handoff dialog so the UI does not rely on stale
    or missing frm.doc._assign data.
    """
    ticket = (ticket or "").strip()
    if not ticket:
        return {"ok": 0, "reason": "missing_ticket"}

    if not frappe.db.exists("HD Ticket", ticket):
        return {"ok": 0, "reason": "invalid_ticket", "ticket": ticket}

    doc = frappe.get_doc("HD Ticket", ticket)

    open_todos = frappe.get_all(
        "ToDo",
        filters={
            "reference_type": "HD Ticket",
            "reference_name": ticket,
            "status": "Open",
        },
        fields=["name", "allocated_to", "creation"],
        order_by="creation asc",
        ignore_permissions=True,
        limit_page_length=20,
    )

    todo_users = []
    seen = set()

    for td in open_todos:
        user = (td.get("allocated_to") or "").strip()
        if not user or user in seen:
            continue
        seen.add(user)
        todo_users.append(user)

    assign_users = []
    raw_assign = doc.get("_assign")

    if raw_assign:
        try:
            parsed = json.loads(raw_assign) if isinstance(raw_assign, str) else raw_assign
            if isinstance(parsed, list):
                assign_users = [
                    str(x).strip()
                    for x in parsed
                    if str(x).strip()
                ]
        except Exception:
            assign_users = []

    effective_users = todo_users or assign_users

    return {
        "ok": 1,
        "ticket": ticket,
        "todo_users": todo_users,
        "assign_users": assign_users,
        "effective_users": effective_users,
        "current_owner": effective_users[0] if effective_users else "",
        "is_pool": not effective_users,
        "has_assignment_drift": todo_users != assign_users,
        "open_todo_count": len(open_todos),
        "status": doc.status,
        "fulfilment_party": doc.get("custom_fulfilment_party"),
    }
