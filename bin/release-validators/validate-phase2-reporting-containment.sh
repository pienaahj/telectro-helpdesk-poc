#!/usr/bin/env bash
set -euo pipefail

case "$#:${1:-}" in
  0:|1:--isolated-site) ;;
  *) printf '%s\n' 'Usage: validate-phase2-reporting-containment.sh [--isolated-site]' >&2; exit 2 ;;
esac

cd /home/frappe/frappe-bench

./env/bin/python -B -u - "$@" <<'PY'
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from io import BytesIO
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock, patch

import frappe
from frappe import sessions
from frappe.core.doctype.page.page import Page
from frappe.desk import desk_page, query_report
from openpyxl import load_workbook

from telephony import commercial_reporting as cost, supervisor_reporting_grant as grants
from telephony.ftelephony.page.customer_labour_cost_analysis import customer_labour_cost_analysis as export
from telephony.ftelephony.page.technician_work_overview import technician_work_overview as overview
from telephony.supervisor_report_runtime import REPORT_NAME, TelectroReport


ROOT = Path("apps/telephony/telephony")
TECH_REPORT = "Technician Own Booked Hours"
OVERVIEW = "technician-work-overview"
ROLE_PREFIX = "TELECTRO-POC Role - "
TECH_ROLE = ROLE_PREFIX + "Tech"
COORDINATOR_ROLES = {"Agent", "Support Team", ROLE_PREFIX + "Coordinator Ops", ROLE_PREFIX + "Coordinator Workspace"}
REPORT_FIELDS = {
    "module": "FTelephony", "is_standard": "Yes", "report_type": "Script Report",
    "ref_doctype": "HD Ticket Priority", "disabled": 0, "prepared_report": 0, "add_total_row": 1,
}
PAGE_FIELDS = {"module": "FTelephony", "standard": "Yes", "system_page": 0}
REPORT_ROLES = {REPORT_NAME: grants.SUPERVISOR_ROLE, TECH_REPORT: TECH_ROLE}
PAGE_ROLES = {OVERVIEW: grants.SUPERVISOR_ROLE, cost.PAGE: cost.ROLE}
WORKSPACE_LINKS = {
    REPORT_NAME: ("TELECTRO-POC Ops", "Report"),
    TECH_REPORT: ("TELECTRO-POC Tech", "Report"),
    OVERVIEW: ("TELECTRO-POC Ops", "Page"),
    cost.PAGE: ("TELECTRO-POC Ops", "Page"),
}
WORKSPACE_METHOD = "frappe.desk.desktop.get_desktop_page"
COST_HOOKS = {
    "extend_bootinfo": "telephony.commercial_reporting.filter_cost_page_discovery",
    "after_request": "telephony.commercial_reporting.set_cost_cache_control",
}
OFFLINE_CASES = {
    "test_supervisor_booked_hours": (18, ("TestSupervisorBookedHours", "TestSupervisorReportDelegation")),
    "test_supervisor_reporting_grant": (9, ("TestSupervisorReportingGrant",)),
    "test_technician_own_booked_hours": (12, ("TestTechnicianOwnBookedHours",)),
    "test_technician_work_overview": (7, ("TestTechnicianWorkOverview", "TestOverviewFeatureGate")),
    "test_customer_labour_workbook": (6, ("TestCustomerLabourWorkbook", "TestCostExportGate")),
    "test_booking_activity_type_durability": (5, ("TestBookingActivityTypeDurability",)),
}
SITE_CASES = (
    ("test_supervisor_booked_hours.TestSupervisorBookedHoursNative", "TELECTRO_SUPERVISOR_REPORT_TEST_DEV"),
    ("test_supervisor_reporting_grant.TestSupervisorReportingGrantMariaDB", "TELECTRO_GRANT_TEST_DEV"),
)


def require(condition, message):
    if not condition:
        raise SystemExit(f"PHASE2_REPORTING_CONTAINMENT_VALIDATION_ERROR: {message}")


@contextmanager
def rejects(message, error=frappe.PermissionError):
    try:
        yield
    except error:
        return
    require(False, message)


def role_list(record):
    return [row.get("role") for row in record.get("roles", [])]


def check_record(record, name, key, fields, role):
    require(record.get("name") == name and record.get(key) == name
            and all(record.get(field) == value for field, value in fields.items())
            and role_list(record) == [role], f"Metadata or role scope changed: {name}")


def check_workspace_links(workspaces):
    observed = {target: [] for target in WORKSPACE_LINKS}
    for workspace in workspaces:
        for section in ("links", "shortcuts"):
            for link in workspace.get(section, []):
                target = link.get("link_to")
                if target in observed:
                    observed[target].append((workspace.get("name"), link.get("link_type")))
    for target, expected in WORKSPACE_LINKS.items():
        require(observed[target] == [expected], f"Reporting Workspace link changed: {target}")


def check_packaging(hooks):
    for folder, roles, key, fields in (
        ("report", REPORT_ROLES, "report_name", REPORT_FIELDS),
        ("page", PAGE_ROLES, "page_name", PAGE_FIELDS),
    ):
        for name, role in roles.items():
            slug = name.lower().replace(" ", "_").replace("-", "_")
            path = ROOT / "ftelephony" / folder / slug / f"{slug}.json"
            record = json.loads(path.read_text())
            require(record["doctype"] == folder.title(), f"Wrong packaged DocType: {name}")
            check_record(record, name, key, fields, role)
    fixtures = ROOT / "fixtures"
    check_workspace_links(json.loads((fixtures / "workspace.json").read_text()))
    profiles = json.loads((fixtures / "role_profile.json").read_text())
    coordinator = [record for record in profiles if record["name"] == "TELECTRO-POC Profile - Coordinator"]
    require(len(coordinator) == 1 and sorted(role_list(coordinator[0])) == sorted(COORDINATOR_ROLES),
            "Coordinator-only profile acquired reporting privileges")

    for name, cls in (("Report", TelectroReport), ("Page", cost.CommercialReportingPage)):
        require(hooks.override_doctype_class.get(name) == f"{cls.__module__}.{cls.__name__}",
                f"Missing controller override: {name}")
    for hook, path in COST_HOOKS.items():
        require(getattr(hooks, hook).count(path) == 1, f"COST hook missing or duplicated: {hook}")
    require(hooks.override_whitelisted_methods.get(WORKSPACE_METHOD)
            == "telephony.commercial_reporting.get_desktop_page", "Missing COST Workspace guard")
    require(hooks.permission_query_conditions.get("Page") == "telephony.commercial_reporting.page_query_condition",
            "Missing COST Page list guard")
    prepared = hooks.doc_events["Prepared Report"]["validate"]
    path = "telephony.supervisor_report_runtime.prevent_supervisor_prepared_report"
    require(prepared == path or (isinstance(prepared, list) and prepared.count(path) == 1),
            "Missing Supervisor prepared-report guard")


def check_cost_paths(hooks):
    # Model only data and transport boundaries. Use the packaged controllers,
    # native report/Page entry points, cached boot and current grant resolver.
    approved = "fixture-supervisor@example.invalid"
    tech = grants.TechnicianBookingIdentity("fixture-tech@example.invalid", "Fixture Employee", "Fixture Company")
    frappe.local.conf = frappe._dict(telectro_time_booking_enabled=1, **{cost.PIERRE_KEY: approved})
    frappe.local.session = frappe._dict(user=approved, data={})
    frappe.local.flags = frappe._dict()
    frappe.local.response = frappe._dict()
    frappe.local.form_dict = frappe._dict()
    frappe.local.site, frappe.local.request = "candidate.invalid", None

    def record_value(doctype, name, fields, **kwargs):
        if fields == "desk_theme":
            return None
        if doctype == "User":
            return frappe._dict(name=name, enabled=int(not user_disabled), user_type="System User")
        if doctype == "Role":
            return frappe._dict(name=name, disabled=int(name == cost.ROLE and role_disabled))
        raise AssertionError(f"Unexpected database lookup: {doctype}")

    def list_rows(doctype, filters, **kwargs):
        if doctype == "Has Role":
            if filters["parent"] in REPORT_ROLES:
                return [frappe._dict(role=REPORT_ROLES[filters["parent"]])]
            return list(roles)
        if doctype == grants.DOCTYPE:
            require(filters == {"supervisor_user": approved, "revoked_at": ["is", "not set"]},
                    "Reporting grants did not filter by current Supervisor and active status")
            return [grant] if grant.revoked_at is None and grant_present else []
        raise AssertionError(f"Unexpected listing: {doctype}")

    def load_document(doctype, name):
        if doctype == "Page" and name == cost.PAGE:
            return page
        require(doctype == "Report" and name in REPORT_ROLES, "Unexpected Page or Report lookup")
        doc = TelectroReport.__new__(TelectroReport)
        doc.name, doc.flags = name, frappe._dict()
        doc.__dict__.update(REPORT_FIELDS)
        return doc

    def cached_boot():
        payload = frappe._dict(user={}, page_info={cost.PAGE: {}, OVERVIEW: {}})
        cache.hget.side_effect = lambda key, _user: payload if key == "bootinfo" else []
        result = sessions.get()
        require(result.get("from_cache") and OVERVIEW in result.page_info, "Cached Desk payload was not preserved")
        return cost.PAGE in result.page_info

    def workspace_links():
        payload = cost.get_desktop_page("TELECTRO-POC Ops")
        return [item["link_to"] for card in payload["cards"]["items"] for item in card["links"]] + [
            item["link_to"] for item in payload["shortcuts"]["items"]
        ]

    def check_denied(label):
        for access in (lambda: desk_page.get(cost.PAGE), export.get_period, export.download_workbook):
            frappe.flags.cost_private_response = False
            with rejects(f"COST access granted through {access} for {label}"):
                access()
            check_private_response()
        require(page.has_permission("read") is False and page.has_permission("select") is False,
                f"COST Page document access granted for {label}")
        require(cost.page_query_condition() == "`tabPage`.`name` != '" + cost.PAGE + "'",
                f"COST Page list exposed for {label}")
        require(not cached_boot() and workspace_links() == [OVERVIEW], f"COST discovery exposed for {label}")

    def check_private_response():
        response = Mock(headers={})
        cost.set_cost_cache_control(response, None)
        require(response.headers.get("Cache-Control") == "private, no-store", "COST response is cacheable")

    def throw(message, exc=frappe.ValidationError):
        raise exc(message)

    page = cost.CommercialReportingPage.__new__(cost.CommercialReportingPage)
    page.name, page.title, page.flags = cost.PAGE, "Customer Labour Cost Analysis", frappe._dict()
    db = Mock(get_value=record_value, escape=lambda value: "'" + value + "'")
    db.exists.side_effect = lambda doctype, filters: (
        doctype == "Has Role" and filters == {
            "parent": approved, "parenttype": "User", "parentfield": "roles", "role": cost.ROLE,
        } and cost.ROLE in roles
    )
    cache = Mock()
    cache.get_value.return_value = 1
    grant = frappe._dict(supervisor_user=approved, technician_user=tech.user, employee=tech.employee,
                         company=tech.company, granted_by="Administrator", granted_at=datetime(2026, 11, 20),
                         grant_reason="Release validator fixture", revoked_at=None, revoked_by=None,
                         revocation_reason=None)
    grant.active_key = grants._active_key(grant)
    grant_present = True
    user_disabled = role_disabled = False
    roles = {cost.ROLE, grants.SUPERVISOR_ROLE}
    workspace = {
        "cards": {"items": [{"links": [{"link_to": OVERVIEW}, {"link_to": cost.PAGE}]}]},
        "shortcuts": {"items": [{"link_to": cost.PAGE}]},
    }

    sham = Mock(return_value=None)
    with (
        patch.multiple(frappe, db=db, cache=cache, get_doc=load_document, get_all=list_rows,
                       get_roles=lambda: list(roles), has_permission=Mock(return_value=True),
                       get_installed_apps=lambda: ["frappe", "erpnext", "helpdesk", "telephony"],
                       throw=throw, get_cached_doc=sham, is_setup_complete=sham,
                       get_hooks=lambda key: getattr(hooks, key)),
        patch.multiple(sessions, get_assets_json=sham, get_apps=sham, get_default_path=sham,
                       is_desk_apps=sham, has_app_update_notifications=sham),
        patch("frappe.boot.get_unseen_notes", sham),
        patch("frappe.translate.get_user_lang", return_value="en"),
        patch("frappe.core.doctype.report.report.get_custom_allowed_roles", return_value=[]),
        patch.object(Page, "has_permission", return_value=True),
        patch.object(Page, "load_assets"),
        patch.object(Page, "as_dict", return_value={"name": cost.PAGE}),
        patch.object(cost, "native_desktop_page", side_effect=lambda _name: deepcopy(workspace)),
        patch.object(cost, "_", str),
        patch.object(cost, "_resolve_technician_identity", return_value=cost.DEV_TECHNICIAN),
        patch.object(grants, "_resolve_technician_identity", return_value=tech),
        patch.object(grants, "get_user_permissions", return_value={}),
        patch.object(grants, "now_datetime", return_value=datetime(2026, 11, 26)),
        patch.object(query_report, "_", str),
        patch.object(overview, "_", str),
        patch.object(overview, "nowdate", return_value="2026-11-26"),
        patch.object(export, "_", str),
    ):
        require(desk_page.get(cost.PAGE).name == cost.PAGE and page.has_permission("read"),
                "Approved commercial identity cannot open COST")
        require(cached_boot() and workspace_links() == [OVERVIEW, cost.PAGE, cost.PAGE],
                "Approved discovery changed")
        require(cost.require_cost_scope() == frozenset({tech}), "Approved COST roster changed")
        with patch.object(export, "authorized_bookings", return_value=[]) as projected:
            export.download_workbook()
            require(projected.call_args.args[0] == frozenset({tech}), "COST export lost the authorized roster")
        require(export.get_period()["dev_test"] is False, "Business period incorrectly uses DEV scope")
        check_private_response()

        # Live report and workbook paths must observe grant removal or revocation.
        for grant_present, revoked_at in ((False, None), (True, datetime(2026, 11, 24))):
            grant.revoked_at = revoked_at
            require(cost.require_cost_scope() == frozenset(), "Missing or revoked grant exposed a roster")
            export.download_workbook()
            with load_empty_workbook(frappe.response.filecontent):
                db.sql.assert_not_called()

        for role_set in (COORDINATOR_ROLES, {TECH_ROLE}, {grants.SUPERVISOR_ROLE}, {cost.ROLE}, {"System Manager"}):
            roles = role_set
            check_denied("unqualified role")
        roles = {cost.ROLE, grants.SUPERVISOR_ROLE}
        user_disabled = True
        check_denied("disabled approved identity")
        user_disabled, role_disabled = False, True
        check_denied("disabled Commercial Reporting role")
        role_disabled = False
        for user in ("other@example.invalid", "Guest"):
            frappe.session.user = user
            check_denied("unapproved identity")
        frappe.session.user = approved
        frappe.conf.pop(cost.PIERRE_KEY)
        check_denied("missing approved identity")
        frappe.conf[cost.PIERRE_KEY] = "invalid identity"
        check_denied("malformed approved identity")

        roles = COORDINATOR_ROLES
        for name in REPORT_ROLES:
            with rejects(f"Coordinator opened {name}"):
                query_report.get_report_doc(name)
        roles = {TECH_ROLE}
        require(query_report.get_report_doc(TECH_REPORT).name == TECH_REPORT, "Technician report unavailable")
        with rejects("Technician opened Supervisor Booked Hours"):
            query_report.get_report_doc(REPORT_NAME)

        frappe.session.user = "Administrator"
        check_denied("Administrator exception off")
        frappe.conf.update({cost.ADMIN_TEST_KEY: 1, "developer_mode": 1, "db_host": "db"})
        check_denied("Administrator exception on another site")
        frappe.local.site = "frontend"
        for key, invalid in (("db_host", "other"), ("developer_mode", 0),
                             (cost.ADMIN_TEST_KEY, "1"), ("telectro_time_booking_enabled", 0)):
            with patch.dict(frappe.conf, {key: invalid}):
                check_denied("Administrator outside DEV exception")
        with patch.object(cost, "_resolve_technician_identity", return_value=tech):
            check_denied("Administrator with a changed DEV Technician mapping")
        require(cost.require_cost_scope() == frozenset({cost.DEV_TECHNICIAN}), "DEV exception lost its exact scope")
        period = export.get_period()
        require(period == {"from_date": "2026-11-20", "to_date": "2026-11-26", "dev_test": True},
                "DEV exception period changed")
        with rejects("DEV exception exported beyond the approved window", frappe.ValidationError):
            export.download_workbook("custom", "2026-11-19", "2026-11-26")
    frappe.destroy()


@contextmanager
def load_empty_workbook(content):
    workbook = load_workbook(BytesIO(content), read_only=True)
    try:
        require("No Customer-attributed" in workbook["Customer Financial Summary"]["A9"].value,
                "Missing or revoked grant returned workbook data")
        yield
    finally:
        workbook.close()


def run_cases(module, expected, classes=(), *, env=None, site=False):
    prefix = f"telephony.tests.{module}"
    names = [f"{prefix}.{cls}" for cls in classes] or [prefix]
    driver = """
import sys, unittest
expected = int(sys.argv[1])
loader = unittest.TestLoader()
suite = loader.loadTestsFromNames(sys.argv[2:])
if loader.errors or suite.countTestCases() != expected:
    raise SystemExit(f"Wrong test inventory: {suite.countTestCases()}/{expected} {loader.errors}")
result = unittest.TextTestRunner(verbosity=1).run(suite)
sys.exit(not (result.wasSuccessful() and result.testsRun == expected
              and not result.skipped and not result.expectedFailures))
"""
    result = subprocess.run([sys.executable, "-B", "-c", driver, str(expected), *names],
                            cwd="sites" if site else None, env=env)
    require(result.returncode == 0, f"Reporting regression failed or skipped: {module}")
    print(f"MODULE={module} TESTS={expected} PASS")


def check_site_and_prepare_fixtures():
    from frappe.model.base_document import get_controller
    from frappe.utils import cint

    path = Path("/qualification/release-validators/validate-isolated-site.py")
    require(path.is_file(), "Run isolated Reporting qualification through validate-isolated-site.py reporting")
    spec = spec_from_file_location("release_site_guard", path)
    guard = module_from_spec(spec)
    spec.loader.exec_module(guard)
    bench = Path.cwd()
    try:
        os.chdir("sites")
        guard.check_site_configuration(frappe, "frontend", validator="reporting")
        frappe.init(site="frontend", sites_path=".")
        require(cint(frappe.conf.get("pause_scheduler")) or cint(frappe.conf.get("disable_scheduler")),
                "Pause the scheduler on the disposable frontend site")
        require(not frappe.conf.get(cost.PIERRE_KEY) and not cint(frappe.conf.get(cost.ADMIN_TEST_KEY)),
                "Disposable site must begin with commercial identity and DEV exception unset or off")
        require(frappe.conf.get("telectro_time_booking_enabled") not in (1, True, "1"),
                "Disposable site must begin with Time Booking dormant")
        frappe.connect()
        frappe.db.sql("START TRANSACTION READ ONLY")
        frappe.set_user("Administrator")
        guard.check_site_database(frappe)
        require(get_controller("Page") is cost.CommercialReportingPage and get_controller("Report") is TelectroReport,
                "Installed Page/Report controller precedence changed")
        for doctype, roles, key, fields in (
            ("Report", REPORT_ROLES, "report_name", REPORT_FIELDS),
            ("Page", PAGE_ROLES, "page_name", PAGE_FIELDS),
        ):
            for name, role in roles.items():
                check_record(frappe.get_doc(doctype, name), name, key, fields, role)
                require(not frappe.db.exists("Custom Role", {doctype.lower(): name}),
                        f"Unexpected Custom Role override: {name}")
        profile = frappe.get_doc("Role Profile", "TELECTRO-POC Profile - Coordinator")
        require(sorted(role_list(profile)) == sorted(COORDINATOR_ROLES), "Installed Coordinator role drift")
        check_workspace_links([frappe.get_doc("Workspace", name) for name in {x[0] for x in WORKSPACE_LINKS.values()}])
        for access in (lambda: desk_page.get(cost.PAGE), export.get_period, export.download_workbook, overview.get_overview):
            with rejects("Dormant Page or API allowed reporting access"):
                access()
        frappe.db.rollback()
        print("PHASE2_REPORTING_CONTAINMENT_INSTALLED_CONTRACT=PASS")
        guard.prepare_fixtures(frappe, reporting=True)
    finally:
        frappe.destroy()
        os.chdir(bench)


frappe.local.conf = frappe._dict()
from telephony import hooks

check_packaging(hooks)
print("PHASE2_REPORTING_CONTAINMENT_PACKAGED_CONTRACT=PASS")
check_cost_paths(hooks)
print("PHASE2_REPORTING_CONTAINMENT_ACCESS_PATHS=PASS")
for module, (expected, classes) in OFFLINE_CASES.items():
    run_cases(module, expected, classes)
print(f"PHASE2_REPORTING_CONTAINMENT_OFFLINE_TESTS={sum(count for count, _ in OFFLINE_CASES.values())}")
print("PHASE2_REPORTING_CONTAINMENT_SEMANTIC_VALIDATION=PASS")
if sys.argv[1:] == ["--isolated-site"]:
    check_site_and_prepare_fixtures()
    for module, setting in SITE_CASES:
        run_cases(module, 1, env={**os.environ, setting: "1"}, site=True)
    print(f"PHASE2_REPORTING_CONTAINMENT_SITE_TESTS={len(SITE_CASES)}")
    print("PHASE2_REPORTING_CONTAINMENT_SITE_VALIDATION=PASS")
PY
