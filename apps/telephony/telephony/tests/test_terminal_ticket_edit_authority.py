"""Installed-site coverage for the ordinary Technician save boundary."""

import json
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

import frappe
from frappe import api
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from telephony import ticket_reopening_evidence as evidence
from telephony.permissions import INTERNAL_BYPASS_ROLES
from telephony.telectro_ticket_edit_guard import TECH_ROLE
from telephony.tests import test_portal_customer_communication as fixtures


class TestTerminalTicketEditAuthority(TestCase):
    def setUp(self):
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user("Administrator")
        self.label = f"S1.2 edit authority {uuid4().hex}"
        self.tickets = []
        self.addCleanup(self._rollback_fixtures)
        self.identity = fixtures.TestPortalCustomerCommunication._portal_identity(self)
        for user in frappe.get_all(
            "Has Role", filters={"parenttype": "User", "role": TECH_ROLE},
            pluck="parent", order_by="parent",
        ):
            if (
                user != "Administrator"
                and frappe.db.get_value("User", user, "enabled")
                and not set(frappe.get_roles(user)).intersection(INTERNAL_BYPASS_ROLES)
            ):
                self.tech = user
                break
        else:
            self.fail("DEV needs an enabled ordinary Technician")

        for target in (
            "frappe.sendmail", "frappe.enqueue", "frappe.publish_realtime",
            "helpdesk.search.HelpdeskSearch.add_document",
            "frappe.search.sqlite_search.SQLiteSearch._index_documents",
        ):
            self.enterContext(patch(target))

    def _rollback_fixtures(self):
        frappe.db.rollback()
        frappe.set_user("Administrator")
        try:
            for name in self.tickets:
                self.assertFalse(frappe.db.exists("HD Ticket", name))
                self.assertFalse(frappe.db.exists("ToDo", {"reference_type": "HD Ticket", "reference_name": name}))
                self.assertFalse(frappe.db.exists(evidence.RESOLUTION, {"ticket": name}))
                self.assertFalse(frappe.db.exists(evidence.REOPENING, {"ticket": name}))
                self.assertFalse(frappe.db.exists("Email Queue", {"reference_name": name}))
                self.assertFalse(frappe.db.exists("Comment", {"reference_doctype": "HD Ticket", "reference_name": name}))
        finally:
            frappe.db.rollback()

    def _ticket(self, status="Open", **fields):
        name = fixtures.TestPortalCustomerCommunication._ticket(
            self, status, status=status,
            status_category=frappe.db.get_value("HD Ticket Status", status, "category"),
            agent_group="CCTV", custom_contextual_assignment_hold=1,
            resolution_details="<p>Original resolution</p>", **fields,
        )
        self.tickets.append(name)
        return name

    def _snapshot(self, name):
        return (
            frappe.db.get_value("HD Ticket", name, [
                "subject", "description", "status", "status_category",
                "_assign", "resolution_details", "modified",
            ]),
            frappe.get_all("ToDo", filters={"reference_type": "HD Ticket", "reference_name": name},
                           fields=["name", "allocated_to", "status"], order_by="name"),
            frappe.get_all(evidence.RESOLUTION, filters={"ticket": name}, fields=["*"], order_by="name"),
            frappe.get_all(evidence.REOPENING, filters={"ticket": name}, fields=["*"], order_by="name"),
        )

    def _route(self, path, method, values):
        request = Request(EnvironBuilder(path=path, method=method, json=values).get_environ())
        with (
            patch.object(frappe.local, "request", request, create=True),
            patch.object(frappe.local, "form_dict", frappe._dict(values)),
            patch.object(frappe.local, "response", frappe._dict()),
        ):
            return api.handle(request)

    def _save(self, boundary, name, values):
        if boundary in {"Document.save", "Desk savedocs"}:
            doc = frappe.get_doc("HD Ticket", name)
            doc.update(values)
            if boundary == "Document.save":
                return doc.save()
            return self._route("/api/method/frappe.desk.form.save.savedocs", "POST", {
                "doc": frappe.as_json({**doc.as_dict(), **values}), "action": "Save",
            })
        if boundary == "frappe.client.set_value":
            return self._route("/api/method/frappe.client.set_value", "POST", {
                "doctype": "HD Ticket", "name": name, "fieldname": json.dumps(values),
            })
        path = "/api/resource" if boundary == "REST v1" else "/api/v2/document"
        return self._route(f"{path}/HD%20Ticket/{quote(name)}", "PUT", values)

    def test_terminal_mutations_denied_across_native_and_request_handlers(self):
        boundaries = ("Document.save", "Desk savedocs", "REST v1", "REST v2", "frappe.client.set_value")
        for status in ("Resolved", "Closed", "Archived"):
            frappe.set_user("Administrator")
            name = self._ticket(status)
            before = self._snapshot(name)
            frappe.set_user(self.tech)
            frappe.get_doc("HD Ticket", name).check_permission("read")
            for boundary in boundaries:
                for values in (
                    {"subject": "Subject edit"},
                    {"resolution_details": "<p>Resolution edit</p>"},
                    {"status": "Open"},
                    {"status": "Open", "subject": "Combined edit"},
                    {"subject": "Client operation marker", "controlled_operation": "customer_update"},
                ):
                    with self.subTest(status=status, boundary=boundary, fields=tuple(values)):
                        with self.assertRaisesRegex(frappe.PermissionError, "may not directly edit"):
                            self._save(boundary, name, values)
                        self.assertEqual(self._snapshot(name), before)

    def test_open_pool_and_own_assignment_can_be_saved(self):
        pool = self._ticket()
        assigned = self._ticket(_assign=json.dumps([self.tech]))
        frappe.set_user(self.tech)
        for name in (pool, assigned):
            self._save("Document.save", name, {"subject": f"{self.label} saved"})
            self.assertEqual(frappe.db.get_value("HD Ticket", name, "subject"), f"{self.label} saved")

    def test_open_document_cannot_overwrite_a_later_terminal_state(self):
        name = self._ticket()
        frappe.set_user(self.tech)
        stale = frappe.get_doc("HD Ticket", name)
        self.assertEqual(stale.status, "Open")

        # Keep the timestamp unchanged to isolate the persisted status guard
        # from Frappe's separate modified-time check.
        frappe.db.set_value("HD Ticket", name, "status", "Closed", update_modified=False)
        before = self._snapshot(name)
        stale.subject = "Stale Open edit"
        with self.assertRaisesRegex(frappe.PermissionError, "may not directly edit"):
            stale.save()
        self.assertEqual(self._snapshot(name), before)

    def test_internal_comment_on_a_terminal_ticket_stays_available(self):
        name = self._ticket("Resolved")
        before = self._snapshot(name)
        frappe.set_user(self.tech)
        doc = frappe.get_doc("HD Ticket", name)
        doc.check_permission("read")
        comment = doc.add_comment("Comment", "Synthetic internal comment")
        self.assertEqual(str(comment.reference_name), name)
        self.assertEqual(self._snapshot(name), before)

    def test_administrator_can_correct_a_terminal_ticket(self):
        name = self._ticket("Closed")
        self._save("Document.save", name, {"subject": f"{self.label} corrected"})
        self.assertEqual(frappe.db.get_value("HD Ticket", name, "subject"), f"{self.label} corrected")
