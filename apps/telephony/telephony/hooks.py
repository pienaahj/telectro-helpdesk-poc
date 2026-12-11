import frappe


app_name = "telephony"
app_title = "Telephony"
app_publisher = "Frappe Technologies Pvt. Ltd."
app_description = "Telephony for Frappe apps"
app_email = "pratik@frappe.io"
app_license = "agpl-3.0"
required_apps = ["frappe/erpnext", "frappe/helpdesk"]


fixtures = [
        {
        "dt": "Role",
        "filters": [[
            "role_name",
            "in",
            [
                "TP Agent",
                "TP Manager",
                "Pilot Admin",
                "TELECTRO-POC Role - Tech",
                "TELECTRO-POC Role - Coordinator Ops",
                "TELECTRO-POC Role - Supervisor Governance",
                "TELECTRO-POC Role - Commercial Reporting",
                "TELECTRO-POC Role - Tech Workspace",
                "TELECTRO-POC Role - Coordinator Workspace",
                "TELECTRO-POC Role - Ops Workspace",
                "TELECTRO-POC Role - Partner",
                "TELECTRO-POC Role - Partner Creator",
                "TELECTRO-POC Role - Faults Tech",
                "TELECTRO-POC Role - PABX Tech",
                "TELECTRO-POC Role - Routing Tech",
            ],
        ]],
    },

    {
        "dt": "Role Profile",
        "filters": [[
            "name",
            "in",
            [
                "TELECTRO-POC Profile - Technician",
                "TELECTRO-POC Profile - Coordinator-Technician",
                "TELECTRO-POC Profile - Supervisor",
                "TELECTRO-POC Profile Partner",
            ],
        ]],
    },

    {
        "dt": "Custom DocPerm",
        "filters": [
            [
                "parent",
                "in",
                [
                    "Customer",
                    "Location",
                    "Activity Type",
                ],
            ],
        ],
        "or_filters": [
            [
                "role",
                "in",
                [
                    "TELECTRO-POC Role - Coordinator Ops",
                    "TELECTRO-POC Role - Coordinator Workspace",
                    "TELECTRO-POC Role - Faults Tech",
                    "TELECTRO-POC Role - Ops Workspace",
                    "TELECTRO-POC Role - PABX Tech",
                    "TELECTRO-POC Role - Partner Creator",
                    "TELECTRO-POC Role - Supervisor Governance",
                    "TELECTRO-POC Role - Tech",
                    "TELECTRO-POC Role - Tech Workspace",
                ],
            ],
            ["parent", "=", "Activity Type"],
        ],
    },

    {
        "dt": "Workspace",
        "filters": [
            ["name", "in", ["TELECTRO-POC Tech", "TELECTRO-POC Ops", "TELECTRO-POC Coordinator", "TELECTRO-POC Partner"]],
        ],
    },

    {
        "dt": "Custom HTML Block",
        "filters": [
            [
                "name",
                "in",
                [
                    "Unclaimed more than 1 Day (Top 4)",
                    "Current Coordinator Uplift",
                    "Grant / Revoke Coordinator",
                ],
            ],
        ],
    },

    {
        "dt": "HD Ticket Type",
        "filters": [
            ["name", "in", ["Faults", "Service Request", "Assistance"]]
        ],
    },

    {
        "dt": "HD Ticket Priority",
        "filters": [
            ["name", "in", ["Urgent", "High", "Medium", "Low"]]
        ],
    },

    {
        "dt": "HD Ticket Template",
        "filters": [
            ["name", "in", ["Default"]],
        ],
    },

    {
        "dt": "Custom Field",
        "filters": [
            ["name", "in", [
                "Timesheet-custom_telectro_booking_origin",
                "Timesheet Detail-custom_work_context",
                "Timesheet Detail-custom_hd_customer",
                "Timesheet Detail-custom_hd_ticket",
                "Timesheet Detail-custom_telectro_pre_creation_us",
                "Timesheet Detail-custom_emergency",
                "Timesheet Detail-custom_unlisted_customer_name",
                "Timesheet Detail-custom_service_area",
                "Timesheet Detail-custom_work_location",
                "Timesheet Detail-custom_work_origin",
                "Timesheet Detail-custom_external_reference",
                "Timesheet Detail-custom_other_origin_description",
                "HD Ticket-custom_customer",
                "HD Ticket-custom_site_group",
                "HD Ticket-custom_fault_category",
                "HD Ticket-custom_site",
                "HD Ticket-custom_fault_asset",
                "HD Ticket-custom_ownership_model",
                "HD Ticket-custom_severity",
                "HD Ticket-custom_affected_equipment",
                "HD Ticket-custom_equipment_ref",
                "HD Ticket-custom_section_break_n0d4t",
                "HD Ticket-custom_service_area",
                "HD Ticket-custom_fulfilment_party",
                "HD Ticket-custom_fulfilment_partner",
                "HD Ticket-custom_request_type",
                "HD Ticket-custom_due_date",
                "HD Ticket-custom_request_source",
                "HD Ticket-custom_telectro_manual_origin",
                "HD Ticket-custom_intake_method",
                "HD Ticket-custom_request_partner",
                "HD Ticket-custom_section_break_kxmjz",
                "HD Ticket-custom_column_break_pxt06",
                "HD Ticket-custom_partner_completion",
                "HD Ticket-custom_partner_acceptance_state",
                "HD Ticket-custom_partner_accepted_on",
                "HD Ticket-custom_column_break_uzsoi",
                "HD Ticket-custom_partner_work_",
                "HD Ticket-custom_partner_work_state",
                "HD Ticket-custom_partner_work_completed",
                "HD Ticket-custom_take_ownership_on_create",
                "HD Ticket-custom_contextual_assignment_hold",
                "HD Ticket-custom_data_request_first_completed_on",
                "HD Customer-custom_erp_customer",
                "Communication-custom_telectro_audience",
                "HD Customer-custom_portal_service_desk_name",
                "HD Customer-custom_portal_primary_colour",
                "HD Customer-custom_portal_accent_colour",
                "HD Customer-custom_portal_foreground_colour",
                "Customer-custom_default_campus",
                "Location-custom_kmz_metadata",
                "Location-custom_kmz_source",
                "Location-custom_kmz_folder_path",
                "Location-custom_kmz_geometry_type",
                "Location-custom_kmz_description",
                "Location-custom_kmz_metadata_json",
                "Location-custom_location_semantics",
                "Location-custom_customer",
                "Location-custom_infrastructure_class",
                "Location-custom_lifecycle_state",
                "Location-custom_customer_visibility",
                "Location-custom_ticket_selectability",
                "Location-custom_first_seen_import",
                "Location-custom_last_seen_import",
                "Location-custom_last_changed_import",
            ]],
        ],
    },

    {
        "dt": "Number Card",
        "filters": [
            ["name", "in", [
                "UNASSIGNED NOW",
                "TELECTRO Ops — Unassigned",
                "TELECTRO Ops — Unassigned above 60m",
                "TELECTRO Ops — Unclaimed above 4 hours",
                "TELECTRO Ops — Total Active",
                "TELECTRO Ops — Partner Queue",
                "Submitted by Partner",
                "Assigned to Partner",
                "TELECTRO Ops — Data Request Overdue",
            ]],
        ],
    },

    {
        "dt": "Dashboard Chart",
        "filters": [
            ["name", "in", [
                "Supervisor Active Work by Bucket",
            ]],
        ],
    },

    {
        "dt": "Client Script",
        "filters": [
            ["dt", "=", "HD Ticket"],
            ["enabled", "=", 1],
        ],
    },

    {
        "dt": "Property Setter",
        "filters": [
            [
                "name",
                "in",
                [
                    "HD Ticket-main-field_order",
                    "HD Ticket-main-quick_entry",
                    "HD Ticket-description-depends_on",
                    "HD Ticket-description-description",
                    "HD Ticket-description-label",
                    "HD Ticket-sb_details-collapsible_depends_on",
                    "HD Ticket-sb_details-label",
                    "HD Ticket-subject-placeholder",
                    "HD Ticket-subject_section-label",
                    "HD Ticket-summary-description",
                    "HD Ticket-summary-label",
                    "HD Ticket-summary-placeholder",
                    "HD Ticket-ticket_type-default",
                    "Location-main-title_field",
                    "Location-main-show_title_field_in_link",
                ],
            ],
        ],
    },

    {
        "dt": "Report",
        "filters": [
            ["name", "in", [
                "Active Tickets by Technician",
                "Aging and At-Risk Tickets",
                "Coordinator Uplift History",
                "First Response Missed",
                "Tickets Assigned to Partner",
                "Partner Archived Tickets",
                "Tickets Submitted by Partner",
                "Supervisor Active Work by Bucket",
                "Supervisor Active Work by Owner Bucket",
                "Supervisor Team Load Snapshot",
                "Supervisor Team Snapshot",
                "Unclaimed Over 1 Day",
                "TELECTRO Assignment Handoff Audit",
                "TELECTRO Repeat Faults by Location",
                "Partner Acceptance Review Queue",
                "Partner Acceptance Rework Queue",
                "Partner Work Completion Review Queue",
                "Partner Workflow War Room",
                "My Current Work",
                "Partner Current Work",
                "My Team Load",
                "New Partner Tickets",
                "My Team Tickets",
                "Customer Ticket Oversight",
                "Customer Resolution Oversight",
                "Customer SLA Breach Oversight",
            ]],
        ],
    },

    {
        "dt": "HD View",
        "filters": [
            ["name", "in", [
                "VIEW-HD Ticket-002",
            ]],
        ],
    },
]

# ------------------
# Crons
# ------------------

scheduler_events = dict(globals().get("scheduler_events") or {})

cron_events = dict(scheduler_events.get("cron") or {})
minute_expr = "*/1 * * * *"
minute_jobs = list(cron_events.get(minute_expr) or [])

job_path = "telephony.jobs.pull_pilot_inboxes.run"
if job_path not in minute_jobs:
    minute_jobs.append(job_path)

escalation_job_path = "telephony.jobs.data_request_escalation.run"
if escalation_job_path not in minute_jobs:
    minute_jobs.append(escalation_job_path)

notification_job_path = (
    "telephony.jobs.data_request_notification_delivery.run"
)
if notification_job_path not in minute_jobs:
    minute_jobs.append(notification_job_path)

cron_events[minute_expr] = minute_jobs
scheduler_events["cron"] = cron_events

# ------------------
# TELECTRO Pilot hooks
# ------------------
import os


# Restore and verify controlled Workspace visibility after migrations.
after_migrate = list(globals().get("after_migrate") or [])

authority_state_after_migrate = "telephony.authority_state.install_authority_root"
if authority_state_after_migrate not in after_migrate:
    after_migrate.append(authority_state_after_migrate)

managed_imap_capture_after_migrate = "telephony.managed_imap_capture.install_capture_table"
if managed_imap_capture_after_migrate not in after_migrate:
    after_migrate.append(managed_imap_capture_after_migrate)

managed_folder_reservation_after_migrate = "telephony.managed_folder_reservation.install_folder_reservation_table"
if managed_folder_reservation_after_migrate not in after_migrate:
    after_migrate.append(managed_folder_reservation_after_migrate)

managed_folder_coverage_after_migrate = "telephony.managed_folder_reservation.require_legacy_folder_reservations"
if managed_folder_coverage_after_migrate not in after_migrate:
    after_migrate.append(managed_folder_coverage_after_migrate)

workspace_visibility_after_migrate = (
    "telephony.setup.workspace_visibility.after_migrate"
)

if workspace_visibility_after_migrate not in after_migrate:
    after_migrate.append(workspace_visibility_after_migrate)

report_transport_cleanup_after_migrate = (
    "telephony.setup.report_transport_cleanup.after_migrate"
)

if report_transport_cleanup_after_migrate not in after_migrate:
    after_migrate.append(report_transport_cleanup_after_migrate)

helpdesk_folder_after_migrate = (
    "telephony.setup.helpdesk_folder.after_migrate"
)

if helpdesk_folder_after_migrate not in after_migrate:
    after_migrate.append(helpdesk_folder_after_migrate)

hd_team_durability_after_migrate = (
    "telephony.setup.hd_team_durability.after_migrate"
)

if hd_team_durability_after_migrate not in after_migrate:
    after_migrate.append(hd_team_durability_after_migrate)

contextual_assignment_durability_after_migrate = (
    "telephony.setup.contextual_assignment_durability.after_migrate"
)

if contextual_assignment_durability_after_migrate not in after_migrate:
    after_migrate.append(
        contextual_assignment_durability_after_migrate
    )

ticket_status_durability_after_migrate = (
    "telephony.setup.ticket_status_durability.after_migrate"
)

if ticket_status_durability_after_migrate not in after_migrate:
    after_migrate.append(ticket_status_durability_after_migrate)

location_customer_durability_after_migrate = (
    "telephony.setup.location_customer_durability.after_migrate"
)

if location_customer_durability_after_migrate not in after_migrate:
    after_migrate.append(location_customer_durability_after_migrate)

unassigned_notification_durability_after_migrate = (
    "telephony.setup.unassigned_notification_durability.after_migrate"
)

if unassigned_notification_durability_after_migrate not in after_migrate:
    after_migrate.append(
        unassigned_notification_durability_after_migrate
    )

booking_activity_type_durability_after_migrate = (
    "telephony.setup.booking_activity_type_durability.after_migrate"
)

if booking_activity_type_durability_after_migrate not in after_migrate:
    after_migrate.append(booking_activity_type_durability_after_migrate)

doc_events = dict(globals().get("doc_events") or {})
doc_events.setdefault("HD Ticket", {})
doc_events.setdefault("DocShare", {})

# Register the reviewed Timesheet runtime. Managed creation still requires a
# private one-use intent; no booking endpoint or feature activation is added.
# Keep these declarations exact: the activation collector rejects extra,
# missing, or reordered Timesheet handlers.
override_doctype_class = dict(globals().get("override_doctype_class") or {})
override_doctype_class["Email Account"] = "telephony.structured_email_intake.TelectroEmailAccount"
override_doctype_class["Email Queue"] = "telephony.managed_email_queue.TelectroEmailQueue"
override_doctype_class["Notification Log"] = "telephony.telectro_notifications.TelectroNotificationLog"
override_doctype_class.update({
    "Contact": "telephony.authority_mutations.AuthorityContact",
    "Customer": "telephony.authority_mutations.AuthorityCustomer",
    "HD Customer": "telephony.authority_mutations.AuthorityHDCustomer",
    "Location": "telephony.authority_mutations.AuthorityLocation",
})
override_doctype_class.setdefault(
    "Timesheet", "telephony.time_booking_timesheet_controller.TelectroBookingTimesheet"
)
_timesheet_provenance_handler = (
    "telephony.time_booking_provenance_lifecycle._validate_timesheet_provenance"
)
doc_events.setdefault("Timesheet", {})
for _timesheet_event in (
    "before_insert", "before_validate", "before_save", "before_submit",
    "before_cancel", "before_update_after_submit", "before_change",
):
    doc_events["Timesheet"].setdefault(_timesheet_event, _timesheet_provenance_handler)

from telephony.time_booking_attribution import CHILD_EVENTS as _attribution_child_events
from telephony.time_booking_attribution import CHILD_HANDLER as _attribution_child_handler

doc_events.setdefault("Timesheet Detail", {})
for _attribution_child_event in _attribution_child_events:
    doc_events["Timesheet Detail"].setdefault(_attribution_child_event, _attribution_child_handler)

def _append_hook(target, event, handler):
    cur = target.get(event)
    if not cur:
        target[event] = handler
        return
    if isinstance(cur, list):
        if handler not in cur:
            cur.append(handler)
        return
    if cur == handler:
        return
    target[event] = [cur, handler]

has_permission = dict(globals().get("has_permission") or {})

_append_hook(
    doc_events.setdefault("Communication", {}),
    "before_insert",
    "telephony.customer_communication_privacy.classify_new_customer_communication",
)

_append_hook(
    doc_events["Communication"],
    "validate",
    "telephony.customer_communication_privacy.validate_communication_audience_integrity",
)

_append_hook(
    doc_events["Communication"],
    "validate",
    "telephony.structured_email_intake.keep_pending_communication_private",
)

_append_hook(
    has_permission,
    "Communication",
    "telephony.customer_communication_permission.communication_has_permission",
)

# Gate debug-only instrumentation (default OFF)
TELECTRO_DEBUG = os.getenv("TELECTRO_DEBUG", "").strip().lower() in ("1", "true", "yes", "on")

# Supervisor exports and screen results must reauthorize on every execution.
_report_override = "telephony.supervisor_report_runtime.TelectroReport"
if "Report" in override_doctype_class and override_doctype_class["Report"] != _report_override:
    raise RuntimeError(f"Conflicting Telephony Report override: {override_doctype_class['Report']!r}")
override_doctype_class["HD Ticket"] = "helpdesk.overrides.managed_hd_ticket.ManagedHDTicket"
override_doctype_class["ToDo"] = "telephony.overrides.hd_ticket_todo.HDTicketToDo"
override_doctype_class["Report"] = _report_override
override_doctype_class["Page"] = "telephony.commercial_reporting.CommercialReportingPage"
_append_hook(
    doc_events.setdefault("Prepared Report", {}),
    "validate",
    "telephony.supervisor_report_runtime.prevent_supervisor_prepared_report",
)

_append_hook(
    has_permission,
    "HD Ticket",
    "telephony.managed_ticket_access.managed_ticket_has_permission",
)

# --- Partner Permissions ---
permission_query_conditions = {
    "Page": "telephony.commercial_reporting.page_query_condition",
    "TELECTRO Authority State": "telephony.authority_state.authority_state_query",
    "HD Ticket": "telephony.permissions.hd_ticket_query_conditions",
}

_append_hook(
    permission_query_conditions,
    "HD Ticket",
    "telephony.managed_ticket_access.managed_ticket_query",
)

_append_hook(
    permission_query_conditions,
    "Communication",
    "telephony.customer_communication_permission.communication_query_conditions",
)

_append_hook(
    permission_query_conditions,
    "Communication",
    "telephony.structured_email_intake.pending_communication_query",
)
_append_hook(
    permission_query_conditions,
    "File",
    "telephony.structured_email_intake.pending_attachment_query",
)

# --- HD Ticket hooks ---
_append_hook(doc_events["HD Ticket"], "before_validate",
             "telephony.ticket_intake_method.enforce_method")
_append_hook(doc_events["HD Ticket"], "before_save",
             "telephony.ticket_intake_method.validate_portal_creation")
_append_hook(doc_events["HD Ticket"], "before_change",
             "telephony.ticket_intake_method.protect_direct_change")
_append_hook(doc_events["HD Ticket"], "before_validate",
             "telephony.hd_ticket_manual_origin.enforce_marker")
_append_hook(doc_events["HD Ticket"], "before_change",
             "telephony.hd_ticket_manual_origin.protect_direct_change")
_append_hook(doc_events["HD Ticket"], "before_change",
             "telephony.managed_ticket_classification.protect_direct_routing_change")
_append_hook(doc_events["HD Ticket"], "before_insert", [
    "telephony.partner_create.enforce_partner_creation_authorization",
    "telephony.ticket_intake_method.bind_native_ticket",
    "telephony.telectro_intake.populate_from_email",
    "telephony.data_request_intake.prepare_data_request_insert",
])
_append_hook(doc_events["HD Ticket"], "after_insert", "telephony.telectro_round_robin.assign_after_insert")
_append_hook(doc_events["HD Ticket"], "after_insert", "telephony.docshare_guard.hd_ticket_after_insert")
_append_hook(doc_events["HD Ticket"], "after_insert", "telephony.data_request_arrival_outbox.capture_arrival_intents")

# validate: synchronise Customer identity before routing and location checks.
# Preserve deterministic ordering of the existing validation handlers.
doc_events["HD Ticket"]["validate"] = [
    "telephony.customer_identity_sync.sync_ticket_customer_identity",
    "telephony.telectro_ticket_routing.seed_ticket_routing",
    "telephony.data_request_intake.validate_data_request_intake",
    "telephony.customer_portal_ticket_type.validate_customer_portal_ticket_type",
    "telephony.telectro_round_robin.initialize_contextual_assignment_hold",
    "telephony.telectro_site_guard.validate_site_fields",
    "telephony.telectro_equipment_guard.validate_affected_equipment",
    "telephony.telectro_ticket_edit_guard.validate_ticket_edit_rights",
    "telephony.customer_ticket_lifecycle_guard.prevent_customer_portal_ticket_closure",
    "telephony.telectro_assign_sync.dedupe_assign_field",
    "telephony.partner_create.enforce_partner_create_v1",
    "telephony.partner_create.apply_partner_work_state",
    "telephony.partner_create.normalize_partner_train_fields",
    "telephony.data_request_completion.capture_first_completion",
]

_append_hook(doc_events["HD Ticket"], "before_validate",
             "telephony.monkey_patches.hd_ticket_assignment.install")
_append_hook(doc_events.setdefault("ToDo", {}), "before_insert",
             "telephony.monkey_patches.hd_ticket_assignment.lock_assignment_parent_before_insert")

_append_hook(doc_events["HD Ticket"], "on_update", "telephony.telectro_reassign_on_update.reassign_if_routing_changed")
_append_hook(doc_events["HD Ticket"], "on_update", "telephony.telectro_assign_sync.sync_ticket_assignments")
_append_hook(doc_events["HD Ticket"], "on_update", "telephony.docshare_guard.hd_ticket_on_update")

# Preserve private correspondence evidence on framework lifecycle operations.
_append_hook(doc_events["HD Ticket"], "on_trash",
             "telephony.ticket_correspondence.prevent_ticket_deletion")
_append_hook(doc_events["HD Ticket"], "before_rename",
             "telephony.ticket_correspondence.prevent_ticket_rename")
for _event in ("on_trash", "before_rename"):
    _append_hook(doc_events["HD Ticket"], _event,
                 "telephony.overrides.hd_ticket_todo.protect_ticket_assignment_history")
for _event in ("on_trash", "before_rename"):
    _append_hook(doc_events["HD Ticket"], _event,
                 "telephony.ticket_reopening_evidence.protect_ticket_evidence_anchor")
    _append_hook(doc_events["Communication"], _event,
                 "telephony.ticket_reopening_evidence.protect_communication_evidence_anchor")
for _event in ("before_validate", "before_change"):
    _append_hook(doc_events["DocShare"], _event,
                 "telephony.ticket_correspondence.prevent_private_share")
    _append_hook(doc_events["DocShare"], _event,
                 "telephony.authority_state.prevent_authority_state_share")
    _append_hook(doc_events["DocShare"], _event,
                 "telephony.ticket_reopening_evidence.prevent_private_share")

# --- DocShare debug hook (OFF by default) ---
if TELECTRO_DEBUG:
    _append_hook(doc_events["DocShare"], "before_insert", "telephony.debug_docshare.log_pool_hd_ticket_docshare")

# Customer Website Users enter the contained Helpdesk customer portal.
get_website_user_home_page = (
    "telephony.customer_portal_landing.get_website_user_home_page"
)

# Protect the Customer login landing from stale browser navigation state.
web_include_js = list(globals().get("web_include_js") or [])

customer_login_landing_js = (
    "/assets/telephony/js/customer_login_landing.js"
    "?v=2026-08-27-1"
)

if customer_login_landing_js not in web_include_js:
    web_include_js.append(customer_login_landing_js)

boot_session = [*globals().get("boot_session", []),
                "telephony.hd_ticket_manual_origin.add_desk_capability"]

extend_bootinfo = [*globals().get("extend_bootinfo", []),
                   "telephony.commercial_reporting.filter_cost_page_discovery"]
after_request = [*globals().get("after_request", []),
                 "telephony.commercial_reporting.set_cost_cache_control"]

# Redirect TELECTRO-POC Tech users off Helpdesk landing to War Room
app_include_js = list(globals().get("app_include_js") or [])
for p in [
    "/assets/telephony/js/telectro_home_redirect.js?v=2026-05-20-2",
    "/assets/telephony/js/telectro_datetime_guard.js?v=2026-02-25-1",
    "/assets/telephony/js/telectro_time_booking.js?v=2026-11-27-7",
    "/assets/telephony/js/telectro_booked_hours_filters.js?v=2026-11-27-4",
    "/assets/telephony/js/hd_ticket_manual_origin.js",
    "/assets/telephony/js/telectro_ops_workspace.js?v=2026-04-14-1",
    "/assets/telephony/js/partner_acceptance_review.js?v=2026-05-13-3",
    "/assets/telephony/js/partner_route_guard.js?v=2026-08-24-1",
    "/assets/telephony/js/telectro_handoff_action.js?v=2026-06-09-1",
     "/assets/telephony/js/customer_resolution_action.js?v=2026-12-09-1",
    "/assets/telephony/js/telectro_location_map_zoom.js?v=2026-05-29-1",
]:
    if p not in app_include_js:
        app_include_js.append(p)

# monkey patches to guard against notification floods and assignment rule loops (pilot)
before_request = list(globals().get("before_request") or [])
for fn in [
    "telephony.monkey_patches.notification_log_guard.apply",
    "telephony.monkey_patches.hd_ticket_assignment.install",
]:
    if fn not in before_request:
        before_request.append(fn)

before_job = list(globals().get("before_job") or [])
for fn in [
    "telephony.monkey_patches.notification_log_guard.apply",
    "telephony.monkey_patches.hd_ticket_assignment.reject_legacy_ticket_assignment_job",
    "telephony.monkey_patches.hd_ticket_assignment.install",
]:
    if fn not in before_job:
        before_job.append(fn)

# Assignment-rule timeline debug is OFF by default.
# This is intentionally separate from TELECTRO_DEBUG because it writes visible HD Ticket comments.
TELECTRO_RULE_DEBUG_COMMENTS = bool(
    frappe.conf.get("telectro_rule_debug_comments")
)

if TELECTRO_RULE_DEBUG_COMMENTS:
    for fn in ["telephony.monkey_patches.assignment_rule_debug.apply"]:
        if fn not in before_request:
            before_request.append(fn)
        if fn not in before_job:
            before_job.append(fn)

auth_hooks = list(globals().get("auth_hooks") or [])
auth_hooks.append("telephony.authority_mutations.lock_rest_authority_write")
auth_hooks.append("telephony.overrides.hd_ticket_todo.prepare_rest_todo_update")

for _authority_doctype in ("TELECTRO Email Authority", "Contact", "Customer", "HD Customer", "Location", "Email Account"):
    _authority_events = doc_events.setdefault(_authority_doctype, {})
    for _event, _handler in (
        ("before_rename", "telephony.authority_mutations.before_authority_rename"),
        ("after_rename", "telephony.authority_mutations.after_authority_rename"),
        ("after_delete", "telephony.authority_mutations.after_authority_delete"),
    ):
        _handlers = _authority_events.get(_event, [])
        if isinstance(_handlers, str):
            _handlers = [_handlers]
        _authority_events[_event] = [*_handlers, _handler]

# ✅ Whitelisted method overrides (must exist at module level)
override_whitelisted_methods = dict(globals().get("override_whitelisted_methods") or {})
override_whitelisted_methods.update({
    "frappe.client.delete": "telephony.authority_mutations.delete",
    "frappe.client.rename_doc": "telephony.authority_mutations.rename_doc",
    "frappe.model.rename_doc.update_document_title": "telephony.authority_mutations.update_document_title",
    "erpnext.utilities.doctype.rename_tool.rename_tool.upload": "telephony.authority_mutations.rename_tool_upload",
    "frappe.desk.reportview.delete_items": "telephony.authority_mutations.delete_items",
    "frappe.email.doctype.email_queue.email_queue.bulk_retry": "telephony.managed_email_queue.bulk_retry",
    "frappe.desk.desktop.get_desktop_page": "telephony.commercial_reporting.get_desktop_page",

    "frappe.automation.doctype.assignment_rule.assignment_rule.bulk_apply":
        "telephony.monkey_patches.hd_ticket_assignment.bulk_apply",
    "frappe.desk.form.assign_to.add": "telephony.overrides.assign_to.add",
    "frappe.desk.form.assign_to.remove": "telephony.overrides.assign_to.remove",
    "frappe.desk.form.assign_to.remove_multiple": "telephony.overrides.assign_to.remove_multiple",
    "frappe.desk.form.assign_to.close_all_assignments": "telephony.overrides.assign_to.close_all_assignments",

    # ✅ Redis search override (stops search on subject type of Customer site)
    "helpdesk.api.article.search": "telephony.api.customer_article_search",
    "helpdesk.search.search": "telephony.managed_ticket_access.search_legacy_helpdesk",

    # Customer ticket API read-containment guards
    "helpdesk.helpdesk.doctype.hd_ticket.api.get_ticket_activities": "telephony.customer_ticket_api_guard.get_ticket_activities",
    "helpdesk.helpdesk.doctype.hd_ticket.api.get_one": "telephony.customer_ticket_api_guard.get_one",
    "helpdesk.helpdesk.doctype.hd_ticket.api.get_ticket_assignees": "telephony.customer_ticket_api_guard.get_ticket_assignees",
    "helpdesk.helpdesk.doctype.hd_ticket.api.get_ticket_contact": "telephony.customer_ticket_api_guard.get_ticket_contact",
    "helpdesk.helpdesk.doctype.hd_ticket.api.get_recent_similar_tickets": "telephony.customer_ticket_api_guard.get_recent_similar_tickets",
})
