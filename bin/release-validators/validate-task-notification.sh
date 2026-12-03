#!/usr/bin/env bash

set -euo pipefail

cd /home/frappe/frappe-bench

./env/bin/python -B <<'PY'
import ast
import json
import sys
import unittest

from pathlib import Path


ROOT = Path("apps/telephony/telephony")
TESTS = ROOT / "tests"


def require(condition, message):
    if not condition:
        raise SystemExit(
            "TASK_NOTIFICATION_VALIDATION_ERROR: " + message
        )


def load_function(filename, name):
    path = ROOT / filename
    require(path.is_file(), f"Missing implementation: {path}")

    tree = ast.parse(path.read_text())

    matches = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == name
    ]

    require(
        len(matches) == 1,
        f"Expected exactly one function: {filename}:{name}",
    )

    return matches[0]


def dotted(node):
    if isinstance(node, ast.Name):
        return node.id

    if isinstance(node, ast.Attribute):
        return dotted(node.value) + "." + node.attr

    return ""


def calls(node, target):
    return [
        item
        for item in ast.walk(node)
        if isinstance(item, ast.Call)
        and dotted(item.func) == target
    ]


def one_call(node, target):
    matches = calls(node, target)
    require(len(matches) == 1, f"{node.name}: expected one {target} call")
    return matches[0]


def run_regressions(suite, expected_count):
    require(suite.countTestCases() == expected_count, "Suite total mismatch")
    result = unittest.TextTestRunner(
        stream=sys.stdout,
        verbosity=1,
    ).run(suite)
    require(result.testsRun == expected_count, "Incorrect executed test count")
    require(result.wasSuccessful(), "Regression failures")
    require(not result.skipped, "Skipped regressions are forbidden")
    require(not result.expectedFailures, "Expected failures are forbidden")
    require(not result.unexpectedSuccesses, "Unexpected successes are forbidden")


print("=== Task Notification regression inventory ===")

expected_modules = {
    "capture_boundary": 6,
    "claim_authorization": 22,
    "claim_boundary": 4,
    "claim_capture": 7,
    "claim_event_identity": 3,
    "claim_schema_guard": 5,
    "duplicate_identity": 6,
    "event_identity": 7,
    "intent_schema": 6,
    "locking_read": 4,
    "outbox": 6,
    "policy": 9,
    "stale_duplicate": 5,
    "transition": 14,
}

require(len(expected_modules) == 14, "Incorrect module inventory")
require(sum(expected_modules.values()) == 104, "Incorrect test total")

loader = unittest.TestLoader()
suite = unittest.TestSuite()

for name, expected_count in expected_modules.items():
    module_path = TESTS / f"test_task_notification_{name}.py"

    require(
        module_path.is_file(),
        f"Missing regression module: {module_path}",
    )

    loaded = loader.loadTestsFromName(
        f"telephony.tests.test_task_notification_{name}"
    )

    require(not loader.errors, f"Test loading failed: {name}")

    count = loaded.countTestCases()

    require(
        count == expected_count,
        f"{name}: expected {expected_count}, found {count}",
    )

    print(f"TASK_NOTIFICATION_MODULE={name} COUNT={count}")

    suite.addTests(loaded)

print()
print("=== Execute Task Notification regressions ===")
run_regressions(suite, 104)

print("TASK_NOTIFICATION_REGRESSION_MODULES=14")
print("TASK_NOTIFICATION_REGRESSION_TEST_COUNT=104")
print("TASK_NOTIFICATION_PYTHON_REGRESSIONS=PASS")


print()
print("=== Claim recorder integration regressions ===")

recorder_targets = {
    "test_claim_capture_recorder_integration.TestClaimCaptureRecorderIntegration": 19,
    (
        "test_claim_assignment_history_integration.TestClaimHistoryIntegration."
        "test_gate_is_off_by_default_and_requires_schema_when_enabled"
    ): 1,
}
recorder_suite = unittest.TestSuite()
for target, expected_count in recorder_targets.items():
    loaded = loader.loadTestsFromName(f"telephony.tests.{target}")
    require(not loader.errors, f"Test loading failed: {target}")
    count = loaded.countTestCases()
    require(count == expected_count, f"{target}: expected {expected_count}, found {count}")
    print(f"TASK_NOTIFICATION_CLAIM_RECORDER_TARGET={target} COUNT={count}")
    recorder_suite.addTests(loaded)

run_regressions(recorder_suite, 20)
print("TASK_NOTIFICATION_CLAIM_RECORDER_REGRESSION_TEST_COUNT=20")
print("TASK_NOTIFICATION_CLAIM_RECORDER_REGRESSIONS=PASS")


print()
print("=== Claim schema prerequisite ===")

claim = load_function(
    "telectro_claim.py",
    "telectro_claim_ticket",
)

def check_schema_guard(node):
    preliminary = [call for call in calls(node, "_require_claim_authorization") if not call.keywords]
    require(len(preliminary) == 1, f"{node.name}: expected one preliminary authorization check")
    schema = one_call(node, "frappe.db.table_exists")
    require(
        len(schema.args) == 1
        and isinstance(schema.args[0], ast.Constant)
        and schema.args[0].value == "TELECTRO Task Notification Intent",
        f"{node.name}: wrong schema prerequisite",
    )
    require(
        any(k.arg == "cached" and isinstance(k.value, ast.Constant)
            and k.value.value is False for k in schema.keywords),
        f"{node.name}: schema check must bypass cached table inventory",
    )
    require(preliminary[0].lineno < schema.lineno, f"{node.name}: schema check before authorization")
    require(
        any(isinstance(value, ast.Constant) and value.value == "notification_schema_unavailable"
            for value in ast.walk(node)),
        f"{node.name}: missing schema rejection response",
    )
    return schema


def check_current_authorization(node):
    locked = [call for call in calls(node, "_require_claim_authorization") if any(
        keyword.arg == "for_update" and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is True for keyword in call.keywords
    )]
    require(len(locked) == 1, f"{node.name}: expected one current authorization check")
    return locked[0]


def check_notification_arguments(capture, event_id):
    args = {keyword.arg: keyword.value for keyword in capture.keywords}
    require(isinstance(args.get("action"), ast.Constant) and args["action"].value == "claim",
            "Claim action identity changed")
    require(isinstance(args.get("transition_confirmed"), ast.Constant)
            and args["transition_confirmed"].value is True, "Confirmed transition contract changed")
    require(dotted(args.get("event_id")) == event_id, "Durable Claim event identity changed")


atomic_claim = load_function("telectro_claim.py", "_atomic_claim")
sql_calls = sorted(calls(atomic_claim, "frappe.db.sql"), key=lambda call: call.lineno)
require(len(sql_calls) == 2, "Expected only the conditional Claim UPDATE and ROW_COUNT query")
update, row_count = sql_calls
require(all(call.args and isinstance(call.args[0], ast.Constant)
            and isinstance(call.args[0].value, str) for call in sql_calls),
        "Claim SQL must be inspectable")
sql = " ".join(update.args[0].value.split())
expected_update = " ".join((
    "UPDATE `tabHD Ticket` SET `_assign` = %s WHERE `name` = %s",
    "AND `status` = 'Open'",
    "AND `custom_fulfilment_party` = 'Telectro'",
    "AND `agent_group` = %s",
    "AND ( IFNULL(`_assign`, '') = '' OR `_assign` = '[]' )",
    "AND NOT EXISTS ( SELECT 1 FROM `tabToDo` AS claim_todo "
    "WHERE claim_todo.reference_type = 'HD Ticket' AND claim_todo.reference_name = "
    "CAST(`tabHD Ticket`.`name` AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
    "AND claim_todo.status = 'Open' )",
    "AND ( %s = 1 OR EXISTS ( SELECT 1 FROM `tabHD Team Member` AS claim_member "
    "WHERE claim_member.parent = `tabHD Ticket`.`agent_group` "
    "AND claim_member.parenttype = 'HD Team' AND claim_member.user = %s ) )",
))
require(sql == expected_update, "Claim must atomically update only an authorized true-pool Ticket")

readback = one_call(atomic_claim, "frappe.db.get_value")
require(row_count.args[0].value.strip().upper() == "SELECT ROW_COUNT()"
        and update.lineno < row_count.lineno < readback.lineno,
        "Claim must read ROW_COUNT before ownership readback")
require(not calls(atomic_claim, "frappe.db.commit"), "Shared Claim mutation must not commit")

legacy_schema = check_schema_guard(claim)
legacy_authorization = check_current_authorization(claim)
legacy_update = one_call(claim, "_atomic_claim")
legacy_normalize = one_call(claim, "_normalize_assignment")
legacy_capture = one_call(claim, "capture_verified_task_ownership_transition")
legacy_commit = one_call(claim, "frappe.db.commit")
capture_gate = one_call(claim, "_assignment_history_capture_enabled")
delegate = one_call(claim, "_claim_with_assignment_capture")
require(
    capture_gate.lineno < delegate.lineno < legacy_schema.lineno < legacy_authorization.lineno < legacy_update.lineno
    < legacy_normalize.lineno < legacy_capture.lineno < legacy_commit.lineno,
    "Legacy Claim schema/update/normalization/capture/commit order changed",
)
check_notification_arguments(legacy_capture, "claim_event_id")

recorded_claim = load_function("telectro_claim.py", "_claim_with_assignment_capture")
callbacks = {node.name: node for node in ast.walk(recorded_claim)
             if isinstance(node, ast.FunctionDef)}
require({"authorize", "claim_transition"} <= callbacks.keys(), "Claim recorder callbacks missing")
recorded_schema = check_schema_guard(recorded_claim)
check_current_authorization(callbacks["authorize"])
transition = callbacks["claim_transition"]
recorded_update = one_call(recorded_claim, "_atomic_claim")
identity = one_call(transition, "_require_recipient_identity")
normalize = one_call(transition, "_normalize_assignment")
recorded_capture = one_call(recorded_claim, "capture_verified_task_ownership_transition")
require(recorded_update in calls(transition, "_atomic_claim")
        and recorded_capture in calls(transition, "capture_verified_task_ownership_transition")
        and identity.lineno < recorded_update.lineno < normalize.lineno < recorded_capture.lineno,
        "Recorder Claim identity/update/normalization/notification must run inside the transition")
check_notification_arguments(recorded_capture, "event_id")
require(any(k.arg == "comment_name" and dotted(k.value) == "event_id" for k in normalize.keywords),
        "Recorder Claim Comment must share the event identity")

scope = one_call(recorded_claim, "_assignment_capture_operation")
require(recorded_schema.lineno < scope.lineno,
        "Recorder Claim must check eligibility and notification schema before entering the locking scope")
recorder = one_call(recorded_claim, "_record_assignment_history")
commit = one_call(recorded_claim, "frappe.db.commit")
scope_nodes = [node for node in ast.walk(recorded_claim) if isinstance(node, ast.With)
               and any(item.context_expr is scope for item in node.items)]
require(len(scope_nodes) == 1 and recorder in ast.walk(scope_nodes[0])
        and scope_nodes[0].end_lineno < commit.lineno,
        "Recorder Claim must capture inside the authorized scope and commit after it exits")
require(any(k.arg == "authorize" and dotted(k.value) == "authorize" for k in scope.keywords),
        "Recorder Claim must provide its authorization callback")
recorder_args = {keyword.arg: keyword.value for keyword in recorder.keywords}
require(dotted(recorder_args.get("resolve_transition")) == "claim_transition"
        and dotted(recorder_args.get("event_id")) == "event_id",
        "Recorder must receive the Claim transition and the shared event identity")

print("TASK_NOTIFICATION_CLAIM_SCHEMA_GUARD=PASS")
print("TASK_NOTIFICATION_CLAIM_CAPTURE_INTEGRATION=PASS")


print()
print("=== Verified transition and outbox boundary ===")

transition = load_function(
    "task_notification_transition.py",
    "capture_verified_task_ownership_transition",
)

require(
    len(calls(transition, "should_notify_assignment")) == 1,
    "Ownership notification policy integration changed",
)

require(
    len(calls(
        transition,
        "outbox.capture_task_notification_intent_safely",
    )) == 1,
    "Safe outbox adapter integration changed",
)

safe = load_function(
    "task_notification_outbox.py",
    "capture_task_notification_intent_safely",
)

require(
    len(calls(safe, "frappe.db.savepoint")) == 1,
    "Missing notification savepoint",
)

require(
    len(calls(safe, "frappe.db.rollback")) == 1,
    "Missing notification rollback",
)

require(
    len(calls(safe, "capture_task_notification_intent")) == 1,
    "Missing durable intent capture",
)

require(
    not calls(safe, "frappe.db.commit"),
    "Safe outbox must not commit caller transaction",
)

require(
    not calls(safe, "frappe.sendmail"),
    "Safe capture must not send email",
)

require(
    not calls(safe, "frappe.enqueue"),
    "Safe capture must not schedule delivery",
)

intent = load_function(
    "task_notification_outbox.py",
    "capture_task_notification_intent",
)

require(
    len(calls(intent, "task_notification_event_key")) == 1,
    "Deterministic event identity missing",
)

require(
    not calls(intent, "frappe.db.commit"),
    "Intent creation must not own transaction",
)

print("TASK_NOTIFICATION_OUTBOX_TRANSACTION_BOUNDARY=PASS")


print()
print("=== Notification Intent DocType schema ===")

doctype_path = (
    ROOT
    / "ftelephony"
    / "doctype"
    / "telectro_task_notification_intent"
    / "telectro_task_notification_intent.json"
)

require(doctype_path.is_file(), "Notification Intent JSON missing")

doctype = json.loads(doctype_path.read_text())

require(
    doctype.get("name") == "TELECTRO Task Notification Intent",
    "Incorrect DocType identity",
)

require(
    doctype.get("module") == "FTelephony",
    "Incorrect DocType module",
)

require(
    doctype.get("autoname") == "field:event_key",
    "Incorrect event naming",
)

fields = {
    row["fieldname"]: row
    for row in doctype["fields"]
}

require(
    len(fields) == len(doctype["fields"]),
    "Duplicate DocType fieldnames",
)

require(
    fields.get("event_key", {}).get("unique") == 1,
    "Event key must be unique",
)

for fieldname in (
    "ticket",
    "action",
    "event_id",
    "recipient",
    "status",
    "attempt_count",
):
    require(fieldname in fields, f"Missing field: {fieldname}")

controller = doctype_path.with_suffix(".py")
require(controller.is_file(), "Notification Intent controller missing")

print("TASK_NOTIFICATION_INTENT_SCHEMA=PASS")


print()
print("=== FTelephony module registration ===")

modules = ROOT / "modules.txt"

require(modules.is_file(), "Telephony modules.txt missing")
require(
    "FTelephony" in modules.read_text().splitlines(),
    "FTelephony module not registered",
)

print("TASK_NOTIFICATION_MODULE_REGISTRATION=PASS")


print()
print("=== Task Notification final acceptance ===")
print("TASK_NOTIFICATION_SEMANTIC_VALIDATION=PASS")
PY
