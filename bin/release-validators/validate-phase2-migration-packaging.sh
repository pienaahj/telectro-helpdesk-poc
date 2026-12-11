#!/usr/bin/env bash
set -euo pipefail

# Prepare a self-contained semantic validator for the Phase 5 single-file mount.
if [[ "${1:-}" == "--prepare" && $# -eq 3 ]]; then
    python3 - "$2" "$3" "${BASH_SOURCE[0]}" <<'PY'
from base64 import b64encode
from gzip import compress
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile

artifact, expected, validator = sys.argv[1:]
with open(artifact, "rb") as stream:
    digest = sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    if digest.hexdigest() != expected:
        raise SystemExit("Source artifact SHA-256 mismatch")
    stream.seek(0)
    with tarfile.open(fileobj=stream, mode="r:gz") as archive:
        commit = archive.pax_headers.get("comment", "")
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise SystemExit("Expected an exact-commit git archive")
        prefix = None
        files = {}
        install_order_ok = False
        template = "apps/helpdesk/helpdesk/www/helpdesk/index.html"
        for member in archive:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts:
                raise SystemExit(f"Invalid archive path: {member.name}")
            root, *parts = path.parts
            prefix = prefix or root
            if root != prefix:
                raise SystemExit("Source archive must have one root")
            if parts == ["bin", "prod-install-apps.sh"] and member.isfile():
                helper = archive.extractfile(member).read()
                install_order_ok = b'APP_NAMES="${APP_NAMES:-helpdesk telephony}"' in helper.splitlines()
            if parts[:2] not in (["apps", "helpdesk"], ["apps", "telephony"]) or member.isdir():
                continue
            name = "/".join(parts)
            if not member.isfile() or name in files:
                raise SystemExit(f"Expected one regular file for overlay path: {name}")
            payload = archive.extractfile(member).read()
            if name == template:
                payload = re.sub(rb"(/assets/helpdesk/desk/assets/index-)[\w-]+(\.(?:js|css))",
                                 rb"\1BUILD\2", payload)
                payload = b"\n".join(line.rstrip() for line in payload.splitlines() if line.strip())
            files[name] = sha256(payload).hexdigest()

required = {"apps/helpdesk/helpdesk/hooks.py", "apps/telephony/telephony/hooks.py", template}
if not required <= files.keys():
    raise SystemExit("Missing required Helpdesk or Telephony overlays")
if not install_order_ok:
    raise SystemExit("Production app installer must default to Helpdesk before Telephony")
manifest = {"commit": commit, "archive_sha256": expected, "files": files}
encoded = b64encode(compress(json.dumps(manifest).encode(), mtime=0)).decode()
script = Path(validator).read_text()
header, body = script.split("\n", 1)
print(header)
print(f"export PHASE2_MIGRATION_PACKAGING_MANIFEST='{encoded}'")
print(body, end="")
PY
    exit
fi

case "$#:${1:-}" in
    0:|2:--site-clean|2:--site-upgrade) ;;
    *) printf '%s\n' 'Usage: validate-phase2-migration-packaging.sh --prepare SOURCE_ARTIFACT SHA256 > prepared.sh' \
        '       bash prepared.sh [--site-clean SITE | --site-upgrade SITE]' >&2; exit 2 ;;
esac

: "${PHASE2_MIGRATION_PACKAGING_MANIFEST:?Prepare this validator from the reviewed source artifact}"
cd /home/frappe/frappe-bench
./env/bin/python -B -u - "$@" <<'PY'
from base64 import b64decode
from collections import defaultdict
from gzip import decompress
from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import Mock, patch

import frappe

from telephony import commercial_reporting, managed_email_delivery, managed_folder_reservation, managed_imap_capture
from telephony import structured_email_intake, telectro_claim
from telephony.setup.workspace_visibility import assert_workspace_visibility
from telephony.time_booking_activity_types import BOOKING_ACTIVITY_TYPES


ROOT = Path("apps/telephony/telephony")
PRINT_HEADING = Path("apps/erpnext/erpnext/setup/doctype/print_heading/print_heading.json")
FRAPPE_PRINT_HEADING = Path("apps/frappe/frappe/printing/doctype/print_heading/print_heading.py")
HELPDESK_TEMPLATE = "apps/helpdesk/helpdesk/www/helpdesk/index.html"
ASSET_PATTERN = rb"(/assets/helpdesk/desk/assets/index-)[\w-]+(\.(?:js|css))"
APPS = ["frappe", "erpnext", "helpdesk", "telephony"]
CONTROLLERS = {
    "Email Account": ("telephony.structured_email_intake.TelectroEmailAccount",
                      "telephony.authority_mutations.AuthorityMutationDocument",
                      "helpdesk.overrides.email_account.CustomEmailAccount", "EmailAccount"),
    "Email Queue": ("telephony.managed_email_queue.TelectroEmailQueue", "EmailQueue"),
    "HD Ticket": ("helpdesk.overrides.managed_hd_ticket.ManagedHDTicket", "HDTicket"),
    "Timesheet": ("telephony.time_booking_timesheet_controller.TelectroBookingTimesheet", "Timesheet"),
    "Report": ("telephony.supervisor_report_runtime.TelectroReport", "Report"),
    "Page": ("telephony.commercial_reporting.CommercialReportingPage", "Page"),
}
REC = "TELECTRO Assignment Capture Receipt"
UNIQUE_FIELDS = {
    REC: {"event_id"},
    "TELECTRO Ticket Assignment History": {"start_event_id", "end_event_id", "active_key"},
    "TELECTRO Ticket Worker Grant": {"active_key"},
    "TELECTRO Project Booking Grant": {"active_key"},
    "TELECTRO Supervisor Reporting Grant": {"active_key"},
    "TELECTRO Booking Correction Audit": {"event_id"},
    "TELECTRO Task Notification Intent": {"event_key"},
    "TELECTRO Data Request Notification Intent": {"intent_id"},
    "TELECTRO Pending Email Intake": {"promoted_ticket"},
    "TELECTRO Email Clarification Intent": {"event_key"},
    "TELECTRO Email Acknowledgement Intent": {"event_key"},
    "TELECTRO Inbound Email Receipt": {"event_key", "communication"},
    "TELECTRO Managed Email Delivery": {"event_key", "queue_name", "message_id", "communication"},
}
SECONDARY_FIELDS = {
    "TELECTRO Task Notification Intent": {"ticket"},
    "TELECTRO Project Booking Grant": {"project"},
    "TELECTRO Supervisor Reporting Grant": {"supervisor_user"},
    "TELECTRO Email Authority": {"address", "customer"},
}
PRIVATE_MODELS = {
    REC, "TELECTRO Booking Correction Audit", "TELECTRO Ticket Assignment History",
    "TELECTRO Ticket Worker Grant", "TELECTRO Project Booking Grant", "TELECTRO Supervisor Reporting Grant",
}
RAW_INDEXES = {
    managed_imap_capture.TABLE: {
        "PRIMARY": (True, ("capture_no",)),
        "transport_identity": (True, ("transport_key",)),
        "outstanding": (False, ("scope_key", "processed_at", "capture_no")),
        "mailbox_epoch": (False, ("scope_key", "uidvalidity", "uid")),
    },
    managed_imap_capture.EXCEPTION_TABLE: {
        "PRIMARY": (True, ("transport_key",)),
        "outstanding": (False, ("scope_key", "resolved_at", "first_failed_at", "transport_key")),
        "mailbox_epoch": (False, ("scope_key", "uidvalidity", "uid")),
    },
    managed_folder_reservation.TABLE: {
        "PRIMARY": (True, ("account_key", "mailbox_key", "address_key", "folder")),
        "by_mailbox": (False, ("mailbox_key",)),
        "by_address": (False, ("address_key",)),
    },
}
STORAGE_HOOKS = (
    "telephony.managed_imap_capture.install_capture_table",
    "telephony.managed_folder_reservation.install_folder_reservation_table",
    "telephony.managed_folder_reservation.require_legacy_folder_reservations",
)
DURABILITY_HOOKS = tuple(f"telephony.setup.{module}.after_migrate" for module in (
    "workspace_visibility", "report_transport_cleanup", "helpdesk_folder", "hd_team_durability",
    "contextual_assignment_durability", "ticket_status_durability", "location_customer_durability",
    "unassigned_notification_durability", "booking_activity_type_durability",
))
POLL = "telephony.jobs.pull_pilot_inboxes.run"
TEAM_LOAD = "My Team Load"
DEFAULT_OFF = (
    "telectro_time_booking_enabled", "telectro_assignment_history_capture", "telectro_cost_admin_dev_test",
)
CASE_COUNTS = {
    "test_phase2_migration_packaging": 5,
    "test_booking_activity_type_durability": 5,
    "test_time_booking_runtime_wiring": 6,
    "test_contextual_assignment_fixture": 3,
    "test_workspace_number_card_fixture": 3,
    "test_workspace_active_filter_fixture": 3,
}
NON_COLUMNS = {"Section Break", "Column Break", "Tab Break", "HTML", "Button", "Table", "Table MultiSelect"}
RIGHTS = ("read", "write", "create", "delete", "submit", "cancel", "amend", "report", "export",
          "import", "share", "print", "email", "select", "set_user_permissions", "if_owner")


def require(condition, message):
    if not condition:
        raise SystemExit(f"PHASE2_MIGRATION_PACKAGING_VALIDATION_ERROR: {message}")


def load_json(path):
    return json.loads(path.read_text())


def fixture(name):
    return load_json(ROOT / "fixtures" / f"{name}.json")


def overlay_proof():
    manifest = json.loads(decompress(b64decode(os.environ["PHASE2_MIGRATION_PACKAGING_MANIFEST"], validate=True)))
    print(f"PHASE2_MIGRATION_PACKAGING_SOURCE_COMMIT={manifest['commit']}")
    print(f"PHASE2_MIGRATION_PACKAGING_SOURCE_ARTIFACT_SHA256={manifest['archive_sha256']}")
    differences = []
    for name, expected in manifest["files"].items():
        path = Path(name)
        require(path.parts[:2] in (("apps", "helpdesk"), ("apps", "telephony"))
                and not path.is_absolute() and ".." not in path.parts, "Invalid manifest path")
        if not path.is_file() or path.is_symlink():
            differences.append(name)
            continue
        payload = path.read_bytes()
        if name == HELPDESK_TEMPLATE:
            refs = re.findall(rb'["\'](/assets/helpdesk/desk/assets/index-[\w-]+\.(?:js|css))["\']', payload)
            require(sorted(Path(os.fsdecode(ref)).suffix for ref in refs) == [".css", ".js"],
                    "Expected one built Helpdesk JS and CSS reference")
            asset_root = Path("sites/assets/helpdesk/desk/assets").resolve()
            for ref in refs:
                asset = (Path("sites") / os.fsdecode(ref).lstrip("/")).resolve()
                require(asset.parent == asset_root and asset.is_file() and asset.stat().st_size > 0,
                        f"Missing rebuilt Helpdesk asset: {asset.name}")
            payload = re.sub(ASSET_PATTERN, rb"\1BUILD\2", payload)
            payload = b"\n".join(line.rstrip() for line in payload.splitlines() if line.strip())
        if sha256(payload).hexdigest() != expected:
            differences.append(name)
    require(not differences, f"Tracked overlay mismatch ({len(differences)}): {', '.join(differences[:20])}")
    print(f"PHASE2_MIGRATION_PACKAGING_OVERLAY_FILES={len(manifest['files'])}")


def check_print_heading():
    sources = set(Path("apps").glob("*/*/*/doctype/print_heading/print_heading.json"))
    require(sources == {PRINT_HEADING}, "ERPNext Setup must own Print Heading model sync")
    require(sha256(PRINT_HEADING.read_bytes()).hexdigest()
            == "0f2144a5011688d4fdb14d6f230d9c47657210f12439a7e8a0aac9a58a9ed446",
            "Pinned ERPNext Print Heading source changed")
    for path in (PRINT_HEADING.with_suffix(".py"), FRAPPE_PRINT_HEADING):
        require(path.is_file(), f"Native Print Heading controller missing: {path}")
    return load_json(PRINT_HEADING)


def check_packaged_hooks(telephony, helpdesk):
    require(telephony.required_apps == ["frappe/erpnext", "frappe/helpdesk"]
            and not getattr(helpdesk, "required_apps", []), "App installation prerequisites changed")
    require(helpdesk.override_doctype_class.get("Email Account") == CONTROLLERS["Email Account"][2],
            "Helpdesk Email Account inheritance changed")
    for name, (override, *parents) in CONTROLLERS.items():
        require(telephony.override_doctype_class.get(name) == override, f"Packaged override changed: {name}")
        check_mro(name, resolve(override), override, parents)
    required = [*STORAGE_HOOKS, *DURABILITY_HOOKS]
    require(all(telephony.after_migrate.count(hook) == 1 and callable(resolve(hook)) for hook in required),
            "Missing, duplicate or unresolvable packaging migration hook")
    offset = telephony.after_migrate.index(STORAGE_HOOKS[0])
    require(tuple(telephony.after_migrate[offset:offset + len(STORAGE_HOOKS)]) == STORAGE_HOOKS,
            "Storage installation must precede legacy reservation guard")
    require(telephony.after_migrate.index("telephony.setup.hd_team_durability.after_migrate")
            < telephony.after_migrate.index("telephony.setup.contextual_assignment_durability.after_migrate"),
            "HD Team provisioning must precede contextual assignment reconciliation")
    check_scheduler(telephony.scheduler_events)
    require(not (ROOT / "fixtures/scheduled_job_type.json").exists(), "Retired scheduler fixture is packaged")


def resolve(dotted):
    module, attr = dotted.rsplit(".", 1)
    return getattr(import_module(module), attr)


def check_mro(name, controller, override, parents):
    chain = [f"{cls.__module__}.{cls.__name__}" for cls in controller.__mro__]
    require(chain[0] == override and all(
        actual == expected if "." in expected else actual.rsplit(".", 1)[-1] == expected
        for actual, expected in zip(chain[1:], parents, strict=False)
    ) and len(chain) > len(parents), f"Controller precedence changed: {name}")


def check_scheduler(events):
    matches = []
    for frequency, methods in events.items():
        intervals = methods if frequency == "cron" else {frequency: methods}
        for interval, jobs in intervals.items():
            if isinstance(jobs, str):
                jobs = [jobs]
            matches.extend((frequency, interval, job) for job in jobs
                           if job.endswith(".pull_pilot_inboxes.run"))
    require(matches == [("cron", "*/1 * * * *", POLL)], "Inbox scheduler ownership or cadence changed")


def check_default_off(*, fresh):
    if fresh:
        require(all(frappe.conf.get(key) in (None, 0, "0", False) for key in DEFAULT_OFF)
                and not frappe.conf.get(commercial_reporting.PIERRE_KEY), "Fresh packaging enabled a managed feature")
        require(not telectro_claim._assignment_history_capture_enabled(), "Capture opened by default")
    gates = [structured_email_intake._require_receiving_scope, managed_email_delivery._scope]
    if fresh:
        gates.append(commercial_reporting.require_cost_scope)
    for gate in gates:
        try:
            gate()
        except frappe.PermissionError:
            continue
        require(False, f"Managed scope opened by default: {gate.__module__}")


def check_storage_installers():
    with patch.object(frappe, "db", Mock()) as database:
        database.get_tables.return_value = []
        installers = [resolve(path) for path in STORAGE_HOOKS[:2]]
        for install in installers:
            install()
        statements = [" ".join(call.args[0].split()) for call in database.sql_ddl.call_args_list]
        require(len(statements) == len(RAW_INDEXES), "Unexpected private storage installer inventory")
        for table, indexes in RAW_INDEXES.items():
            ddl = next((sql for sql in statements if sql.startswith(f"CREATE TABLE IF NOT EXISTS {table} (")), "")
            require("ENGINE=InnoDB" in ddl, f"Missing InnoDB installer: {table}")
            for name, (unique, columns) in indexes.items():
                if name == "PRIMARY" and len(columns) == 1:
                    pattern = rf"\b{columns[0]}\b[^,]+\bPRIMARY KEY\b"
                else:
                    kind = "PRIMARY KEY" if name == "PRIMARY" else f"{'UNIQUE ' if unique else ''}KEY {name}"
                    pattern = rf", {kind} \({', '.join(columns)}\)"
                require(re.search(pattern, ddl), f"Missing installer index: {table}.{name}")
        require(any("mime MEDIUMBLOB NOT NULL" in ddl for ddl in statements)
                and any("folder VARBINARY(140) NOT NULL" in ddl for ddl in statements), "Binary storage contract changed")
        database.sql_ddl.reset_mock()
        database.get_tables.return_value = list(RAW_INDEXES)
        for install in installers:
            install()
        require(not database.sql_ddl.called, "Private storage installer rewrites existing data structures")


def check_models():
    models = {}
    for name in UNIQUE_FIELDS.keys() | SECONDARY_FIELDS.keys() | {"TELECTRO Assignment Handoff Log"}:
        slug = name.lower().replace(" ", "_")
        record = load_json(ROOT / "ftelephony/doctype" / slug / f"{slug}.json")
        models[name] = record
        require(record["name"] == name and record["module"] == "FTelephony"
                and not any(record.get(key) for key in ("custom", "istable", "issingle", "allow_rename")),
                f"Model ownership changed: {name}")
        fields = record["fields"]
        require({f["fieldname"] for f in fields if f.get("unique")} == UNIQUE_FIELDS.get(name, set())
                and {f["fieldname"] for f in fields if f.get("search_index")} == SECONDARY_FIELDS.get(name, set()),
                f"Packaged index flags changed: {name}")
        if name in PRIVATE_MODELS:
            require(not record["permissions"], f"Private DocType grants ordinary access: {name}")
        if name in ("TELECTRO Pending Email Intake", "TELECTRO Email Clarification Intent",
                    "TELECTRO Email Acknowledgement Intent", "TELECTRO Inbound Email Receipt",
                    "TELECTRO Managed Email Delivery"):
            require(permission_matrix(record["permissions"]) == [("System Manager", 0, ("read",))],
                    f"Managed evidence permissions changed: {name}")
        if name == "TELECTRO Email Authority":
            require(permission_matrix(record["permissions"]) == [("System Manager", 0, ("read", "write", "create"))],
                    "Email Authority permission boundary changed")
        for field in fields:
            key = field["fieldname"]
            if key in {"active_key", "promoted_ticket", "communication", "end_event_id"} and field.get("unique"):
                require(not field.get("reqd"), f"Nullable unique field changed: {name}.{key}")
    event = next(f for f in models[REC]["fields"] if f["fieldname"] == "event_id")
    require(all(event.get(k) for k in ("read_only", "reqd", "no_copy")), "Receipt event field protections changed")
    return models


def role_names(rows):
    return [row.get("role") for row in rows]


def check_fixtures(telephony, models):
    paths = {path.stem: path for path in (ROOT / "fixtures").glob("*.json")}
    exported = {frappe.scrub(entry["dt"] if isinstance(entry, dict) else entry) for entry in telephony.fixtures}
    require(len(paths) == 15 and paths.keys() == exported, "Approved fixture file inventory changed")
    seen = set()
    protected = models.keys() | {"Print Heading"}
    for path in paths.values():
        for row in load_json(path):
            identity = (row["doctype"], row["name"])
            require(frappe.scrub(row["doctype"]) == path.stem and identity not in seen,
                    f"Duplicate or misfiled fixture record: {identity}")
            require(row["doctype"] not in protected | {"Scheduled Job Type"}
                    and not any(row.get(key) in protected for key in ("parent", "dt", "doc_type")),
                    f"Unexpected private model or native owner fixture: {identity}")
            seen.add(identity)
    team_load, = [row for row in fixture("report") if row["name"] == TEAM_LOAD]
    roles = role_names(team_load["roles"])
    require(len(roles) == len(set(roles)) == 20 and team_load["ref_doctype"] == "HD Ticket"
            and team_load["report_type"] == "Script Report" and team_load["is_standard"] == "Yes"
            and not team_load["disabled"], "My Team Load fixture contract changed")
    workspaces = fixture("workspace")
    tech, = [row for row in workspaces if row["name"] == "TELECTRO-POC Tech"]
    blocks = json.loads(tech["content"])
    anchor = next((block for block in blocks if block["id"] == "oNqAjqwmUa"), {})
    require("Time Booking" in anchor.get("data", {}).get("text", ""), "Tracked Book Time Workspace anchor absent")
    for workspace in workspaces:
        ids = [block["id"] for block in json.loads(workspace["content"])]
        require(len(ids) == len(set(ids)), f"Repeated Workspace block ID: {workspace['name']}")
    launcher = ROOT / "public/js/telectro_time_booking.js"
    require(sum(url.split("?")[0].endswith(f"/{launcher.name}") for url in telephony.app_include_js) == 1,
            "Book Time asset registration changed")
    script = launcher.read_text()
    for anchor in ('launchButton("telectro-time-bookings"', 'launchButton("telectro-workspace-book-time"',
                   'getById("oNqAjqwmUa")', 'insertAfter(toolbar)', 'insertAfter(title)'):
        require(anchor in script, f"Book Time launcher wiring missing: {anchor}")
    fields = {row["name"]: row for row in fixture("custom_field")}
    bridge = fields["HD Customer-custom_erp_customer"]
    require(bridge["fieldtype"] == "Link" and bridge["options"] == "Customer"
            and bridge["search_index"] and not bridge["unique"], "HD Customer reverse index contract changed")
    work_origin = fields["Timesheet Detail-custom_work_origin"]
    intake = fields["HD Ticket-custom_intake_method"]
    require(work_origin["options"].split("\n") == ["", "Snapfix", "Other", "Direct / Ad-hoc", "Not applicable"],
            "Work Origin catalogue changed")
    require(intake["options"].split("\n") == ["", "Email", "Manual", "Portal"]
            and intake["read_only"] and not intake["default"], "Trusted Intake Method fixture changed")
    return team_load, workspaces, (bridge, work_origin, intake)


def run_regressions():
    for name, count in CASE_COUNTS.items():
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromName(f"telephony.tests.{name}")
        require(not loader.errors and suite.countTestCases() == count, f"Wrong regression inventory: {name}")
        result = unittest.TextTestRunner(stream=sys.stdout, verbosity=1).run(suite)
        require(result.wasSuccessful() and result.testsRun == count and not result.skipped
                and not result.expectedFailures, f"Regression failed or skipped: {name}")
        print(f"MODULE={name} TESTS={count} PASS")
    print(f"PHASE2_MIGRATION_PACKAGING_REGRESSION_TESTS={sum(CASE_COUNTS.values())}")


def permission_matrix(rows):
    return sorted((row.get("role"), int(row.get("permlevel") or 0),
                   tuple(right for right in RIGHTS if row.get(right))) for row in rows)


def physical_indexes(table):
    result = defaultdict(list)
    for name, non_unique, column, prefix, kind in frappe.db.sql("""
        SELECT index_name, non_unique, column_name, sub_part, index_type
        FROM information_schema.statistics
        WHERE table_schema = DATABASE() AND table_name = %s
        ORDER BY index_name, seq_in_index
    """, table):
        result[name].append((not non_unique, column, prefix, kind))
    return result


def full_index(unique, columns):
    return [(unique, field, None, "BTREE") for field in columns]


def check_installed_model(name, expected):
    meta = frappe.get_meta(name, cached=False)
    require(meta.module == expected["module"] and not meta.custom
            and bool(meta.allow_rename) == bool(expected.get("allow_rename"))
            and (meta.autoname or None) == expected.get("autoname")
            and (meta.naming_rule or None) == (expected.get("naming_rule") or None),
            f"Installed model identity changed: {name}")
    require(permission_matrix(meta.permissions) == permission_matrix(expected["permissions"])
            and not frappe.db.exists("Custom DocPerm", {"parent": name}), f"Installed permissions changed: {name}")
    physical = set(frappe.db.get_table_columns(name))
    for field in expected["fields"]:
        key = field["fieldname"]
        actual = meta.get_field(key)
        require(actual and all((actual.get(attr) or None) == (field.get(attr) or None)
                               for attr in ("fieldtype", "options", "reqd", "read_only", "no_copy", "unique", "search_index")),
                f"Installed field metadata changed: {name}.{key}")
        require(field["fieldtype"] in NON_COLUMNS or key in physical, f"Missing installed column: {name}.{key}")
    indexes = physical_indexes(f"tab{name}").values()
    for unique, keys in ((True, UNIQUE_FIELDS.get(name, ())), (False, SECONDARY_FIELDS.get(name, ()))):
        for key in keys:
            require(full_index(unique, (key,)) in indexes, f"Missing full installed index: {name}.{key}")


def check_live_metadata(team_load, workspaces, fields):
    report = frappe.get_doc("Report", TEAM_LOAD)
    require(role_names(report.roles) == role_names(team_load["roles"])
            and not frappe.db.exists("Custom Role", {"report": TEAM_LOAD})
            and all(report.get(key) == team_load[key] for key in ("is_standard", "ref_doctype", "report_type", "disabled")),
            "Installed My Team Load report differs from its approved fixture")
    assert_workspace_visibility()
    for expected in workspaces:
        live = frappe.get_doc("Workspace", expected["name"])
        require(json.loads(live.content) == json.loads(expected["content"]),
                f"Installed Workspace blocks differ: {live.name}")
        for table in ("links", "shortcuts", "number_cards", "charts", "quick_lists", "custom_blocks", "roles"):
            rows = expected.get(table, [])
            keys = set().union(*(row.keys() for row in rows)) - {"name", "idx"}
            def values(children):
                return [{key: (row.get(key) if row.get(key) is not None else "") for key in keys} for row in children]
            require(values(live.get(table, [])) == values(rows),
                    f"Installed Workspace {table} differ: {live.name}")
    for expected in fields:
        field = frappe.get_meta(expected["dt"], cached=False).get_field(expected["fieldname"])
        require(field and all((field.get(key) or None) == (expected.get(key) or None)
                              for key in ("options", "fieldtype", "default", "read_only", "search_index", "unique")),
                f"Installed custom field differs: {expected['name']}")
    require(full_index(False, ("custom_erp_customer",))
            in physical_indexes("tabHD Customer").values(), "Missing HD Customer non-unique reverse index")
    require(not frappe.db.sql("""
        SELECT 1 FROM `tabHD Customer` WHERE COALESCE(custom_erp_customer, '') <> ''
        GROUP BY custom_erp_customer HAVING COUNT(*) > 1 LIMIT 1
    """), "Ambiguous HD Customer bridge")
    check_scheduler(frappe.get_hooks("scheduler_events"))
    rows = frappe.db.sql("""
        SELECT name, method, frequency, cron_format, create_log
        FROM `tabScheduled Job Type` WHERE name = 'pull_pilot_inboxes.run' OR method = %s
    """, POLL)
    require(rows == (("pull_pilot_inboxes.run", POLL, "Cron", "*/1 * * * *", 1),),
            "Installed inbox job identity or cadence changed")


def check_site(site, clean, models, print_heading, team_load, workspaces, fields):
    from frappe.model.base_document import get_controller

    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", site), "Provide an exact isolated site name")
    os.chdir("sites")
    frappe.init(site=site, sites_path=".")
    try:
        frappe.connect()
        frappe.db.sql("START TRANSACTION READ ONLY")
        require(frappe.get_installed_apps() == APPS, "Installed application order changed")
        require(frappe.db.sql("SELECT @@tx_isolation")[0][0] == "REPEATABLE-READ",
                "Folder reservation requires MariaDB REPEATABLE-READ")
        for name, (override, *parents) in CONTROLLERS.items():
            check_mro(name, get_controller(name), override, parents)
        check_installed_model("Print Heading", print_heading)
        require(full_index(True, ("print_heading",)) in physical_indexes("tabPrint Heading").values(),
                "Missing full Print Heading unique index")
        for name, expected in models.items():
            check_installed_model(name, expected)
        for table, indexes in RAW_INDEXES.items():
            require(frappe.db.sql("""
                SELECT engine FROM information_schema.tables
                WHERE table_schema = DATABASE() AND table_name = %s
            """, table) == (("InnoDB",),), f"Missing private InnoDB table: {table}")
            actual = physical_indexes(table)
            for name, (unique, columns) in indexes.items():
                require(actual.get(name) == full_index(unique, columns), f"Installed index changed: {table}.{name}")
        for table, field, column_type in (
            (managed_imap_capture.TABLE, "mime", "mediumblob"),
            (managed_folder_reservation.TABLE, "folder", "varbinary(140)"),
        ):
            rows = frappe.db.sql("""
                SELECT column_type, is_nullable FROM information_schema.columns
                WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s
            """, (table, field))
            require(rows == ((column_type, "NO"),), f"Installed binary storage changed: {table}.{field}")
        check_live_metadata(team_load, workspaces, fields)
        check_default_off(fresh=clean)
        managed_folder_reservation.require_legacy_folder_reservations()
        for activity in BOOKING_ACTIVITY_TYPES:
            disabled = frappe.db.get_value("Activity Type", activity, "disabled")
            require(disabled is not None and (not clean or disabled == 0),
                    f"Missing installed activity or disabled on clean site: {activity}")
        if clean:
            require(all(not frappe.db.count(name) for name in models),
                    "Fresh site contains private migration or grant state")
            for table in RAW_INDEXES:
                require(not frappe.db.sql(f"SELECT 1 FROM `{table}` LIMIT 1"), f"Fresh private table is not empty: {table}")
    finally:
        if getattr(frappe.local, "db", None) is not None:
            frappe.db.rollback()
        frappe.destroy()
    print(f"PHASE2_MIGRATION_PACKAGING_SITE_SCHEMA=PASS MODE={'clean' if clean else 'upgrade'}")


frappe.local.conf, frappe.local.flags = frappe._dict(), frappe._dict()
frappe.local.db = Mock()
telephony, helpdesk = import_module("telephony.hooks"), import_module("helpdesk.hooks")
overlay_proof()
print_heading = check_print_heading()
check_packaged_hooks(telephony, helpdesk)
check_storage_installers()
with patch.object(commercial_reporting, "_", str):
    check_default_off(fresh=True)
models = check_models()
team_load, workspaces, fields = check_fixtures(telephony, models)
print("PHASE2_MIGRATION_PACKAGING_STATIC_CONTRACT=PASS")
run_regressions()
print("PHASE2_MIGRATION_PACKAGING_SEMANTIC_VALIDATION=PASS")
if sys.argv[1:]:
    # Remove the no-site mock before connecting to the explicitly selected site.
    frappe.destroy()
    check_site(sys.argv[2], sys.argv[1] == "--site-clean", models, print_heading, team_load, workspaces, fields)
PY
