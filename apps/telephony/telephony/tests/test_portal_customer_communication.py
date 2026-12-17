"""Focused acceptance for operational Portal Customer communication."""

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from helpdesk.utils import get_customer

from telephony import authority_state
from telephony import customer_communication_privacy as privacy
from telephony import customer_ticket_api_guard
from telephony import customer_ticket_resolution as resolution
from telephony import ticket_correspondence as correspondence
from telephony import ticket_portal_correspondence as portal
from telephony.tests import test_ticket_intake_method as intake_tests
from telephony.ticket_correspondence import AUDIT, RELATIONSHIP


class TestPortalCustomerCommunication(TestCase):
    def setUp(self):
        self.addCleanup(frappe.set_user, frappe.session.user)
        self.addCleanup(frappe.db.rollback)
        frappe.set_user("Administrator")
        self.label = f"Portal operational fixture {uuid4().hex}"
        self.identity = self._portal_identity()
        self.tech = self._enabled_actor("TELECTRO-POC Role - Tech")
        self.sendmail = self.enterContext(patch.object(frappe, "sendmail"))
        self.addCleanup(self.sendmail.assert_not_called)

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

    def _other_portal_user(self, exclude_customer):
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
            if len(customers) != 1 or customers[0] == exclude_customer:
                continue
            return user
        self.fail("DEV needs a second Customer organisation fixture")

    def _ticket(self, suffix="", **overrides):
        campus = frappe.db.get_value(
            "Location",
            {"is_group": 1, "custom_customer": self.identity["custom_customer"]},
        )
        values = {
            "doctype": "HD Ticket",
            "subject": f"{self.label} {suffix}",
            "status": "Open",
            "raised_by": self.identity["raised_by"],
            "customer": self.identity["customer"],
            "custom_customer": self.identity["custom_customer"],
            "custom_site_group": campus or "",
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

    def _portal_ticket(self, suffix):
        fixture = intake_tests.TestTicketIntakeMethod()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        owner = fixture.use_customer()
        created = fixture.dispatch("create_portal_ticket", fixture.payload(
            suffix, custom_request_source="Customer",
        ))
        frappe.set_user(self.tech)
        return fixture, str(created.name), owner

    def _publish(self, callback, *args, **kwargs):
        with patch.object(frappe.db, "commit"):
            return callback(*args, **kwargs)

    def _independent(self, callback):
        site, sites_path = frappe.local.site, frappe.local.sites_path

        def worker():
            frappe.init(site=site, sites_path=sites_path)
            frappe.connect()
            try:
                return callback()
            finally:
                frappe.db.rollback()
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(worker).result(timeout=20)

    def _revoke_role(self, user, role):
        filters = {
            "parent": user,
            "parenttype": "User",
            "parentfield": "roles",
            "role": role,
        }
        def revoke():
            row, = frappe.get_all("Has Role", filters=filters, fields=["*"])
            frappe.db.delete("Has Role", {"name": row.name})
            frappe.db.commit()
            return row

        return self._independent(revoke)

    def _restore_role(self, row):
        from frappe.model.base_document import BaseDocument

        frappe.set_user("Administrator")
        frappe.db.rollback()
        self.assertFalse(frappe.db.exists("Has Role", row.name))
        BaseDocument.db_insert(frappe.get_doc({"doctype": "Has Role", **row}))
        frappe.db.commit()
        frappe.clear_cache(user=row.parent)
        restored, = frappe.get_all("Has Role", filters={"name": row.name}, fields=["*"])
        self.assertEqual(restored, row)

    def _relationship(self, ticket):
        name = frappe.db.get_value(RELATIONSHIP, {"ticket": ticket}, "name")
        self.assertTrue(name)
        return frappe.get_doc(RELATIONSHIP, name)

    def _communication(self, ticket, content=None):
        filters = {"reference_doctype": "HD Ticket", "reference_name": ticket}
        if content is not None:
            filters["content"] = ["like", f"%{content}%"]
        names = frappe.get_all("Communication", filters=filters, pluck="name")
        self.assertEqual(len(names), 1)
        return frappe.get_doc("Communication", names[0])

    def _file(self, ticket, file_name, content):
        doc = frappe.get_doc({
            "doctype": "File",
            "file_name": file_name,
            "content": content,
            "is_private": 1,
            "attached_to_doctype": "HD Ticket",
            "attached_to_name": ticket,
        })
        doc.insert(ignore_permissions=True)
        self.addCleanup(self._delete_file, doc.name)
        return doc

    def _delete_file(self, name):
        if frappe.db.exists("File", name):
            frappe.delete_doc("File", name, force=True, ignore_permissions=True)

    def _assert_no_publication(self, ticket):
        self.assertFalse(frappe.db.exists(RELATIONSHIP, {"ticket": ticket}))
        self.assertFalse(frappe.db.exists("Communication", {
            "reference_doctype": "HD Ticket", "reference_name": ticket,
        }))

    def test_authorized_portal_customer_update_publishes_without_email(self):
        _, ticket, owner = self._portal_ticket("update visibility")

        result = self._publish(
            resolution.add_customer_update, ticket, "Synthetic Portal update",
        )

        self.assertEqual(result["channel"], "Portal")
        self.assertEqual(result["correspondence_revision"], 1)
        self.assertEqual(result["message"], "Customer update published to Portal.")

        relationship = self._relationship(ticket)
        self.assertEqual((relationship.channel, relationship.revision), ("Portal", 1))

        comm = self._communication(ticket, "Synthetic Portal update")
        self.assertEqual(comm.custom_telectro_audience, "Customer")
        self.assertEqual(comm.communication_medium, "Other")
        self.assertFalse(comm.recipients or comm.cc or comm.bcc)
        self.assertFalse(comm.email_status)
        self.assertFalse(comm.delivery_status)
        self.assertFalse(frappe.db.exists("Email Queue", {"reference_name": ticket}))
        self.assertFalse(frappe.db.exists("Communication", {
            "reference_doctype": "HD Ticket",
            "reference_name": ticket,
            "communication_medium": "Email",
        }))

        frappe.set_user(owner)
        activities = customer_ticket_api_guard.get_ticket_activities(ticket)
        self.assertEqual(
            [row["name"] for row in activities["communications"]],
            [comm.name],
        )

    def test_authorized_customer_updates_preserve_resolved_ticket_fields(self):
        for channel in ("Portal", "Email"):
            with self.subTest(channel=channel):
                frappe.set_user("Administrator")
                ticket = self._ticket(
                    f"resolved {channel}", status="Resolved", status_category="Resolved",
                    custom_intake_method="Portal" if channel == "Portal" else "",
                    description="<p>Historical description</p>",
                    resolution_details="<p>Historical resolution</p>",
                )
                frappe.set_user(self.tech)
                fields = ["status", "description", "resolution_details", "_assign"]
                before = frappe.db.get_value("HD Ticket", ticket, fields)
                args = () if channel == "Portal" else (None, self.identity["raised_by"])
                note = f"Synthetic {channel} update after resolution"
                result = self._publish(resolution.add_customer_update, ticket, note, *args)
                self.assertEqual(result["status"], "Resolved")
                self.assertEqual(frappe.db.get_value("HD Ticket", ticket, fields), before)
                self.assertTrue(frappe.db.get_value("HD Ticket", ticket, "first_responded_on"))
                self.assertEqual(self._communication(ticket, note).custom_telectro_audience, "Customer")
                self.assertFalse(frappe.db.exists("Email Queue", {"reference_name": ticket}))
                with self.assertRaisesRegex(frappe.PermissionError, "may not directly edit"):
                    doc = frappe.get_doc("HD Ticket", ticket)
                    doc.subject = "Subsequent direct edit"
                    doc.save()
                # The Portal operation holds the authority root until rollback.
                frappe.db.rollback()

    def test_terminal_updates_keep_an_existing_first_response_for_both_channels(self):
        for channel in ("Portal", "Email"):
            with self.subTest(channel=channel):
                frappe.set_user("Administrator")
                ticket = self._ticket(
                    f"existing first response {channel}", status="Resolved", status_category="Resolved",
                    custom_intake_method="Portal" if channel == "Portal" else "",
                    first_responded_on="2026-12-01 09:30:00",
                )
                before = frappe.db.get_value("HD Ticket", ticket, "first_responded_on")
                self.assertIsNotNone(before)
                frappe.set_user(self.tech)
                args = () if channel == "Portal" else (None, self.identity["raised_by"])
                result = self._publish(resolution.add_customer_update, ticket, "Synthetic update", *args)
                self.assertEqual(result["status"], "Resolved")
                self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "first_responded_on"), before)
                frappe.db.rollback()

    def test_portal_publication_scope_is_bound_and_does_not_authorize_ticket_save(self):
        ticket = self._ticket("scope containment", status="Resolved", status_category="Resolved")
        frappe.set_user(self.tech)
        with portal.portal_correspondence_scope(ticket) as context:
            parent = portal.require_current_portal_publication(context)
            original_subject = parent.subject

            def communication():
                return frappe.get_doc({
                    "doctype": "Communication", "reference_doctype": "HD Ticket",
                    "reference_name": ticket, "sent_or_received": "Sent",
                    "communication_type": "Communication", "communication_medium": "Other",
                    "sender": self.tech,
                })

            for mismatch in ("document", "ticket", "actor"):
                with self.subTest(mismatch=mismatch):
                    expected = communication()
                    attempted = communication() if mismatch == "document" else expected
                    if mismatch == "ticket":
                        attempted.reference_name = str(int(ticket) + 1)
                    with self.assertRaisesRegex(frappe.PermissionError, "authorised publication"):
                        with privacy.customer_portal_communication_scope(expected, ticket, self.tech):
                            if mismatch == "actor":
                                # Only the authenticated identity changes, not the sender field.
                                frappe.set_user("Administrator")
                                try:
                                    privacy.classify_new_customer_communication(attempted)
                                finally:
                                    frappe.set_user(self.tech)
                            else:
                                privacy.classify_new_customer_communication(attempted)
                    self.assertIsNone(privacy._customer_portal_publication.get())
                    self.assertFalse(attempted.custom_telectro_audience)

            expected = communication()
            with self.assertRaisesRegex(frappe.PermissionError, "may not directly edit"):
                with privacy.customer_portal_communication_scope(expected, ticket, self.tech):
                    privacy.classify_new_customer_communication(expected)
                    self.assertTrue(privacy.is_controlled_customer_publication(expected, ticket))
                    parent.subject = "Synthetic generic edit during Portal publication"
                    parent.save()
            self.assertIsNone(privacy._customer_portal_publication.get())
            self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "subject"), original_subject)

    def _email_concurrency_fixture(self):
        from telephony.tests.test_customer_ticket_followup import TestCustomerTicketFollowup

        fixture = TestCustomerTicketFollowup()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        technician = fixture._staff()
        successor = fixture._staff()
        ticket = fixture._ticket(custom_intake_method="")
        frappe.db.set_value("HD Ticket", ticket, "_assign", json.dumps([technician]))
        frappe.db.commit()
        return fixture, technician, successor, ticket

    def _assert_email_publication_denied_after_change(
        self, fixture, technician, ticket, operation, change, assert_old_snapshot, denial,
    ):
        ready, changed = Event(), Event()
        args = (ticket, "Synthetic stale publication", None, fixture.actor)
        site, sites_path = frappe.local.site, frappe.local.sites_path

        def publish():
            frappe.init(site=site, sites_path=sites_path)
            frappe.connect()
            try:
                frappe.set_user(technician)
                assert_old_snapshot()
                access = privacy.get_current_actor_access(ticket)
                self.assertEqual(access["actor_kind"], "internal")
                self.assertTrue(access["ticket_read_allowed"])
                self.assertTrue(frappe.has_permission("HD Ticket", "write", doc=ticket))
                ready.set()
                self.assertTrue(changed.wait(10), "Concurrent authority change did not commit")
                assert_old_snapshot()
                with self.assertRaisesRegex(frappe.PermissionError, denial):
                    operation(*args)
            finally:
                frappe.db.rollback()
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=1) as pool:
            attempt = pool.submit(publish)
            try:
                if not ready.wait(10):
                    attempt.result(timeout=1)
                    self.fail("Publication snapshot was not established")
                change()
                frappe.db.commit()
            finally:
                changed.set()
            attempt.result(timeout=15)

        def evidence():
            return (
                frappe.db.get_value("HD Ticket", ticket, ["status", "resolution_details", "first_responded_on"]),
                *(frappe.db.count(doctype, filters) for doctype, filters in (
                    ("Communication", {"reference_doctype": "HD Ticket", "reference_name": ticket}),
                    ("Comment", {"reference_doctype": "HD Ticket", "reference_name": ticket}),
                    ("Email Queue", {"reference_name": ticket}),
                )),
            )
        self.assertEqual(self._independent(evidence), (("Open", None, None), 0, 0, 0))

    def test_email_publication_denies_former_assignee_with_an_open_snapshot(self):
        for operation in (resolution.add_customer_update, resolution.resolve_customer_ticket):
            with self.subTest(operation=operation.__name__):
                fixture, technician, successor, ticket = self._email_concurrency_fixture()
                def handoff():
                    frappe.db.set_value("HD Ticket", ticket, "_assign", json.dumps([successor]))

                def old_assignee():
                    assignment = frappe.db.get_value("HD Ticket", ticket, "_assign")
                    self.assertEqual(json.loads(assignment), [technician])

                self._assert_email_publication_denied_after_change(
                    fixture, technician, ticket, operation, handoff, old_assignee,
                    "assigned to you",
                )
                frappe.set_user(successor)
                result = operation(ticket, "Synthetic authorized publication", None, fixture.actor)
                expected_status = "Open" if operation is resolution.add_customer_update else "Resolved"
                self.assertEqual(result["status"], expected_status)
                self.assertEqual(
                    frappe.db.get_value("Communication", result["communication"], ["sender", "custom_telectro_audience"]),
                    (successor, "Customer"),
                )
                self.assertTrue(frappe.db.exists("Comment", result["comment"]))

    def test_email_publication_denies_revoked_recipient_membership_with_an_open_snapshot(self):
        for operation in (resolution.add_customer_update, resolution.resolve_customer_ticket):
            with self.subTest(operation=operation.__name__):
                fixture, technician, _, ticket = self._email_concurrency_fixture()
                def revoke_contact_link():
                    contact = frappe.get_doc("Contact", fixture.users[fixture.actor])
                    contact.set("links", [])
                    contact.save()

                def old_recipient():
                    self.assertEqual(list(get_customer(fixture.actor)), [fixture.identity["customer"]])

                self._assert_email_publication_denied_after_change(
                    fixture, technician, ticket, operation, revoke_contact_link, old_recipient,
                    "Recipient does not belong",
                )

    def test_authorized_portal_customer_resolution_publishes_and_resolves(self):
        _, ticket, owner = self._portal_ticket("resolution visibility")

        result = self._publish(
            resolution.resolve_customer_ticket, ticket, "Synthetic Portal resolution",
        )

        self.assertEqual(result["channel"], "Portal")
        self.assertEqual(result["status"], "Resolved")
        self.assertEqual(result["message"], "Customer resolution published to Portal.")

        relationship = self._relationship(ticket)
        self.assertEqual((relationship.channel, relationship.revision), ("Portal", 1))
        self.assertEqual(len(frappe.get_all("Communication", filters={
            "reference_doctype": "HD Ticket", "reference_name": ticket,
        })), 1)

        comm = self._communication(ticket, "Synthetic Portal resolution")
        self.assertEqual(comm.custom_telectro_audience, "Customer")
        self.assertFalse(frappe.db.exists("Email Queue", {"reference_name": ticket}))

        frappe.set_user(owner)
        activities = customer_ticket_api_guard.get_ticket_activities(ticket)
        self.assertEqual([row["name"] for row in activities["communications"]], [comm.name])
        self.assertEqual(
            frappe.db.get_value("HD Ticket", ticket, "resolution_details"),
            "Synthetic Portal resolution",
        )

    def test_establishment_and_publication_roll_back_after_communication_failure(self):
        ticket = self._ticket("atomic publication")
        frappe.set_user(self.tech)
        savepoint = f"p2_atomic_{uuid4().hex}"
        frappe.db.savepoint(savepoint)

        def fail_after_establishment(doc, note):
            self.assertTrue(frappe.db.exists(RELATIONSHIP, {"ticket": ticket}))
            raise RuntimeError("synthetic Portal communication failure")

        with patch.object(resolution, "_create_customer_visible_portal_communication", fail_after_establishment):
            with self.assertRaisesRegex(RuntimeError, "synthetic Portal communication failure"):
                resolution.add_customer_update(ticket, "Synthetic failed publication")
        frappe.db.rollback(save_point=savepoint)
        frappe.db.release_savepoint(savepoint)

        self.assertTrue(frappe.db.exists("HD Ticket", ticket))
        self._assert_no_publication(ticket)

    def test_existing_active_relationship_is_revalidated_without_new_revision(self):
        ticket = self._ticket("active revalidation")
        frappe.set_user(self.tech)

        first = self._publish(resolution.add_customer_update, ticket, "Synthetic first active update")
        second = self._publish(resolution.add_customer_update, ticket, "Synthetic second active update")

        self.assertEqual((first["correspondence_revision"], second["correspondence_revision"]), (1, 1))
        self.assertEqual(frappe.db.count(RELATIONSHIP, filters={"ticket": ticket}), 1)
        self.assertEqual(self._relationship(ticket).revision, 1)
        self.assertEqual(frappe.db.count("Communication", filters={
            "reference_doctype": "HD Ticket", "reference_name": ticket,
        }), 2)

    def test_resolution_status_and_communication_roll_back_together(self):
        ticket = self._ticket("atomic resolution")
        frappe.set_user(self.tech)
        savepoint = f"p2_resolution_{uuid4().hex}"
        frappe.db.savepoint(savepoint)

        def fail_after_status_change(doc, note):
            self.assertEqual(
                frappe.db.get_value("HD Ticket", ticket, "status"),
                "Resolved",
            )
            raise RuntimeError("synthetic Portal resolution failure")

        with patch.object(resolution, "_create_customer_visible_portal_communication", fail_after_status_change):
            with self.assertRaisesRegex(RuntimeError, "synthetic Portal resolution failure"):
                resolution.resolve_customer_ticket(ticket, "Synthetic failed resolution")
        frappe.db.rollback(save_point=savepoint)
        frappe.db.release_savepoint(savepoint)

        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "status"), "Open")
        self._assert_no_publication(ticket)

    def test_attachment_failure_rolls_back_communication_and_establishment(self):
        ticket = self._ticket("atomic attachment")
        selected = self._file(ticket, f"{self.label}-atomic.txt", "Synthetic atomic attachment")
        frappe.set_user(self.tech)
        savepoint = f"p2_attachment_{uuid4().hex}"
        frappe.db.savepoint(savepoint)

        def fail_attachment(*args, **kwargs):
            self.assertTrue(frappe.db.exists(RELATIONSHIP, {"ticket": ticket}))
            self.assertTrue(frappe.db.exists("Communication", {
                "reference_doctype": "HD Ticket",
                "reference_name": ticket,
                "content": ["like", "%Synthetic atomic attachment update%"],
            }))
            raise RuntimeError("synthetic attachment failure")

        with patch.object(resolution, "_attach_file_to_customer_communication", fail_attachment):
            with self.assertRaisesRegex(RuntimeError, "synthetic attachment failure"):
                resolution.add_customer_update(
                    ticket,
                    "Synthetic atomic attachment update",
                    selected.name,
                )
        frappe.db.rollback(save_point=savepoint)
        frappe.db.release_savepoint(savepoint)

        self.assertTrue(frappe.db.exists("File", selected.name))
        self._assert_no_publication(ticket)

    def test_unauthorized_and_revoked_actor_are_rejected(self):
        ticket = self._ticket("actor revocation")

        frappe.set_user(self.identity["raised_by"])
        with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
            resolution.add_customer_update(ticket, "Synthetic unauthorized update")
        self._assert_no_publication(ticket)

        frappe.set_user(self.tech)
        frappe.get_roles(self.tech)
        frappe.db.delete("Has Role", {
            "parent": self.tech,
            "parenttype": "User",
            "parentfield": "roles",
            "role": "TELECTRO-POC Role - Tech",
        })
        with self.assertRaises(frappe.PermissionError):
            resolution.add_customer_update(ticket, "Synthetic stale actor update")
        self._assert_no_publication(ticket)

    def test_committed_actor_role_revocation_cannot_use_stale_cache(self):
        ticket = self._ticket("committed actor revocation")
        frappe.set_user(self.tech)
        self.assertIn("TELECTRO-POC Role - Tech", frappe.get_roles(self.tech))

        role_row = self._revoke_role(self.tech, "TELECTRO-POC Role - Tech")
        try:
            self.assertIn("TELECTRO-POC Role - Tech", frappe.get_roles(self.tech))

            with self.assertRaises(frappe.PermissionError):
                resolution.add_customer_update(ticket, "Synthetic committed revocation update")

            self._assert_no_publication(ticket)
        finally:
            self._restore_role(role_row)

    def test_committed_requester_role_revocation_cannot_use_stale_cache(self):
        ticket = self._ticket("committed requester revocation")
        requester = self.identity["raised_by"]
        frappe.set_user(requester)
        self.assertIn("Customer", frappe.get_roles(requester))
        frappe.set_user(self.tech)

        role_row = self._revoke_role(requester, "Customer")
        try:
            self.assertIn("Customer", frappe.get_roles(requester))

            with self.assertRaises(frappe.PermissionError):
                resolution.add_customer_update(ticket, "Synthetic committed requester revocation")

            self._assert_no_publication(ticket)
        finally:
            self._restore_role(role_row)

    def test_authority_root_is_held_through_the_communication_write(self):
        ticket = self._ticket("root through publication")
        frappe.set_user(self.tech)
        original = resolution._create_customer_visible_portal_communication

        def observe(doc, note):
            self.assertIsNotNone(authority_state._active_root.get())
            return original(doc, note)

        with patch.object(resolution, "_create_customer_visible_portal_communication", observe):
            result = self._publish(
                resolution.add_customer_update, ticket, "Synthetic root-held update",
            )

        self.assertEqual(result["channel"], "Portal")
        self._communication(ticket, "Synthetic root-held update")

    def test_disabled_requester_is_rejected(self):
        ticket = self._ticket("disabled requester")
        frappe.set_user(self.tech)
        frappe.db.set_value("User", self.identity["raised_by"], "enabled", 0, update_modified=False)

        with self.assertRaises(frappe.PermissionError):
            resolution.add_customer_update(ticket, "Synthetic disabled requester update")

        self._assert_no_publication(ticket)

    def test_revoked_requester_role_is_rejected_despite_cached_roles(self):
        ticket = self._ticket("revoked requester")
        frappe.set_user(self.identity["raised_by"])
        frappe.get_roles(self.identity["raised_by"])
        frappe.set_user(self.tech)
        frappe.db.delete("Has Role", {
            "parent": self.identity["raised_by"],
            "parenttype": "User",
            "parentfield": "roles",
            "role": "Customer",
        })

        with self.assertRaises(frappe.PermissionError):
            resolution.add_customer_update(ticket, "Synthetic revoked requester update")

        self._assert_no_publication(ticket)

    def test_invalidated_relationship_requires_explicit_reestablishment(self):
        ticket = self._ticket("invalidated reestablishment")
        frappe.set_user(self.tech)
        portal.establish_portal_correspondence(ticket)
        frappe.db.set_value("HD Ticket", ticket, "custom_service_area", "SIM")
        correspondence._invalidate(ticket, expected_revision=1)

        with self.assertRaisesRegex(frappe.ValidationError, "invalidated"):
            resolution.add_customer_update(ticket, "Synthetic invalidated update")
        self.assertFalse(frappe.db.exists("Communication", {
            "reference_doctype": "HD Ticket", "reference_name": ticket,
        }))
        state = resolution.get_customer_portal_correspondence(ticket)
        self.assertEqual((state["channel"], state["revision"], state["is_invalidated"]), (
            "Portal", 2, 1,
        ))

        with self.assertRaisesRegex(frappe.ValidationError, "Stale"):
            resolution.reestablish_customer_portal_correspondence(ticket, 1)
        self.assertTrue(self._relationship(ticket).is_invalidated)

        with patch.object(frappe.db, "commit"):
            restored = resolution.reestablish_customer_portal_correspondence(ticket, 2)
        self.assertEqual((restored["revision"], restored["is_invalidated"]), (3, 0))
        state = resolution.get_customer_portal_correspondence(ticket)
        self.assertEqual((state["revision"], state["is_invalidated"]), (3, 0))

        result = self._publish(
            resolution.add_customer_update, ticket, "Synthetic update after re-establishment",
        )
        self.assertEqual(result["correspondence_revision"], 3)
        self._communication(ticket, "Synthetic update after re-establishment")

    def test_selected_attachment_visibility_and_download(self):
        _, ticket, owner = self._portal_ticket("selected attachment")
        selected = self._file(ticket, f"{self.label}-selected.txt", "Synthetic selected evidence")
        internal = self._file(ticket, f"{self.label}-internal.txt", "Synthetic internal evidence")

        result = self._publish(
            resolution.add_customer_update,
            ticket,
            "Synthetic update with selected attachment",
            selected.name,
        )
        comm = self._communication(ticket, "Synthetic update with selected attachment")
        linked = frappe.get_doc("File", result["update_file"])
        self.assertEqual((linked.attached_to_doctype, linked.attached_to_name), (
            "Communication", comm.name,
        ))
        self.assertFalse(frappe.db.exists("File", {
            "attached_to_doctype": "Communication",
            "attached_to_name": comm.name,
            "name": internal.name,
        }))

        frappe.set_user(owner)
        activities = customer_ticket_api_guard.get_ticket_activities(ticket)
        attachments = activities["communications"][0]["attachments"]
        self.assertEqual([row["file_id"] for row in attachments], [linked.name])
        self.assertEqual([row["file_name"] for row in attachments], [selected.file_name])

        frappe.local.response = frappe._dict()
        from urllib.parse import parse_qs, urlsplit

        projected = urlsplit(attachments[0]["download_url"])
        self.assertEqual(projected.path, "/api/method/telephony.customer_ticket_resolution.download_customer_completion_evidence")
        parameters = {key: values[0] for key, values in parse_qs(projected.query).items()}
        self.assertEqual(parameters, {"ticket_name": ticket, "file_id": linked.name})
        frappe.get_attr(projected.path.rsplit("/", 1)[1])(**parameters)
        self.assertEqual(frappe.local.response.filecontent, "Synthetic selected evidence")

        with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
            resolution.download_customer_completion_evidence(ticket, file_id=internal.name)

        unrelated = frappe.get_doc({
            "doctype": "File",
            "file_name": f"{self.label}-unrelated.txt",
            "content": "Synthetic unrelated evidence",
            "is_private": 1,
        })
        unrelated.insert(ignore_permissions=True)
        self.addCleanup(self._delete_file, unrelated.name)
        frappe.set_user(self.tech)
        with self.assertRaises(frappe.PermissionError):
            self._publish(
                resolution.add_customer_update,
                ticket,
                "Synthetic unrelated attachment publication",
                unrelated.name,
            )
        self.assertFalse(frappe.db.exists("Communication", {
            "reference_doctype": "HD Ticket",
            "reference_name": ticket,
            "content": ["like", "%Synthetic unrelated attachment publication%"],
        }))

    def test_cross_customer_access_is_rejected(self):
        _, ticket, owner = self._portal_ticket("cross customer")
        selected = self._file(ticket, f"{self.label}-cross.txt", "Synthetic cross evidence")
        result = self._publish(
            resolution.add_customer_update, ticket, "Synthetic cross update", selected.name,
        )
        ticket_customer = frappe.db.get_value("HD Ticket", ticket, "customer")
        other = self._other_portal_user(ticket_customer)

        frappe.set_user(other)
        with self.assertRaises(frappe.PermissionError):
            customer_ticket_api_guard.get_ticket_activities(ticket)
        with self.assertRaises(frappe.PermissionError):
            resolution.download_customer_completion_evidence(ticket, file_id=result["update_file"])

        frappe.set_user(owner)
        self.assertTrue(customer_ticket_api_guard.get_ticket_activities(ticket)["communications"])

    def test_technical_only_resolution_remains_private(self):
        _, ticket, owner = self._portal_ticket("technical only")
        doc = frappe.get_doc("HD Ticket", ticket)
        doc.status = "Resolved"
        doc.resolution_details = "Synthetic technical-only resolution"
        doc.save(ignore_permissions=True)

        self.assertFalse(frappe.db.exists(RELATIONSHIP, {"ticket": ticket}))
        self.assertFalse(frappe.db.exists("Communication", {
            "reference_doctype": "HD Ticket", "reference_name": ticket,
        }))

        frappe.set_user(owner)
        activities = customer_ticket_api_guard.get_ticket_activities(ticket)
        self.assertEqual(activities["communications"], [])

    def test_email_relationship_cannot_be_converted_by_operational_action(self):
        ticket = self._ticket("email relationship")
        frappe.set_user(self.tech)
        correspondence._establish(ticket, "Email")

        with self.assertRaises(frappe.PermissionError):
            resolution.add_customer_update(ticket, "Synthetic Email conversion update")

        relationship = self._relationship(ticket)
        self.assertEqual((relationship.channel, relationship.revision), ("Email", 1))
        self.assertFalse(frappe.db.exists("Communication", {
            "reference_doctype": "HD Ticket", "reference_name": ticket,
        }))

    def test_legacy_customer_ticket_keeps_email_behaviour_without_portal_correspondence(self):
        ticket = self._ticket(
            "legacy email",
            custom_intake_method="",
            via_customer_portal=1,
            custom_request_source="Customer",
        )
        frappe.set_user(self.tech)

        self._publish(
            resolution.add_customer_update,
            ticket,
            "Synthetic legacy email update",
            None,
            self.identity["raised_by"],
        )

        self.assertFalse(frappe.db.exists(RELATIONSHIP, {"ticket": ticket}))
        comm = self._communication(ticket, "Synthetic legacy email update")
        self.assertEqual(comm.communication_medium, "Email")
        self.assertEqual(comm.recipients, self.identity["raised_by"])

    def test_unselected_internal_communication_and_activity_stay_private(self):
        _, ticket, owner = self._portal_ticket("internal activity privacy")
        internal = frappe.get_doc({
            "doctype": "Communication",
            "reference_doctype": "HD Ticket",
            "reference_name": ticket,
            "sender": self.tech,
            "content": "Synthetic internal activity",
            "communication_type": "Communication",
            "communication_medium": "Other",
            "sent_or_received": "Received",
        })
        # Simulate historical internal correspondence predating
        # the controlled Portal publication boundary.
        internal.custom_telectro_audience = "Internal"
        internal.set_new_name()
        internal.db_insert()

        self.assertTrue(
            frappe.db.exists("Communication", internal.name)
        )
        self._publish(resolution.add_customer_update, ticket, "Synthetic public activity")

        frappe.set_user(owner)
        activities = customer_ticket_api_guard.get_ticket_activities(ticket)
        self.assertEqual(len(activities["communications"]), 1)
        self.assertNotEqual(activities["communications"][0]["name"], internal.name)
        self.assertNotIn("Synthetic internal activity", str(activities))
