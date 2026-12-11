"""Framework assignment containment with an in-memory ToDo store."""

from copy import deepcopy
from inspect import unwrap
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe
from frappe.automation.doctype.assignment_rule import assignment_rule
from frappe.desk.form import assign_to
from frappe.model import delete_doc as deletion

from telephony.monkey_patches import hd_ticket_assignment as lifecycle
from telephony.overrides import assign_to as desk_assign_to


class TestHDTicketAssignmentLifecycle(TestCase):
    def setUp(self):
        self.enterContext(patch.object(frappe, "flags", frappe._dict()))
        self.apps = self.enterContext(patch.object(frappe, "get_installed_apps", return_value=["frappe", "telephony"]))
        self.db = self.enterContext(patch.object(frappe, "db", Mock()))
        self.status = "Open"
        self.ticket = frappe._dict(doctype="HD Ticket", name="1000")
        self.rows = [
            self._row("closed", "Closed"), self._row("cancelled", "Cancelled"),
        ]
        self.history = self._history()
        self.db.get_value.side_effect = lambda *args, **kwargs: self.status
        self.db.get_values.side_effect = self._select
        self.db.set_value.side_effect = self._set_value
        self.enterContext(patch.object(frappe, "get_all", side_effect=self._select))
        self.enterContext(patch.object(frappe, "get_doc", side_effect=self._get_doc))
        self.enterContext(patch.object(assign_to, "get", return_value=[]))
        self.enterContext(patch.object(assign_to, "add", side_effect=self._add))
        for module, functions in (
            (assignment_rule, ("apply", "reopen_closed_assignment", "bulk_apply", "update_due_date")),
            (deletion, ("delete_doc",)),
            (assign_to, ("clear", "close_all_assignments")),
        ):
            for function in functions:
                self.enterContext(patch.object(module, function, unwrap(getattr(module, function))))
        self.original_clear = assign_to.clear
        self.native_set_status = self.enterContext(patch.object(assign_to, "set_status", side_effect=self._set_status))
        self.rule = Mock(name="rule")
        self.rule.name = "rule"
        self.rule.due_date_based_on = None
        self.rule.is_rule_not_applicable_today.return_value = False
        self.rule.apply_unassign.return_value = False
        self.rule.apply_assign.return_value = False
        self.rule.safe_eval.return_value = False
        self.enterContext(patch.object(assignment_rule, "get_doctype_map", return_value=[{"name": "rule"}]))
        self.enterContext(patch.object(frappe, "get_cached_doc", return_value=self.rule))
        self.enterContext(patch.object(frappe, "render_template", return_value="Assigned"))
        lifecycle.install()

    def _row(self, name, status, doctype="HD Ticket", user="tech"):
        return frappe._dict(name=name, status=status, reference_type=doctype, reference_name=self.ticket.name,
                            allocated_to=user, assignment_rule="rule", description=f"original {name}")

    def _history(self):
        return deepcopy([row for row in self.rows if row.name in ("closed", "cancelled")])

    def _select(self, doctype, filters=None, fields=None, *, pluck=None, **kwargs):
        self.assertEqual(doctype, "ToDo")
        matches = self.rows
        for field, expected in filters.items():
            if isinstance(expected, tuple):
                self.assertEqual(expected[0], "!=")
                matches = [row for row in matches if row[field] != expected[1]]
            else:
                matches = [row for row in matches if row[field] == expected]
        if pluck:
            return [row[pluck] for row in matches]
        return [frappe._dict(row) for row in matches]

    def _set_value(self, doctype, name, field, value, **kwargs):
        if doctype == "ToDo":
            filters = name if isinstance(name, dict) else {"name": name}
            for row in self.rows:
                if all(row[key] == expected for key, expected in filters.items()):
                    row[field] = value

    def _get_doc(self, doctype, name, **kwargs):
        if doctype != "ToDo":
            return SimpleNamespace(check_permission=Mock())
        row = next(row for row in self.rows if row.name == name)
        doc = SimpleNamespace(status=row.status)
        doc.save = lambda **kwargs: self._set_value("ToDo", name, "status", doc.status)
        return doc

    def _set_status(self, doctype, name, todo, user, status, ignore_permissions):
        self._set_value("ToDo", todo, "status", status)
        return []

    def _add(self, payload, **kwargs):
        self.rows.append(self._row("fresh", "Open", user=payload["assign_to"][0]))

    def _apply_rules(self):
        doc = SimpleNamespace(
            doctype=self.ticket.doctype, name=self.ticket.name,
            as_dict=lambda: self.ticket,
        )
        assignment_rule.apply(doc)

    def test_native_reactivation_cannot_adopt_historical_assignments(self):
        self.rows.append(self._row("live", "Open"))
        self._apply_rules()
        self.assertFalse(assignment_rule.reopen_closed_assignment(self.ticket))
        self.assertEqual(self._history(), self.history)
        self.assertEqual(self.rows[-1].status, "Open")
        self.rule.apply_unassign.assert_called_once()
        self.assertEqual([row.name for row in self.rule.apply_unassign.call_args.args[1]], ["live"])

    def test_native_close_condition_closes_only_live_assignment(self):
        self.rows.append(self._row("live", "Open"))
        self.rule.safe_eval.return_value = True
        self._apply_rules()
        self.assertEqual(self.rows[-1].status, "Closed")
        self.assertEqual(self._history(), self.history)
        self.native_set_status.assert_called_once_with("HD Ticket", "1000", "live", "tech", "Closed", True)

    def test_native_clear_explicit_status_and_old_alias_preserve_history(self):
        self.assertFalse(assign_to.clear("HD Ticket", "1000", ignore_permissions=True))
        self.assertFalse(assign_to.close_all_assignments("HD Ticket", "1000", ignore_permissions=True))
        assign_to.set_status("HD Ticket", "1000", todo="closed", status="Open", ignore_permissions=True)
        assign_to.set_status("HD Ticket", "1000", "cancelled", status="Closed", ignore_permissions=True)
        self.native_set_status.assert_not_called()

        self.rows.append(self._row("live", "Open"))
        self.original_clear("HD Ticket", "1000", ignore_permissions=True)
        self.assertEqual(self.rows[-1].status, "Cancelled")
        self.assertEqual(self._history(), self.history)
        self.native_set_status.assert_called_once()

    def test_native_reassignment_clears_open_and_creates_fresh_todo(self):
        self.rows.append(self._row("live", "Open", user="previous"))
        self.rule.clear_assignment.side_effect = lambda doc: assign_to.clear("HD Ticket", doc.name, True)
        self.rule.apply_unassign.side_effect = lambda doc, rows: self.rule.clear_assignment(doc)
        self.rule.get_user.return_value = "tech"
        self.rule.apply_assign.side_effect = lambda doc: assignment_rule.AssignmentRule.do_assignment(self.rule, doc)

        self._apply_rules()

        self.assertEqual(self._history(), self.history)
        self.assertEqual(self.rows[-2].status, "Cancelled")
        self.assertEqual((self.rows[-1].name, self.rows[-1].status), ("fresh", "Open"))
        self.rule.db_set.assert_called_once_with("last_user", "tech")

    def test_desk_reassignment_uses_fresh_todo_even_for_former_owner(self):
        with (
            patch.object(desk_assign_to, "_block_if_needed"),
            patch.object(desk_assign_to, "_snap_ticket_seq_state"),
        ):
            desk_assign_to.add({"doctype": "HD Ticket", "name": "1000", "assign_to": ["tech"]})
        self.assertEqual(self._history(), self.history)
        self.assertEqual((self.rows[-1].name, self.rows[-1].status), ("fresh", "Open"))

    def test_terminal_apply_clears_live_assignments_and_blocks_new_insert(self):
        self.status = "Resolved"
        self.rows.append(self._row("live", "Open"))
        self._apply_rules()
        self.assertEqual(self.rows[-1].status, "Cancelled")
        self.assertEqual(self._history(), self.history)
        self.db.set_value.assert_called_with("HD Ticket", "1000", "_assign", "[]", update_modified=False)
        self.rule.apply_assign.assert_not_called()
        with self.assertRaisesRegex(frappe.ValidationError, "terminal Ticket"):
            lifecycle.lock_assignment_parent_before_insert(self._row("new", "Open"))

    def test_non_ticket_native_rule_still_reactivates_its_own_closed_assignment(self):
        self.ticket.doctype = "Task"
        self.rows.append(self._row("other", "Closed", doctype="Task"))
        self._apply_rules()
        self.assertEqual(self.rows[-1].status, "Open")
        self.assertEqual(self._history(), self.history)
        self.db.get_value.assert_not_called()

    def test_helpdesk_on_site_without_telephony_keeps_native_behavior(self):
        self.apps.return_value = ["frappe", "helpdesk"]
        self._apply_rules()
        self.assertEqual(self.rows[0].status, "Open")
        self.assertEqual(self.rows[1].status, "Cancelled")
