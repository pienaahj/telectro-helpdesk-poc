"""Targeted C1 acceptance on the installed DEV database."""

import json
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.api import handle, v1, v2
from frappe.auth import validate_auth
from frappe.desk.form.save import savedocs
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from telephony import authority_state, telectro_intake
from telephony import ticket_correspondence as correspondence


class TestTicketContextProtection(TestCase):
    def setUp(self):
        self.actor, self.site = frappe.session.user, frappe.local.site
        frappe.set_user("Administrator")
        self.key = f"ucc-c1f-{uuid4().hex[:16]}"
        self.tickets = []
        self.default_campus = frappe.db.get_value("Location", {"parent_location": "Pilot Sites", "is_group": 1})
        self.assertTrue(self.default_campus)
        self.addCleanup(self._cleanup)
        for target in (
            "frappe.search.sqlite_search.SQLiteSearch._index_documents",
            "helpdesk.search.HelpdeskSearch.add_document",
            "frappe.contacts.doctype.contact.contact.has_gravatar",
        ):
            self.enterContext(patch(target, return_value=None))
        self.enterContext(patch.object(frappe, "sendmail", side_effect=AssertionError("Live mail is excluded.")))

    def _cleanup(self):
        frappe.db.rollback()
        frappe.set_user("Administrator")
        for name in self.tickets:
            if not frappe.db.exists("HD Ticket", name):
                continue
            relation = frappe.db.get_value(correspondence.RELATIONSHIP, {"ticket": name})
            if relation:
                frappe.db.delete(correspondence.AUDIT, {"correspondence": relation})
                frappe.db.delete(correspondence.RELATIONSHIP, {"name": relation})
            frappe.db.delete("HD Ticket", {"name": name, "subject": self.key})
        frappe.db.commit()
        for name in self.tickets:
            self.assertFalse(frappe.db.exists("HD Ticket", name))
            self.assertFalse(frappe.db.exists(correspondence.RELATIONSHIP, {"ticket": name}))
        print(f"TEST_FIXTURE_CLEANUP=PASS fixture={self.key}", flush=True)
        frappe.db.rollback()
        frappe.set_user(self.actor)

    def _ticket(self, **values):
        doc = frappe.get_doc({
            "doctype": "HD Ticket", "subject": self.key, "status": "Open",
            "ticket_type": "Service Request", "custom_request_type": "Other",
            "custom_request_source": "Telectro", "custom_service_area": "CCTV",
            "custom_site_group": self.default_campus, **values,
        })
        doc.set_new_name()
        doc.db_insert()
        self.tickets.append(str(doc.name))
        return frappe.get_doc("HD Ticket", doc.name)

    def _campus(self, suffix):
        return frappe.get_doc({
            "doctype": "Location", "location_name": f"{self.key}-{suffix}", "parent_location": "Pilot Sites",
            "is_group": 1,
        }).insert()

    def _customers(self, suffix):
        erp = frappe.get_doc({
            "doctype": "Customer", "customer_name": f"{self.key}-{suffix}", "customer_type": "Company",
        }).insert()
        hd = frappe.get_doc({
            "doctype": "HD Customer", "customer_name": f"{self.key}-{suffix}", "custom_erp_customer": erp.name,
        }).insert()
        return hd.name, erp.name

    def _snapshot(self, relation):
        rows = frappe.get_all(correspondence.AUDIT, {"correspondence": relation.name},
                              ["before_state", "after_state", "revision"], order_by="revision")
        return [(json.loads(row.before_state) if row.before_state else None, json.loads(row.after_state))
                for row in rows]

    @contextmanager
    def _without_authority_root_lock(self):
        sql = frappe.db.sql

        def check(query, *args, **kwargs):
            statement = str(query).upper()
            self.assertFalse("TELECTRO AUTHORITY STATE" in statement and "FOR UPDATE" in statement)
            return sql(query, *args, **kwargs)

        with patch.object(frappe.db, "sql", side_effect=check):
            yield

    def _rest_update(self, endpoint, ticket, **values):
        prefix = "/api/resource" if endpoint is v1 else "/api/v2/document"
        request = Request(EnvironBuilder(path=f"{prefix}/HD Ticket/{ticket.name}", method="PUT", json=values).get_environ())
        previous = getattr(frappe.local, "request", None), frappe.local.form_dict
        frappe.local.request, frappe.local.form_dict = request, frappe._dict(values)
        try:
            validate_auth()
            return handle(request)
        finally:
            frappe.local.request, frappe.local.form_dict = previous

    def test_campus_desk_rest_aba_and_late_validated_service_area(self):
        campus = self._campus("campus")
        ticket = self._ticket()
        name = str(ticket.name)
        relation = correspondence._establish(name, "Portal")
        ticket.custom_site_group = campus.name
        with (
            self._without_authority_root_lock(),
            patch("frappe.desk.form.save.send_updated_docs"),
        ):
            savedocs(ticket.as_json(), "Save")
        relation.reload()
        self.assertEqual((relation.channel, relation.revision, relation.is_invalidated), ("Portal", 2, 1))

        self._rest_update(v1, ticket, custom_site_group=self.default_campus)
        relation.reload()
        self.assertEqual((relation.revision, relation.is_invalidated), (3, 1))

        native = type(ticket).run_before_save_methods

        def update_after_native_validation(doc):
            native(doc)
            doc.custom_service_area = "SIM"

        with patch.object(type(ticket), "run_before_save_methods", update_after_native_validation):
            self._rest_update(v2, ticket, subject=f"{self.key}-normalized")
        relation.reload()
        self.assertEqual((relation.revision, relation.is_invalidated), (4, 1))
        snapshots = self._snapshot(relation)
        self.assertEqual([event[1]["ticket_context"]["custom_site_group"] for event in snapshots],
                         [self.default_campus, campus.name, self.default_campus, self.default_campus])
        self.assertEqual(snapshots[-1][0]["ticket_context"]["custom_service_area"], "CCTV")
        self.assertEqual(snapshots[-1][1]["ticket_context"]["custom_service_area"], "SIM")
        self.assertEqual([before for before, _ in snapshots[1:]], [after for _, after in snapshots[:-1]])

    def test_email_route_direct_write_clears_recipient_and_preserves_history(self):
        ticket = self._ticket()
        contact = frappe.get_doc({"doctype": "Contact", "first_name": self.key}).insert()
        relation = correspondence._establish(str(ticket.name), "Email")
        relation = correspondence._set_recipient(str(ticket.name), f"{self.key}@example.invalid", contact.name,
                                                expected_revision=relation.revision)
        ticket.db_set("email_account", "Helpdesk")
        relation.reload()
        self.assertEqual((relation.channel, relation.revision, relation.is_invalidated), ("Email", 3, 1))
        self.assertFalse(relation.recipient_email or relation.represented_contact)
        previous, current = self._snapshot(relation)[-1]
        self.assertEqual(previous["relationship"]["represented_contact"], contact.name)
        self.assertEqual((previous["ticket_context"]["email_account"], current["ticket_context"]["email_account"]),
                         ("", "Helpdesk"))
        with self.assertRaisesRegex(frappe.ValidationError, "Stale correspondence revision"):
            correspondence._reestablish(str(ticket.name), expected_revision=2)
        with self.assertRaises(frappe.ValidationError):
            ticket.db_set("email_account", "", commit=True)
        self.assertEqual(relation.reload().revision, 3)

    def test_non_material_updates_and_absent_correspondence(self):
        ticket = self._ticket()
        absent = self._ticket(subject=f"{self.key}-absent")
        relation = correspondence._establish(str(ticket.name), "Portal")
        snapshot = self._snapshot(relation)
        with self._without_authority_root_lock():
            self._rest_update(v2, ticket, subject=f"{self.key}-subject")
            ticket.reload().db_set({"priority": "High", "status": "Closed", "resolution_details": "Fixture resolved"})
            self._rest_update(v1, absent, custom_service_area="SIM")
        self.assertEqual(self._snapshot(relation.reload()), snapshot)
        self.assertEqual(relation.revision, 1)
        self.assertFalse(frappe.db.exists(correspondence.RELATIONSHIP, {"ticket": absent.name}))

    def test_ownership_fields_and_initial_normalization(self):
        hd, erp = self._customers("original")
        other_hd, other_erp = self._customers("other")
        ticket = self._ticket(customer=hd)
        relation = correspondence._establish(str(ticket.name), "Portal")
        self._rest_update(v2, ticket, subject=f"{self.key}-fill")
        self.assertEqual(ticket.reload().custom_customer, erp)
        self.assertEqual(relation.reload().revision, 2)
        for change in ({"customer": other_hd, "custom_customer": other_erp}, {"custom_customer": other_erp},
                       {"customer": other_hd}, {"customer": ""}, {"custom_customer": ""}):
            with self.subTest(change=change), self.assertRaises(frappe.PermissionError):
                ticket.db_set(change)
        self.assertEqual((ticket.reload().customer, ticket.custom_customer), (hd, erp))
        self.assertEqual(relation.reload().revision, 2)

        blank = self._ticket(subject=f"{self.key}-history", description="Prior confidential content")
        with self.assertRaises(frappe.PermissionError):
            self._rest_update(v1, blank, customer=other_hd, custom_customer=other_erp)
        self.assertFalse(blank.reload().customer or blank.custom_customer)
        self.assertFalse(frappe.db.exists(correspondence.RELATIONSHIP, {"ticket": blank.name}))

    def test_stage_a_writer_propagates_failures_and_does_not_expand_ownership(self):
        hd, erp = self._customers("intake")
        ticket = self._ticket(customer=hd)
        relation = correspondence._establish(str(ticket.name), "Portal")
        comm = frappe._dict(reference_doctype="HD Ticket", reference_name=ticket.name, sender=f"{self.key}@example.invalid",
                            sent_or_received="Received", subject="fixture")
        native = correspondence._write

        def fail_audit(doc, **kwargs):
            native(doc, **kwargs)
            if doc.doctype == correspondence.AUDIT:
                raise RuntimeError("C1 audit fixture failure")

        with (
            patch.object(telectro_intake, "_customer_from_sender", return_value=(erp, "fixture")),
            patch.object(telectro_intake, "_maybe_send_autoreply") as autoresponder,
            patch.object(correspondence, "_write", side_effect=fail_audit),
            self.assertRaisesRegex(RuntimeError, "audit fixture failure"),
        ):
            telectro_intake.populate_ticket_from_communication(comm)
        autoresponder.assert_not_called()
        self.assertFalse(ticket.reload().custom_customer)
        self.assertEqual(relation.reload().revision, 1)
        self.assertEqual(len(self._snapshot(relation)), 1)

        with (
            patch.object(telectro_intake, "_customer_from_sender", return_value=(erp, "fixture")),
            patch.object(telectro_intake, "_maybe_send_autoreply"),
        ):
            telectro_intake.populate_ticket_from_communication(comm)
            self.assertEqual(ticket.reload().custom_customer, erp)
            self.assertEqual(relation.reload().revision, 2)
            other = self._ticket(subject=f"{self.key}-unowned")
            comm.reference_name = other.name
            with self.assertRaises(frappe.PermissionError):
                telectro_intake.populate_ticket_from_communication(comm)
            self.assertFalse(other.reload().custom_customer)

    def test_ticket_and_relationship_write_roll_back_when_persistence_fails(self):
        ticket = self._ticket()
        relation = correspondence._establish(str(ticket.name), "Portal")
        native = correspondence._write

        def fail_relationship(doc, **kwargs):
            native(doc, **kwargs)
            if doc.doctype == correspondence.RELATIONSHIP:
                raise RuntimeError("C1 relationship fixture failure")

        with patch.object(correspondence, "_write", side_effect=fail_relationship):
            with self.assertRaisesRegex(RuntimeError, "relationship fixture failure"):
                self._rest_update(v2, ticket, custom_service_area="SIM")
        self.assertEqual(ticket.reload().custom_service_area, "CCTV")
        self.assertEqual(relation.reload().revision, 1)
        self.assertEqual(len(self._snapshot(relation)), 1)

    def test_location_lifecycle_and_raw_kmz_writer_cannot_rewrite_context(self):
        from telephony.scripts.merge_duplicate_kmz_locations import _migrate_references

        campus, destination = self._campus("source"), self._campus("destination")
        ticket = self._ticket(custom_site_group=campus.name)
        relation = correspondence._establish(str(ticket.name), "Portal")
        for action in (
            lambda: campus.rename(f"{self.key}-renamed"),
            lambda: campus.delete(force=True),
            lambda: _migrate_references(campus.name, destination.name, dry_run=False),
        ):
            with self.assertRaises(frappe.LinkExistsError):
                action()
        self.assertEqual(ticket.reload().custom_site_group, campus.name)
        self.assertEqual(relation.reload().revision, 1)

    def test_concurrent_ticket_change_serializes_stale_correspondence_transition(self):
        ticket = self._ticket()
        name = str(ticket.name)
        relation = correspondence._establish(name, "Portal")
        connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
        frappe.db.commit()
        root_held, contended, starting = Event(), Event(), Event()

        def transition():
            frappe.init(site=self.site, force=True)
            frappe.connect()
            frappe.set_user("Administrator")
            try:
                self.assertNotEqual(frappe.db.sql("SELECT CONNECTION_ID()")[0][0], connection)
                self.assertTrue(root_held.wait(10))
                with self.assertRaises(frappe.QueryTimeoutError):
                    frappe.db.get_value("HD Ticket", name, "name", for_update=True, wait=False)
                frappe.db.rollback()
                contended.set()
                starting.set()
                with self.assertRaisesRegex(frappe.ValidationError, "Stale correspondence revision"):
                    correspondence._invalidate(name, expected_revision=1)
            finally:
                frappe.db.rollback()
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(transition)
            ticket.db_set("custom_service_area", "SIM")
            root_held.set()
            self.assertTrue(contended.wait(10))
            self.assertTrue(starting.wait(10))
            frappe.db.commit()
            future.result(10)
        self.assertEqual((relation.reload().revision, relation.is_invalidated), (2, 1))
        self.assertEqual(len(self._snapshot(relation)), 2)


class TestTicketContextIntegratedPaths(TestCase):
    def test_managed_classification_and_handoff_invalidate_without_reassigning_early(self):
        from frappe.client import set_value

        from telephony import authority_mutations
        from telephony.telectro_claim import telectro_claim_ticket, telectro_handoff_ticket, telectro_release_ticket
        from telephony.tests import test_managed_classification_lock as native

        class PromotionFixture(native.promotion.TestManagedTicketPromotion):
            def _cleanup_committed(self):
                if not self.fixture_committed:
                    return super()._cleanup_committed()
                frappe.set_user("Administrator")
                frappe.db.rollback()
                for ticket in self._ticket_names():
                    relation = frappe.db.get_value(correspondence.RELATIONSHIP, {"ticket": ticket})
                    if relation:
                        frappe.db.delete(correspondence.AUDIT, {"correspondence": relation})
                        frappe.db.delete(correspondence.RELATIONSHIP, {"name": relation})
                self.commit()
                documents = self.fixture_documents
                self.fixture_documents = [(dt, name) for dt, name in documents if dt not in authority_mutations._DOCTYPES]
                try:
                    super()._cleanup_committed()
                finally:
                    self.fixture_documents = documents
                for doctype, name in documents:
                    if doctype in authority_mutations._DOCTYPES and frappe.db.exists(doctype, name):
                        authority_mutations.delete_authority_doc(
                            doctype, name, ignore_permissions=True, delete_permanently=True,
                        )
                # ERPNext User and Employee fixture workflows can leave their
                # generated Contacts behind after unlinking the deleted users.
                for name in frappe.get_all("Contact", {"first_name": ("like", f"%{self.key}%")}, pluck="name"):
                    authority_mutations.delete_authority_doc(
                        "Contact", name, ignore_permissions=True, delete_permanently=True,
                    )
                frappe.db.delete(authority_state.DOCTYPE, {"scope_key": ("like", f"%{self.key}%")})
                frappe.db.delete("Deleted Document", {"data": ("like", f"%{self.key}%")})
                self.commit()

        harness = native.TestManagedClassificationLock()
        self.addCleanup(harness.doCleanups)
        from telephony import managed_imap_intake

        receive_batch = managed_imap_intake._receive_batch

        def trace_fixture_receive(*args, **kwargs):
            try:
                return receive_batch(*args, **kwargs)
            except Exception:
                # Managed intake intentionally redacts production tracebacks.
                # This branch only processes the scripted fixture message.
                import traceback
                traceback.print_exc()
                raise

        with (
            patch.object(native.promotion, "TestManagedTicketPromotion", PromotionFixture),
            patch.object(managed_imap_intake, "_receive_batch", side_effect=trace_fixture_receive),
        ):
            harness.setUp()
        self.addCleanup(frappe.set_user, "Administrator")
        name = harness.ticket
        self.assertFalse(frappe.db.exists(correspondence.RELATIONSHIP, {"ticket": name}))
        relation = correspondence._establish(name, "Email")
        relation = correspondence._set_recipient(name, harness.fixture.sender,
                                                harness.fixture.relationship.contact, expected_revision=relation.revision)
        harness.fixture._employee(harness.owner)
        harness.fixture._employee(harness.other)
        harness.fixture.commit()

        frappe.set_user(harness.owner)
        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 0}),
            patch.object(frappe.db, "commit", side_effect=harness.fixture.commit),
        ):
            self.assertEqual(telectro_release_ticket(name, "C1 release fixture")["ok"], 1)
        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 1}),
            patch.object(frappe.db, "commit", side_effect=harness.fixture.commit),
        ):
            self.assertEqual(telectro_claim_ticket(name)["ok"], 1)
        self.assertEqual(relation.reload().revision, 2)
        history = "TELECTRO Ticket Assignment History"
        active = {"ticket": name, "state": "Active"}
        self.assertEqual(frappe.get_all(history, active, pluck="technician_user"), [harness.owner])

        set_value("HD Ticket", name, {"custom_service_area": "SIM"})
        self.assertEqual(relation.reload().revision, 3)
        self.assertTrue(relation.is_invalidated)
        self.assertFalse(relation.recipient_email or relation.represented_contact)
        todos = {"reference_type": "HD Ticket", "reference_name": name, "status": "Open"}
        self.assertEqual(frappe.get_all("ToDo", todos, pluck="allocated_to"), [harness.owner])
        harness.fixture.commit()

        # The ordinary technician may classify their own Ticket; controlled
        # handoff remains an intervention operation.
        self.assertEqual(
            telectro_handoff_ticket(name, harness.other, "C1 unauthorized handoff", "CCTV"),
            {"ok": 0, "reason": "not_permitted"},
        )
        frappe.set_user("Administrator")

        def fail_handoff(**kwargs):
            self.assertEqual(relation.reload().revision, 4)
            self.assertEqual(frappe.get_all(history, active, pluck="technician_user"), [harness.other])
            raise RuntimeError("C1 classified handoff downstream fixture failure")

        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 1}),
            patch("telephony.telectro_claim._notify_controlled_handoff_receiver", side_effect=fail_handoff),
            self.assertRaisesRegex(RuntimeError, "downstream fixture failure"),
        ):
            telectro_handoff_ticket(name, harness.other, "C1 classified rollback fixture", "CCTV")
        self.assertEqual(relation.reload().revision, 3)
        self.assertEqual(frappe.db.get_value("HD Ticket", name, "custom_service_area"), "SIM")
        self.assertEqual(frappe.get_all("ToDo", todos, pluck="allocated_to"), [harness.owner])
        self.assertEqual(frappe.get_all(history, active, pluck="technician_user"), [harness.owner])

        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 1}),
            patch.object(frappe.db, "commit", side_effect=harness.fixture.commit),
            patch("telephony.telectro_claim._notify_controlled_handoff_receiver"),
        ):
            result = telectro_handoff_ticket(name, harness.other, "C1 classified handoff fixture", "CCTV")
        self.assertEqual((result["ok"], result["from"], result["to"]), (1, harness.owner, harness.other))
        self.assertEqual(frappe.get_all("ToDo", todos, pluck="allocated_to"), [harness.other])
        self.assertEqual(frappe.get_all(history, active, pluck="technician_user"), [harness.other])
        self.assertEqual((relation.reload().revision, relation.is_invalidated), (4, 1))
        self.assertEqual(frappe.db.get_value("HD Ticket", name, "custom_service_area"), "CCTV")

        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 1}),
            patch.object(frappe.db, "commit", side_effect=harness.fixture.commit),
            patch("telephony.telectro_claim._notify_controlled_handoff_receiver"),
        ):
            result = telectro_handoff_ticket(name, harness.owner, "C1 unchanged-context handoff fixture")
        self.assertEqual((result["ok"], result["from"], result["to"]), (1, harness.other, harness.owner))
        self.assertEqual(relation.reload().revision, 4)
        self.assertEqual(frappe.get_all(history, active, pluck="technician_user"), [harness.owner])
        print(f"MANAGED_CONTEXT_FIXTURE={harness.fixture.key}", flush=True)

    def test_portal_history_remains_in_original_customer_scope(self):
        from helpdesk.utils import get_customer

        from telephony import customer_ticket_api_guard
        from telephony.customer_communication_permission import communication_has_permission
        from telephony.tests.test_ticket_intake_method import TestTicketIntakeMethod

        fixture = TestTicketIntakeMethod()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        owner = fixture.use_customer()
        created = fixture.dispatch("create_portal_ticket", fixture.payload("C1 Portal"))
        ticket = frappe.get_doc("HD Ticket", created.name)
        owner_hd, owner_erp = ticket.customer, ticket.custom_customer
        self.assertTrue(owner_hd and owner_erp)
        self.assertFalse(frappe.db.exists(correspondence.RELATIONSHIP, {"ticket": ticket.name}))

        comm = frappe.get_doc({
            "doctype": "Communication", "reference_doctype": "HD Ticket", "reference_name": str(ticket.name),
            "sender": owner, "subject": fixture.key, "content": "Historical Customer-visible fixture",
            "custom_telectro_audience": "Customer", "communication_type": "Communication", "sent_or_received": "Received",
        })
        comm.db_insert()
        file = frappe.get_doc({
            "doctype": "File", "file_name": f"{fixture.key}.txt", "attached_to_doctype": "Communication",
            "attached_to_name": comm.name, "is_private": 1,
        })
        file.db_insert()

        frappe.set_user("Administrator")
        original = correspondence._establish(str(ticket.name), "Portal")
        other = fixture.use_user("Customer", lambda user: len(get_customer(user)) == 1 and get_customer(user)[0] != owner_hd)
        other_hd = get_customer(other)[0]
        other_erp = frappe.db.get_value("HD Customer", other_hd, "custom_erp_customer")
        frappe.set_user("Administrator")
        with self.assertRaises(frappe.PermissionError):
            ticket.db_set({"customer": other_hd, "custom_customer": other_erp})
        self.assertEqual((ticket.reload().customer, ticket.custom_customer), (owner_hd, owner_erp))
        self.assertEqual(original.reload().revision, 1)

        frappe.set_user(other)
        self.assertFalse(frappe.get_list("HD Ticket", filters={"name": ticket.name}, pluck="name"))
        for reader in (customer_ticket_api_guard.get_one, customer_ticket_api_guard.get_ticket_activities):
            with self.assertRaises(frappe.PermissionError):
                reader(str(ticket.name))
        self.assertFalse(communication_has_permission(comm, ptype="read", user=other))
        self.assertFalse(frappe.get_doc("File", file.name).has_permission("read"))

        frappe.set_user(owner)
        self.assertTrue(frappe.get_list("HD Ticket", filters={"name": ticket.name}, pluck="name"))
        self.assertEqual(customer_ticket_api_guard.get_one(str(ticket.name))["customer"], owner_hd)
