#!/usr/bin/env bash

set -euo pipefail

cd /home/frappe/frappe-bench

./env/bin/python -B <<'PY'
import ast
from collections import Counter
from importlib.util import find_spec
from pathlib import Path
import re
import subprocess
import sys
import unittest


ROOT = Path("apps/telephony/telephony")
BOOKING_ASSET = "telectro_time_booking.js"
BOOKING_ROUTES = {
    "get_booking_form": "GET",
    "get_booking_ticket_area": "GET",
    "get_booking_reference_customer": "GET",
    "search_booking_tickets": None,  # Native Frappe Link query.
    "get_booking_projects": "GET",
    "get_booking_tasks": "GET",
    "list_own_bookings": "GET",
    "book_technician_time": "POST",
}
CORRECTION_ROUTES = {
    "correct_draft_booking": "POST",
    "withdraw_draft_booking": "POST",
    "cancel_submitted_booking": "POST",
    "replace_submitted_booking": "POST",
}
REGRESSION_MODULES = {
    "test_time_booking_runtime_wiring": {"TestRuntimeWiring": 6},
    "test_time_booking_cooption": {"TestCooptionFoundation": 13},
    "test_ticket_worker_grant_listing": {"TestListing": 6},
    "test_ticket_worker_grant_revocation": {"TestTicketWorkerGrantRevocation": 20},
    "test_time_booking_project_grant": {"CoverageTests": 7, "TransitionTests": 10},
}
BOOKING_POST_CASES = (
    "test_disabled_and_incomplete_activation_denied_before_identity",
    "test_nonexistent_and_hidden_references_denied_without_leak",
    "test_terminal_ticket_retrospective_booking",
)


def require(condition, message):
    if not condition:
        raise SystemExit(f"PHASE2_TIME_BOOKING_VALIDATION_ERROR: {message}")


def parse_source(root, relative_path):
    path = root / relative_path
    require(path.is_file(), f"Missing packaged source: {path}")
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def one_definition(scope, name, kind=ast.FunctionDef):
    matches = [node for node in scope.body if isinstance(node, kind) and node.name == name]
    require(len(matches) == 1, f"Expected one definition of {name}")
    return matches[0]


def calls(scope, target):
    return [
        node for node in ast.walk(scope)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == target
    ]


def check_routes(module, expected):
    observed = {}
    for node in module.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        decorators = [
            decorator for decorator in node.decorator_list
            if ast.unparse(decorator.func if isinstance(decorator, ast.Call) else decorator)
            == "frappe.whitelist"
        ]
        if decorators:
            require(len(decorators) == 1 and node.name not in observed,
                    f"Duplicate whitelisted booking route: {node.name}")
            observed[node.name] = ast.unparse(decorators[0])
    required = {
        name: "frappe.whitelist()" if method is None else f"frappe.whitelist(methods=['{method}'])"
        for name, method in expected.items()
    }
    require(observed == required, f"Whitelisted booking route contract changed: {observed}")


def check_timesheet_controller(hooks):
    mapping = "override_doctype_class"
    controller = "telephony.time_booking_timesheet_controller.TelectroBookingTimesheet"
    initializer = f"{mapping} = dict(globals().get('{mapping}') or {{}})"
    declaration = f"{mapping}.setdefault('Timesheet', '{controller}')"
    initializers = [node for node in hooks.body if ast.unparse(node) == initializer]
    registrations = [node for node in hooks.body if ast.unparse(node) == declaration]
    require(len(initializers) == len(registrations) == 1
            and initializers[0].lineno < registrations[0].lineno,
            "Expected the packaged Timesheet controller registration after map initialization")
    map_keys = [node for node in ast.walk(hooks)
                if isinstance(node, ast.Constant) and node.value == mapping]
    require(len(map_keys) == 1, "Unexpected indirect controller map reference")

    # Every reference to this map must have an inspectable target. Allow other
    # literal DocTypes without letting a local write shadow Timesheet's setdefault.
    allowed = {initializers[0].targets[0], registrations[0].value.func.value}
    for node in ast.walk(hooks):
        if isinstance(node, ast.Subscript) and ast.unparse(node.value) == mapping:
            if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                if node.slice.value != "Timesheet" or isinstance(node.ctx, ast.Load):
                    allowed.add(node.value)
        elif isinstance(node, ast.Compare) and len(node.ops) == 1:
            if isinstance(node.ops[0], (ast.In, ast.NotIn)) and ast.unparse(node.comparators[0]) == mapping:
                allowed.add(node.comparators[0])
        elif isinstance(node, ast.Call) and ast.unparse(node.func) == f"{mapping}.setdefault":
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                if node.args[0].value != "Timesheet":
                    allowed.add(node.func.value)
        elif isinstance(node, ast.Call) and ast.unparse(node.func) == f"{mapping}.update":
            if len(node.args) <= 1 and (not node.args or isinstance(node.args[0], ast.Dict)):
                keys = node.args[0].keys if node.args else ()
                if all(isinstance(key, ast.Constant) and isinstance(key.value, str)
                       and key.value != "Timesheet" for key in keys) and all(
                           kw.arg not in (None, "Timesheet") for kw in node.keywords):
                    allowed.add(node.func.value)
    references = {node for node in ast.walk(hooks) if isinstance(node, ast.Name) and node.id == mapping}
    require(references == allowed, "Conflicting or uninspectable Timesheet controller registration")


def literal_binding(module, name, before=None):
    stores = [node for node in ast.walk(module)
              if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del))]
    assignments = [node for node in module.body if isinstance(node, ast.Assign)
                   and len(node.targets) == 1 and node.targets[0] in stores]
    require(len(stores) == len(assignments) == 1 and (before is None or assignments[0].lineno < before),
            f"Expected one declaration for {name} before use")
    return assignments[0].value


def check_event_inventory(node, expected, doctype):
    require(isinstance(node, (ast.List, ast.Tuple))
            and all(isinstance(event, ast.Constant) for event in node.elts)
            and tuple(event.value for event in node.elts) == expected,
            f"{doctype} lifecycle event inventory changed")


def registration_loop(hooks, doctype):
    target = f"doc_events[{doctype!r}].setdefault"
    registrations = calls(hooks, target)
    loops = [
        node for node in hooks.body if isinstance(node, ast.For) and len(node.body) == 1
        and isinstance(node.body[0], ast.Expr) and node.body[0].value in registrations
    ]
    require(len(registrations) == len(loops) == 1, f"{doctype} must register inside its lifecycle loop")
    registration, loop = registrations[0], loops[0]
    require(len(registration.args) == 2 and not registration.keywords
            and all(isinstance(arg, ast.Name) for arg in registration.args)
            and isinstance(loop.target, ast.Name) and registration.args[0].id == loop.target.id,
            f"{doctype} registration must bind the lifecycle loop event and its handler")
    return loop, registration.args[1].id


def check_timesheet_hooks(hooks, attribution):
    check_timesheet_controller(hooks)
    parent_events = (
        "before_insert", "before_validate", "before_save", "before_submit",
        "before_cancel", "before_update_after_submit", "before_change",
    )
    parent_loop, parent_name = registration_loop(hooks, "Timesheet")
    check_event_inventory(parent_loop.iter, parent_events, "Timesheet")
    parent_handler = literal_binding(hooks, parent_name, parent_loop.lineno)
    require(isinstance(parent_handler, ast.Constant) and parent_handler.value ==
            "telephony.time_booking_provenance_lifecycle._validate_timesheet_provenance",
            "Timesheet provenance handler declaration changed")

    child_loop, child_name = registration_loop(hooks, "Timesheet Detail")
    require(isinstance(child_loop.iter, ast.Name), "Timesheet Detail must iterate the attribution events")
    for binding, symbol in ((child_loop.iter.id, "CHILD_EVENTS"), (child_name, "CHILD_HANDLER")):
        imports = [
            (node, alias.name) for node in ast.walk(hooks) if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names if (alias.asname or alias.name.split(".")[0]) == binding
        ]
        require(len(imports) == 1 and isinstance(imports[0][0], ast.ImportFrom)
                and imports[0][0].module == "telephony.time_booking_attribution"
                and imports[0][0].level == 0 and imports[0][1] == symbol
                and imports[0][0] in hooks.body and imports[0][0].lineno < child_loop.lineno
                and not any(isinstance(node, ast.Name) and node.id == binding
                            and isinstance(node.ctx, (ast.Store, ast.Del)) for node in ast.walk(hooks)),
                f"Timesheet Detail must use attribution {symbol}")
    check_event_inventory(literal_binding(attribution, "CHILD_EVENTS"),
                          (*parent_events, "on_trash"), "Timesheet Detail")
    child_handler = literal_binding(attribution, "CHILD_HANDLER")
    require(isinstance(child_handler, ast.Constant)
            and child_handler.value == "telephony.time_booking_attribution.protect_child",
            "Timesheet Detail attribution handler declaration changed")


def check_packaged_source(root):
    booking = parse_source(root, "api/time_booking.py")
    correction = parse_source(root, "api/booking_correction.py")
    check_routes(booking, BOOKING_ROUTES)
    check_routes(correction, CORRECTION_ROUTES)

    booking_flag = "frappe.conf.get('telectro_time_booking_enabled') not in (1, True, '1')"
    for guard in (one_definition(booking, "_booking_identity"), one_definition(correction, "_guard")):
        require(isinstance(guard.body[0], ast.If) and ast.unparse(guard.body[0].test) == booking_flag
                and isinstance(guard.body[0].body[0], ast.Raise),
                f"{guard.name} must deny by default before consulting live authority")

    for name in BOOKING_ROUTES:
        gate = "_booking_lookup" if name in ("get_booking_projects", "get_booking_tasks") else "_booking_identity"
        require(calls(one_definition(booking, name), gate), f"Booking authority missing from {name}")
    require(calls(one_definition(booking, "_booking_lookup"), "_booking_identity"),
            "Project and Task lookups must use the booking gate")
    for name in CORRECTION_ROUTES:
        gate = "_execute" if name in ("correct_draft_booking", "withdraw_draft_booking") else "_guard"
        require(calls(one_definition(correction, name), gate), f"Correction authority missing from {name}")
    require(calls(one_definition(correction, "_execute"), "_guard"),
            "Draft corrections and withdrawal must use the correction gate")

    claim = parse_source(root, "telectro_claim.py")
    capture_gate = one_definition(claim, "_assignment_history_capture_enabled")
    setting = calls(capture_gate, "frappe.conf.get")
    require(len(setting) == 1 and ast.unparse(setting[0]) ==
            "frappe.conf.get('telectro_assignment_history_capture', 0)",
            "Assignment history capture must default to off")
    off_branch = next((node for node in capture_gate.body if isinstance(node, ast.If)), None)
    require(off_branch is not None and ast.unparse(off_branch.test) == "value in (0, None, False, '0')"
            and isinstance(off_branch.body[0], ast.Return)
            and ast.unparse(off_branch.body[0].value) == "False",
            "Capture-off values must return False")

    book = one_definition(booking, "book_technician_time")
    creation_calls = [
        calls(book, target) for target in (
            "_booking_identity", "_authorize_references", "_validate_helpdesk_interval",
            "_phase2_creation_intent", "timesheet.insert",
        )
    ]
    require(all(len(matches) == 1 for matches in creation_calls), "Managed booking boundaries changed")
    creation_lines = [matches[0].lineno for matches in creation_calls]
    require(all(left < right for left, right in zip(creation_lines, creation_lines[1:])),
            "Booking authority and interval checks must precede managed native insertion")
    references = one_definition(booking, "_authorize_references")
    require(any(ast.unparse(call.args[0]) == "'HD Ticket'" for call in calls(references, "_visible") if call.args)
            and len(calls(references, "require_project_booking_grant")) == 1,
            "Expected current Ticket visibility and Project/Task grant authority")
    grant = calls(references, "require_project_booking_grant")[0]
    grant_scope = {keyword.arg: ast.unparse(keyword.value) for keyword in grant.keywords}
    require(grant_scope.get("start") == "start" and grant_scope.get("end") == "end"
            and "task" in grant_scope, "Project and Task authority must cover the requested interval")
    interval = one_definition(booking, "_validate_helpdesk_interval")
    require(len(calls(interval, "validate_ticket_interval")) == 1, "Ticket lifetime validation is missing")

    controller = parse_source(root, "time_booking_timesheet_controller.py")
    insert = one_definition(one_definition(controller, "TelectroBookingTimesheet", ast.ClassDef), "insert")
    require(len(calls(insert, "super().insert")) == 1 and calls(insert, "_insertion_attempt"),
            "Expected the managed provenance check and native Timesheet delegation")
    require(any(isinstance(node, ast.If) and ast.unparse(node.test) == booking_flag
                for node in ast.walk(insert)), "Managed Timesheet insert must have the booking flag guard")

    asset_path = root / "public" / "js" / BOOKING_ASSET
    require(asset_path.is_file(), f"Missing packaged booking asset: {asset_path}")
    asset_text = asset_path.read_text(encoding="utf-8")
    asset_url = f"/assets/telephony/js/{BOOKING_ASSET}"
    hooks = parse_source(root, "hooks.py")
    check_timesheet_hooks(hooks, parse_source(root, "time_booking_attribution.py"))
    registrations = [
        item for node in ast.walk(hooks)
        if isinstance(node, ast.For) and isinstance(node.iter, (ast.List, ast.Tuple))
        and calls(node, "app_include_js.append")
        for item in node.iter.elts
        if isinstance(item, ast.Constant) and isinstance(item.value, str)
        and item.value.partition("?")[0] == asset_url
    ]
    require(len(registrations) == 1, "Expected exactly one booking asset registration in app_include_js")

    disallowed = re.compile(r"attest|assignment_history|assignment_capture|worker_grant|cooption", re.I)
    ticket_interval = parse_source(root, "time_booking_ticket_interval.py")
    require(not any(disallowed.search(source) for source in
                    (ast.unparse(booking), ast.unparse(ticket_interval), asset_text)),
            "Initial V1 booking must not expose or depend on attestation or assignment authority")
    return asset_path


def load_packaged_tests(loader, module, root, selector=""):
    name = f"telephony.tests.{module}"
    expected_path = root / "tests" / f"{module}.py"
    spec = find_spec(name)
    require(expected_path.is_file() and spec is not None and spec.origin is not None
            and Path(spec.origin).resolve() == expected_path.resolve(),
            f"Regression must resolve to packaged source: {name}")
    suite = loader.loadTestsFromName(name + selector)
    require(not loader.errors, f"Failed to load {name}{selector}: {loader.errors}")
    return suite


def run_regressions(root):
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for module, class_counts in REGRESSION_MODULES.items():
        selected = load_packaged_tests(loader, module, root)
        expected = {f"telephony.tests.{module}.{cls}": count for cls, count in class_counts.items()}
        observed = Counter(
            f"{type(case).__module__}.{type(case).__qualname__}"
            for group in selected for case in group
        )
        require(observed == expected, f"{module}: expected {expected}, found {dict(observed)}")
        require(selected.countTestCases() == sum(class_counts.values()), f"{module}: count mismatch")
        suite.addTests(selected)
        print(f"PHASE2_TIME_BOOKING_REGRESSION_MODULE={module} COUNT={selected.countTestCases()}", flush=True)

    for method in BOOKING_POST_CASES:
        selected = load_packaged_tests(loader, "test_time_booking_post", root, f".TestBookingPost.{method}")
        expected_id = f"telephony.tests.test_time_booking_post.TestBookingPost.{method}"
        require([case.id() for case in selected] == [expected_id], f"Wrong selection for {expected_id}")
        suite.addTests(selected)
        print(f"PHASE2_TIME_BOOKING_REGRESSION_CASE={expected_id} COUNT=1", flush=True)

    require(suite.countTestCases() == 65, "Expected exactly 65 discovered regressions")
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=1).run(suite)
    require(result.testsRun == 65, "Expected exactly 65 executed regressions")
    require(result.wasSuccessful(), "Time Booking regressions failed")
    require(not result.skipped, "Skipped regressions are forbidden")
    require(not result.expectedFailures, "Expected failures are forbidden")
    require(not result.unexpectedSuccesses, "Unexpected successes are forbidden")
    print("PHASE2_TIME_BOOKING_REGRESSION_TEST_COUNT=65")


asset_path = check_packaged_source(ROOT)
subprocess.run(["node", "--check", str(asset_path)], check=True)
print("PHASE2_TIME_BOOKING_PACKAGED_SOURCE_CONTRACT=PASS", flush=True)
run_regressions(ROOT)
print("PHASE2_TIME_BOOKING_SEMANTIC_VALIDATION=PASS")
PY
