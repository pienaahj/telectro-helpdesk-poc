"""Isolated claim/release/handoff capture and rollback tests."""

import ast
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, call, patch

from telephony.tests.test_task_notification_claim_capture import isolate_claim_retirement


class TestClaimHistoryIntegration(unittest.TestCase):
    def setUp(self):
        self.retire = Mock()
        isolate_claim_retirement(self, self.retire)
        source = Path(__file__).resolve().parents[1] / "telectro_claim.py"
        tree = ast.parse(source.read_text())
        wanted = {"_assignment_history_capture_enabled", "_atomic_claim", "telectro_claim_ticket",
                  "_normalize_to_pool", "telectro_release_ticket", "telectro_handoff_ticket", "_handoff"}
        functions = []
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in wanted:
                node.decorator_list = []
                functions.append(node)
        module = ast.fix_missing_locations(ast.Module(body=functions, type_ignores=[]))
        self.ns = {"json": json, "now_datetime": lambda: "2026-11-17 12:00:00"}
        exec(compile(module, str(source), "exec"), self.ns)
        self.f = types.ModuleType("frappe")
        self.f.conf = {"telectro_assignment_history_capture": 1}
        self.f.session = types.SimpleNamespace(user="tech")
        self.f.db = types.SimpleNamespace(
            table_exists=Mock(return_value=True), sql=Mock(side_effect=self.sql),
            get_value=Mock(side_effect=self.get_value), exists=Mock(return_value=True),
            commit=Mock(), rollback=Mock(), set_value=Mock(),
        )
        self.f.get_doc = Mock(return_value=types.SimpleNamespace(status="Open", get=lambda k: "Telectro" if k == "custom_fulfilment_party" else "subject"))
        self.f.utils = types.SimpleNamespace(now_datetime=lambda: "2026-11-17 12:00:00")
        p = patch.dict(sys.modules, {"frappe": self.f, "frappe.utils": self.f.utils})
        p.start(); self.addCleanup(p.stop)
        self.ns["frappe"] = self.f
        self.normalize_to_pool = self.ns["_normalize_to_pool"]
        self.ns.update(
            _claim_with_assignment_capture=Mock(return_value={"ok": 1, "ticket": "T", "assigned_to": "tech"}),
            _lock_claim_pending=Mock(return_value=True),
            _require_claim_authorization=Mock(return_value={"agent_group": "team", "privileged": False}),
            _normalize_assignment=Mock(return_value="COMMENT-1"),
            _normalize_to_pool=Mock(return_value="COMMENT-2"),
            _first_assignee=lambda raw: "tech" if raw == '["tech"]' else None,
            _history_active_episode=Mock(return_value="EP-1"),
            _record_assignment_start=Mock(), _record_assignment_end=Mock(),
            capture_verified_task_ownership_transition=Mock(),
            _is_operational_intervention_user=Mock(return_value=True),
            _insert_handoff_audit_log=Mock(), _notify_controlled_handoff_receiver=Mock(),
        )
        history = types.ModuleType("telephony.time_booking_assignment_history")
        history._lock_ticket = Mock()
        p2 = patch.dict(sys.modules, {"telephony.time_booking_assignment_history": history})
        p2.start(); self.addCleanup(p2.stop)
        unmanaged = patch.dict(sys.modules, {
            "telephony.managed_ticket_promotion": types.SimpleNamespace(promoted_pending=lambda ticket: None),
        })
        unmanaged.start()
        self.addCleanup(unmanaged.stop)
        self.lock = history._lock_ticket
        self.assign = '["tech"]'
        self.claimed = True

    def sql(self, query, *args, **kwargs):
        if "ROW_COUNT" in query:
            return [[1 if self.claimed else 0]]
        return []

    def get_value(self, doctype, name, field, **kwargs):
        if doctype == "User":
            return types.SimpleNamespace(name=name, enabled=1)
        return self.assign

    def test_gate_is_off_by_default_and_requires_schema_when_enabled(self):
        self.f.conf.clear()
        self.assertFalse(self.ns["_assignment_history_capture_enabled"]())
        self.f.db.table_exists.assert_not_called()
        self.f.conf["telectro_assignment_history_capture"] = 1
        self.f.db.table_exists.return_value = False
        with self.assertRaises(RuntimeError): self.ns["_assignment_history_capture_enabled"]()

    def test_claim_delegates_to_transactional_capture_path(self):
        self.assertEqual(self.ns["telectro_claim_ticket"]("T")["ok"], 1)
        self.ns["_claim_with_assignment_capture"].assert_called_once_with("T")
        self.ns["_record_assignment_start"].assert_not_called()
        self.f.db.commit.assert_not_called()

    def test_capture_disabled_contested_claim_does_not_write_history(self):
        self.f.conf.clear()
        self.claimed = False
        self.ns["telectro_claim_ticket"]("T")
        self.ns["_record_assignment_start"].assert_not_called()
        self.f.db.commit.assert_not_called()

    def test_capture_path_failure_propagates_without_legacy_commit(self):
        self.ns["_claim_with_assignment_capture"].side_effect = RuntimeError("history")
        with self.assertRaises(RuntimeError):
            self.ns["telectro_claim_ticket"]("T")
        self.f.db.commit.assert_not_called()

    def test_release_ends_exact_episode(self):
        self.ns["telectro_release_ticket"]("T", "done")
        self.lock.assert_called_once_with("T")
        self.f.db.get_value.assert_called_once_with("HD Ticket", "T", "_assign", for_update=True)
        self.ns["_normalize_to_pool"].assert_called_once_with(
            "T", note="Release: tech -> Pool | Reason: done", retire_for_release=True)
        self.ns["_record_assignment_end"].assert_called_once_with(
            "T", "tech", "EP-1", "tech", "Release", "done", "COMMENT-2", "2026-11-17 12:00:00")
        self.f.db.commit.assert_called_once()

    def test_release_capture_failure_rolls_back(self):
        self.ns["_record_assignment_end"].side_effect = RuntimeError("history")
        with self.assertRaises(RuntimeError): self.ns["telectro_release_ticket"]("T", "done")
        self.f.db.rollback.assert_called_once(); self.f.db.commit.assert_not_called()

    def test_release_retires_only_open_todos_for_one_ticket(self):
        self.normalize_to_pool("T", retire_for_release=True)

        self.assertEqual(self.f.db.set_value.call_args_list, [
            call("ToDo", {
                "reference_type": "HD Ticket",
                "reference_name": "T",
                "status": "Open",
            }, "status", "Cancelled", update_modified=False),
            call("HD Ticket", "T", {"_assign": "[]", "custom_contextual_assignment_hold": 1}),
        ])

    def test_shared_pool_normalization_keeps_closed_status_and_preserves_hold(self):
        self.normalize_to_pool("T")

        self.assertEqual(self.f.db.set_value.call_args_list, [
            call("ToDo", {"reference_type": "HD Ticket", "reference_name": "T", "status": "Open"},
                 "status", "Closed", update_modified=False),
            call("HD Ticket", "T", "_assign", "[]", update_modified=False),
        ])

    def test_waiting_release_authorizes_against_current_owner_in_both_modes(self):
        for history_enabled in (0, 1):
            with self.subTest(history_enabled=history_enabled):
                self.f.conf["telectro_assignment_history_capture"] = history_enabled
                # The regular snapshot still belongs to tech. The current read
                # after a competing allocation belongs to someone else.
                self.f.db.get_value.side_effect = (
                    lambda *args, for_update=False: '["other"]' if for_update else '["tech"]'
                )
                self.ns["_first_assignee"] = lambda raw: json.loads(raw)[0]

                result = self.ns["telectro_release_ticket"]("T", "done")

                self.assertEqual(result["reason"], "not_owner")
                self.assertEqual(result["from"], "other")
                self.ns["_normalize_to_pool"].assert_not_called()
                self.f.db.commit.assert_not_called()

    def test_release_audit_failure_rolls_back_without_history_capture(self):
        self.f.conf.clear()
        self.ns["_normalize_to_pool"].side_effect = RuntimeError("audit")

        with self.assertRaisesRegex(RuntimeError, "audit"):
            self.ns["telectro_release_ticket"]("T", "done")

        self.f.db.get_value.assert_called_once_with("HD Ticket", "T", "_assign", for_update=True)
        self.f.db.rollback.assert_called_once()
        self.f.db.commit.assert_not_called()

    def test_held_release_pool_accepts_claim_and_controlled_handoff(self):
        self.f.conf.clear()
        self.ns["_normalize_to_pool"] = self.normalize_to_pool
        comment = Mock(name="release_comment")
        comment.name = "RELEASE"
        self.f.get_doc.side_effect = [
            comment, types.SimpleNamespace(status="Open", get=lambda key: "Telectro"),
        ]
        saved_ticket = {}

        def set_value(doctype, name, fields, *args, **kwargs):
            if doctype == "HD Ticket":
                saved_ticket.update(fields)
                self.assign = fields["_assign"]

        def claim_sql(query, args=None, **kwargs):
            if query.lstrip().startswith("UPDATE"):
                self.assertEqual(saved_ticket, {
                    "_assign": "[]", "custom_contextual_assignment_hold": 1,
                })
                self.assign = args[0]
            return self.sql(query, args, **kwargs)

        self.f.db.set_value.side_effect = set_value
        self.f.db.sql.side_effect = claim_sql

        self.assertEqual(self.ns["telectro_release_ticket"]("T", "done")["ok"], 1)
        self.assertEqual(self.ns["telectro_claim_ticket"]("T")["ok"], 1)
        self.ns["_normalize_assignment"].assert_called_once_with("T", "tech", note="Claim")
        self.retire.assert_called_once_with("T")

        # Exercise the other authorized allocation from the same held Pool state.
        self.assign = saved_ticket["_assign"]
        self.ns["_normalize_assignment"].reset_mock()
        self.assertEqual(self.ns["telectro_handoff_ticket"]("T", "other", "allocate")["ok"], 1)
        self.assertEqual(self.ns["_normalize_assignment"].call_args.args, ("T", "other"))
        self.assertEqual(saved_ticket["custom_contextual_assignment_hold"], 1)
        self.assertEqual(self.f.db.set_value.call_count, 2)

    def test_handoff_ends_and_starts_at_same_timestamp(self):
        self.ns["telectro_handoff_ticket"]("T", "other", "transfer")
        self.lock.assert_called_once_with("T")
        self.ns["_record_assignment_end"].assert_called_once_with(
            "T", "tech", "EP-1", "tech", "Controlled Handoff", "transfer", "COMMENT-1", "2026-11-17 12:00:00")
        self.ns["_record_assignment_start"].assert_called_once_with(
            "T", "other", "tech", "Controlled Handoff", "transfer", "COMMENT-1", "2026-11-17 12:00:00")
        self.f.db.commit.assert_called_once()

    def test_handoff_start_or_notification_failure_rolls_back(self):
        for name in ("_record_assignment_start", "_notify_controlled_handoff_receiver"):
            with self.subTest(name=name):
                self.ns[name].side_effect = RuntimeError("failure")
                with self.assertRaises(RuntimeError): self.ns["telectro_handoff_ticket"]("T", "other", "transfer")
                self.f.db.rollback.assert_called()
                self.f.db.commit.assert_not_called()
                self.ns[name].side_effect = None
                self.f.db.rollback.reset_mock()

    def test_disabled_capture_keeps_existing_transition_commit(self):
        self.f.conf.clear()
        self.ns["telectro_claim_ticket"]("T")
        self.ns["telectro_release_ticket"]("T", "done")
        self.ns["telectro_handoff_ticket"]("T", "other", "transfer")
        self.lock.assert_not_called()
        self.ns["_record_assignment_start"].assert_not_called()
        self.ns["_record_assignment_end"].assert_not_called()
        self.assertEqual(self.f.db.commit.call_count, 3)


if __name__ == "__main__": unittest.main()
