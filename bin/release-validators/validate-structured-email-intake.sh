#!/usr/bin/env bash
set -euo pipefail

case "$#:${1:-}" in
  0:|1:--isolated-site) ;;
  *) printf '%s\n' 'Usage: validate-structured-email-intake.sh [--isolated-site]' >&2; exit 2 ;;
esac

cd /home/frappe/frappe-bench

./env/bin/python -B -u - "$@" <<'PY'
import ast
from collections import defaultdict
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import Mock, patch

import frappe

from telephony import managed_email_delivery, managed_folder_reservation, managed_imap_capture
from telephony import structured_email_intake


ROOT = Path("apps/telephony/telephony")
SITE = "frontend"  # Accepted concurrency fixtures open independent connections to this site.
MODEL_CONTRACTS = {
    # DocType suffix: (autoname, required unique fields, nullable unique fields)
    "Pending Email Intake": ("hash", (), ("promoted_ticket",)),
    "Email Clarification Intent": ("field:event_key", ("event_key",), ()),
    "Email Acknowledgement Intent": ("field:event_key", ("event_key",), ()),
    "Inbound Email Receipt": ("hash", ("event_key",), ("communication",)),
    "Email Authority": ("hash", (), ()),
    "Managed Email Delivery": ("field:event_key", ("event_key", "queue_name", "message_id"), ("communication",)),
}
RAW_INDEXES = {
    "telectro_inbound_mime_capture": {
        "PRIMARY": (True, ("capture_no",)),
        "transport_identity": (True, ("transport_key",)),
        "outstanding": (False, ("scope_key", "processed_at", "capture_no")),
        "mailbox_epoch": (False, ("scope_key", "uidvalidity", "uid")),
    },
    "telectro_imap_fetch_exception": {
        "PRIMARY": (True, ("transport_key",)),
        "outstanding": (False, ("scope_key", "resolved_at", "first_failed_at", "transport_key")),
        "mailbox_epoch": (False, ("scope_key", "uidvalidity", "uid")),
    },
    "telectro_managed_folder_reservation": {
        "PRIMARY": (True, ("account_key", "mailbox_key", "address_key", "folder")),
        "by_mailbox": (False, ("mailbox_key",)),
        "by_address": (False, ("address_key",)),
    },
}
AFTER_MIGRATE = (
    "telephony.managed_imap_capture.install_capture_table",
    "telephony.managed_folder_reservation.install_folder_reservation_table",
    "telephony.managed_folder_reservation.require_legacy_folder_reservations",
)
PENDING_QUERY_HOOKS = {
    "Communication": "telephony.structured_email_intake.pending_communication_query",
    "File": "telephony.structured_email_intake.pending_attachment_query",
}
NATIVE_TICKET_QUERY = "helpdesk.hooks.grouped_hd_ticket_permission_query"
TICKET_QUERY_HOOKS = (
    "telephony.permissions.hd_ticket_query_conditions",
    "telephony.managed_ticket_access.managed_ticket_query",
)
PENDING_VALIDATION = "telephony.structured_email_intake.keep_pending_communication_private"
POLL_JOB = "telephony.jobs.pull_pilot_inboxes.run"
OFFLINE_MODULES = {
    "test_email01": 44,
    "test_email_intake_classification": 4,
    "test_data_request_intake": 17,
}
SITE_MODULES = {
    "test_structured_email_intake": 24,
    "test_managed_imap_intake": 24,
    "test_pending_email_replies": 21,
    # Includes ordinary Claim numeric identity and managed/ordinary handoffs.
    "test_managed_ticket_promotion": 57,
    "test_ticket_intake_method": 20,
    "test_ticket_permission_composition": 5,
    "test_phase2_migration_packaging": 5,
}


def require(condition, message):
    if not condition:
        raise SystemExit(f"STRUCTURED_EMAIL_INTAKE_VALIDATION_ERROR: {message}")


def one_hook(value, expected):
    return value == expected or (isinstance(value, list) and value.count(expected) == 1)


def models():
    result = {}
    for suffix, (autoname, required, nullable) in MODEL_CONTRACTS.items():
        name = f"TELECTRO {suffix}"
        slug = name.lower().replace(" ", "_")
        path = ROOT / "ftelephony/doctype" / slug / f"{slug}.json"
        data = json.loads(path.read_text())
        fields = {field["fieldname"]: field for field in data["fields"]}
        permissions = {"role": "System Manager", "read": 1}
        if suffix == "Email Authority":
            permissions.update(write=1, create=1)
            for field in ("address", "customer"):
                require(fields[field].get("search_index"), f"Missing authority index: {field}")
        require(data["name"] == name and data["autoname"] == autoname and not data.get("allow_rename")
                and not data.get("custom") and not data.get("istable") and not data.get("issingle"),
                f"Unexpected DocType identity: {name}")
        require(data["permissions"] == [permissions], f"Unexpected permissions: {name}")
        require({key for key, field in fields.items() if field.get("unique")} == set(required + nullable),
                f"Unexpected unique fields: {name}")
        for key in required + nullable:
            require(bool(fields[key].get("reqd")) == (key in required), f"Unexpected required field: {name}.{key}")
        result[name] = data
    return result


def check_intake_field(field):
    require(field and field.fieldtype == "Select" and not field.default and field.read_only
            and (field.options or "").split("\n") == ["", "Email", "Manual", "Portal"],
            "Trusted Intake Method field contract changed")


def check_storage_installers():
    with patch.object(frappe, "db", Mock()) as db:
        db.get_tables.return_value = []
        managed_imap_capture.install_capture_table()
        managed_folder_reservation.install_folder_reservation_table()
        statements = [re.sub(r"\s+", " ", call.args[0]).strip() for call in db.sql_ddl.call_args_list]
        require(len(statements) == len(RAW_INDEXES), "Unexpected private storage installer inventory")
        for table, indexes in RAW_INDEXES.items():
            matches = [sql for sql in statements if sql.startswith(f"CREATE TABLE IF NOT EXISTS {table} (")]
            require(len(matches) == 1 and re.search(r"\bENGINE=InnoDB\b", matches[0]),
                    f"Missing private InnoDB installer: {table}")
            ddl = matches[0]
            for key, (unique, fields) in indexes.items():
                if key == "PRIMARY" and len(fields) == 1:
                    pattern = rf"\b{fields[0]}\b[^,]+\bPRIMARY KEY\b"
                else:
                    kind = "PRIMARY KEY" if key == "PRIMARY" else f"{'UNIQUE ' if unique else ''}KEY {key}"
                    pattern = rf"\b{kind} \({', '.join(fields)}\)"
                require(re.search(pattern, ddl), f"Missing installer index: {table}.{key}")
            if table == managed_imap_capture.TABLE:
                require("mime MEDIUMBLOB NOT NULL" in ddl, "Capture must preserve exact MIME bytes")
            if table == managed_folder_reservation.TABLE:
                require("folder VARBINARY(140) NOT NULL" in ddl, "Reservation must preserve exact wire folder")
        db.sql_ddl.reset_mock()
        db.get_tables.return_value = list(RAW_INDEXES)
        managed_imap_capture.install_capture_table()
        managed_folder_reservation.install_folder_reservation_table()
        require(not db.sql_ddl.called, "An installer rewrites existing private storage")


def check_wiring():
    from frappe.email.doctype.email_account.email_account import EmailAccount
    from frappe.email.doctype.email_queue.email_queue import EmailQueue
    from helpdesk.helpdesk.doctype.hd_ticket.hd_ticket import HDTicket
    from helpdesk.hooks import grouped_hd_ticket_permission_query
    from helpdesk.overrides.email_account import CustomEmailAccount
    from helpdesk.overrides.managed_hd_ticket import ManagedHDTicket
    from telephony.authority_mutations import AuthorityMutationDocument
    from telephony.managed_email_queue import TelectroEmailQueue

    helpdesk = import_module("helpdesk.hooks")
    telephony = import_module("telephony.hooks")
    controllers = {
        "Email Account": (structured_email_intake.TelectroEmailAccount, AuthorityMutationDocument,
                          CustomEmailAccount, EmailAccount),
        "Email Queue": (TelectroEmailQueue, EmailQueue),
        "HD Ticket": (ManagedHDTicket, HDTicket),
    }
    require(list(telephony.required_apps) == ["frappe/erpnext", "frappe/helpdesk"]
            and not getattr(helpdesk, "required_apps", []), "Packaged app prerequisite order changed")
    for name, classes in controllers.items():
        controller = classes[0]
        require(controller.__mro__[:len(classes)] == classes, f"Packaged controller MRO changed: {name}")
        require(telephony.override_doctype_class.get(name) == f"{controller.__module__}.{controller.__name__}",
                f"Missing Telephony controller override: {name}")
    require(helpdesk.override_doctype_class.get("Email Account") == "helpdesk.overrides.email_account.CustomEmailAccount",
            "Missing native Helpdesk Email Account adapter")
    require(one_hook(helpdesk.permission_query_conditions.get("HD Ticket"), NATIVE_TICKET_QUERY),
            "Missing grouped native Ticket query")
    for hook in TICKET_QUERY_HOOKS:
        require(one_hook(telephony.permission_query_conditions.get("HD Ticket"), hook),
                f"Missing Telephony Ticket restriction: {hook}")
    with patch("helpdesk.helpdesk.doctype.hd_ticket.hd_ticket.permission_query", return_value="A OR B") as native:
        require(grouped_hd_ticket_permission_query("fixture@example.invalid") == "(A OR B)",
                "Native Ticket OR branches escape permission intersection")
        native.assert_called_once_with("fixture@example.invalid")

    start = telephony.after_migrate.index(AFTER_MIGRATE[0]) if AFTER_MIGRATE[0] in telephony.after_migrate else -1
    require(start >= 0 and tuple(telephony.after_migrate[start:start + len(AFTER_MIGRATE)]) == AFTER_MIGRATE
            and all(telephony.after_migrate.count(hook) == 1 for hook in AFTER_MIGRATE),
            "Storage installers and legacy reservation guard must run once in order")
    require(telephony.scheduler_events["cron"]["*/1 * * * *"].count(POLL_JOB) == 1,
            "Managed/native poller scheduling changed")
    for doctype, hook in PENDING_QUERY_HOOKS.items():
        require(one_hook(telephony.permission_query_conditions.get(doctype), hook),
                f"Missing private list hook: {doctype}")
    require(one_hook(telephony.doc_events["Communication"]["validate"], PENDING_VALIDATION),
            "Missing pending Communication privacy validation")
    require(one_hook(telephony.has_permission.get("Communication"),
                     "telephony.customer_communication_permission.communication_has_permission"),
            "Missing direct Communication privacy hook")
    require(telephony.override_whitelisted_methods.get("frappe.email.doctype.email_queue.email_queue.bulk_retry")
            == "telephony.managed_email_queue.bulk_retry", "Missing controlled native bulk retry")
    return controllers


def check_default_off():
    for gate in (structured_email_intake._require_receiving_scope, managed_email_delivery._scope):
        try:
            gate()
        except frappe.PermissionError:
            continue
        require(False, f"Managed email gate opened by default: {gate.__module__}")


def check_inventory():
    for module, expected in (OFFLINE_MODULES | SITE_MODULES).items():
        path = ROOT / "tests" / f"{module}.py"
        require(path.is_file(), f"Missing accepted module: {module}")
        source = ast.parse(path.read_text(), filename=str(path))
        count = sum(isinstance(node, ast.FunctionDef) and node.name.startswith("test_") for node in ast.walk(source))
        require(count == expected, f"Accepted inventory changed: {module} ({count}/{expected})")


def run_regressions(modules):
    for module, expected in modules.items():
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromName(f"telephony.tests.{module}")
        require(not loader.errors, "\n".join(loader.errors))
        require(suite.countTestCases() == expected, f"Discovered count mismatch: {module}")
        result = unittest.TextTestRunner(stream=sys.stdout, verbosity=1).run(suite)
        require(result.wasSuccessful() and result.testsRun == expected
                and not result.skipped and not result.expectedFailures and not result.unexpectedSuccesses,
                f"Regression failure, skip or count mismatch: {module}")
        print(f"MODULE={module} TESTS={expected} PASS")


def installed_indexes(table):
    indexes = defaultdict(list)
    rows = frappe.db.sql("""
        SELECT index_name, non_unique, column_name, sub_part, index_type
        FROM information_schema.statistics
        WHERE table_schema = DATABASE() AND table_name = %s
        ORDER BY index_name, seq_in_index
    """, table)
    for name, non_unique, column, prefix, kind in rows:
        indexes[name].append((not non_unique, column, prefix, kind))
    return indexes


def full_index(unique, *columns):
    return [(unique, column, None, "BTREE") for column in columns]


def check_installed_schema(source_models):
    for name, source in source_models.items():
        meta = frappe.get_meta(name, cached=False)
        require(not meta.custom and not meta.allow_rename and meta.autoname == source["autoname"],
                f"Installed DocType identity changed: {name}")
        require(len(meta.permissions) == 1, f"Unexpected installed permission rows: {name}")
        grant = meta.permissions[0]
        expected = source["permissions"][0]
        rights = ("read", "write", "create", "delete", "submit", "cancel", "amend", "report", "export",
                  "import", "share", "print", "email", "select", "set_user_permissions")
        require(grant.role == expected["role"] and not grant.permlevel and not grant.if_owner
                and all(bool(grant.get(right)) == bool(expected.get(right)) for right in rights),
                f"Unexpected installed permission grants: {name}")
        require(not frappe.db.exists("Custom DocPerm", {"parent": name}), f"Custom permission drift: {name}")
        indexes = installed_indexes(f"tab{name}")
        for field in source["fields"]:
            key = field["fieldname"]
            installed = meta.get_field(key)
            require(installed and all((installed.get(attr) or None) == (field.get(attr) or None)
                                      for attr in ("fieldtype", "options", "reqd", "unique", "search_index")),
                    f"Installed field contract changed: {name}.{key}")
            if field.get("unique") or field.get("search_index"):
                require(full_index(bool(field.get("unique")), key) in indexes.values(),
                        f"Missing full installed index: {name}.{key}")
    for table, indexes in RAW_INDEXES.items():
        engine = frappe.db.sql("""
            SELECT engine FROM information_schema.tables
            WHERE table_schema = DATABASE() AND table_name = %s
        """, table)
        require(engine == (("InnoDB",),), f"Missing private InnoDB table: {table}")
        actual = installed_indexes(table)
        for name, (unique, columns) in indexes.items():
            require(actual.get(name) == full_index(unique, *columns), f"Installed index changed: {table}.{name}")
    for table, field, expected in (
        (managed_imap_capture.TABLE, "mime", "mediumblob"),
        (managed_folder_reservation.TABLE, "folder", "varbinary(140)"),
    ):
        rows = frappe.db.sql("""
            SELECT column_type, is_nullable FROM information_schema.columns
            WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s
        """, (table, field))
        require(rows == ((expected, "NO"),), f"Installed private binary storage changed: {table}.{field}")
    check_intake_field(frappe.get_meta("HD Ticket", cached=False).get_field("custom_intake_method"))
    require(full_index(False, "custom_erp_customer") in installed_indexes("tabHD Customer").values(),
            "HD Customer bridge must retain its full non-unique index")
    require(not frappe.db.sql("""
        SELECT 1 FROM `tabHD Customer`
        WHERE COALESCE(custom_erp_customer, '') <> ''
        GROUP BY custom_erp_customer HAVING COUNT(*) > 1 LIMIT 1
    """), "HD Customer bridge has ambiguous mappings")
    require(frappe.db.sql("SELECT @@tx_isolation")[0][0] == "REPEATABLE-READ",
            "Folder reservation checks require MariaDB REPEATABLE-READ")
    managed_folder_reservation.require_legacy_folder_reservations()


def run_isolated_site(source_models, controllers):
    path = Path("/qualification/release-validators/validate-isolated-site.py")
    require(path.is_file(), "Run isolated qualification through validate-isolated-site.py")
    spec = spec_from_file_location("release_site_guard", path)
    guard = module_from_spec(spec)
    spec.loader.exec_module(guard)
    os.chdir("sites")
    try:
        guard.check_site_configuration(frappe, SITE)
        frappe.init(site=SITE, sites_path=".")
        frappe.connect()
        frappe.set_user("Administrator")
        guard.check_site_database(frappe)
        from frappe.model.base_document import get_controller

        for name, classes in controllers.items():
            require(get_controller(name).__mro__[:len(classes)] == classes,
                    f"Effective site controller precedence changed: {name}")
        queries = frappe.get_hooks("permission_query_conditions")
        for hook in (NATIVE_TICKET_QUERY, *TICKET_QUERY_HOOKS):
            require(one_hook(queries.get("HD Ticket"), hook), f"Missing effective Ticket query hook: {hook}")
        for doctype, hook in PENDING_QUERY_HOOKS.items():
            require(one_hook(queries.get(doctype), hook), f"Missing effective private list hook: {doctype}")
        check_default_off()
        check_installed_schema(source_models)
        print("STRUCTURED_EMAIL_INTAKE_INSTALLED_SCHEMA_AND_CONTROLLERS=PASS")
        guard.prepare_fixtures(frappe)
        run_regressions(SITE_MODULES)
    finally:
        frappe.destroy()
    print(f"STRUCTURED_EMAIL_INTAKE_SITE_TESTS={sum(SITE_MODULES.values())}")
    print("STRUCTURED_EMAIL_INTAKE_SITE_VALIDATION=PASS")


frappe.local.conf = frappe._dict()
source_models = models()
fixtures = json.loads((ROOT / "fixtures/custom_field.json").read_text())
intake_fields = [field for field in fixtures if field["name"] == "HD Ticket-custom_intake_method"]
require(len(intake_fields) == 1, "Expected a single trusted Intake Method fixture")
check_intake_field(frappe._dict(intake_fields[0]))
check_storage_installers()
controllers = check_wiring()
check_default_off()
check_inventory()
print("STRUCTURED_EMAIL_INTAKE_PACKAGED_CONTRACT=PASS")
run_regressions(OFFLINE_MODULES)
print(f"STRUCTURED_EMAIL_INTAKE_OFFLINE_TESTS={sum(OFFLINE_MODULES.values())}")
print("STRUCTURED_EMAIL_INTAKE_RELEASE_SEMANTIC_VALIDATION=PASS")
if sys.argv[1:] == ["--isolated-site"]:
    run_isolated_site(source_models, controllers)
PY
