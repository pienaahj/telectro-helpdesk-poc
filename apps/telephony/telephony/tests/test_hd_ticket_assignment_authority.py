"""Focused contracts for the HD Ticket assignment mutation boundaries."""

from contextlib import ExitStack
from unittest import TestCase
from unittest.mock import Mock, call, patch

import frappe
from frappe.automation.doctype.assignment_rule import assignment_rule
from frappe.desk.doctype.todo.todo import ToDo
from frappe.utils.background_jobs import execute_job
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from telephony import telectro_assign_sync as sync
from telephony.monkey_patches import hd_ticket_assignment as lifecycle
from telephony.overrides import assign_to, hd_ticket_todo as guard


class TestAssignmentMutationBoundary(TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.events = []
        self.existing = frappe._dict(reference_type="HD Ticket", reference_name="1000",
                                     status="Open", allocated_to="assigned@example.invalid")
        self.proposed = object.__new__(guard.HDTicketToDo)
        self.proposed.__dict__.update(self.existing, name="todo", doctype="ToDo")
        self.db = self.stack.enter_context(patch.object(frappe, "db", Mock()))
        self.db.get_value.side_effect = self._get_value

    def _get_value(self, doctype, name, fields, **kwargs):
        self.events.append((doctype, kwargs["for_update"]))
        return name if doctype == "HD Ticket" else self.existing

    def test_new_ticket_validation_skips_todo_range_read(self):
        doc = frappe._dict(name=1000, status="Open", is_new=lambda: True, _assign="[]")
        with (
            patch.object(sync, "_validate_site_group_and_leaf"),
            patch.object(sync, "_open_todos") as open_todos,
        ):
            sync.dedupe_assign_field(doc)
        open_todos.assert_not_called()

    def test_rest_dispatch_prepares_parent_before_framework_child_lock(self):
        with patch.object(frappe, "get_doc") as get_doc:
            for path in ("/api/resource/ToDo/todo", "/api/v2/document/ToDo/todo"):
                with self.subTest(path=path):
                    self.events.clear()
                    request = Request(EnvironBuilder(path=path, method="PUT").get_environ())
                    with (
                        patch.object(frappe.local, "request", request, create=True),
                        patch.object(frappe, "form_dict", frappe._dict()),
                        patch.object(frappe, "session", frappe._dict(user="assigned@example.invalid")),
                    ):
                        guard.prepare_rest_todo_update()
                    self.assertEqual(self.events, [("ToDo", False), ("HD Ticket", True), ("ToDo", True)])
            self.assertEqual(get_doc.return_value.check_permission.call_args_list, [call("write"), call("write")])

    def test_normal_save_locks_parent_before_child_and_allows_open_retirement(self):
        self.proposed.status = "Cancelled"
        with patch.object(ToDo, "check_if_latest") as native:
            guard.HDTicketToDo.check_if_latest(self.proposed)
        self.assertEqual(self.events, [("ToDo", False), ("HD Ticket", True), ("ToDo", True)])
        native.assert_called_once()

    def test_historical_save_edits_reactivation_and_delete_are_rejected(self):
        for status in ("Closed", "Cancelled"):
            with self.subTest(status=status):
                self.existing.status = status
                self.proposed.status = "Open"
                with (
                    patch.object(ToDo, "check_if_latest") as native,
                    self.assertRaisesRegex(frappe.ValidationError, "past assignment"),
                ):
                    guard.HDTicketToDo.check_if_latest(self.proposed)
                native.assert_not_called()
                self.proposed.status = status
                self.proposed.description = "change"
                with self.assertRaisesRegex(frappe.ValidationError, "change its history"):
                    guard._lock_existing("todo", self.proposed)
                with self.assertRaisesRegex(frappe.ValidationError, "instead of deleting"):
                    guard.reject_assignment_delete("ToDo", "todo")

    def test_relink_both_directions_is_rejected_before_parent_lock(self):
        with self.assertRaisesRegex(frappe.ValidationError, "relinked"):
            guard._lock_existing("todo", frappe._dict(reference_type="Task", reference_name="TASK"))
        self.existing.reference_type = "Task"
        self.events.clear()
        with self.assertRaisesRegex(frappe.ValidationError, "relinked"):
            guard._lock_existing("todo", self.proposed)
        self.assertEqual(self.events, [("ToDo", False)])

    def test_non_ticket_todo_and_native_delete_are_delegated(self):
        self.existing.reference_type = "Task"
        self.proposed.reference_type = "Task"
        with patch.object(ToDo, "check_if_latest") as native:
            guard.HDTicketToDo.check_if_latest(self.proposed)
        native.assert_called_once()
        guard.reject_assignment_delete("ToDo", ["todo"])
        self.assertEqual(self.events, [("ToDo", False), ("ToDo", False)])

    def test_linked_insert_locks_parent_even_if_historical(self):
        self.db.get_value.side_effect = None
        self.db.get_value.return_value = "Open"
        lifecycle.lock_assignment_parent_before_insert(
            frappe._dict(reference_type="HD Ticket", reference_name="1000", status="Closed"),
        )
        self.db.get_value.assert_called_once_with("HD Ticket", "1000", "status", for_update=True)

    @staticmethod
    def _raise_validation(message):
        raise frappe.ValidationError(message)

    def test_desk_rechecks_owner_after_intervening_claim(self):
        snapshot = frappe._dict(creation="original", _assign="[]", custom_fulfilment_party="Telectro")
        current = frappe._dict(snapshot, _assign='["winner@example.invalid"]')

        def get_doc(doctype, name, *, for_update=False):
            self.events.append((doctype, for_update))
            return current if for_update else snapshot

        def open_todos(name):
            self.events.append(("ToDo", True))
            return [frappe._dict(allocated_to="winner@example.invalid")]

        d = {"doctype": "HD Ticket", "name": "1000", "assign_to": ["assigned@example.invalid"]}
        with (
            patch.object(frappe, "session", frappe._dict(user="assigned@example.invalid")),
            patch.object(frappe, "_", side_effect=lambda value: value),
            patch.object(frappe, "throw", side_effect=lambda message: self._raise_validation(message)),
            patch.object(frappe, "get_doc", side_effect=get_doc),
            patch.object(assign_to, "_open_todos", side_effect=open_todos),
            patch("telephony.managed_ticket_promotion.promoted_pending", return_value=None),
            self.assertRaisesRegex(frappe.ValidationError, "already has an accountable owner"),
        ):
            assign_to._block_if_needed(d, "assignment")
        self.assertEqual(self.events, [("HD Ticket", False), ("HD Ticket", True), ("ToDo", True)])


class TestAssignmentDispatch(TestCase):
    def assignment_authority(self):
        stack = self.enterContext(ExitStack())
        actor = "coordinator@example.invalid"
        session = stack.enter_context(patch.object(frappe, "session", frappe._dict(user=actor)))
        db = stack.enter_context(patch.object(frappe, "db", Mock()))
        db.get_value.return_value = (1, "System User")
        roles = stack.enter_context(patch(
            "telephony.customer_communication_privacy.current_roles",
            return_value={"TELECTRO-POC Role - Coordinator Ops"},
        ))
        promoted = stack.enter_context(patch(
            "telephony.managed_ticket_promotion.promoted_pending", return_value=None,
        ))
        docs = {}

        def get_ticket(doctype, name, *, for_update=False):
            if name not in docs:
                docs[name] = frappe._dict(
                    name=name, creation="2026-12-15 09:00:00", status="Open",
                    custom_fulfilment_party="Telectro", _assign="[]",
                    has_permission=Mock(return_value=True),
                )
            return docs[name]

        get_doc = stack.enter_context(patch.object(frappe, "get_doc", side_effect=get_ticket))
        todos = stack.enter_context(patch.object(assign_to, "_open_todos", return_value=[]))
        apply = stack.enter_context(patch.object(lifecycle, "_apply_ticket_rules"))
        enqueue = stack.enter_context(patch.object(frappe, "enqueue"))
        return frappe._dict(actor=actor, session=session, db=db, roles=roles, promoted=promoted,
                            docs=docs, get_doc=get_doc, todos=todos, apply=apply, enqueue=enqueue)

    def test_inline_bulk_locks_ticket_ids_in_canonical_order(self):
        f = self.assignment_authority()
        lifecycle._bulk_ticket_assignments(["50", "1000", "20", "20"])
        expected = ["20", "50", "1000"]
        self.assertEqual([args[1] for args, kwargs in f.get_doc.call_args_list if kwargs.get("for_update")], expected)
        self.assertEqual(f.apply.call_args_list, [call(f.docs[name], name) for name in expected])
        f.db.get_value.assert_called_once_with("User", f.actor, ["enabled", "user_type"], for_update=True)
        f.roles.assert_called_once_with(f.actor, for_update=True)
        f.enqueue.assert_not_called()

        for denial in ("write", "owned", "managed", "partner", "terminal", "external", "mixed", "technician"):
            with self.subTest(denial=denial):
                f.docs.clear()
                f.apply.reset_mock()
                denied = f.get_doc("HD Ticket", "50")
                f.promoted.side_effect = lambda name: "pending" if (denial == "managed" and name == "50") else None
                f.todos.side_effect = lambda name: [
                    frappe._dict(allocated_to="owner@example.invalid")
                ] if denial == "owned" and name == "50" else []
                f.roles.return_value = {"TELECTRO-POC Role - Coordinator Ops"}
                if denial == "write":
                    denied.has_permission.return_value = False
                elif denial == "partner":
                    denied.custom_fulfilment_party = "Partner"
                elif denial == "terminal":
                    denied.status = "Resolved"
                elif denial == "external":
                    f.roles.return_value = {"Customer"}
                elif denial == "mixed":
                    f.roles.return_value.add("TELECTRO-POC Role - Partner")
                elif denial == "technician":
                    f.roles.return_value = {"TELECTRO-POC Role - Tech"}
                with self.assertRaises(frappe.PermissionError):
                    lifecycle._bulk_ticket_assignments(["20", "50"])
                f.apply.assert_not_called()
                f.enqueue.assert_not_called()

    def test_non_ticket_bulk_delegates_to_native(self):
        with patch.object(assignment_rule, "bulk_apply", return_value="native") as native:
            self.assertEqual(lifecycle.bulk_apply("Task", '["T-1"]'), "native")
        native.assert_called_once_with("Task", '["T-1"]')

    def test_queued_method_is_resolved_before_before_job_on_cold_worker(self):
        f = self.assignment_authority()
        events = []

        def resolve(path):
            events.append("resolve")
            self.assertEqual(path, "telephony.monkey_patches.hd_ticket_assignment.apply_queued_ticket_assignment")
            return lifecycle.apply_queued_ticket_assignment

        def install():
            events.append("install")

        names = [str(i) for i in range(1, 7)]
        f.get_doc("HD Ticket", "6").has_permission.return_value = False
        with self.assertRaises(frappe.PermissionError):
            lifecycle._bulk_ticket_assignments(names)
        f.enqueue.assert_not_called()
        f.apply.assert_not_called()
        f.docs["6"].has_permission.return_value = True

        with (
            patch.object(frappe, "get_attr", side_effect=resolve),
            patch.object(frappe, "get_hooks", side_effect=lambda name: [install] if name == "before_job" else []),
            patch.object(lifecycle, "install", side_effect=install),
        ):
            lifecycle._bulk_ticket_assignments(names)
            self.assertEqual(f.enqueue.call_count, 6)
            path, = f.enqueue.call_args_list[0].args
            payload = dict(f.enqueue.call_args_list[0].kwargs)
            self.assertTrue(payload.pop("enqueue_after_commit"))
            self.assertEqual(payload, {"name": "1", "actor": f.actor, "creation": f.docs["1"].creation})
            f.apply.side_effect = lambda doc, name: events.append(("contained", name))
            execute_job(frappe.local.site, path, None, "synthetic-job",
                        payload, is_async=False)
        self.assertEqual(events, ["resolve", "install", "install", ("contained", "1")])
        f.apply.assert_called_once_with(f.docs["1"], "1")

        for denial in ("revoked", "disabled", "wrong actor", "owned", "recreated", "old payload"):
            with self.subTest(denial=denial), patch.object(lifecycle, "install"):
                f.apply.reset_mock()
                f.session.user = "Administrator" if denial == "wrong actor" else f.actor
                f.db.get_value.return_value = (0 if denial == "disabled" else 1, "System User")
                f.roles.return_value = set() if denial == "revoked" else {"TELECTRO-POC Role - Coordinator Ops"}
                f.docs["1"].creation = "2026-12-15 10:00:00" if denial == "recreated" else payload["creation"]
                f.todos.return_value = [frappe._dict(allocated_to="owner@example.invalid")] if denial == "owned" else []
                kwargs = {"name": "1"} if denial == "old payload" else payload
                with self.assertRaises(frappe.PermissionError):
                    lifecycle.apply_queued_ticket_assignment(**kwargs)
                f.apply.assert_not_called()

    def test_cold_worker_rejects_legacy_hd_ticket_callable_before_it_can_run(self):
        legacy = "frappe.automation.doctype.assignment_rule.assignment_rule.apply"
        native = Mock()
        with (
            patch.object(frappe, "get_attr", return_value=native) as resolve,
            patch.object(frappe, "get_hooks", side_effect=lambda name: [
                lifecycle.reject_legacy_ticket_assignment_job
            ] if name == "before_job" else []),
            patch.object(frappe, "db", Mock()),
        ):
            with self.assertRaisesRegex(frappe.ValidationError, "Resubmit"):
                execute_job(frappe.local.site, legacy, None, "legacy-job",
                            {"doctype": "HD Ticket", "name": "1000"}, is_async=False)
            resolve.assert_called_once_with(legacy)
            native.assert_not_called()
            execute_job(frappe.local.site, legacy, None, "native-task-job",
                        {"doctype": "Task", "name": "TASK"}, is_async=False)
            native.assert_called_once_with(doctype="Task", name="TASK")

    def test_due_date_save_rechecks_locked_open_status_after_retirement(self):
        doc = frappe._dict(name="1000", doctype="HD Ticket", due_date="2026-12-15",
                           meta=Mock(), has_value_changed=Mock(return_value=True))
        retired = frappe._dict(name="retired", status="Cancelled", flags=frappe._dict(), save=Mock())
        live = frappe._dict(name="live", status="Open", flags=frappe._dict(), save=Mock())
        with (
            patch.object(frappe, "flags", frappe._dict()),
            patch.object(frappe, "_", side_effect=lambda value: value),
            patch.object(lifecycle, "_lock_ticket", return_value="Open") as lock,
            patch.object(assignment_rule, "get_doctype_map", return_value=[{"name": "rule"}]),
            patch.object(frappe, "get_cached_doc", return_value=frappe._dict(due_date_based_on="due_date")),
            patch.object(lifecycle, "_open_assignments", return_value=[retired, live]) as open_todos,
            patch.object(frappe, "get_doc", side_effect=[retired, live]) as get_doc,
        ):
            lifecycle._update_ticket_due_date(doc)
        lock.assert_called_once_with("1000")
        open_todos.assert_called_once_with("1000", "name", assignment_rule="rule")
        self.assertEqual(get_doc.call_args_list, [call("ToDo", "retired", for_update=True),
                                                 call("ToDo", "live", for_update=True)])
        retired.save.assert_not_called()
        live.save.assert_called_once_with(ignore_permissions=True)
        self.assertEqual(live.date, doc.due_date)
