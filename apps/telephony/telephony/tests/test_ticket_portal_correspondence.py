"""Focused DEV acceptance for controlled Portal correspondence establishment."""

import json
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.model.base_document import get_controller
from helpdesk.utils import get_customer

from telephony import authority_state
from telephony import ticket_correspondence as correspondence
from telephony import ticket_portal_correspondence as portal
from telephony.tests import test_ticket_intake_method as intake_tests
from telephony.ticket_correspondence import AUDIT, RELATIONSHIP


class TestTicketPortalCorrespondence(TestCase):
    def setUp(self):
        self.addCleanup(frappe.set_user, frappe.session.user)
        self.addCleanup(frappe.db.rollback)
        frappe.set_user("Administrator")
        self.label = f"Portal correspondence fixture {uuid4().hex}"
        self.identity = self._portal_identity()
        self.tech = self._enabled_actor("TELECTRO-POC Role - Tech")
        # The established Customer communication policy classifies Administrator
        # as unknown; use a real internal technician actor for acceptance.
        frappe.set_user(self.tech)

    def _enabled_actor(self, role):
        for user in frappe.get_all(
            "Has Role", filters={"parenttype": "User", "role": role}, pluck="parent",
        ):
            if user != "Administrator" and frappe.db.get_value("User", user, "enabled"):
                return user
        self.fail(f"DEV needs a representative {role} actor")

    def _portal_identity(self):
        for user in sorted(set(frappe.get_all(
            "Has Role",
            filters={"parenttype": "User", "role": "Customer"},
            pluck="parent",
            limit_page_length=0,
        ))):
            account = frappe.db.get_value("User", user, ["enabled", "user_type"], as_dict=True)
            if not account or not account.enabled or account.user_type != "Website User":
                continue
            customers = list(get_customer(user))
            if len(customers) != 1:
                continue
            erp_customer = frappe.db.get_value("HD Customer", customers[0], "custom_erp_customer")
            contacts = frappe.get_all("Contact", filters={"email_id": user}, pluck="name", limit=2)
            if not erp_customer or len(contacts) > 1:
                continue
            if contacts and set(get_customer(contacts[0])) != set(customers):
                continue
            return {
                "raised_by": user,
                "customer": customers[0],
                "custom_customer": erp_customer,
                "contact": contacts[0] if contacts else "",
            }
        self.fail("DEV needs an enabled Customer Portal fixture")

    def _ticket(self, suffix="", **overrides):
        values = {
            "doctype": "HD Ticket",
            "subject": f"{self.label} {suffix}",
            "status": "Open",
            "raised_by": self.identity["raised_by"],
            "customer": self.identity["customer"],
            "custom_customer": self.identity["custom_customer"],
            "contact": self.identity["contact"],
            "via_customer_portal": 1,
            "custom_request_source": "Customer",
            "custom_intake_method": "Portal",
            "custom_service_area": "CCTV",
            **overrides,
        }
        ticket = frappe.get_doc(values)
        ticket.set_new_name()
        ticket.db_insert()
        return str(ticket.name)

    def _relationship(self, ticket):
        name = frappe.db.get_value(RELATIONSHIP, {"ticket": ticket}, "name")
        return frappe.get_doc(RELATIONSHIP, name) if name else None

    def _history(self, ticket):
        name = frappe.db.get_value(RELATIONSHIP, {"ticket": ticket}, "name")
        if not name:
            return []
        return frappe.get_all(
            AUDIT, filters={"correspondence": name}, fields=["*"], order_by="revision",
        )

    def _assert_unestablished(self, ticket):
        self.assertFalse(frappe.db.exists(RELATIONSHIP, {"ticket": ticket}))
        self.assertFalse(frappe.db.exists(AUDIT, {"after_state": ["like", f'%"ticket":"{ticket}"%']}))

    def test_authorized_establishment_derives_channel_and_context_server_side(self):
        ticket = self._ticket("authorized")

        result = portal.establish_portal_correspondence(ticket)

        self.assertEqual((result["ticket"], result["channel"], result["revision"], result["is_invalidated"]), (
            ticket, "Portal", 1, 0,
        ))
        document = self._relationship(ticket)
        self.assertEqual(document.name, result["name"])
        self.assertEqual((document.channel, document.revision, document.is_invalidated), ("Portal", 1, 0))
        self.assertFalse(document.recipient_email or document.represented_contact)

        event, = self._history(ticket)
        self.assertEqual((event.revision, event.actor), (1, self.tech))
        self.assertFalse(event.before_state)
        state = json.loads(event.after_state)
        self.assertEqual(state["relationship"]["channel"], "Portal")
        self.assertEqual(state["ticket_context"], {
            "customer": self.identity["customer"],
            "custom_customer": self.identity["custom_customer"],
            "custom_site_group": "",
            "custom_service_area": "CCTV",
            "email_account": "",
        })

        # No Email recipient, mailbox enrolment or Email delivery is involved.
        self.assertEqual(frappe.db.count("Communication", {
            "reference_doctype": "HD Ticket", "reference_name": ticket,
        }), 0)
        self.assertEqual(frappe.db.count("Email Queue", {"reference_name": ticket}), 0)

    def test_existing_internal_technician_is_an_authorized_actor(self):
        ticket = self._ticket("technician actor")

        result = portal.establish_portal_correspondence(ticket)

        self.assertEqual(result["revision"], 1)
        event, = self._history(ticket)
        self.assertEqual(event.actor, self.tech)

    def test_unauthorized_actor_is_rejected_without_writes(self):
        ticket = self._ticket("unauthorized actor")
        frappe.set_user(self.identity["raised_by"])

        with self.assertRaises(frappe.PermissionError):
            portal.establish_portal_correspondence(ticket)

        self._assert_unestablished(ticket)

    def test_missing_or_false_portal_provenance_remains_unestablished(self):
        variants = {
            "via only": {"custom_intake_method": "", "custom_request_source": "Telectro"},
            "source only": {"custom_intake_method": "", "via_customer_portal": 0},
            "email method": {"custom_intake_method": "Email"},
            "manual method": {"custom_intake_method": "Manual"},
            "empty method": {"custom_intake_method": ""},
        }
        for label, overrides in variants.items():
            with self.subTest(label=label):
                ticket = self._ticket(label, **overrides)
                with self.assertRaises(frappe.PermissionError):
                    portal.establish_portal_correspondence(ticket)
                self._assert_unestablished(ticket)

    def test_authority_root_precedes_current_ticket_and_identity_locks(self):
        ticket = self._ticket("lock order")
        get_value = frappe.db.get_value
        observed = []

        def check_order(doctype, *args, **kwargs):
            if kwargs.get("for_update") and doctype in ("HD Ticket", "User", "HD Customer"):
                observed.append((doctype, authority_state._active_root.get()))
            return get_value(doctype, *args, **kwargs)

        with patch.object(frappe.db, "get_value", side_effect=check_order):
            portal.establish_portal_correspondence(ticket)

        self.assertEqual({doctype for doctype, _ in observed}, {"HD Ticket", "User", "HD Customer"})
        self.assertTrue(all(scope is not None for _, scope in observed))

    def test_server_controlled_intake_method_is_positive_provenance(self):
        ticket = self._ticket("method provenance", via_customer_portal=0, custom_request_source="Telectro")

        result = portal.establish_portal_correspondence(ticket)

        self.assertEqual((result["channel"], result["revision"]), ("Portal", 1))

    def test_customer_requester_and_erp_mapping_mismatches_are_rejected(self):
        other = frappe.db.get_value(
            "HD Customer",
            {"name": ["!=", self.identity["customer"]], "custom_erp_customer": ["is", "set"]},
            ["name", "custom_erp_customer"], as_dict=True,
        )
        self.assertTrue(other)
        other_contact = frappe.db.get_value(
            "Contact", {"name": ["!=", self.identity["contact"]]}, "name",
        )
        self.assertTrue(other_contact)

        variants = {
            "customer mismatch": {"customer": other.name},
            "erp mapping mismatch": {"custom_customer": other.custom_erp_customer},
            "contact mismatch": {"contact": other_contact},
            "requester is not a portal customer": {"raised_by": self.tech},
        }
        for label, overrides in variants.items():
            with self.subTest(label=label):
                ticket = self._ticket(label, **overrides)
                with self.assertRaises(frappe.PermissionError):
                    portal.establish_portal_correspondence(ticket)
                self._assert_unestablished(ticket)

    def test_contact_remains_optional_for_the_existing_portal_identity_model(self):
        ticket = self._ticket("optional contact", contact="")

        result = portal.establish_portal_correspondence(ticket)

        self.assertEqual(result["revision"], 1)
        document = self._relationship(ticket)
        self.assertEqual((document.channel, document.represented_contact), ("Portal", ""))

    def test_repeated_establishment_is_stable(self):
        ticket = self._ticket("duplicate establishment")
        first = portal.establish_portal_correspondence(ticket)
        second = portal.establish_portal_correspondence(ticket, expected_revision=first["revision"])

        self.assertEqual(second, first)
        self.assertEqual(frappe.db.count(RELATIONSHIP, {"ticket": ticket}), 1)
        self.assertEqual(len(self._history(ticket)), 1)
        self.assertEqual(self._relationship(ticket).revision, 1)

    def test_invalidated_relationship_requires_explicit_reestablishment(self):
        ticket = self._ticket("reestablishment")
        portal.establish_portal_correspondence(ticket)
        frappe.db.set_value("HD Ticket", ticket, "custom_service_area", "Access Control")
        invalid = correspondence._invalidate(ticket, expected_revision=1)
        self.assertEqual((invalid.revision, invalid.is_invalidated), (2, 1))

        with self.assertRaises(frappe.ValidationError):
            portal.establish_portal_correspondence(ticket, expected_revision=2)
        self.assertEqual(self._relationship(ticket).revision, 2)

        restored = portal.reestablish_portal_correspondence(ticket, expected_revision=2)
        self.assertEqual((restored["revision"], restored["is_invalidated"]), (3, 0))
        self.assertEqual(json.loads(self._history(ticket)[-1].after_state)["ticket_context"]["custom_service_area"],
                         "Access Control")

        # Fresh context verification: an identified requester that has since
        # become invalid must not be silently restored.
        frappe.db.set_value("HD Ticket", ticket, "custom_service_area", "SIM")
        correspondence._invalidate(ticket, expected_revision=3)
        frappe.db.set_value("User", self.identity["raised_by"], "enabled", 0, update_modified=False)
        with self.assertRaises(frappe.PermissionError):
            portal.reestablish_portal_correspondence(ticket, expected_revision=4)
        self.assertEqual(self._relationship(ticket).revision, 4)
        self.assertTrue(self._relationship(ticket).is_invalidated)

    def test_stale_revision_is_rejected(self):
        ticket = self._ticket("stale revision")
        portal.establish_portal_correspondence(ticket)

        with self.assertRaisesRegex(frappe.ValidationError, "Stale"):
            portal.establish_portal_correspondence(ticket, expected_revision=0)

        self.assertEqual(self._relationship(ticket).revision, 1)
        self.assertEqual(len(self._history(ticket)), 1)

    def test_email_channel_cannot_be_converted_to_portal(self):
        ticket = self._ticket("email immutability")
        correspondence._establish(ticket, "Email")
        with self.assertRaises(frappe.PermissionError):
            portal.establish_portal_correspondence(ticket, expected_revision=1)

        correspondence._invalidate(ticket, expected_revision=1)
        with self.assertRaises(frappe.PermissionError):
            portal.establish_portal_correspondence(ticket, expected_revision=2)
        with self.assertRaises(frappe.PermissionError):
            portal.reestablish_portal_correspondence(ticket, expected_revision=2)

        document = self._relationship(ticket)
        self.assertEqual((document.channel, document.revision, document.is_invalidated), ("Email", 2, 1))
        self.assertEqual([row.revision for row in self._history(ticket)], [1, 2])

    def test_relationship_and_audit_roll_back_together(self):
        ticket = self._ticket("atomic rollback")
        audit_controller = get_controller(AUDIT)
        write_audit = audit_controller.db_insert

        def insert_then_fail(audit, *args, **kwargs):
            write_audit(audit, *args, **kwargs)
            self.assertTrue(frappe.db.exists(RELATIONSHIP, {"ticket": ticket}))
            raise RuntimeError("synthetic audit failure")

        with patch.object(audit_controller, "db_insert", insert_then_fail):
            with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
                portal.establish_portal_correspondence(ticket)

        self._assert_unestablished(ticket)
        self.assertEqual(portal.establish_portal_correspondence(ticket)["revision"], 1)

    def test_server_created_portal_ticket_establishes_end_to_end(self):
        fixture = intake_tests.TestTicketIntakeMethod()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        fixture.use_customer()
        created = fixture.dispatch("create_portal_ticket", fixture.payload(
            "controlled establishment", custom_request_source="Customer",
        ))
        frappe.set_user(self.tech)

        result = portal.establish_portal_correspondence(created.name)

        self.assertEqual((result["channel"], result["revision"]), ("Portal", 1))
        self.assertTrue(frappe.db.get_value("HD Ticket", created.name, "custom_intake_method") == "Portal")
        self.assertEqual(self._history(created.name)[0].actor, self.tech)
