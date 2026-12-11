"""Portal publication checks through authenticated Frappe WSGI requests."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.app import application
from frappe.model.base_document import BaseDocument
from frappe.utils.password import set_encrypted_password
from helpdesk.helpdesk.doctype.hd_ticket.hd_ticket import HDTicket
from helpdesk.overrides.managed_hd_ticket import ManagedHDTicket
from werkzeug.test import Client
from werkzeug.wrappers import Response

from telephony import customer_ticket_resolution as resolution
from telephony import ticket_correspondence as correspondence
from telephony import ticket_portal_correspondence as portal
from telephony.ticket_reopening_evidence import RESOLUTION
from telephony.tests.test_portal_customer_communication import TestPortalCustomerCommunication as Fixtures


class TestPortalPublicationBoundary(TestCase):
    def setUp(self):
        self.site = frappe.local.site
        self.previous_user = frappe.session.user
        self.addCleanup(frappe.set_user, self.previous_user)
        frappe.set_user("Administrator")
        self.label = f"P21 fixture {uuid4().hex}"
        self.email = f"p21-{uuid4().hex}@example.invalid"
        self.key, self.secret = uuid4().hex, uuid4().hex
        self.tickets = []
        self.rollbacks = []
        self.addCleanup(self._cleanup)
        self.identity = Fixtures._portal_identity(self)
        self.enterContext(patch.object(frappe, "sendmail", side_effect=AssertionError("Unexpected email transport")))
        self.enterContext(patch("helpdesk.search.HelpdeskSearch.add_document", return_value=None))
        self.enterContext(patch("frappe.search.sqlite_search.SQLiteSearch._index_documents", return_value=None))
        self.enterContext(patch("frappe.desk.doctype.notification_log.notification_log.send_notification_email"))

        user = frappe.get_doc({
            "doctype": "User", "name": self.email, "email": self.email,
            "first_name": self.label, "enabled": 1, "user_type": "System User",
            "api_key": self.key, "language": "en",
        })
        BaseDocument.db_insert(user)
        for role in ("Agent", "TELECTRO-POC Role - Tech", "System Manager"):
            user.append("roles", {"role": role}).db_insert()
        set_encrypted_password("User", self.email, self.secret, fieldname="api_secret")

    def _ticket(self, **overrides):
        ticket = Fixtures._ticket(self, **overrides)
        self.tickets.append(ticket)
        return ticket

    def _file(self, ticket):
        return frappe.get_doc({
            "doctype": "File", "file_name": f"{self.label}.csv",
            "is_private": 1, "content": "fixture,value\nP21,synthetic\n",
            "attached_to_doctype": "HD Ticket", "attached_to_name": ticket,
        }).insert(ignore_permissions=True).name

    def _independent(self, callback):
        def work():
            frappe.init(site=self.site, force=True)
            frappe.connect()
            frappe.set_user("Administrator")
            try:
                return callback()
            finally:
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(work).result(20)

    def _request(self, action, method="POST", **data):
        dotted = action if "." in action else f"telephony.customer_ticket_resolution.{action}"
        return self._http(f"/api/method/{dotted}", method, **data)

    def _http(self, path, method="POST", **data):
        def work():
            client = Client(application, Response)
            kwargs = {"json": data} if method == "POST" else {"query_string": data}
            response = client.open(
                path, method=method,
                headers={"X-Frappe-Site-Name": self.site, "Authorization": f"token {self.key}:{self.secret}"},
                **kwargs,
            )
            return response.status_code, response.get_json()

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(work).result(20)

    def _snapshot(self, ticket):
        def read():
            relation = frappe.db.get_value(correspondence.RELATIONSHIP, {"ticket": ticket},
                                           ["name", "channel", "revision", "is_invalidated"], as_dict=True)
            messages = frappe.get_all("Communication", {
                "reference_doctype": "HD Ticket", "reference_name": ticket,
            }, pluck="name")
            files = frappe.get_all("File", {
                "attached_to_doctype": "Communication", "attached_to_name": ("in", messages),
            }, pluck="name") if messages else []
            return {
                "ticket": frappe.db.get_value("HD Ticket", ticket,
                                              ["status", "resolution_details", "custom_service_area"], as_dict=True),
                "relationship": relation,
                "resolution_evidence": frappe.db.count(RESOLUTION, {"ticket": ticket}),
                "audit": frappe.db.count(correspondence.AUDIT, {"correspondence": relation.name}) if relation else 0,
                "messages": sorted(messages),
                "files": sorted(files),
                "comments": frappe.db.count("Comment", {"reference_doctype": "HD Ticket", "reference_name": ticket}),
                "queue": frappe.db.count("Email Queue", {"reference_doctype": "HD Ticket", "reference_name": ticket}),
                "message_queue": frappe.db.count("Email Queue", {
                    "communication": ("in", messages),
                }) if messages else 0,
            }

        return self._independent(read)

    def _after_write_failure(self, write, check):
        def run(*args, **kwargs):
            result = write(*args, **kwargs)
            check(result)
            connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
            frappe.db.after_rollback.add(lambda: self.rollbacks.append(connection))
            raise frappe.ValidationError("P21 synthetic transaction failure")

        return run

    def _cleanup(self):
        frappe.db.rollback()
        frappe.set_user("Administrator")
        for ticket in self.tickets:
            messages = frappe.get_all("Communication", {
                "reference_doctype": "HD Ticket", "reference_name": ticket,
            }, pluck="name")
            for doctype, names in (("HD Ticket", [ticket]), ("Communication", messages)):
                if names:
                    filters = {"attached_to_doctype": doctype, "attached_to_name": ("in", names)}
                    for name in frappe.get_all("File", filters, pluck="name"):
                        frappe.delete_doc("File", name, force=True, ignore_permissions=True, delete_permanently=True)
            if messages:
                frappe.db.delete("Comment", {"reference_doctype": "Communication",
                                            "reference_name": ("in", messages)})
            relation = frappe.db.get_value(correspondence.RELATIONSHIP, {"ticket": ticket})
            if relation:
                frappe.db.delete(correspondence.AUDIT, {"correspondence": relation})
                frappe.db.delete(correspondence.RELATIONSHIP, {"name": relation})
            for doctype, filters in (
                (RESOLUTION, {"ticket": ticket}),
                ("Communication", {"reference_doctype": "HD Ticket", "reference_name": ticket}),
                ("Comment", {"reference_doctype": "HD Ticket", "reference_name": ticket}),
                ("HD Ticket Activity", {"ticket": ticket}),
                ("Version", {"ref_doctype": "HD Ticket", "docname": ticket}),
                ("HD Ticket", {"name": ticket, "subject": ("like", f"{self.label}%")}),
            ):
                frappe.db.delete(doctype, filters)
        frappe.db.delete("Has Role", {"parenttype": "User", "parent": self.email})
        frappe.db.delete("User", {"name": self.email})
        frappe.db.sql("DELETE FROM `__Auth` WHERE doctype = 'User' AND name = %s", self.email)
        frappe.clear_cache(user=self.email)
        frappe.db.commit()
        for ticket in self.tickets:
            self.assertFalse(frappe.db.exists("HD Ticket", ticket))
            self.assertFalse(frappe.db.exists(correspondence.RELATIONSHIP, {"ticket": ticket}))
        self.assertFalse(frappe.db.exists("File", {"file_name": ("like", f"{self.label}%")}))
        self.assertFalse(frappe.db.exists("User", self.email))
        print(f"TEST_FIXTURE_CLEANUP=PASS {self.label}", flush=True)
        frappe.db.rollback()

    def test_get_cannot_mutate_and_read_endpoint_still_works(self):
        ticket = self._ticket()
        relation = correspondence._establish(ticket, "Portal")
        correspondence._invalidate(ticket, expected_revision=relation.revision)
        frappe.db.commit()
        baseline = self._snapshot(ticket)
        for name, kwargs in (
            ("add_customer_update", {"update_note": "P21 forbidden GET"}),
            ("resolve_customer_ticket", {"resolution_note": "P21 forbidden GET"}),
            ("reestablish_customer_portal_correspondence", {"expected_revision": 2}),
        ):
            with self.subTest(name=name):
                status, response = self._request(name, method="GET", ticket_name=ticket, **kwargs)
                self.assertEqual(status, 403, response)
                self.assertEqual(self._snapshot(ticket), baseline)
        status, response = self._request("get_customer_portal_correspondence", method="GET", ticket_name=ticket)
        self.assertEqual(status, 200, response)
        self.assertEqual(response["message"]["revision"], 2)
        status, response = self._request("reestablish_customer_portal_correspondence", ticket_name=ticket,
                                         expected_revision=2)
        self.assertEqual(status, 200, response)
        self.assertEqual(self._snapshot(ticket)["relationship"].revision, 3)

    def test_request_rollback_after_each_publication_stage(self):
        ticket = self._ticket()
        source = self._file(ticket)
        frappe.db.commit()
        baseline = self._snapshot(ticket)

        def established(_):
            self.assertEqual(frappe.db.get_value(correspondence.RELATIONSHIP, {"ticket": ticket}, "revision"), 1)

        def communication(row):
            self.assertTrue(frappe.db.exists("Communication", row.name))

        def attachment(row):
            self.assertTrue(frappe.db.exists("File", row.name))
            self.assertEqual(row.attached_to_doctype, "Communication")

        def resolved(_):
            self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "status"), "Resolved")

        cases = (
            (resolution, "_create_customer_visible_portal_communication", lambda *args: None, established,
             "add_customer_update", {"update_note": "P21 rollback after establishment"}),
            (resolution, "_create_customer_visible_portal_communication",
             resolution._create_customer_visible_portal_communication, communication,
             "add_customer_update", {"update_note": "P21 rollback after communication"}),
            (resolution, "_attach_file_to_customer_communication", resolution._attach_file_to_customer_communication,
             attachment, "add_customer_update", {"update_note": "P21 rollback after attachment", "update_file": source}),
            (ManagedHDTicket, "_save", ManagedHDTicket._save, resolved,
             "resolve_customer_ticket", {"resolution_note": "P21 rollback after native resolution"}),
        )
        for owner, method, write, check, action, args in cases:
            with self.subTest(method=method, action=action):
                start = len(self.rollbacks)
                with patch.object(owner, method, self._after_write_failure(write, check)):
                    status, response = self._request(action, ticket_name=ticket, **args)
                self.assertEqual(status, 417, response)
                self.assertIn("P21 synthetic transaction failure", str(response))
                self.assertEqual(len(self.rollbacks), start + 1)
                self.assertEqual(self._snapshot(ticket), baseline)
                print(f"REQUEST_ROLLBACK=PASS {action} {method}", flush=True)

    def test_late_validated_context_invalidates_then_request_rolls_back(self):
        ticket = self._ticket()
        frappe.db.commit()
        status, response = self._request("add_customer_update", ticket_name=ticket, update_note="P21 baseline")
        self.assertEqual(status, 200, response)
        baseline = self._snapshot(ticket)

        native = ManagedHDTicket.run_before_save_methods
        check = portal.require_current_portal_publication
        observed = []

        def late_context_change(doc):
            native(doc)
            if str(doc.name) == ticket:
                doc.custom_service_area = "SIM"

        def observe(context):
            observed.append(frappe.db.get_value(correspondence.RELATIONSHIP, {"ticket": ticket},
                                                ["revision", "is_invalidated"]))
            return check(context)

        with (
            patch.object(ManagedHDTicket, "run_before_save_methods", late_context_change),
            patch.object(portal, "require_current_portal_publication", side_effect=observe),
            patch.object(resolution, "_create_customer_visible_portal_communication") as publish,
        ):
            status, response = self._request("resolve_customer_ticket", ticket_name=ticket,
                                             resolution_note="P21 forbidden superseded publication")
        self.assertEqual(status, 417, response)
        self.assertEqual(observed, [(2, 1)])
        publish.assert_not_called()
        self.assertEqual(self._snapshot(ticket), baseline)

    def test_resolution_never_uses_native_email_feedback(self):
        ticket = self._ticket(via_customer_portal=0, key=uuid4().hex)
        source = self._file(ticket)
        frappe.db.commit()
        with (
            patch.object(HDTicket, "handle_email_feedback", side_effect=AssertionError("Native mail feedback")),
            patch.object(HDTicket, "on_communication_update", side_effect=AssertionError("Native reply callback")),
        ):
            status, response = self._request("resolve_customer_ticket", ticket_name=ticket,
                                             resolution_note="P21 valid resolution", completion_file=source)
        self.assertEqual(status, 200, response)
        snapshot = self._snapshot(ticket)
        self.assertEqual(snapshot["ticket"].status, "Resolved")
        self.assertEqual(snapshot["resolution_evidence"], 1)
        self.assertEqual((snapshot["relationship"].revision, snapshot["relationship"].is_invalidated), (1, 0))
        self.assertEqual((len(snapshot["messages"]), len(snapshot["files"]), snapshot["queue"],
                          snapshot["message_queue"]), (1, 1, 0, 0))

    def test_native_and_generic_reply_are_denied_even_with_forged_initial_flag(self):
        ticket = self._ticket()
        relation = correspondence._establish(ticket, "Portal")
        correspondence._invalidate(ticket, expected_revision=relation.revision)
        frappe.db.commit()
        baseline = self._snapshot(ticket)
        for route, args in (
            (f"/api/v2/document/HD Ticket/{ticket}/method/reply_via_agent", {"message": "P21 native reply"}),
            (f"/api/v2/document/HD Ticket/{ticket}/method/create_communication_via_contact",
             {"message": "P21 fake first message", "new_ticket": True}),
            ("/api/method/frappe.core.doctype.communication.email.make",
             {"doctype": "HD Ticket", "name": ticket, "content": "P21 generic reply",
              "recipients": "p21-recipient@example.invalid", "send_email": 1}),
        ):
            with self.subTest(route=route):
                status, response = self._http(route, **args)
                self.assertEqual(status, 403, response)
                self.assertIn("Portal", str(response))
                self.assertEqual(self._snapshot(ticket), baseline)

    def test_native_legacy_email_reply_keeps_its_delivery_path(self):
        ticket = self._ticket(custom_intake_method="", via_customer_portal=0)
        initial = frappe.get_doc({
            "doctype": "Communication", "communication_medium": "Email",
            "communication_type": "Communication", "sent_or_received": "Received",
            "reference_doctype": "HD Ticket", "reference_name": ticket,
            "sender": self.identity["raised_by"], "subject": self.label,
            "content": "P21 legacy inbound fixture", "message_id": f"{uuid4().hex}@example.invalid",
        })
        BaseDocument.db_insert(initial)
        frappe.db.commit()
        native = type(frappe.local.db).get_single_value

        def enable_reply(db, doctype, field, *args, **kwargs):
            if (doctype, field) == ("HD Settings", "enable_reply_email_via_agent"):
                return 1
            return native(db, doctype, field, *args, **kwargs)

        with (
            patch.object(type(frappe.local.db), "get_single_value", enable_reply),
            patch.object(HDTicket, "skip_email_workflow", return_value=False),
            patch.object(HDTicket, "sender_email", return_value=SimpleNamespace(
                name="Helpdesk", email_id="p21-legacy-sender@example.invalid",
            )),
            patch.object(frappe, "sendmail") as transport,
        ):
            status, response = self._http(f"/api/v2/document/HD Ticket/{ticket}/method/reply_via_agent",
                                          message="P21 legacy native reply")
        self.assertEqual(status, 200, response)
        transport.assert_called_once()
        self.assertEqual(str(transport.call_args.kwargs["reference_name"]), ticket)
        self.assertEqual(transport.call_args.kwargs["in_reply_to"], initial.name)
        self.assertEqual(len(self._snapshot(ticket)["messages"]), 2)

    def test_ticket_notifications_keep_non_email_channels(self):
        from frappe.email.doctype.notification import notification

        ticket = self._ticket()
        for channel in ("Email", "System Notification"):
            name = f"{self.label} {channel}"
            BaseDocument.db_insert(frappe.get_doc({
                "doctype": "Notification", "name": name, "document_type": "HD Ticket",
                "enabled": 1, "channel": channel, "event": "Save",
            }))
        doc = frappe.get_doc("HD Ticket", ticket)
        doc.flags.notifications = [frappe._dict(name=f"{self.label} Email", event="Save")]
        with patch.object(notification, "evaluate_alert") as evaluate:
            doc.run_notifications("on_update")
        evaluate.assert_called_once()
        self.assertEqual(evaluate.call_args.args[1], f"{self.label} System Notification")

    def test_native_queue_blocks_direct_and_communication_references(self):
        ticket = self._ticket()
        frappe.db.commit()
        status, response = self._request("add_customer_update", ticket_name=ticket, update_note="P21 queue anchor")
        self.assertEqual(status, 200, response)
        message = response["message"]["communication"]
        for reference in (
            {"reference_doctype": "HD Ticket", "reference_name": ticket},
            {"reference_doctype": "Communication", "reference_name": message},
            {"communication": message},
        ):
            queue = frappe.get_doc({
                "doctype": "Email Queue", "message": "P21 queue fixture", "sender": self.email,
                "recipients": [{"recipient": "p21-recipient@example.invalid"}],
                **reference,
            })
            with self.assertRaisesRegex(frappe.PermissionError, "Portal"):
                queue.insert(ignore_permissions=True)
            with patch("telephony.managed_email_queue.EmailQueue.send", side_effect=AssertionError("Queue transport")):
                self.assertIsNone(queue.send(force_send=True))
        comm = frappe.get_doc("Communication", message)
        comm.communication_medium = "Email"
        with self.assertRaises(frappe.PermissionError):
            comm.save(ignore_permissions=True)
        self.assertEqual(self._snapshot(ticket)["message_queue"], 0)


class TestPortalNativeIntake(TestCase):
    def test_first_requester_communication_still_uses_native_intake(self):
        from telephony.tests.test_ticket_intake_method import TestTicketIntakeMethod

        fixture = TestTicketIntakeMethod()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        owner = fixture.use_customer()
        ticket = fixture.dispatch("create_portal_ticket", fixture.payload("P21 native intake",
                                  description="P21 initial Portal request"))
        match = frappe.db.get_value("Communication", {
            "reference_doctype": "HD Ticket", "reference_name": ticket.name,
        }, ["sender", "sent_or_received", "custom_telectro_audience"])
        self.assertEqual(match, (owner, "Received", "Customer"))
