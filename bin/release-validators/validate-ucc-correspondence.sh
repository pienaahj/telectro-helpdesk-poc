#!/usr/bin/env bash
set -euo pipefail

case "$#:${1:-}" in
  0:|1:--isolated-site) ;;
  *) printf '%s\n' 'Usage: validate-ucc-correspondence.sh [--isolated-site]' >&2; exit 2 ;;
esac

# The offline outbox mocks replace modules in sys.modules. Keep them outside
# the interpreter that will open the real isolated site.
if [[ ${1:-} == --isolated-site ]]; then
  bash "$0"
fi

cd /home/frappe/frappe-bench

./env/bin/python -B -u - "$@" <<'PY'
import ast
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
import re
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import frappe


BENCH = Path.cwd()
ROOT = BENCH / "apps/telephony/telephony"
TESTS = ROOT / "tests"
HELPDESK_OVERRIDE = BENCH / "apps/helpdesk/helpdesk/overrides/managed_hd_ticket.py"
SITE = os.environ.get("UCC_VALIDATION_SITE", "frontend")

INTENT_DOCTYPE = "TELECTRO Task Notification Intent"
INTENT_SCHEMA = (
    ROOT
    / "ftelephony"
    / "doctype"
    / "telectro_task_notification_intent"
    / "telectro_task_notification_intent.json"
)
INTENT_CONTROLLER = INTENT_SCHEMA.with_suffix(".py")

DELIVERY_MODULES = {
    "task_notification_email.py": "telephony.task_notification_email",
    "task_notification_email_authority.py": "telephony.task_notification_email_authority",
    "task_notification_email_transport.py": "telephony.task_notification_email_transport",
}

ACTIONS = {
    "assignment",
    "claim",
    "handoff",
    "share_context",
    "customer_followup",
    "customer_reopen",
    "customer_reopen_pool",
    "customer_reopen_escalation",
    "initial_arrival_pool",
}
DELIVERY_ACTIONS = {
    "customer_followup",
    "customer_reopen",
    "customer_reopen_pool",
    "customer_reopen_escalation",
    "initial_arrival_pool",
}
OWNER_ACTIONS = {"customer_followup", "customer_reopen"}
INITIAL_ARRIVAL_ACTION = "initial_arrival_pool"

EMAIL_STATES = {
    "Pending",
    "Queued",
    "TransportAccepted",
    "Retry",
    "Failed",
    "InFlight",
    "Ambiguous",
    "Suppressed",
}

# The five fields introduced with the dedicated delivery foundation.
NEW_DELIVERY_FIELDS = {
    "email_context": ("Long Text", None, "Email Event Context"),
    "email_attempt_token": ("Data", None, "Email Attempt Token"),
    "email_message_id": ("Data", 254, "Email Message ID"),
    "email_wire_sha256": ("Data", 64, "Email Wire SHA-256"),
    "email_reconciliation": ("Long Text", None, "Email Reconciliation Evidence"),
}

# Exact accepted D4.4B P2.2B selection. Do not broaden this to whole
# modules, delivery-prefix discovery or the wider UCC regression inventory.
CUSTOMER_MODULE = "telephony.tests.test_customer_ticket_followup"
CUSTOMER_CLASS = "TestCustomerTicketFollowup"
CUSTOMER_DELIVERY_METHODS = [
    "test_delivery_activation_and_server_owned_context",
    "test_delivery_all_actions_minimal_and_idempotent",
    "test_delivery_ambiguity_and_interrupted_transport_require_explicit_reconciliation",
    "test_delivery_claim_resolution_and_new_reopening_supersede_old_event",
    "test_delivery_concurrent_consumers_contend_for_one_reservation",
    "test_delivery_definite_failure_bounded_retry_and_stable_message_id",
    "test_delivery_escalation_requires_named_authority_and_still_empty_pool",
    "test_delivery_exclusive_reservation_and_unlocked_transport",
    "test_delivery_in_app_only_alert_realtime_contract",
    "test_delivery_intent_db_update_guard_preserves_authority",
    "test_delivery_interrupted_reservation_recovers_but_stale_token_cannot_send",
    "test_delivery_native_portal_email_queue_containment_remains",
    "test_delivery_non_in_app_alert_delegates_to_native_after_insert",
    "test_delivery_open_to_replied_retires_email_and_replied_cycles_do_not_rearm",
    "test_delivery_preserves_data_request_alert_and_queue_reconciliation",
    "test_delivery_recipient_loss_and_identity_substitution",
    "test_delivery_reconcile_not_accepted_and_closed_unknown_do_not_resend",
    "test_delivery_repeat_reopening_uses_chronology_not_hash_order",
    "test_delivery_replied_followup_captures_fresh_customer_followup",
    "test_delivery_retirement_index_resolution_is_allowlisted",
    "test_delivery_tls_adapter_distinguishes_rejection_disconnect_and_acceptance",
]
CUSTOMER_LIFECYCLE_METHODS = [
    "test_reopening_episode_tie_breaks_on_creation",
    "test_same_customer_lifecycle_and_native_p21_entry_remains_contained",
    "test_reopening_restores_accountable_technician_each_cycle_and_exact_retry_is_unique",
    "test_reopening_pool_context_deduplicates_and_uses_generic_alert",
    "test_reopening_pool_intent_alert_and_marker_failures_are_atomic",
    "test_capture_enabled_cannot_restore_using_customer_authority",
]

SCHEMA_MODULE = "telephony.tests.test_task_notification_intent_schema"
SCHEMA_CLASS = "TestTaskNotificationIntentSchema"
SCHEMA_METHODS = [
    "test_doctype_identity_and_naming",
    "test_event_identity_is_unique_and_complete",
    "test_in_app_and_email_states_are_separate",
    "test_initial_state_is_pending",
    "test_operational_permissions_are_read_only",
    "test_retry_and_delivery_evidence_fields",
]

OUTBOX_MODULE = "telephony.tests.test_task_notification_outbox"
OUTBOX_CLASS = "TestTaskNotificationOutbox"
OUTBOX_METHODS = [
    "test_distinct_events_get_distinct_identities",
    "test_duplicate_insert_race_is_idempotent",
    "test_existing_event_is_not_inserted_again",
    "test_invalid_events_fail_without_side_effects",
    "test_new_event_creates_pending_intent",
    "test_share_context_is_separate_from_assignment",
]

EMAIL_MODULE = "telephony.tests.test_data_request_notification_email"
EMAIL_CLASS = "TestEmailQueueing"
EMAIL_METHODS = [
    "test_arrival_creates_queue",
    "test_queued_email_is_reused",
]

DISPATCHER_MODULE = "telephony.tests.test_data_request_notification_dispatcher"
DISPATCHER_CLASS = "TestNotificationDispatcher"
DISPATCHER_METHODS = [
    "test_native_sent_marks_complete",
]

EXPECTED_IDENTITIES = (
    [f"{CUSTOMER_MODULE}.{CUSTOMER_CLASS}.{name}"
     for name in CUSTOMER_DELIVERY_METHODS + CUSTOMER_LIFECYCLE_METHODS]
    + [f"{SCHEMA_MODULE}.{SCHEMA_CLASS}.{name}" for name in SCHEMA_METHODS]
    + [f"{OUTBOX_MODULE}.{OUTBOX_CLASS}.{name}" for name in OUTBOX_METHODS]
    + [f"{EMAIL_MODULE}.{EMAIL_CLASS}.{name}" for name in EMAIL_METHODS]
    + [f"{DISPATCHER_MODULE}.{DISPATCHER_CLASS}.{name}" for name in DISPATCHER_METHODS]
)
EXPECTED_COUNT = 42
OFFLINE_COUNT = 15

INITIAL_ARRIVAL_MODULE = "test_initial_portal_arrival"
INITIAL_ARRIVAL_COUNT = 15
INITIAL_ARRIVAL_METHODS = [
    "test_claim_before_reservation_and_release_with_both_capture_modes",
    "test_committed_inflight_survives_claim_and_ambiguity_is_not_retried",
    "test_competing_claim_between_reservation_and_preparation",
    "test_coverage_restricts_team_and_empty_pool_is_valid",
    "test_direct_owner_and_unsupported_context_do_not_capture",
    "test_late_assignment_and_inconsistent_mirror_prevent_capture",
    "test_manual_intake_preserves_unrelated_native_email_notification",
    "test_nested_native_save_and_repeated_capture_are_idempotent",
    "test_partial_fan_out_failure_rolls_back_native_creation_and_alerts",
    "test_partner_fulfilment_and_contextual_assignment_do_not_capture",
    "test_pool_excludes_disabled_external_mixed_and_non_technicians",
    "test_recipient_membership_role_account_coverage_and_read_revocation",
    "test_route_reversal_and_terminal_transition_retire_email",
    "test_routing_and_pabx_fan_out_from_native_portal_creation",
    "test_separate_email_gate_and_generic_transport",
]
INITIAL_ARRIVAL_IDENTITIES = [
    f"telephony.tests.{INITIAL_ARRIVAL_MODULE}.TestInitialPortalArrival.{name}"
    for name in INITIAL_ARRIVAL_METHODS
]

TICKET_INDEX_NAMES = {"ticket", "ticket_index"}
# Broader lifecycle tests cover all remaining methods in this class.
CUSTOMER_REMAINING_METHODS = [
    "test_assignment_collaboration_capture_failure_and_duplicate",
    "test_assignment_failure_rolls_back_and_same_submission_can_retry",
    "test_authority_precedes_ticket_and_concurrent_followups_retry",
    "test_changed_retry_conflicts_without_mutating_original",
    "test_closed_archived_and_rated_are_denied_in_api_and_capability",
    "test_closed_assignment_reactivation_rolls_back_reopen",
    "test_evidence_denies_generic_access_mutation_sharing_and_anchor_removal",
    "test_existing_active_episode_blocks_restore_and_pool_fallback",
    "test_history_mutation_after_reassignment_rolls_back_followup",
    "test_identical_retry_returns_original_communication_after_relink",
    "test_ineligible_previous_technician_leaves_open_ticket_in_pool",
    "test_legacy_reopening_keeps_sla_evidence_and_does_not_infer_owner",
    "test_multipart_selection_relink_copy_and_framework_rollback",
    "test_previously_recorded_technician_can_be_resolved_after_losing_eligibility",
    "test_reopening_empty_pool_marker_without_escalation_is_immutable",
    "test_reopening_empty_pool_persists_and_escalates_only_to_named_staff",
    "test_reopening_pool_locking_reads_reject_role_membership_and_share_revocations",
    "test_reopening_pool_team_fallback_requires_current_internal_technician_read",
    "test_reopening_war_room_excludes_mixed_external_viewers",
    "test_reopening_war_room_tracks_only_the_latest_unassigned_open_episode",
    "test_resolution_and_reopening_roll_back_with_native_and_request_failures",
    "test_supported_contact_membership_revocation_serializes",
    "test_technical_resolution_records_owner_before_cleanup_and_only_on_transition",
    "test_unknown_and_unassigned_accountability_leave_ticket_in_pool",
]

# Pin both the count and the SHA-256 of newline-delimited, sorted unittest IDs
# for each complete module. Isolated-site logs list the individual identities.
LIFECYCLE_MODULES = {
    # Prospective Ticket provenance and entry points.
    "test_ticket_intake_method": (20, "0a777d115dab53dc94e3745fcf932f301f854919e287b440cedd572827c90c98"),
    # Private Ticket relationship and revision durability.
    "test_ticket_correspondence": (13, "e6aa75af256b379349a8597af96f9ffbdf881dc23f19c4459461ebdaa3f608f2"),
    # Controlled Portal relationship establishment.
    "test_ticket_portal_correspondence": (14, "cf9eea05376179c84a27317a54f2e945f2ce97a7d1ec99d0d35baed0f09aa0c4"),
    # Native publication and attachment containment.
    "test_portal_publication_boundary": (9, "351e7eddbe18204661853bf99f0f96958d5873bb935ce70b6be3a7f52f3d83d3"),
    # Customer communication and private download authority.
    "test_portal_customer_communication": (19, "89eacd1ca313a9a7837bad794da4552899937c1c64dbc51965f9d4c9a26bd542"),
    # Material context invalidation across native paths.
    "test_ticket_context_protection": (10, "d3509dfa8e62018120c8b9cbd1b656a9a52dac7b906b33606f6f43c4c110b724"),
    # MariaDB authority state, rollback and serialization.
    "test_authority_state": (15, "434469260b03fa5e353fa0b0b3d860d09b3ac1491fb7bb0e63f72720a069c9c1"),
    # Authority write and lifecycle integration.
    "test_authority_mutations": (23, "a6816b84a71e2b5cf441d5ff59b8e7e2042a9f0077d19416d2f9a5bab886dfc5"),
    # Authority integration with managed intake and delivery.
    "test_authority_operation_integration": (6, "cb4898f98a1c6b607763df1e057bbe6375a88701306d23a0044ae91b48202284"),
    # Classification lock order and stale authority.
    "test_managed_classification_lock": (10, "b4ea0a52c9874fae67f13140a68be5ded78f9df7ac3fbbf09fcd42a49d81c749"),
    # Claim authority and contention.
    "test_claim_managed_current_read": (5, "da28141d1c1af0a27c01d8eb39f7353c883cf3ad8e170177af01b605fdb6dd27"),
    # Effective native assignment ownership.
    "test_hd_ticket_assignment_authority": (13, "1db0caf3e29a456c06fd90f538fbfc316bfddb254cdb9572f71b0cf5fe8fa0d2"),
    # Historical assignment protection and pool lifecycle.
    "test_hd_ticket_assignment_lifecycle": (8, "85f9d233f15e8731becb9360d9bb67e2fba9c662f126b02977a1ed0f7b8e2cff"),
}
LIFECYCLE_COUNT = 189

PRIVATE_MODELS = (
    "TELECTRO Ticket Correspondence", "TELECTRO Ticket Correspondence Audit",
    "TELECTRO Ticket Resolution Evidence", "TELECTRO Ticket Reopening Event",
    "TELECTRO Authority State", "TELECTRO Ticket Assignment History",
    "TELECTRO Assignment Capture Receipt",
)
DATA_REQUEST_INTENT = "TELECTRO Data Request Notification Intent"
MODELS = (*PRIVATE_MODELS, INTENT_DOCTYPE, DATA_REQUEST_INTENT)
EMPTY_BASELINE_DOCTYPES = (
    "Email Queue", "Email Queue Recipient",
    *[doctype for doctype in MODELS if doctype != "TELECTRO Authority State"],
    "TELECTRO Pending Email Intake", "TELECTRO Email Authority",
    "TELECTRO Inbound Email Receipt", "TELECTRO Managed Email Delivery",
    "TELECTRO Email Acknowledgement Intent", "TELECTRO Email Clarification Intent",
)
PROTECTED_DOCTYPES = (
    *EMPTY_BASELINE_DOCTYPES, "TELECTRO Authority State", "Communication",
    "HD Ticket", "File", "ToDo", "DocShare", "HD Ticket Activity", "Notification Log", "HD Notification",
    "User", "Has Role", "Contact", "Contact Email", "Contact Phone", "Dynamic Link",
    "Customer", "HD Customer", "Location", "HD Team", "HD Team Member",
    "Assignment Rule", "Assignment Rule User", "Company", "Email Account",
    "TELECTRO Partner", "TELECTRO Partner Member", "HD Agent", "Employee",
    "Version", "Deleted Document", "Comment",
)
RAW_TABLE_KEYS = {
    "__Auth": ("doctype", "name", "fieldname"),
    "telectro_inbound_mime_capture": ("capture_no",),
    "telectro_imap_fetch_exception": ("transport_key",),
    "telectro_managed_folder_reservation": ("account_key", "mailbox_key", "address_key", "folder"),
}

CONTROLLERS = {
    "HD Ticket": "helpdesk.overrides.managed_hd_ticket.ManagedHDTicket",
    "ToDo": "telephony.overrides.hd_ticket_todo.HDTicketToDo",
    "Notification Log": "telephony.telectro_notifications.TelectroNotificationLog",
    "Email Account": "telephony.structured_email_intake.TelectroEmailAccount",
    "Email Queue": "telephony.managed_email_queue.TelectroEmailQueue",
    "Contact": "telephony.authority_mutations.AuthorityContact",
    "Customer": "telephony.authority_mutations.AuthorityCustomer",
    "HD Customer": "telephony.authority_mutations.AuthorityHDCustomer",
    "Location": "telephony.authority_mutations.AuthorityLocation",
    "Timesheet": "telephony.time_booking_timesheet_controller.TelectroBookingTimesheet",
}
REQUIRED_DOC_EVENTS = {
    ("HD Ticket", "before_validate"): ("telephony.ticket_intake_method.enforce_method",
                                      "telephony.monkey_patches.hd_ticket_assignment.install"),
    ("HD Ticket", "before_save"): ("telephony.ticket_intake_method.validate_portal_creation",),
    ("HD Ticket", "after_insert"): ("telephony.data_request_arrival_outbox.capture_arrival_intents",),
    ("HD Ticket", "on_update"): ("telephony.telectro_reassign_on_update.reassign_if_routing_changed",
                                 "telephony.telectro_assign_sync.sync_ticket_assignments"),
    ("HD Ticket", "on_trash"): ("telephony.ticket_correspondence.prevent_ticket_deletion",
                                "telephony.overrides.hd_ticket_todo.protect_ticket_assignment_history",
                                "telephony.ticket_reopening_evidence.protect_ticket_evidence_anchor"),
    ("HD Ticket", "before_rename"): ("telephony.ticket_correspondence.prevent_ticket_rename",
                                    "telephony.overrides.hd_ticket_todo.protect_ticket_assignment_history",
                                    "telephony.ticket_reopening_evidence.protect_ticket_evidence_anchor"),
    ("Communication", "on_trash"): ("telephony.ticket_reopening_evidence.protect_communication_evidence_anchor",),
    ("Communication", "before_rename"): ("telephony.ticket_reopening_evidence.protect_communication_evidence_anchor",),
    ("DocShare", "before_validate"): ("telephony.ticket_correspondence.prevent_private_share",
                                     "telephony.authority_state.prevent_authority_state_share",
                                     "telephony.ticket_reopening_evidence.prevent_private_share"),
    ("ToDo", "before_insert"): ("telephony.monkey_patches.hd_ticket_assignment.lock_assignment_parent_before_insert",),
}


def require(condition, message):
    if not condition:
        raise SystemExit(f"UCC_CORRESPONDENCE_VALIDATION_ERROR: {message}")


def dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return dotted(node.value) + "." + node.attr
    return ""


def call_names(node):
    return {
        dotted(item.func)
        for item in ast.walk(node)
        if isinstance(item, ast.Call)
    }


def calls(node, target):
    return [
        item
        for item in ast.walk(node)
        if isinstance(item, ast.Call) and dotted(item.func) == target
    ]


def load_function(filename, name):
    path = ROOT / filename
    require(path.is_file(), f"Missing implementation: {path}")
    tree = ast.parse(path.read_text(), filename=str(path))
    matches = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    require(len(matches) == 1, f"Expected exactly one function: {filename}:{name}")
    return matches[0]


def class_methods(path, class_name):
    require(path.is_file(), f"Missing test module: {path}")
    tree = ast.parse(path.read_text(), filename=str(path))
    classes = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == class_name
    ]
    require(len(classes) == 1, f"Expected exactly one class: {path}:{class_name}")
    return [
        node.name
        for node in classes[0].body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def packaged_module(filename, module_name):
    path = ROOT / filename
    require(path.is_file(), f"Missing packaged module: {path}")
    module = import_module(module_name)
    resolved = Path(module.__file__).resolve()
    expected = path.resolve()
    require(resolved == expected, f"Module resolves outside packaged candidate source: {module_name}")
    require(
        resolved == ROOT.resolve() or ROOT.resolve() in resolved.parents,
        f"Module is not beneath packaged candidate source: {module_name}",
    )
    return module


def model_path(name):
    slug = name.lower().replace(" ", "_")
    return ROOT / "ftelephony" / "doctype" / slug / f"{slug}.json"


def model_source(name):
    source = json.loads(model_path(name).read_text())
    require(source["name"] == name and source["module"] == "FTelephony"
            and source["engine"] == "InnoDB" and not source.get("allow_rename")
            and not source.get("istable") and not source.get("issingle") and not source.get("custom"),
            f"Packaged DocType identity changed: {name}")
    if name in PRIVATE_MODELS:
        require(source["permissions"] == [], f"Private DocType grants direct permissions: {name}")
    return source


def check_hooks(get_hook):
    for (doctype, event), expected in REQUIRED_DOC_EVENTS.items():
        require_ordered_hooks(get_hook("doc_events").get(doctype, {}).get(event, ()), expected,
                              f"{doctype}.{event}")
    require_ordered_hooks(get_hook("after_migrate") or (),
                          ("telephony.authority_state.install_authority_root",), "after_migrate")
    require_ordered_hooks(get_hook("before_job") or (), (
        "telephony.monkey_patches.hd_ticket_assignment.reject_legacy_ticket_assignment_job",
        "telephony.monkey_patches.hd_ticket_assignment.install",
    ), "before_job")
    for method, expected in (
        ("frappe.email.doctype.email_queue.email_queue.bulk_retry", "telephony.managed_email_queue.bulk_retry"),
        ("frappe.automation.doctype.assignment_rule.assignment_rule.bulk_apply",
         "telephony.monkey_patches.hd_ticket_assignment.bulk_apply"),
    ):
        registered = get_hook("override_whitelisted_methods").get(method)
        require(registered == expected or registered and registered[-1] == expected,
                f"Effective whitelisted override changed: {method}")
    require("telephony.task_notification_email." not in json.dumps(get_hook("scheduler_events")),
            "Dedicated transport must not run through the scheduler")


def require_ordered_hooks(registered, expected, label):
    if isinstance(registered, str):
        registered = [registered]
    require(all(registered.count(hook) == 1 for hook in expected)
            and [hook for hook in registered if hook in expected] == list(expected),
            f"UCC hook order or registration changed: {label}")


def check_packaged_modules():
    from telephony import hooks

    check_hooks(lambda name: getattr(hooks, name))
    for doctype, registered in CONTROLLERS.items():
        require(hooks.override_doctype_class.get(doctype) == registered,
                f"Packaged controller override changed: {doctype}")
        module = registered.rsplit(".", 1)[0]
        if module.startswith("telephony."):
            filename = module.removeprefix("telephony.").replace(".", "/") + ".py"
            packaged_module(filename, module)
        else:
            require(Path(import_module(module).__file__).resolve() == HELPDESK_OVERRIDE.resolve(),
                    "Managed HD Ticket import is outside the candidate")
    for name in MODELS:
        model_source(name)

    modules = {}
    for filename, module_name in DELIVERY_MODULES.items():
        modules[module_name] = packaged_module(filename, module_name)
    delivery = modules["telephony.task_notification_email"]
    for attribute in ("dispatch", "reconcile", "_config", "_process"):
        require(callable(getattr(delivery, attribute, None)),
                f"Dedicated delivery contract missing: {attribute}")
    arrival = packaged_module("initial_portal_arrival.py", "telephony.initial_portal_arrival")
    require(callable(arrival._capture_initial_arrival), "Initial Portal arrival capture is missing")
    authority = modules["telephony.task_notification_email_authority"]
    require(set(authority.ACTIONS) == DELIVERY_ACTIONS,
            "Dedicated delivery action authority changed")
    require(set(authority.FOLLOWUP_ACTIONS) == DELIVERY_ACTIONS - {INITIAL_ARRIVAL_ACTION},
            "The prior dedicated delivery action set changed")
    require(set(authority.OWNER_ACTIONS) == OWNER_ACTIONS,
            "Dedicated delivery owner actions changed")
    transport = modules["telephony.task_notification_email_transport"]
    for attribute in ("make_message", "transmit", "site_url"):
        require(callable(getattr(transport, attribute, None)),
                f"Dedicated transport contract missing: {attribute}")


def check_schema(fields):
    schema = json.loads(INTENT_SCHEMA.read_text())
    require(schema.get("name") == INTENT_DOCTYPE, "Notification Intent identity changed")
    require(schema.get("autoname") == "field:event_key", "Notification Intent naming changed")

    ordered = schema.get("field_order") or []
    for name, (fieldtype, length, label) in NEW_DELIVERY_FIELDS.items():
        field = fields.get(name)
        require(field is not None, f"Missing delivery field: {name}")
        require(field.get("fieldtype") == fieldtype,
                f"Delivery field type changed: {name}")
        require(field.get("label") == label,
                f"Delivery field label changed: {name}")
        require(field.get("read_only") == 1,
                f"Delivery field must remain server-owned: {name}")
        if length is None:
            require(not field.get("length"),
                    f"Unexpected fixed length for delivery field: {name}")
        else:
            require(field.get("length") == length,
                    f"Delivery field length changed: {name}")
        require(name in ordered,
                f"Delivery field missing from field order: {name}")

    statuses = (fields.get("email_status", {}).get("options") or "").splitlines()
    require(len(statuses) == len(EMAIL_STATES) and set(statuses) == EMAIL_STATES,
            "All eight email delivery states are required")
    require(fields["email_status"].get("default") == "Pending",
            "Email delivery state must default to Pending")

    actions = (fields.get("action", {}).get("options") or "").splitlines()
    require(set(actions) == ACTIONS,
            "Existing and new notification actions changed")

    ticket = fields.get("ticket", {})
    require(ticket.get("fieldtype") == "Link" and ticket.get("options") == "HD Ticket",
            "Notification Intent ticket contract changed")
    require(bool(ticket.get("search_index")),
            "Notification Intent ticket indexing intent is missing")
    require(ticket.get("fieldname") == "ticket", "Ticket field identity changed")


def check_notification_log_controller():
    from frappe.desk.doctype.notification_log.notification_log import NotificationLog

    from telephony.telectro_notifications import TelectroNotificationLog

    require(issubclass(TelectroNotificationLog, NotificationLog),
            "Notification Log controller override changed")
    tree = ast.parse(
        (ROOT / "telectro_notifications.py").read_text(),
        filename=str(ROOT / "telectro_notifications.py"),
    )
    classes = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TelectroNotificationLog"
    ]
    require(len(classes) == 1, "Missing Notification Log controller")
    methods = {
        node.name: node
        for node in classes[0].body
        if isinstance(node, ast.FunctionDef)
    }
    require("after_insert" in methods, "Notification Log after_insert override missing")
    method = methods["after_insert"]
    require("frappe.publish_realtime" in call_names(method),
            "In-app-only Notification Log must publish realtime")
    require("set_notifications_as_unseen" in call_names(method),
            "In-app-only Notification Log must mark notifications unseen")
    require(
        any(
            isinstance(node, ast.Attribute) and node.attr == "telectro_in_app_only"
            for node in ast.walk(method)
        ),
        "In-app-only Notification Log gate missing",
    )


def check_intent_controller():
    require(INTENT_CONTROLLER.is_file(), "Notification Intent controller missing")
    tree = ast.parse(
        INTENT_CONTROLLER.read_text(),
        filename=str(INTENT_CONTROLLER),
    )
    classes = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "TELECTROTaskNotificationIntent"
    ]
    require(len(classes) == 1, "Notification Intent controller identity changed")
    methods = {
        node.name: node
        for node in classes[0].body
        if isinstance(node, ast.FunctionDef)
    }
    for name in ("db_insert", "db_update", "db_set", "before_rename", "on_trash",
                 "_reject_email_mutation", "_guard_email_mutation"):
        require(name in methods, f"Notification Intent server-owned guard missing: {name}")
    guard_source = ast.get_source_segment(
        INTENT_CONTROLLER.read_text(),
        methods["_guard_email_mutation"],
    ) or ""
    require("email_context" in guard_source,
            "Notification Intent update guard must protect email evidence")


def check_lifecycle_and_hooks():
    from telephony import task_notification_email_authority

    require(HELPDESK_OVERRIDE.is_file(), "Managed HD Ticket lifecycle source missing")
    tree = ast.parse(HELPDESK_OVERRIDE.read_text(), filename=str(HELPDESK_OVERRIDE))
    classes = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "ManagedHDTicket"
    ]
    require(len(classes) == 1, "ManagedHDTicket lifecycle class missing")
    methods = {
        node.name: node
        for node in classes[0].body
        if isinstance(node, ast.FunctionDef)
    }
    require(
        "retire_open_episode" in call_names(methods["db_update"]),
        "Ticket save must retire open delivery episodes",
    )
    require(
        "retire_open_episode" in call_names(methods["db_set"]),
        "Ticket field updates must retire open delivery episodes",
    )
    require(
        "leaves_open_status" in call_names(methods["db_set"]),
        "Ticket field updates must detect leaving the Open episode",
    )
    require(
        callable(task_notification_email_authority.retire_open_episode),
        "Delivery episode retirement contract missing",
    )

    followup = load_function("customer_ticket_followup.py", "_write_followup")
    require("capture_followup_notifications" in call_names(followup),
            "Customer follow-up lifecycle must capture notifications")

    notifications = load_function(
        "customer_followup_notifications.py",
        "capture_followup_notifications",
    )
    require("_capture" in call_names(notifications),
            "Customer follow-up notification lifecycle is not wired")
    require(
        "frappe.sendmail" not in call_names(notifications)
        and "frappe.enqueue" not in call_names(notifications),
        "Customer follow-up notification capture must not transmit",
    )


def check_capture_is_offline():
    capture = load_function("customer_followup_notifications.py", "_capture")
    names = call_names(capture)
    for forbidden in (
        "frappe.sendmail",
        "frappe.enqueue",
        "transmit",
        "dispatch",
        "_process",
        "_reserve",
        "_finish",
    ):
        require(forbidden not in names,
                f"Notification capture must not initiate transport: {forbidden}")
    require("capture_context" in names,
            "Notification capture must bind server-owned email context")
    require("capture_task_notification_intent" in names,
            "Notification capture must persist the durable intent")
    log_calls = calls(capture, "_create_notification_log")
    require(len(log_calls) == 1, "Notification capture must create one in-app alert")
    keywords = {keyword.arg: keyword.value for keyword in log_calls[0].keywords}
    require(
        isinstance(keywords.get("in_app_only"), ast.Constant)
        and keywords["in_app_only"].value is True,
        "Customer notification alerts must remain in-app only",
    )


def check_initial_arrival_capture():
    portal = load_function("ticket_intake_method.py", "create_portal_ticket")
    native = calls(portal, "native_create")
    capture = calls(portal, "_capture_initial_arrival")
    require(len(native) == len(capture) == 1 and native[0].lineno < capture[0].lineno
            and {"_authority_root", "_portal_creation_writes"} <= set(call_names(portal))
            and "_authority_savepoint" in call_names(load_function("ticket_intake_method.py", "_portal_creation_writes")),
            "Initial arrival must capture after native Portal creation in the authority transaction")
    require("retire_initial_arrival_on_claim" in call_names(load_function("telectro_claim.py", "_atomic_claim")),
            "Both Claim capture modes must retire initial arrival")
    finalizer = load_function("initial_portal_arrival.py", "_capture_initial_arrival")
    names = call_names(finalizer)
    require("capture_task_notification_intent" in names and not set(names).intersection({
        "frappe.sendmail", "frappe.enqueue", "frappe.db.commit", "transmit", "dispatch",
    }), "Initial arrival capture must persist its obligation without initiating transport or committing")
    logs = calls(finalizer, "_create_notification_log")
    require(len(logs) == 1 and all(any(k.arg == flag and isinstance(k.value, ast.Constant) and k.value.value is True
                                      for k in logs[0].keywords) for flag in ("generic", "in_app_only")),
            "Initial arrival logs must be generic and in-app only")



def check_delivery_default_off():
    from telephony import task_notification_email as delivery

    original = getattr(frappe.local, "conf", None)
    try:
        frappe.local.conf = frappe._dict()
        require(delivery._config() is None,
                "Dedicated delivery must be disabled without explicit configuration")
        frappe.local.conf = frappe._dict({
            "mute_emails": 1,
            "task_notification_email": {
                "enabled": True,
                "eligible_since": "2000-01-01",
                "sender": "notifications@example.invalid",
                "relay_host": "test-relay.invalid",
            },
        })
        require(delivery._config() is None,
                "Muted email must keep dedicated delivery disabled")
        frappe.local.conf.mute_emails = 0
        with patch.object(delivery, "site_url", return_value="https://qualification.invalid"):
            config = delivery._config()
            require(config is not None and config["initial_arrival_since"] is None,
                    "General dedicated delivery must not activate initial arrival")
    finally:
        if original is None:
            frappe.local.conf = frappe._dict()
        else:
            frappe.local.conf = original


def source_module_identities(module_name):
    path = TESTS / f"{module_name}.py"
    tree = ast.parse(path.read_text(), filename=str(path))
    identities = sorted(
        f"telephony.tests.{module_name}.{cls.name}.{method.name}"
        for cls in tree.body if isinstance(cls, ast.ClassDef)
        for method in cls.body if isinstance(method, ast.FunctionDef) and method.name.startswith("test_")
    )
    require(len(identities) == len(set(identities)), f"Duplicate source test identity: {module_name}")
    return identities


def lifecycle_identities():
    identities = [f"{CUSTOMER_MODULE}.{CUSTOMER_CLASS}.{name}" for name in CUSTOMER_REMAINING_METHODS]
    for module, (count, digest) in LIFECYCLE_MODULES.items():
        selected = source_module_identities(module)
        require(len(selected) == count and sha256("".join(f"{name}\n" for name in selected).encode())
                .hexdigest() == digest, f"Packaged lifecycle test inventory changed: {module}")
        identities.extend(selected)
    require(len(identities) == LIFECYCLE_COUNT and len(set(identities + EXPECTED_IDENTITIES))
            == LIFECYCLE_COUNT + EXPECTED_COUNT, "Combined UCC identity inventory changed")
    return identities


def check_inventory():
    customer_methods = class_methods(
        TESTS / "test_customer_ticket_followup.py",
        CUSTOMER_CLASS,
    )
    customer_tests = [name for name in customer_methods if name.startswith("test_")]
    require(sorted(customer_tests) ==
            sorted(CUSTOMER_DELIVERY_METHODS + CUSTOMER_LIFECYCLE_METHODS + CUSTOMER_REMAINING_METHODS),
            "Full Customer Ticket Follow-up test inventory changed")
    lifecycle_identities()
    require(source_module_identities(INITIAL_ARRIVAL_MODULE) == INITIAL_ARRIVAL_IDENTITIES
            and len(INITIAL_ARRIVAL_IDENTITIES) == INITIAL_ARRIVAL_COUNT,
            "Initial Portal arrival regression inventory changed")
    discovered_delivery = sorted(
        name for name in customer_methods if name.startswith("test_delivery_")
    )
    require(discovered_delivery == CUSTOMER_DELIVERY_METHODS,
            "Accepted delivery method inventory changed")
    missing_lifecycle = set(CUSTOMER_LIFECYCLE_METHODS) - set(customer_methods)
    require(not missing_lifecycle,
            f"Accepted lifecycle method inventory changed: {sorted(missing_lifecycle)}")

    schema_methods = [
        name for name in class_methods(
            TESTS / "test_task_notification_intent_schema.py", SCHEMA_CLASS
        )
        if name.startswith("test_")
    ]
    require(sorted(schema_methods) == SCHEMA_METHODS,
            "Accepted Notification Intent schema inventory changed")

    outbox_methods = [
        name for name in class_methods(
            TESTS / "test_task_notification_outbox.py", OUTBOX_CLASS
        )
        if name.startswith("test_")
    ]
    require(sorted(outbox_methods) == OUTBOX_METHODS,
            "Accepted Notification Intent outbox inventory changed")

    email_methods = class_methods(
        TESTS / "test_data_request_notification_email.py", EMAIL_CLASS
    )
    require(set(EMAIL_METHODS) <= set(email_methods),
            "Accepted Data Request email selection changed")

    dispatcher_methods = class_methods(
        TESTS / "test_data_request_notification_dispatcher.py", DISPATCHER_CLASS
    )
    require(set(DISPATCHER_METHODS) <= set(dispatcher_methods),
            "Accepted Data Request dispatcher selection changed")

    require(len(EXPECTED_IDENTITIES) == EXPECTED_COUNT,
            "Accepted regression identity total changed")
    require(len(set(EXPECTED_IDENTITIES)) == EXPECTED_COUNT,
            "Accepted regression identities are not unique")


def check_packaged_contract():
    check_packaged_modules()
    schema = json.loads(INTENT_SCHEMA.read_text())
    fields = {field["fieldname"]: field for field in schema["fields"]}
    require(len(fields) == len(schema["fields"]),
            "Duplicate Notification Intent fieldnames")
    check_schema(fields)
    check_notification_log_controller()
    check_intent_controller()
    check_lifecycle_and_hooks()
    check_capture_is_offline()
    check_initial_arrival_capture()
    check_delivery_default_off()
    check_inventory()


def iter_tests(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from iter_tests(test)
        else:
            yield test


def run_suite(suite, expected, label, expected_identities=None):
    tests = list(iter_tests(suite))
    identities = [test.id() for test in tests]
    require(suite.countTestCases() == expected,
            f"{label}: expected {expected} discovered tests, found {suite.countTestCases()}")
    require(len(identities) == expected,
            f"{label}: expected {expected} identities, found {len(identities)}")
    require(len(set(identities)) == expected,
            f"{label}: discovered test identities are not unique")
    if expected_identities is not None:
        require(identities == expected_identities,
                f"{label}: discovered selection or order differs from acceptance")
    print(f"{label}_DISCOVERED={len(identities)}")
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
    print(f"{label}_EXECUTED={result.testsRun}")
    require(result.testsRun == expected,
            f"{label}: expected {expected} executed tests, found {result.testsRun}")
    require(result.wasSuccessful(), f"{label}: regressions failed")
    require(not result.errors, f"{label}: regression errors")
    require(not result.failures, f"{label}: regression failures")
    require(not result.skipped, f"{label}: skipped regressions are forbidden")
    require(not result.expectedFailures,
            f"{label}: expected failures are forbidden")
    require(not result.unexpectedSuccesses,
            f"{label}: unexpected successes are forbidden")
    return identities


def run_offline_regressions():
    targets = EXPECTED_IDENTITIES[-OFFLINE_COUNT:]
    suite = build_suite(targets)
    run_suite(
        suite,
        OFFLINE_COUNT,
        "UCC_P22B_OFFLINE",
        expected_identities=targets,
    )
    print(f"UCC_P22B_DELIVERY_OFFLINE_TEST_COUNT={OFFLINE_COUNT}")
    print("UCC_P22B_DELIVERY_OFFLINE_VALIDATION=PASS")


def build_suite(identities, *, full_modules=()):
    for module in sorted({name.rsplit(".", 2)[0] for name in identities}):
        filename = f"tests/{module.rsplit('.', 1)[-1]}.py"
        packaged_module(filename, module)
    loader = unittest.TestLoader()
    for module in full_modules:
        runtime = import_module(f"telephony.tests.{module}")
        local_classes = {value for value in vars(runtime).values()
                         if isinstance(value, type) and issubclass(value, unittest.TestCase)
                         and value.__module__ == runtime.__name__}
        discovered = sorted(test.id() for cls in local_classes
                            for test in iter_tests(loader.loadTestsFromTestCase(cls)))
        require(discovered == source_module_identities(module), f"Runtime discovery differs from source: {module}")
    suite = loader.loadTestsFromNames(identities)
    require(not loader.errors, "\n".join(loader.errors))
    return suite


def load_isolation_guard():
    path = Path("/qualification/release-validators/validate-isolated-site.py")
    require(path.is_file(), "Run isolated qualification through validate-isolated-site.py")
    spec = spec_from_file_location("release_site_guard", path)
    guard = module_from_spec(spec)
    spec.loader.exec_module(guard)
    return guard


def check_installed_wiring():
    from frappe.model.base_document import get_controller

    from telephony import managed_email_delivery, structured_email_intake
    from telephony import task_notification_email as delivery

    for doctype, override in CONTROLLERS.items():
        module, name = override.rsplit(".", 1)
        require(get_controller(doctype) is getattr(import_module(module), name),
                f"Effective controller precedence changed: {doctype}")
    check_hooks(frappe.get_hooks)
    require(not frappe.db.exists("Scheduled Job Type", {"method": ("like", "telephony.task_notification_email.%")}),
            "Dedicated transport is registered in the installed scheduler")
    require(delivery._config() is None, "Dedicated delivery is active")
    for gate in (structured_email_intake._require_receiving_scope, managed_email_delivery._scope):
        try:
            gate()
        except frappe.PermissionError:
            continue
        require(False, f"Managed mail gate is active: {gate.__module__}")
    print("UCC_INSTALLED_WIRING=PASS")


def check_installed_schema():
    from frappe.model.base_document import get_controller

    from telephony.authority_state import _validate_root
    from telephony.task_notification_email_authority import _ticket_index_sql

    for name in MODELS:
        source = model_source(name)
        meta = frappe.get_meta(name, cached=False)
        require(not meta.custom and not meta.istable and not meta.issingle and not meta.allow_rename
                and meta.module == source["module"] and (meta.autoname or "") == (source.get("autoname") or ""),
                f"Installed DocType identity changed: {name}")
        require(not frappe.db.exists("Custom DocPerm", {"parent": name}), f"Unexpected custom permissions: {name}")
        rights = ("read", "write", "create", "delete", "submit", "cancel", "amend", "report",
                  "export", "import", "share", "print", "email", "select", "set_user_permissions",
                  "permlevel", "if_owner")
        def permissions(grants):
            return sorted((p.get("role"), tuple(bool(p.get(key)) for key in rights)) for p in grants)

        require(permissions(meta.permissions) == permissions(source["permissions"]),
                f"Installed permissions changed: {name}")
        require(Path(sys.modules[get_controller(name).__module__].__file__).resolve()
                == model_path(name).with_suffix(".py").resolve(),
                f"Effective controller does not resolve to its packaged source: {name}")
        table = f"tab{name}"
        require(frappe.db.sql("""
            SELECT engine FROM information_schema.tables
            WHERE table_schema = DATABASE() AND table_name = %s
        """, table) == (("InnoDB",),), f"Expected an installed InnoDB table: {name}")
        cols = dict(frappe.db.sql("""
            SELECT column_name, column_type FROM information_schema.columns
            WHERE table_schema = DATABASE() AND table_name = %s
        """, table))
        indexes = {}
        for key, non_unique, column, prefix, kind in frappe.db.sql("""
            SELECT index_name, non_unique, column_name, sub_part, index_type
            FROM information_schema.statistics
            WHERE table_schema = DATABASE() AND table_name = %s
            ORDER BY index_name, seq_in_index
        """, table):
            indexes.setdefault(key, []).append((non_unique, column, prefix, kind))
        require(indexes.get("PRIMARY") == [(0, "name", None, "BTREE")], f"Invalid primary key: {name}")
        for field in source["fields"]:
            key = field["fieldname"]
            installed = meta.get_field(key)
            require(installed and all((installed.get(attr) or None) == (field.get(attr) or None)
                                      for attr in ("fieldtype", "options", "reqd", "unique", "search_index",
                                                   "read_only", "length", "default", "label")),
                    f"Installed model field changed: {name}.{key}")
            if field["fieldtype"] in ("Section Break", "Column Break", "Tab Break", "HTML"):
                continue
            require(key in cols, f"Missing physical column: {name}.{key}")
            if field.get("unique") or field.get("search_index"):
                expected = [(0 if field.get("unique") else 1, key, None, "BTREE")]
                require(expected in indexes.values(), f"Missing full installed index: {name}.{key}")
        if name == INTENT_DOCTYPE:
            for key, (fieldtype, length, _) in NEW_DELIVERY_FIELDS.items():
                column_type = f"varchar({length or 140})" if fieldtype == "Data" else "longtext"
                require(cols[key] == column_type,
                        f"Unexpected physical delivery column type: {key}")
            supported = {key for key in TICKET_INDEX_NAMES
                         if indexes.get(key) == [(1, "ticket", None, "BTREE")]}
            resolved = _ticket_index_sql()
            selected = next((key for key in sorted(supported) if resolved == f"FORCE INDEX (`{key}`)"), None)
            require(selected, "Application resolver did not accept a supported nonunique full Ticket index")
            print(f"UCC_P22B_TICKET_INDEX={selected}")
        if name == "TELECTRO Ticket Correspondence Audit":
            require(indexes.get("ucc_correspondence_revision") ==
                    [(0, "correspondence", None, "BTREE"), (0, "revision", None, "BTREE")],
                    "Missing unique correspondence revision constraint")
        if name == "TELECTRO Authority State":
            require(cols["generation"] in ("bigint", "bigint(20)"), "Authority generation must be signed BIGINT")
    _validate_root(frappe.db.sql("""
        SELECT name, scope_kind, scope_key, generation FROM `tabTELECTRO Authority State`
        WHERE name = 'authority-root-v1' OR scope_kind = 'Root'
    """))

    fields = json.loads((ROOT / "fixtures/custom_field.json").read_text())
    for name in ("custom_intake_method", "custom_telectro_manual_origin"):
        source, = [field for field in fields if field["name"] == f"HD Ticket-{name}"]
        installed = frappe.get_meta("HD Ticket", cached=False).get_field(name)
        require(installed and frappe.db.has_column("HD Ticket", name)
                and all((installed.get(key) or "") == (source.get(key) or "")
                        for key in ("fieldtype", "read_only", "options", "default")),
                f"Installed Ticket provenance field changed: {name}")
    print("UCC_INSTALLED_SCHEMA=PASS")


def row_digests(rows, key_fields):
    return {
        tuple(str(row[k]) for k in key_fields): sha256(
            json.dumps(row, default=str, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        for row in rows
    }


def containment_snapshot():
    snapshot = {}
    for doctype in PROTECTED_DOCTYPES:
        rows = frappe.db.sql(f"SELECT * FROM `tab{doctype}`", as_dict=True)
        snapshot[doctype] = row_digests(rows, ("name",))
    for table, key_fields in RAW_TABLE_KEYS.items():
        rows = frappe.db.sql(f"SELECT * FROM `{table}`", as_dict=True)
        snapshot[table] = row_digests(rows, key_fields)
    for rel in ("public/files", "private/files"):
        folder = Path(SITE) / rel
        files = {}
        for path in folder.rglob("*"):
            require(not path.is_symlink(), "Unexpected symlink in the qualification attachment directory")
            if path.is_file():
                files[(str(path.relative_to(folder)),)] = sha256(path.read_bytes()).hexdigest()
        snapshot[rel] = files
    return snapshot


def fresh_database_read(callback):
    """Verify committed state independently of the runner's connection and hooks."""
    def work():
        frappe.init(site=SITE, sites_path=".", force=True)
        try:
            frappe.connect()
            frappe.db.sql("START TRANSACTION READ ONLY")
            return callback()
        finally:
            if getattr(frappe.local, "db", None):
                frappe.db.rollback()
            frappe.destroy()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(work).result()


def snapshot_digest(snapshot):
    canonical = [(table, sorted(rows.items())) for table, rows in sorted(snapshot.items())]
    return sha256(json.dumps(canonical, separators=(",", ":")).encode()).hexdigest()


def establish_containment_baseline(*, record=True):
    frappe.db.rollback()
    baseline = fresh_database_read(containment_snapshot)
    for doctype in EMPTY_BASELINE_DOCTYPES:
        require(not baseline[doctype], f"Containment baseline is not clean: {doctype}")
    require(set(baseline["TELECTRO Authority State"]) == {("authority-root-v1",)},
            "Fresh qualification contains prior Authority State")
    for table in ("telectro_inbound_mime_capture", "telectro_imap_fetch_exception",
                  "telectro_managed_folder_reservation"):
        require(not baseline[table], f"Containment baseline is not clean: {table}")
    if record:
        print(f"UCC_CONTAINMENT_BASELINE_SHA256={snapshot_digest(baseline)}")
        print("UCC_CONTAINMENT_BASELINE=PASS")
    return baseline


def containment_differences(baseline, post):
    for table, expected in baseline.items():
        actual = post[table]
        added = sorted(actual.keys() - expected.keys())
        removed = sorted(expected.keys() - actual.keys())
        changed = sorted(key for key in expected.keys() & actual.keys() if expected[key] != actual[key])
        if added or removed or changed:
            yield {"table": table, "added": added, "removed": removed, "changed": changed}


def verify_post_test_containment(baseline):
    post = fresh_database_read(containment_snapshot)
    print(f"UCC_CONTAINMENT_POST_SHA256={snapshot_digest(post)}")
    differences = list(containment_differences(baseline, post))
    for difference in differences:
        print("UCC_CONTAINMENT_DIFFERENCE=" + json.dumps(difference, sort_keys=True))
    require(not differences, "Committed regression rows or attachments changed the protected baseline")
    print("UCC_POST_TEST_CONTAINMENT=PASS")


def install_assignment_guard():
    from frappe.automation.doctype.assignment_rule import assignment_rule
    from telephony.monkey_patches.hd_ticket_assignment import install

    install()
    require(
        getattr(assignment_rule.apply, "_telectro_hd_ticket_guard", False) is True,
        "Synthetic-site assignment monkey patch is not installed",
    )


def run_initial_arrival_suite():
    return run_suite(build_suite(INITIAL_ARRIVAL_IDENTITIES, full_modules=(INITIAL_ARRIVAL_MODULE,)),
                     INITIAL_ARRIVAL_COUNT, "UCC_INITIAL_ARRIVAL_SITE", INITIAL_ARRIVAL_IDENTITIES)


def run_site_suites():
    baseline = establish_containment_baseline()
    package = import_module("telephony")
    outbox = import_module("telephony.task_notification_outbox")
    try:
        try:
            run_suite(build_suite(EXPECTED_IDENTITIES), EXPECTED_COUNT, "UCC_P22B_SITE", EXPECTED_IDENTITIES)
        finally:
            # Outbox unit tests deliberately replace their imported module.
            # Keep the controller and producers on the same original ContextVar.
            sys.modules[outbox.__name__] = outbox
            package.task_notification_outbox = outbox
        print("UCC_P22B_SITE_REGRESSIONS=PASS")
        lifecycle = lifecycle_identities()
        run_suite(build_suite(lifecycle, full_modules=LIFECYCLE_MODULES), LIFECYCLE_COUNT,
                  "UCC_LIFECYCLE_SITE", lifecycle)
        print("UCC_LIFECYCLE_SITE_REGRESSIONS=PASS")
        run_initial_arrival_suite()
    finally:
        # Read committed state even if test setup, discovery or execution failed.
        # Do the independent read even if the runner connection was lost.
        try:
            if getattr(frappe.local, "db", None):
                frappe.db.rollback()
        finally:
            verify_post_test_containment(baseline)


def run_isolated_site():
    guard = load_isolation_guard()
    require(SITE == "frontend" or re.fullmatch(r"[a-z0-9][a-z0-9-]*\.invalid", SITE),
            "Expected frontend or a synthetic .invalid site")
    os.chdir(BENCH / "sites")
    try:
        guard.check_site_configuration(frappe, SITE)
        frappe.init(site=SITE, sites_path=".")
        frappe.connect()
        frappe.set_user("Administrator")
        guard.check_site_database(frappe)
        check_installed_wiring()
        check_installed_schema()
        # Check the empty transaction boundary before fixture provisioning.
        establish_containment_baseline(record=False)
        guard.prepare_fixtures(frappe)
        install_assignment_guard()
        run_site_suites()
    finally:
        try:
            if getattr(frappe.local, "db", None):
                frappe.db.rollback()
        finally:
            frappe.destroy()
    print(f"UCC_SITE_TEST_COUNT={EXPECTED_COUNT + LIFECYCLE_COUNT}")
    print(f"UCC_INITIAL_ARRIVAL_SITE_TEST_COUNT={INITIAL_ARRIVAL_COUNT}")
    print("UCC_SITE_VALIDATION=PASS")


frappe.local.conf = frappe._dict()
if sys.argv[1:] == ["--isolated-site"]:
    run_isolated_site()
else:
    check_packaged_contract()
    print("UCC_CORRESPONDENCE_PACKAGED_CONTRACT=PASS")
    print(f"UCC_P22B_DELIVERY_INVENTORY_COUNT={EXPECTED_COUNT}")
    print(f"UCC_LIFECYCLE_INVENTORY_COUNT={LIFECYCLE_COUNT}")
    print(f"UCC_INITIAL_ARRIVAL_INVENTORY_COUNT={INITIAL_ARRIVAL_COUNT}")
    run_offline_regressions()
    print("UCC_PACKAGED_VALIDATION=PASS")
PY
