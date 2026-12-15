"""Focused DEV persistence tests. No fixtures use operational Tickets or mail."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe import client, share
from frappe.desk.form.load import get_docinfo
from frappe.model.base_document import BaseDocument, get_controller
from frappe.model.rename_doc import rename_doc

from telephony import ticket_correspondence as correspondence
from telephony.ticket_correspondence import AUDIT, RELATIONSHIP


class TestTicketCorrespondence(TestCase):
    def setUp(self):
        self.addCleanup(frappe.set_user, frappe.session.user)
        self.addCleanup(frappe.db.rollback)
        frappe.set_user("Administrator")
        self.label = f"Correspondence foundation fixture {uuid4().hex}"
        self.ticket = self._ticket()
        self.contacts = [f"{self.label} {suffix}" for suffix in ("a", "b")]
        for name in self.contacts:
            frappe.get_doc({"doctype": "Contact", "name": name, "first_name": name}).db_insert()
        self.addresses = ["CorrespondenceA@example.invalid", "correspondenceb@example.invalid"]

    def _ticket(self, suffix=""):
        ticket = frappe.get_doc({
            "doctype": "HD Ticket", "subject": self.label + suffix, "status": "Open",
            "custom_service_area": "CCTV",
        })
        ticket.set_new_name()
        ticket.db_insert()
        return str(ticket.name)

    def _establish(self, channel="Email"):
        return correspondence._establish(self.ticket, channel)

    def _recipient(self, index, revision):
        return correspondence._set_recipient(
            self.ticket, self.addresses[index], self.contacts[index], expected_revision=revision,
        )

    def _history(self, doc):
        return frappe.get_all(
            AUDIT, filters={"correspondence": doc.name}, fields=["*"], order_by="revision",
        )

    def _current(self):
        return frappe.db.get_value(RELATIONSHIP, {"ticket": self.ticket}, "name")

    def test_initial_unique_ticket_and_unique_revision_are_database_constraints(self):
        relationship = self._establish()
        event, = self._history(relationship)
        self.assertEqual((relationship.revision, event.revision, event.actor), (1, 1, "Administrator"))
        self.assertTrue(event.recorded_at)
        self.assertFalse(event.before_state)
        state = json.loads(event.after_state)
        self.assertEqual(state["relationship"]["ticket"], self.ticket)
        self.assertEqual(state["relationship"]["recipient_email"], "")
        self.assertEqual(state["ticket_context"], {
            "customer": "", "custom_customer": "", "custom_site_group": "",
            "custom_service_area": "CCTV", "email_account": "",
        })

        # Bypass the controller only in this fixture to prove DB enforcement.
        for original in (relationship, frappe.get_doc(AUDIT, event.name)):
            duplicate = frappe.get_doc({**original.as_dict(), "name": uuid4().hex, "docstatus": 0})
            with self.subTest(doctype=original.doctype), self.assertRaises(frappe.UniqueValidationError):
                BaseDocument.db_insert(duplicate)

    def test_invariants_and_immutable_channel(self):
        with self.assertRaises(frappe.ValidationError):
            self._establish("SMS")
        with self.assertRaises(frappe.ValidationError):
            correspondence._establish(self.ticket, "Email", expected_revision=-1)
        self.assertFalse(self._current())
        portal = self._establish("Portal")
        with self.assertRaises(frappe.ValidationError):
            correspondence._establish(self.ticket, "Email", expected_revision=1)
        with self.assertRaises(frappe.ValidationError):
            self._recipient(0, 1)
        with self.assertRaises(frappe.ValidationError):
            correspondence._set_recipient(
                self.ticket, self.addresses[0], "", expected_revision=1,
            )
        self.assertEqual(len(self._history(portal)), 1)

    def test_controller_checks_state_even_under_an_exact_intent(self):
        for override in (
            {"revision": 0},
            {"revision": 2},
            {"channel": "SMS"},
            {"recipient_email": self.addresses[0]},
            {"represented_contact": self.contacts[0]},
            {"channel": "Portal", "recipient_email": self.addresses[0], "represented_contact": self.contacts[0]},
            {"is_invalidated": 1, "recipient_email": self.addresses[0], "represented_contact": self.contacts[0]},
        ):
            state = self._initial_values()
            state.update(override)
            doc = frappe.get_doc({"doctype": RELATIONSHIP, **state})
            with self.subTest(override=tuple(override)), self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
                with self._intent(doc, state):
                    doc.insert(ignore_permissions=True)
        self.assertFalse(self._current())

    def test_recipient_replacements_are_audited_and_no_ops_respect_revision(self):
        first = self._establish()
        self.assertEqual(
            correspondence._establish(self.ticket, "Email", expected_revision=1).name, first.name,
        )
        second = self._recipient(0, 1)
        self.assertEqual((second.revision, second.recipient_email, second.represented_contact), (
            2, self.addresses[0], self.contacts[0],
        ))
        self.assertEqual(self._recipient(0, 2).revision, 2)
        with self.assertRaisesRegex(frappe.ValidationError, "Stale"):
            self._recipient(0, 1)
        self.assertEqual(self._recipient(1, 2).revision, 3)
        self.assertEqual(self._recipient(0, 3).revision, 4)
        with self.assertRaisesRegex(frappe.ValidationError, "Stale"):
            self._recipient(0, 2)
        events = self._history(first)
        self.assertEqual([row.revision for row in events], [1, 2, 3, 4])
        for before, after in zip(events, events[1:]):
            self.assertEqual(before.after_state, after.before_state)
        self.assertEqual(json.loads(events[-1].after_state)["relationship"]["recipient_email"], self.addresses[0])

    def test_invalidation_and_reestablishment_never_revive_a_generation(self):
        self._establish()
        current = self._recipient(0, 1)
        frappe.db.set_value("HD Ticket", self.ticket, "custom_service_area", "Access Control")
        with self.assertRaises(frappe.ValidationError):
            self._recipient(0, 2)
        invalid = correspondence._invalidate(self.ticket, expected_revision=2)
        self.assertEqual((invalid.revision, invalid.is_invalidated, invalid.channel), (3, 1, "Email"))
        self.assertFalse(invalid.recipient_email or invalid.represented_contact)
        self.assertEqual(correspondence._invalidate(self.ticket, expected_revision=3).revision, 3)
        with self.assertRaises(frappe.ValidationError):
            self._recipient(1, 3)

        frappe.db.set_value("HD Ticket", self.ticket, "custom_service_area", "CCTV")
        self.assertEqual(correspondence._invalidate(self.ticket, expected_revision=3).revision, 4)
        active = correspondence._reestablish(self.ticket, expected_revision=4)
        self.assertEqual((active.revision, active.is_invalidated), (5, 0))
        self.assertFalse(active.recipient_email or active.represented_contact)
        self.assertEqual(self._recipient(0, 5).revision, 6)
        events = self._history(current)
        self.assertEqual([row.revision for row in events], list(range(1, 7)))
        self.assertEqual(
            [json.loads(row.after_state)["ticket_context"]["custom_service_area"] for row in events],
            ["CCTV", "CCTV", "Access Control", "CCTV", "CCTV", "CCTV"],
        )

    def _initial_values(self):
        return {
            "ticket": self.ticket, "channel": "Email", "revision": 1,
            "recipient_email": "", "represented_contact": "", "is_invalidated": 0,
        }

    def _intent(self, doc, values):
        return correspondence._authorize_write(
            doc, ticket=self.ticket, expected_revision=0, actor=frappe.session.user, values=values,
        )

    def test_one_use_intent_binds_actor_ticket_document_and_exact_values(self):
        expected = self._initial_values()
        doc = frappe.get_doc({"doctype": RELATIONSHIP, **expected})
        other = frappe.get_doc({"doctype": RELATIONSHIP, **expected})
        other_ticket = self._ticket(" other")
        with self._intent(doc, expected):
            retained_context = copy_context()
            with self.assertRaises(frappe.PermissionError):
                other.insert(ignore_permissions=True)
            for field, bad_value in (("ticket", other_ticket), ("channel", "Portal")):
                with self.assertRaises(frappe.PermissionError):
                    doc.set(field, bad_value)
                    doc.db_insert()
                doc.set(field, expected[field])
            frappe.set_user("Guest")
            with self.assertRaises(frappe.PermissionError):
                doc.db_insert()
            frappe.set_user("Administrator")
            doc.insert(ignore_permissions=True)
            with self.assertRaises(frappe.PermissionError):
                doc.db_insert()
        with self.assertRaises(frappe.PermissionError):
            retained_context.run(doc.db_insert)
        with self.assertRaisesRegex(RuntimeError, "scope exited before use"):
            with self._intent(other, expected):
                expired = copy_context()
                raise RuntimeError("scope exited before use")
        with self.assertRaises(frappe.PermissionError):
            expired.run(other.db_insert)

    def test_orm_relationship_and_audit_mutation_denied(self):
        with self.assertRaises(frappe.PermissionError):
            frappe.get_doc({"doctype": RELATIONSHIP, **self._initial_values()}).insert(ignore_permissions=True)
        relationship = self._establish()
        audit_record, = self._history(relationship)
        audit = frappe.get_doc(AUDIT, audit_record.name)
        with self.assertRaises(frappe.PermissionError):
            frappe.get_doc({
                "doctype": AUDIT, **{field: audit.get(field) for field in correspondence._AUDIT_FIELDS},
            }).insert(ignore_permissions=True)
        for doc in (relationship, audit):
            with self.subTest(doctype=doc.doctype):
                doc.revision = 2
                with self.assertRaises(frappe.PermissionError):
                    doc.save(ignore_permissions=True)
                with self.assertRaises(frappe.PermissionError):
                    doc.db_set("revision", 2)
                with self.assertRaises(frappe.PermissionError):
                    rename_doc(doc.doctype, doc.name, uuid4().hex, force=True, ignore_permissions=True)
                with self.assertRaises(frappe.PermissionError):
                    frappe.delete_doc(doc.doctype, doc.name, force=True, ignore_permissions=True)
        self.assertEqual(frappe.db.get_value(RELATIONSHIP, relationship.name, "revision"), 1)
        self.assertEqual(frappe.db.get_value(AUDIT, audit.name, "revision"), 1)

    def test_merge_and_parent_retention(self):
        first = self._establish()
        second_ticket = self._ticket(" merge target")
        second = correspondence._establish(second_ticket, "Portal")
        first_event, = self._history(first)
        second_event, = self._history(second)
        for doctype, old, new in (
            (RELATIONSHIP, first.name, second.name),
            (AUDIT, first_event.name, second_event.name),
            ("HD Ticket", self.ticket, second_ticket),
            ("HD Ticket", self._ticket(" merge source"), second_ticket),
        ):
            with self.subTest(doctype=doctype), self.assertRaises(frappe.PermissionError):
                rename_doc(doctype, old, new, merge=True, force=True, ignore_permissions=True)
        with self.assertRaises(frappe.PermissionError):
            rename_doc("HD Ticket", self.ticket, str(int(self.ticket) + 1000000000), force=True, ignore_permissions=True)
        with self.assertRaises(frappe.PermissionError):
            frappe.delete_doc("HD Ticket", self.ticket, force=True, ignore_permissions=True)

        unrelated = self._ticket(" ordinary delete")
        frappe.delete_doc("HD Ticket", unrelated, force=True, ignore_permissions=True)
        self.assertFalse(frappe.db.exists("HD Ticket", unrelated))
        self.assertEqual(str(frappe.db.get_value(RELATIONSHIP, first.name, "ticket")), self.ticket)
        self.assertTrue(frappe.db.exists(AUDIT, first_event.name))

    def test_caught_initial_and_update_audit_failures_undo_both_writes(self):
        audit_controller = get_controller(AUDIT)
        write_audit = audit_controller.db_insert

        def insert_then_fail(audit, *args, **kwargs):
            self.assertTrue(self._current())
            write_audit(audit, *args, **kwargs)
            self.assertTrue(frappe.db.exists(AUDIT, audit.name))
            raise RuntimeError("synthetic audit failure")

        with patch.object(audit_controller, "db_insert", insert_then_fail):
            with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
                self._establish()
            self.assertFalse(self._current())
            self.assertFalse(frappe.db.exists(AUDIT, {"after_state": ["like", f'%"ticket":"{self.ticket}"%']}))

        first = self._establish()
        with patch.object(audit_controller, "db_insert", insert_then_fail):
            with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
                self._recipient(0, 1)
        self.assertEqual(frappe.db.get_value(RELATIONSHIP, first.name, "revision"), 1)
        self.assertEqual([row.revision for row in self._history(first)], [1])
        self.assertEqual(self._recipient(0, 1).revision, 2)

    def _enabled_actor(self, role):
        candidates = frappe.get_all("Has Role", {"parenttype": "User", "role": role}, pluck="parent")
        for user in candidates:
            if user != "Administrator" and frappe.db.get_value("User", user, "enabled"):
                return user
        self.fail(f"DEV needs a representative {role} actor")

    def test_effective_customer_partner_and_agent_generic_permissions(self):
        relationship = self._establish()
        audit, = self._history(relationship)
        for role in ("Customer", "TELECTRO-POC Role - Partner", "Agent"):
            frappe.set_user("Administrator")
            actor = self._enabled_actor(role)
            frappe.set_user(actor)
            self.assertIn(role, frappe.get_roles())
            for doctype, name in ((RELATIONSHIP, relationship.name), (AUDIT, audit.name)):
                for operation in (
                    lambda: client.get(doctype, name),
                    lambda: client.get_list(doctype, fields=["name"]),
                    lambda: get_docinfo(doctype=doctype, name=name),
                    lambda: client.set_value(doctype, name, "revision", 2),
                    lambda: client.delete(doctype, name),
                    lambda: share.add(doctype, name, user=actor),
                ):
                    with self.subTest(role=role, doctype=doctype), self.assertRaises(frappe.PermissionError):
                        operation()
            with self.assertRaises(frappe.PermissionError):
                client.insert({"doctype": RELATIONSHIP, **self._initial_values()})
            with self.assertRaises(frappe.PermissionError):
                client.insert({
                    "doctype": AUDIT, **{field: audit.get(field) for field in correspondence._AUDIT_FIELDS},
                })

    def test_even_permission_bypassed_docshare_insert_cannot_share_private_rows(self):
        relationship = self._establish()
        audit, = self._history(relationship)
        for doctype, name in ((RELATIONSHIP, relationship.name), (AUDIT, audit.name)):
            docshare = frappe.get_doc({
                "doctype": "DocShare", "share_doctype": doctype, "share_name": name,
                "user": self._enabled_actor("Customer"), "read": 1,
            })
            docshare.flags.ignore_validate = True
            with self.assertRaises(frappe.PermissionError):
                docshare.insert(ignore_permissions=True)
            self.assertFalse(frappe.db.exists("DocShare", {"share_doctype": doctype, "share_name": name}))

    def _delete_committed_fixture(self):
        frappe.db.rollback()
        frappe.set_user("Administrator")
        if frappe.db.get_value("HD Ticket", self.ticket, "subject") != self.label:
            raise AssertionError("Refusing to clean up a Ticket outside this test fixture")
        names = frappe.get_all(RELATIONSHIP, filters={"ticket": self.ticket}, pluck="name")
        if names:
            frappe.db.delete(AUDIT, {"correspondence": ["in", names]})
            frappe.db.delete(RELATIONSHIP, {"name": ["in", names]})
        frappe.db.delete("HD Ticket", {"name": self.ticket, "subject": self.label})
        frappe.db.delete("Contact", {"name": ["in", self.contacts]})
        frappe.db.commit()
        self.assertFalse(frappe.db.exists("HD Ticket", self.ticket))
        self.assertFalse(frappe.db.exists(RELATIONSHIP, {"ticket": self.ticket}))
        for name in names:
            self.assertFalse(frappe.db.exists(AUDIT, {"correspondence": name}))
        for contact in self.contacts:
            self.assertFalse(frappe.db.exists("Contact", contact))

    def _race(self, operation):
        self.addCleanup(self._delete_committed_fixture)
        frappe.db.commit()
        barrier = Barrier(2)
        contention_observed = Event()
        site, sites_path = frappe.local.site, frappe.local.sites_path

        def worker(index):
            frappe.init(site=site, sites_path=sites_path)
            try:
                frappe.connect()
                frappe.set_user("Administrator")
                connection_id = frappe.db.sql("select connection_id()")[0][0]
                if index == 0:
                    frappe.db.get_value("HD Ticket", self.ticket, "name", for_update=True)
                barrier.wait(timeout=10)
                if index == 0:
                    if not contention_observed.wait(timeout=10):
                        raise AssertionError("Second connection did not observe the locked Ticket")
                else:
                    try:
                        frappe.db.get_value("HD Ticket", self.ticket, "name", for_update=True, wait=False)
                    except frappe.QueryTimeoutError:
                        contention_observed.set()
                    else:
                        raise AssertionError("The independent connection unexpectedly acquired the Ticket lock")
                try:
                    result = operation(index)
                    frappe.db.commit()
                    return connection_id, "applied", result.revision
                except frappe.ValidationError as error:
                    frappe.db.rollback()
                    if "Stale correspondence revision" not in str(error):
                        raise
                    return connection_id, "stale", None
            finally:
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(worker, index) for index in range(2)]
            results = [job.result(timeout=25) for job in jobs]
        frappe.db.rollback()
        self.assertEqual(len({result[0] for result in results}), 2)
        self.assertCountEqual([result[1] for result in results], ["applied", "stale"])
        print("Two independent DB connections: NOWAIT observed parent contention; one applied, one stale")
        return results

    def test_concurrent_first_establishment_has_one_relationship_and_event(self):
        results = self._race(lambda index: self._establish())
        self.assertEqual([revision for _, outcome, revision in results if outcome == "applied"], [1])
        name, = frappe.get_all(RELATIONSHIP, filters={"ticket": self.ticket}, pluck="name")
        current = frappe.get_doc(RELATIONSHIP, name)
        self.assertEqual([row.revision for row in self._history(current)], [1])

    def test_concurrent_updates_of_expected_revision_only_one_applies(self):
        first = self._establish()
        results = self._race(lambda index: self._recipient(index, 1))
        self.assertEqual([revision for _, outcome, revision in results if outcome == "applied"], [2])
        self.assertEqual([row.revision for row in self._history(first)], [1, 2])
        current = frappe.get_doc(RELATIONSHIP, first.name)
        self.assertIn((current.recipient_email, current.represented_contact), zip(self.addresses, self.contacts))
