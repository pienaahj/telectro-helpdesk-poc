from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe

from telephony import desk_fault_location
from telephony.telectro_site_guard import validate_site_fields
from telephony.tests import test_portal_customer_communication


class TestDeskFaultLocation(TestCase):
    def setUp(self):
        self.addCleanup(frappe.set_user, frappe.session.user)
        self.addCleanup(frappe.db.rollback)
        frappe.set_user("Administrator")
        self.label = f"DEF-01A {uuid4().hex}"
        self.identity = test_portal_customer_communication.TestPortalCustomerCommunication._portal_identity(self)
        users = frappe.get_all("Has Role", filters={
            "parenttype": "User", "role": "TELECTRO-POC Role - Tech",
        }, pluck="parent", order_by="parent")
        self.tech = next(
            name for name in users
            if frappe.db.get_value("User", name, ["enabled", "user_type"]) == (1, "System User")
        )
        self.terminal = "EL-SITE-001"
        self.detailed = "Boschendal"
        self.terminal_customer = frappe.db.get_value("Location", self.terminal, "custom_customer")
        self.detailed_customer = frappe.db.get_value("Location", self.detailed, "custom_customer")
        self.enterContext(patch.object(frappe, "sendmail"))
        self.enterContext(patch.object(frappe, "enqueue"))
        self.enterContext(patch.object(frappe, "publish_realtime"))
        self.enterContext(patch("helpdesk.search.HelpdeskSearch.index_doc"))
        self.enterContext(patch("frappe.search.sqlite_search.SQLiteSearch._index_documents"))

    def _ticket(self, campus, **fields):
        customer = frappe.db.get_value("Location", campus, "custom_customer")
        hd_customer = frappe.db.get_value("HD Customer", {"custom_erp_customer": customer}, "name")
        values = {
            "status_category": "Open", "agent_group": "CCTV", "ticket_type": "Faults",
            "custom_severity": "Sev3", "custom_service_area": "CCTV",
            "custom_contextual_assignment_hold": 1, "custom_site_group": campus,
            "customer": hd_customer, "custom_customer": customer, "contact": "",
            "via_customer_portal": 0, "custom_request_source": "Telectro", "custom_intake_method": "Manual",
        }
        values.update(fields)
        name = test_portal_customer_communication.TestPortalCustomerCommunication._ticket(self, "", **values)
        return frappe.get_doc("HD Ticket", name)

    def test_desk_lookup_returns_minimal_context_and_honors_customer_and_location_boundaries(self):
        frappe.set_user(self.tech)
        self.assertEqual(desk_fault_location.get_context(self.terminal, self.terminal_customer),
                         {"terminal": True, "default_category": None})
        self.assertEqual(desk_fault_location.get_context(self.detailed, self.detailed_customer),
                         {"terminal": False, "default_category": "Buildings"})
        self.assertIsNone(desk_fault_location.get_context(self.terminal, self.detailed_customer))
        self.assertIsNone(desk_fault_location.get_context("Pilot Sites"))
        self.assertIsNone(desk_fault_location.get_context("Unknown Campus"))
        frappe.set_user(self.identity["raised_by"])
        with self.assertRaises(frappe.PermissionError):
            desk_fault_location.get_context(self.terminal, self.terminal_customer)

    def test_terminal_campus_fault_saves_without_detailed_fields(self):
        doc = self._ticket(self.terminal)
        frappe.set_user(self.tech)
        doc.subject += " updated"
        doc.save()
        saved = frappe.get_doc("HD Ticket", doc.name)
        self.assertEqual(saved.custom_site_group, self.terminal)
        for field in ("custom_fault_category", "custom_site", "custom_fault_asset"):
            self.assertFalse(saved.get(field), field)

    def test_detailed_fault_save_and_integrity(self):
        bucket = f"{self.detailed} - Buildings"
        point = frappe.db.get_value("Location", {
            "parent_location": bucket, "is_group": 0, "custom_kmz_geometry_type": "Point",
        }, "name")
        other = frappe.db.get_value("Location", {
            "parent_location": f"{self.detailed} - Network Nodes", "is_group": 0,
        }, "name")
        self.assertTrue(point and other, "Existing Boschendal point fixtures are required")
        doc = self._ticket(self.detailed)
        frappe.set_user(self.tech)
        with self.assertRaisesRegex(frappe.ValidationError, "Fault Point"):
            validate_site_fields(doc)
        doc.custom_fault_category = "Buildings"
        doc.custom_site = other
        with self.assertRaisesRegex(frappe.ValidationError, "must be under"):
            validate_site_fields(doc)
        doc.custom_site = point
        doc.custom_fault_asset = point
        doc.subject += " updated"
        doc.save()
        self.assertEqual(frappe.db.get_value("HD Ticket", doc.name, "custom_site"), point)
