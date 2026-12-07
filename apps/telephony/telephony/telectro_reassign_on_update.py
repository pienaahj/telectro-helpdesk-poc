import json

import frappe
from frappe.utils import now_datetime

from telephony.telectro_claim import (
    _assignment_history_capture_enabled,
    _normalize_assignment,
    _normalize_to_pool,
    _record_assignment_end,
)
from telephony.partner_identity import resolve_partner_dispatch_user
from telephony.telectro_ticket_routing import seed_ticket_routing
from telephony.telectro_routing_policy import resolve_ticket_routing_policy
from telephony.service_coverage import (
    resolve_contextual_team_assignment,
)
from telephony.native_team_assignment import (
    advance_native_team_cursor as _advance_native_team_cursor,
    native_team_assignment_state as _native_team_assignment_state,
)
from telephony.assignment_policy import (
    MISSING_COVERAGE_POOL_AREAS,
    get_ticket_assignment_policy,
    requires_cctv_context_triage,
)
from telephony.service_coverage import get_ticket_context

ROUTING_FIELDS = {
    "ticket_type",
    "custom_request_type",
    "customer",
    "custom_customer",
    "custom_site_group",
    "custom_site",
    "custom_fault_asset",
    "custom_service_area",
    "custom_fulfilment_party",
    "custom_fulfilment_partner",
    "agent_group",
}

def _clean(val) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _parse_assign_users(assign_val) -> list[str]:
    if not assign_val:
        return []
    if isinstance(assign_val, list):
        return [str(x).strip() for x in assign_val if str(x).strip()]
    if not isinstance(assign_val, str):
        return []
    s = assign_val.strip()
    if not s:
        return []
    try:
        parsed = json.loads(s)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    return []


def _current_assignee(ticket_name: str) -> str | None:
    assign_val = frappe.db.get_value("HD Ticket", ticket_name, "_assign") or ""
    users = _parse_assign_users(assign_val)
    return users[0] if users else None

def _native_team_users(group: str) -> list[str]:
    group = _clean(group)
    if not group:
        return []

    rule = _clean(
        frappe.db.get_value(
            "HD Team",
            group,
            "assignment_rule",
        )
    )
    if not rule:
        return []

    if not frappe.db.exists("Assignment Rule", rule):
        return []

    if frappe.db.get_value("Assignment Rule", rule, "disabled"):
        return []

    users = frappe.get_all(
        "Assignment Rule User",
        filters={
            "parent": rule,
            "parenttype": "Assignment Rule",
            "parentfield": "users",
        },
        pluck="user",
        order_by="idx asc",
    )

    return [
        _clean(user)
        for user in users
        if _clean(user)
    ]

def _release_for_native_team_assignment(
    doc,
    ticket: str,
    note: str | None = None,
) -> str | None:
    ticket = _clean(ticket)
    if not ticket:
        return

    # Preserve the existing TELECTRO pool-release behaviour and audit comment.
    event_id = _normalize_to_pool(ticket, note=note)

    # Native Assignment Rule processing treats any non-Cancelled ToDo as an
    # existing assignment. Closed ToDos can also be reopened, so routing
    # replacement must permanently retire every previous assignment first.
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

    # sync_ticket_assignments() runs immediately after this hook. Clear both
    # representations so it cannot repair ownership from stale in-memory state.
    assign_json = json.dumps([])
    doc._assign = assign_json

    frappe.db.set_value(
        "HD Ticket",
        ticket,
        "_assign",
        assign_json,
        update_modified=False,
    )
    return event_id


def _hold_restricted_cctv_assignment(
    doc,
    old_doc,
    ticket: str,
    *,
    party: str,
    group: str,
    release_note: str,
) -> None:
    """Hold restricted CCTV routing and retire stale ownership."""

    previous_context = get_ticket_context(old_doc)
    current_context = get_ticket_context(doc)

    same_context = all(
        previous_context[field] == current_context[field]
        for field in ("customer", "campus", "service_area")
    )

    same_route = (
        _clean(old_doc.get("custom_fulfilment_party")) == party
        and _clean(old_doc.get("agent_group")) == group
    )

    previous_hold = (
        _clean(old_doc.get("custom_contextual_assignment_hold"))
        == "1"
    )

    frappe.db.set_value(
        "HD Ticket",
        ticket,
        "custom_contextual_assignment_hold",
        1,
        update_modified=False,
    )

    doc.update({
        "custom_contextual_assignment_hold": 1,
    })

    # An existing manual owner is preserved only when the
    # routing context is unchanged and was already held.
    # Otherwise retire stale ownership and assignment ToDos.
    if not (same_context and same_route and previous_hold):
        _release_for_native_team_assignment(
            doc,
            ticket,
            note=release_note,
        )

def _get_old_doc(doc):
    old_doc = None

    try:
        old_doc = doc.get_doc_before_save()
    except Exception:
        old_doc = None

    if old_doc:
        return old_doc

    if not getattr(doc, "name", None):
        return None

    try:
        return frappe.get_doc(doc.doctype, doc.name)
    except Exception:
        return None


def _routing_changed(doc, old_doc) -> bool:
    if not old_doc:
        return False

    for fieldname in ROUTING_FIELDS:
        old_val = _clean(old_doc.get(fieldname))
        new_val = _clean(doc.get(fieldname))
        if old_val != new_val:
            return True

    return False


def reassign_if_routing_changed(doc, method=None):
    """
    Re-evaluate ownership when routing-relevant fields change on an existing ticket.

    Behavior:
    - Trigger on upstream or final routing field changes
    - Re-seed final routing state first (important for service-area edits)
    - Partner overrides all and assigns to the selected Partner organisation's
      Default Dispatch User
    - Explicit internal direct-owner policy may assign a specific user directly
    - Contextual coverage can narrow the current HD Team Assignment Rule
    - Scoped routes without matching coverage retire ownership and stay held
    - Other routes retain their existing native team fallback
    """
    from telephony.managed_ticket_promotion import is_managed_ticket

    if is_managed_ticket(doc):
        return

    ticket = _clean(getattr(doc, "name", ""))
    if not ticket:
        return

    if doc.is_new():
        return

    old_doc = _get_old_doc(doc)
    if not _routing_changed(doc, old_doc):
        return

    # IMPORTANT:
    # Refresh final routing state from current doc values before deciding ownership.
    seed_ticket_routing(doc, method=None)

    group = _clean(doc.get("agent_group"))
    party = _clean(doc.get("custom_fulfilment_party"))
    subject = _clean(doc.get("subject")) or ticket
    current_assignee = _current_assignee(ticket)

    # 1) Partner override
    if party == "Partner":
        partner_name = _clean(
            doc.get("custom_fulfilment_partner")
        )

        partner_user = resolve_partner_dispatch_user(
            partner_name
        )

        # Contextual Service Coverage is no longer authoritative once
        # Partner fulfilment takes ownership.
        frappe.db.set_value(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            0,
            update_modified=False,
        )

        doc.update({
            "custom_contextual_assignment_hold": 0,
        })

        _normalize_assignment(
            ticket,
            partner_user,
            note=(
                "Routing change: reassigned to Partner "
                f"fulfilment | {subject}"
            ),
        )
        return

    # 2) Explicit internal direct-owner routing policy
    policy = resolve_ticket_routing_policy(doc)

    if policy and policy.get("target_user"):
        target_user = _clean(
            policy.get("target_user")
        )

        if target_user:
            # Explicit direct ownership supersedes any previous
            # contextual Service Coverage hold.
            frappe.db.set_value(
                "HD Ticket",
                ticket,
                "custom_contextual_assignment_hold",
                0,
                update_modified=False,
            )

            doc.update({
                "custom_contextual_assignment_hold": 0,
            })

            if current_assignee != target_user:
                _normalize_assignment(
                    ticket,
                    target_user,
                    note=(
                        f"Routing change: reassigned via "
                        f"{policy.get('reason') or 'Direct-owner routing policy'} "
                        f"| {subject}"
                    ),
                )

        return

    # 3) Assignment Policy controls whether automatic assignment is allowed.
    # True Pool takes precedence over contextual Service Coverage and
    # native HD Team round-robin, but not Partner or explicit direct-owner
    # routing.
    assignment_policy = get_ticket_assignment_policy(doc)

    if (
        assignment_policy
        and assignment_policy.get("assignment_mode") == "True Pool"
    ):
        previous_policy = get_ticket_assignment_policy(old_doc)

        same_pool_policy = bool(
            previous_policy
            and previous_policy.get("assignment_mode") == "True Pool"
            and previous_policy.get("name") == assignment_policy.get("name")
        )

        previous_context = get_ticket_context(old_doc)
        current_context = get_ticket_context(doc)

        context_changed = any(
            previous_context.get(field) != current_context.get(field)
            for field in ("customer", "campus", "service_area")
        )

        previous_party = _clean(
            old_doc.get("custom_fulfilment_party")
        )
        previous_group = _clean(
            old_doc.get("agent_group")
        )

        frappe.db.set_value(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )

        doc.update({
            "custom_contextual_assignment_hold": 1,
        })

        # A transition into this pool must retire previous ownership
        # and historical ToDos. Preserve an intentional manual owner
        # when the ticket remains within the same pool-only context.
        if (
            not same_pool_policy
            or context_changed
            or previous_party != party
            or previous_group != group
        ):
            _release_for_native_team_assignment(
                doc,
                ticket,
                note=(
                    "Routing change: released to Assignment Policy "
                    "True Pool "
                    f"(group={group or 'blank'}) | {subject}"
                ),
            )

        return

    # Incomplete CCTV context requires manual triage.
    # Never permit unrestricted native team fallback.
    if requires_cctv_context_triage(doc):
        _hold_restricted_cctv_assignment(
            doc,
            old_doc,
            ticket,
            party=party,
            group=group,
            release_note=(
                "Routing change: released for incomplete CCTV "
                f"context triage | {subject}"
            ),
        )
        return

    # CCTV requires an explicitly scoped Assignment Policy.
    # A missing policy or generic Default policy must never
    # authorize unrestricted native team assignment.
    if (
        get_ticket_context(doc)["service_area"] == "CCTV"
        and (
            not assignment_policy
            or assignment_policy.get("coverage_scope") == "Default"
        )
    ):
        _hold_restricted_cctv_assignment(
            doc,
            old_doc,
            ticket,
            party=party,
            group=group,
            release_note=(
                "Routing change: released for CCTV without "
                "approved Assignment Policy "
                f"(group={group or 'blank'}) | {subject}"
            ),
        )
        return

    # 3) Contextual Service Coverage can narrow the native team.
    native_state = _native_team_assignment_state(group)

    contextual = resolve_contextual_team_assignment(
        doc,
        native_state.get("users") or [],
        last_user=native_state.get("last_user") or "",
    )

    if contextual.get("coverage_applies"):
        selected_user = _clean(
            contextual.get("selected_user")
        )

        if not selected_user:
            frappe.db.set_value(
                "HD Ticket",
                ticket,
                "custom_contextual_assignment_hold",
                1,
                update_modified=False,
            )

            doc.update({
                "custom_contextual_assignment_hold": 1,
            })

            _release_for_native_team_assignment(
                doc,
                ticket,
                note=(
                    "Routing change: released to contextual "
                    "Service Coverage true pool "
                    f"(group={group or 'blank'}) | {subject}"
                ),
            )

            return

        frappe.db.set_value(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            0,
            update_modified=False,
        )

        doc.update({
            "custom_contextual_assignment_hold": 0,
        })

        eligible_users = {
            _clean(user)
            for user in (
                contextual.get("eligible_users") or []
            )
            if _clean(user)
        }

        if (
            current_assignee
            and _clean(current_assignee) in eligible_users
        ):
            return

        if current_assignee != selected_user:
            _normalize_assignment(
                ticket,
                selected_user,
                note=(
                    "Routing change: reassigned via contextual "
                    f"Service Coverage | {subject}"
                ),
            )

            _advance_native_team_cursor(
                native_state.get("rule") or "",
                selected_user,
            )

        return

    # An approved CCTV Assignment Policy without matching
    # Service Coverage does not authorize native fallback.
    if get_ticket_context(doc)["service_area"] == "CCTV":
        _hold_restricted_cctv_assignment(
            doc,
            old_doc,
            ticket,
            party=party,
            group=group,
            release_note=(
                "Routing change: released for CCTV without "
                "matching Service Coverage "
                f"(group={group or 'blank'}) | {subject}"
            ),
        )
        return

    if get_ticket_context(doc)["service_area"] in MISSING_COVERAGE_POOL_AREAS:
        # Native Helpdesk may already have cleared the old owner on a team
        # change. Use the locked pre-save mirror to find that owner's episode.
        previous_users = _parse_assign_users(old_doc.get("_assign"))
        previous_user = previous_users[0] if previous_users else current_assignee
        episode = None
        if previous_user and _assignment_history_capture_enabled():
            from telephony.time_booking_assignment_history import _active

            episode = _active(ticket, previous_user)
            if episode:
                at = now_datetime()

        frappe.db.set_value(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )
        doc.custom_contextual_assignment_hold = 1
        note = (
            "Routing change: released to Pool without matching "
            f"Service Coverage (group={group or 'blank'}) | {subject}"
        )
        event_id = _release_for_native_team_assignment(doc, ticket, note=note)
        if episode:
            _record_assignment_end(
                ticket, previous_user, episode["name"], frappe.session.user,
                "Routing Change", note, event_id, at,
            )
        return

    # Outside this scope, remove stale suppression before native routing.
    frappe.db.set_value(
        "HD Ticket",
        ticket,
        "custom_contextual_assignment_hold",
        0,
        update_modified=False,
    )

    doc.update({
        "custom_contextual_assignment_hold": 0,
    })


    team_users = _native_team_users(group)

    # Preserve the current owner when that user remains a valid member
    # of the team selected by the current routing state.
    if current_assignee and current_assignee in team_users:
        return

    # Otherwise remove stale ownership. Frappe's later wildcard
    # Assignment Rule on_update hook will evaluate the current HD Team
    # rule and choose the appropriate team member.
    _release_for_native_team_assignment(
        doc,
        ticket,
        note=(
            f"Routing change: released for native team assignment "
            f"(group={group or 'blank'}) | {subject}"
        ),
    )
