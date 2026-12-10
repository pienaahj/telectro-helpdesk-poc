"""Authenticated follow-up integration against synthetic, isolated DEV records."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

import frappe
from frappe.app import application
from frappe.model.base_document import BaseDocument
from frappe.utils.password import set_encrypted_password
from werkzeug.test import Client
from werkzeug.wrappers import Response

from telephony import authority_state, customer_followup_notifications, customer_ticket_followup
from telephony import ticket_correspondence
from telephony import ticket_reopening_evidence as evidence
from telephony.task_notification_outbox import INTENT_DOCTYPE
from telephony.tests import test_portal_customer_communication

FOLLOWUP = "/api/method/telephony.customer_ticket_followup.add_customer_followup"
UPLOAD = "telephony.customer_ticket_followup.upload_customer_followup_attachment"


class TestCustomerTicketFollowup(TestCase):
    def setUp(self):
        self.assertTrue(frappe.conf.get("encryption_key"), "DEV needs its existing site encryption key")
        self.site = frappe.local.site
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user("Administrator")
        self.label = f"P22A {uuid4().hex}"
        self.identity = test_portal_customer_communication.TestPortalCustomerCommunication._portal_identity(self)
        other = test_portal_customer_communication.TestPortalCustomerCommunication._other_portal_user(self, self.identity["customer"])
        from helpdesk.utils import get_customer
        foreign_customer = next(iter(get_customer(other)))
        self.users, self.tickets, self.credentials = {}, [], {}
        self.addCleanup(self._cleanup)
        self.actor = self._user("Website User", ("Customer",), self.identity["customer"])
        self.peer = self._user("Website User", ("Customer",), self.identity["customer"])
        self.foreign = self._user("Website User", ("Customer",), foreign_customer)
        self.identity.update(raised_by=self.actor, contact=self.users[self.actor])
        self.sendmail = self.enterContext(patch.object(
            frappe, "sendmail", side_effect=AssertionError("Unexpected email transport"),
        ))
        self.addCleanup(self.sendmail.assert_not_called)
        self.enterContext(patch("helpdesk.search.HelpdeskSearch.add_document", return_value=None))
        self.enterContext(patch("frappe.search.sqlite_search.SQLiteSearch._index_documents", return_value=None))

    def _user(self, user_type, roles, customer=None):
        user = f"p22a-{uuid4().hex}@example.invalid"
        key, secret = uuid4().hex, uuid4().hex
        row = frappe.get_doc({
            "doctype": "User", "name": user, "email": user, "first_name": self.label,
            "enabled": 1, "user_type": user_type, "api_key": key, "language": "en",
        })
        BaseDocument.db_insert(row)
        for role in roles:
            row.append("roles", {"role": role}).db_insert()
        contact = None
        if customer:
            contact = frappe.get_doc({
                "doctype": "Contact", "name": user, "email_id": user,
                "first_name": self.label, "user": user,
                "links": [{"link_doctype": "HD Customer", "link_name": customer}],
            })
            BaseDocument.db_insert(contact)
            for link in contact.links:
                link.db_insert()
        self.users[user] = contact.name if contact else None
        self.credentials[user] = f"token {key}:{secret}"
        set_encrypted_password("User", user, secret, fieldname="api_secret")
        frappe.clear_cache(user=user)
        return user

    def _ticket(self, **values):
        status = values.get("status", "Open")
        values.setdefault("status_category", frappe.db.get_value("HD Ticket Status", status, "category"))
        values.setdefault("agent_group", "CCTV")
        values.setdefault("ticket_type", "Faults")
        values.setdefault("custom_severity", "Sev3")
        values.setdefault("custom_contextual_assignment_hold", 1)
        ticket = test_portal_customer_communication.TestPortalCustomerCommunication._ticket(self, "follow-up", **values)
        self.tickets.append(ticket)
        return ticket

    def _request_here(self, user, path, **kwargs):
        headers = {"X-Frappe-Site-Name": self.site}
        if user:
            headers["Authorization"] = self.credentials[user]
        response = Client(application, Response).open(path, headers=headers, **kwargs)
        return response.status_code, response.get_json()

    def _request(self, user, path, **kwargs):
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(self._request_here, user, path, **kwargs).result(20)

    def _submission(self, ticket, **values):
        return {
            "ticket_name": ticket, "message": "Synthetic Customer follow-up",
            "submission_id": str(uuid4()), **values,
        }

    def _upload(self, ticket, **values):
        return self._request(self.actor, "/api/method/upload_file", method="POST", data={
            "doctype": "HD Ticket", "docname": ticket, "method": UPLOAD,
            "is_private": "1", **values,
        })

    def _fresh(self, callback):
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

    def _snapshot(self, ticket):
        def read():
            messages = frappe.get_all("Communication", filters={
                "reference_doctype": "HD Ticket", "reference_name": ticket,
            }, fields=["name", "sender", "custom_telectro_audience"], order_by="name")
            names = [row.name for row in messages]
            files = frappe.get_all("File", filters={"attached_to_doctype": "HD Ticket", "attached_to_name": ticket},
                                   fields=["name", "file_name", "is_private"], order_by="name")
            linked = frappe.get_all("File", filters={
                "attached_to_doctype": "Communication", "attached_to_name": ("in", names),
            }, fields=["name", "file_name", "is_private"], order_by="name") if names else []
            relationship = frappe.db.get_value(ticket_correspondence.RELATIONSHIP, {"ticket": ticket},
                                               ["name", "revision", "is_invalidated"], as_dict=True)
            return {
                "ticket": frappe.db.get_value("HD Ticket", ticket, [
                    "status", "status_category", "first_responded_on", "resolution_details", "_assign",
                    "resolution_date", "resolution_time", "resolution_by",
                ], as_dict=True),
                "messages": messages, "files": files, "linked": linked,
                "actions": frappe.get_all("HD Ticket Activity", filters={"ticket": ticket}, pluck="name", order_by="name"),
                "assignments": frappe.get_all("ToDo", filters={
                    "reference_type": "HD Ticket", "reference_name": ticket,
                }, fields=["name", "allocated_to", "status"], order_by="name"),
                "resolutions": frappe.get_all(evidence.RESOLUTION, filters={"ticket": ticket},
                                              fields=["*"], order_by="name"),
                "reopenings": frappe.get_all(evidence.REOPENING, filters={"ticket": ticket},
                                             fields=["*"], order_by="name"),
                "reopening_summary": evidence.reopening_summary(ticket),
                "relationship": relationship,
                "audits": frappe.db.count(ticket_correspondence.AUDIT, {
                    "correspondence": relationship.name,
                }) if relationship else 0,
                "intents": frappe.get_all(INTENT_DOCTYPE, filters={"ticket": ticket}, fields=[
                    "name", "event_id", "recipient", "action", "status", "email_status",
                    "in_app_status", "notification_log",
                ], order_by="recipient"),
                "alerts": frappe.get_all("Notification Log", filters={
                    "document_type": "HD Ticket", "document_name": ticket,
                }, pluck="name", order_by="name"),
                "queue": frappe.db.count("Email Queue", {"reference_name": ticket}),
                "linked_queue": frappe.db.count("Email Queue", {
                    "communication": ("in", names),
                }) if names else 0,
            }
        return self._fresh(read)

    def _cleanup(self):
        frappe.db.rollback()
        frappe.set_user("Administrator")
        for ticket in self.tickets:
            messages = frappe.get_all("Communication", filters={
                "reference_doctype": "HD Ticket", "reference_name": ticket,
            }, pluck="name")
            for doctype, references in (("HD Ticket", [ticket]), ("Communication", messages)):
                if references:
                    for file in frappe.get_all("File", filters={
                        "attached_to_doctype": doctype, "attached_to_name": ("in", references),
                    }, pluck="name"):
                        frappe.delete_doc("File", file, force=True, ignore_permissions=True, delete_permanently=True)
            relation = frappe.db.get_value(ticket_correspondence.RELATIONSHIP, {"ticket": ticket})
            if relation:
                frappe.db.delete(ticket_correspondence.AUDIT, {"correspondence": relation})
                frappe.db.delete(ticket_correspondence.RELATIONSHIP, {"name": relation})
            for doctype, filters in (
                (evidence.REOPENING, {"ticket": ticket}),
                (evidence.RESOLUTION, {"ticket": ticket}),
                ("ToDo", {"reference_type": "HD Ticket", "reference_name": ticket}),
                ("DocShare", {"share_doctype": "HD Ticket", "share_name": ticket}),
                (INTENT_DOCTYPE, {"ticket": ticket}),
                ("Notification Log", {"document_type": "HD Ticket", "document_name": ticket}),
                ("HD Notification", {"reference_ticket": ticket}),
                ("Communication", {"reference_doctype": "HD Ticket", "reference_name": ticket}),
                ("Comment", {"reference_doctype": "HD Ticket", "reference_name": ticket}),
                ("HD Ticket Activity", {"ticket": ticket}),
                ("Version", {"ref_doctype": "HD Ticket", "docname": ticket}),
                ("HD Ticket", {"name": ticket, "subject": ("like", f"{self.label}%")}),
            ):
                frappe.db.delete(doctype, filters)
        for user, contact in self.users.items():
            if contact:
                for child in ("Dynamic Link", "Contact Email", "Contact Phone"):
                    frappe.db.delete(child, {"parenttype": "Contact", "parent": contact})
                frappe.db.delete("Contact", {"name": contact})
            frappe.db.delete("Has Role", {"parenttype": "User", "parent": user})
            frappe.db.delete("User", {"name": user})
            frappe.db.sql("DELETE FROM `__Auth` WHERE doctype = 'User' AND name = %s", user)
            frappe.clear_cache(user=user)
        frappe.db.commit()

    def _staff(self):
        return self._user("System User", ("Agent", "TELECTRO-POC Role - Tech"))

    def _share(self, ticket, user):
        BaseDocument.db_insert(frappe.get_doc({
            "doctype": "DocShare", "name": uuid4().hex, "share_doctype": "HD Ticket",
            "share_name": ticket, "user": user, "read": 1, "everyone": 0,
        }))

    def test_same_customer_lifecycle_and_native_p21_entry_remains_contained(self):
        for status in ("Open", "Replied", "Resolved"):
            with self.subTest(status=status):
                ticket = self._ticket(status=status, resolution_details="Preserved completion evidence")
                if status == "Resolved":
                    relation = ticket_correspondence._establish(ticket, "Portal")
                    ticket_correspondence._invalidate(ticket, expected_revision=relation.revision)
                initial = frappe.get_doc({
                    "doctype": "Communication", "name": uuid4().hex, "communication_type": "Communication",
                    "communication_medium": "Email", "sent_or_received": "Received",
                    "reference_doctype": "HD Ticket", "reference_name": ticket,
                    "sender": self.actor, "content": "Synthetic prior Customer request",
                    "custom_telectro_audience": "Customer",
                })
                BaseDocument.db_insert(initial)
                frappe.db.commit()
                baseline = self._snapshot(ticket)
                for actor in (self.foreign, None):
                    code, body = self._request(actor, FOLLOWUP, method="POST", json=self._submission(ticket))
                    self.assertEqual(code, 403, body)

                code, body = self._request(self.peer, FOLLOWUP, method="GET", query_string=self._submission(ticket))
                self.assertEqual(code, 403, body)
                code, body = self._request(
                    self.peer, f"/api/v2/document/HD Ticket/{ticket}/method/create_communication_via_contact",
                    method="POST", json={"message": "Native follow-up must remain blocked"},
                )
                self.assertEqual(code, 403, body)
                code, body = self._request(self.peer, FOLLOWUP, method="POST", json=self._submission(ticket))
                self.assertEqual(code, 200, body)
                result = self._snapshot(ticket)
                self.assertEqual(result["ticket"]["status"], "Open")
                self.assertEqual(result["ticket"]["resolution_details"], "Preserved completion evidence")
                self.assertEqual(result["ticket"]["first_responded_on"], baseline["ticket"]["first_responded_on"])
                self.assertEqual(result["relationship"], baseline["relationship"])
                self.assertEqual(result["audits"], baseline["audits"])
                self.assertTrue(set(baseline["actions"]).issubset(result["actions"]))
                messages = {row.name: row for row in result["messages"]}
                self.assertEqual(messages[initial.name].sender, self.actor)
                followup = messages[body["message"]["communication"]]
                self.assertEqual(followup.sender, self.peer)
                self.assertEqual(followup.custom_telectro_audience, "Customer")
                self.assertEqual(result["queue"] + result["linked_queue"], 0)

    def test_closed_archived_and_rated_are_denied_in_api_and_capability(self):
        for values in ({"status": "Closed"}, {"status": "Archived"}, {"status": "Resolved", "feedback_rating": 4}):
            ticket = self._ticket(**values)
            frappe.db.commit()
            baseline = self._snapshot(ticket)
            code, body = self._request(self.actor, FOLLOWUP, method="POST", json=self._submission(ticket))
            self.assertNotEqual(code, 200, body)
            code, body = self._request(self.actor, "/api/method/helpdesk.helpdesk.doctype.hd_ticket.api.get_one",
                                       method="GET", query_string={"name": ticket, "is_customer_portal": 1})
            self.assertEqual(code, 200, body)
            self.assertFalse(body["message"]["portal_followup"])
            self.assertEqual(self._snapshot(ticket), baseline)

    def test_multipart_selection_relink_copy_and_framework_rollback(self):
        ticket, other = self._ticket(), self._ticket()
        frappe.db.commit()
        code, body = self._upload(ticket, file_url="/private/files/unapproved.csv", file_name="upload.csv")
        self.assertEqual(code, 403, body)
        code, body = self._upload(ticket, file=(BytesIO(b"approved evidence"), f"{self.label}.csv"))
        self.assertEqual(code, 200, body)
        entry = body["message"]
        for target, attachment in (
            (other, entry), (ticket, {"name": entry["name"]}),
            (ticket, {**entry, "followup_receipt": "0" * 64}),
        ):
            code, body = self._request(self.actor, FOLLOWUP, method="POST",
                                       json=self._submission(target, attachments=[attachment]))
            self.assertEqual(code, 403, body)

        before = self._snapshot(ticket)
        payload = self._submission(ticket, attachments=[entry])
        rolled_back = Event()

        def fail_after_native(ticket_doc, _comm, _actor, *, reopened):
            self.assertEqual(frappe.db.get_value("File", entry["name"], "attached_to_doctype"), "Communication")
            frappe.db.after_rollback.add(rolled_back.set)
            raise frappe.ValidationError("Synthetic post-relink failure")

        with patch.object(customer_followup_notifications, "capture_followup_notifications", fail_after_native):
            code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertNotEqual(code, 200, body)
        self.assertTrue(rolled_back.is_set())
        self.assertEqual(self._snapshot(ticket), before)

        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertEqual(code, 200, body)
        after = self._snapshot(ticket)
        self.assertEqual([f.name for f in after["linked"]], [entry["name"]])
        self.assertEqual(len(after["files"]), 1)
        self.assertNotEqual(after["files"][0].name, entry["name"])
        self.assertTrue(after["files"][0].is_private)
        self.assertEqual(after["files"][0].file_name, entry["file_name"])
        code, body = self._request(
            self.peer, "/api/method/helpdesk.helpdesk.doctype.hd_ticket.api.get_ticket_activities",
            method="GET", query_string={"ticket": ticket},
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["message"]["communications"][0]["attachments"], [{
            "file_id": entry["name"], "file_name": entry["file_name"],
        }])

    def test_identical_retry_returns_original_communication_after_relink(self):
        ticket = self._ticket()
        frappe.db.commit()
        attachments = []
        for part in ("first", "second"):
            code, body = self._upload(ticket, file=(
                BytesIO(part.encode()), f"{self.label} {part}.csv",
            ))
            self.assertEqual(code, 200, body)
            attachments.append(body["message"])

        payload = self._submission(ticket, message="<p>Synthetic retry</p>", attachments=attachments)
        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertEqual(code, 200, body)
        original = body["message"]["communication"]
        self.assertFalse(body["message"]["duplicate"])
        saved = self._snapshot(ticket)
        self.assertEqual({file.name for file in saved["linked"]}, {file["name"] for file in attachments})

        for retry in (
            payload,
            {**payload, "attachments": [
                {"name": file["name"], "followup_receipt": file["followup_receipt"]}
                for file in reversed(attachments)
            ]},
        ):
            code, body = self._request(self.actor, FOLLOWUP, method="POST", json=retry)
            self.assertEqual(code, 200, body)
            self.assertEqual(body["message"], {"communication": original, "duplicate": True})
            self.assertEqual(self._snapshot(ticket), saved)

    def test_changed_retry_conflicts_without_mutating_original(self):
        ticket = self._ticket()
        frappe.db.commit()
        attachments = []
        for part in ("original", "replacement"):
            code, body = self._upload(ticket, file=(
                BytesIO(part.encode()), f"{self.label} {part}.csv",
            ))
            self.assertEqual(code, 200, body)
            attachments.append(body["message"])

        original_file, replacement = attachments
        payload = self._submission(ticket, attachments=[original_file])
        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertEqual(code, 200, body)
        original_message = body["message"]["communication"]
        saved = self._snapshot(ticket)

        for changes in (
            {"message": payload["message"] + " with an edit"},
            {"attachments": []},
            {"attachments": attachments},
            {"attachments": [replacement]},
        ):
            with self.subTest(changes=changes):
                code, body = self._request(
                    self.actor, FOLLOWUP, method="POST", json={**payload, **changes},
                )
                self.assertEqual(code, 409, body)
                self.assertEqual(body["exc_type"], "FollowupSubmissionConflict")
                self.assertEqual(self._snapshot(ticket), saved)

        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["message"], {"communication": original_message, "duplicate": True})

    def test_assignment_collaboration_capture_failure_and_duplicate(self):
        tech, collaborator, former = self._staff(), self._staff(), self._staff()
        ticket = self._ticket(status="Resolved", _assign=json.dumps([tech]))
        for user, status in ((tech, "Open"), (former, "Cancelled")):
            BaseDocument.db_insert(frappe.get_doc({
                "doctype": "ToDo", "name": uuid4().hex, "reference_type": "HD Ticket",
                "reference_name": ticket, "allocated_to": user, "status": status,
                "description": self.label,
            }))
        self._share(ticket, collaborator)

        frappe.db.set_value(
            "HD Ticket",
            ticket,
            "_assign",
            json.dumps([tech]),
            update_modified=False,
        )

        frappe.db.commit()

        baseline = self._snapshot(ticket)
        self.assertEqual(
            json.loads(baseline["ticket"]["_assign"] or "[]"),
            [tech],
        )
        payload = self._submission(ticket)
        write_alert = customer_followup_notifications._create_notification_log

        def fail_after_alert(**kwargs):
            write_alert(**kwargs)
            raise frappe.ValidationError("Synthetic capture failure after in-app alert")

        with patch.object(customer_followup_notifications, "_create_notification_log", fail_after_alert):
            code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertNotEqual(code, 200, body)
        self.assertEqual(self._snapshot(ticket), baseline)

        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertEqual(code, 200, body)
        result = self._snapshot(ticket)
        self.assertEqual({row.recipient for row in result["intents"]}, {tech, collaborator})
        self.assertEqual(len(result["alerts"]), 2)
        for intent in result["intents"]:
            self.assertEqual(intent.action, "customer_reopen")
            self.assertEqual(intent.event_id, body["message"]["communication"])
            self.assertEqual((intent.email_status, intent.in_app_status), ("Pending", "Created"))
            self.assertIn(intent.notification_log, result["alerts"])
        self.assertEqual(result["ticket"]["_assign"], baseline["ticket"]["_assign"])
        self.assertEqual(result["assignments"], baseline["assignments"])
        self.assertEqual(result["queue"] + result["linked_queue"], 0)
        code, retry = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertEqual(code, 200, retry)
        self.assertTrue(retry["message"]["duplicate"])
        self.assertEqual(self._snapshot(ticket), result)

    def test_closed_assignment_reactivation_rolls_back_reopen(self):
        from helpdesk.helpdesk.doctype.hd_ticket.hd_ticket import HDTicket

        former = self._staff()
        ticket = self._ticket(status="Resolved")
        todo = uuid4().hex
        BaseDocument.db_insert(frappe.get_doc({
            "doctype": "ToDo", "name": todo, "reference_type": "HD Ticket",
            "reference_name": ticket, "allocated_to": former, "status": "Closed",
            "description": self.label,
        }))
        frappe.db.commit()
        baseline = self._snapshot(ticket)
        native_followup = HDTicket.create_communication_via_contact

        def run_and_reactivate(doc, *args, **kwargs):
            native_followup(doc, *args, **kwargs)
            past = frappe.get_doc("ToDo", todo)
            past.status = "Open"
            past.save(ignore_permissions=True)

        with patch.object(HDTicket, "create_communication_via_contact", run_and_reactivate):
            code, body = self._request(self.actor, FOLLOWUP, method="POST", json=self._submission(ticket))
        self.assertNotEqual(code, 200, body)
        self.assertIn("reactivate a past assignment", str(body))
        self.assertEqual(self._snapshot(ticket), baseline)

    def test_authority_precedes_ticket_and_concurrent_followups_retry(self):
        first, second = self._ticket(), self._ticket()
        frappe.db.commit()
        entered, release = Event(), Event()
        lock = customer_ticket_followup._locked_ticket

        def pause(ticket_name):
            authority_state._require_root()
            ticket = lock(ticket_name)
            if str(ticket_name) == first:
                entered.set()
                self.assertTrue(release.wait(8))
            return ticket

        payload = self._submission(second)
        with patch.object(customer_ticket_followup, "_locked_ticket", pause):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self._request_here, self.actor, FOLLOWUP, method="POST",
                                      json=self._submission(first))
                try:
                    self.assertTrue(entered.wait(8))
                    code, body = self._request(self.peer, FOLLOWUP, method="POST", json=payload)
                    self.assertNotEqual(code, 200, body)
                finally:
                    release.set()
                self.assertEqual(pending.result(15)[0], 200)
        self.assertFalse(self._snapshot(second)["messages"])
        self.assertEqual(self._request(self.peer, FOLLOWUP, method="POST", json=payload)[0], 200)

    def test_supported_contact_membership_revocation_serializes(self):
        ticket = self._ticket()
        frappe.db.commit()
        locked, release = Event(), Event()

        def revoke():
            frappe.init(site=self.site, force=True)
            frappe.connect()
            frappe.set_user("Administrator")
            try:
                contact = frappe.get_doc("Contact", self.users[self.peer])
                contact.set("links", [])
                contact.save()
                locked.set()
                self.assertTrue(release.wait(8))
                frappe.db.commit()
            finally:
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(revoke)
            try:
                self.assertTrue(locked.wait(8))
                code, body = self._request(self.peer, FOLLOWUP, method="POST", json=self._submission(ticket))
                self.assertNotEqual(code, 200, body)
            finally:
                release.set()
            pending.result(15)
        code, body = self._request(self.peer, FOLLOWUP, method="POST", json=self._submission(ticket))
        self.assertEqual(code, 403, body)
        self.assertFalse(self._snapshot(ticket)["messages"])

    def _assign_for_resolution(self, ticket, technician):
        todo = frappe.get_doc({
            "doctype": "ToDo", "name": uuid4().hex, "reference_type": "HD Ticket",
            "reference_name": ticket, "allocated_to": technician, "status": "Open",
            "description": self.label,
        })
        BaseDocument.db_insert(todo)
        frappe.db.set_value("HD Ticket", ticket, "_assign", json.dumps([technician]))
        return todo.name

    def _resolve_technically(self, ticket):
        doc = frappe.get_doc("HD Ticket", ticket)
        doc.status = "Resolved"
        doc.status_category = "Resolved"
        doc.resolution_details = "Synthetic technical resolution"
        doc.save()

    def test_technical_resolution_records_owner_before_cleanup_and_only_on_transition(self):
        technician = self._staff()
        ticket = self._ticket()
        todo = self._assign_for_resolution(ticket, technician)
        with self.assertRaisesRegex(frappe.ValidationError, "native Ticket save lifecycle"):
            frappe.get_doc("HD Ticket", ticket).db_set("status", "Resolved")
        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "status"), "Open")
        self._resolve_technically(ticket)
        frappe.db.commit()

        first = self._snapshot(ticket)
        resolution, = first["resolutions"]
        self.assertEqual(resolution.accountability, "Assigned")
        self.assertEqual(resolution.accountable_technician, technician)
        self.assertEqual(resolution.assignment_todo, todo)
        self.assertEqual(resolution.resolved_by, "Administrator")
        self.assertNotEqual(resolution.resolved_by, resolution.accountable_technician)
        self.assertTrue(resolution.resolved_at)
        self.assertEqual(first["assignments"], [
            {"name": todo, "allocated_to": technician, "status": "Cancelled"},
        ])
        self.assertEqual(first["messages"], [])
        self.assertIsNone(first["relationship"])

        self._resolve_technically(ticket)
        frappe.db.commit()
        after_save = self._snapshot(ticket)
        self.assertEqual(after_save["resolutions"], first["resolutions"])
        self.assertEqual(after_save["assignments"], first["assignments"])

    def test_reopening_links_latest_resolution_in_each_cycle_and_exact_retry_is_unique(self):
        technician = self._staff()
        ticket = self._ticket()
        communication_names = set()
        assignment_names = set()
        previous_evidence = None
        for cycle in range(1, 3):
            if cycle == 1:
                assignment_names.add(self._assign_for_resolution(ticket, technician))
            self._resolve_technically(ticket)
            frappe.db.commit()
            before = self._snapshot(ticket)
            resolution = before["resolutions"][-1]
            self.assertEqual(len(before["resolutions"]), cycle)
            if previous_evidence is not None:
                self.assertGreater(resolution.name, previous_evidence)
            previous_evidence = resolution.name
            self.assertEqual(resolution.accountability, "Assigned" if cycle == 1 else "Unassigned")

            payload = self._submission(ticket)
            code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
            self.assertEqual(code, 200, body)
            communication = body["message"]["communication"]
            self.assertNotIn(communication, communication_names)
            communication_names.add(communication)
            after = self._snapshot(ticket)
            self.assertEqual(after["reopening_summary"], {"classification": "Reopened", "reopen_count": cycle})
            event, = (row for row in after["reopenings"] if row.communication == communication)
            self.assertEqual(event.ticket, ticket)
            self.assertEqual(event.reopened_by, self.actor)
            self.assertTrue(event.reopened_at)
            self.assertEqual(event.resolution_evidence, str(resolution.name))
            self.assertEqual(event.accountability, resolution.accountability)
            self.assertEqual(event.previous_accountable_technician or None, technician if cycle == 1 else None)
            self.assertEqual(after["resolutions"], before["resolutions"])
            self.assertEqual(after["assignments"], before["assignments"])
            self.assertEqual({row.name for row in after["assignments"]}, assignment_names)

            code, retry = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
            self.assertEqual(code, 200, retry)
            self.assertEqual(retry["message"], {"communication": communication, "duplicate": True})
            self.assertEqual(self._snapshot(ticket), after)

    def test_legacy_reopening_keeps_sla_evidence_and_does_not_infer_owner(self):
        technician = self._staff()
        ticket = self._ticket(
            status="Resolved", resolution_date="2026-01-07 15:16:17",
            resolution_time=7500, resolution_by="2026-01-08 16:17:18",
        )
        todo = self._assign_for_resolution(ticket, technician)
        frappe.db.set_value("ToDo", todo, "status", "Cancelled")
        frappe.db.set_value("HD Ticket", ticket, "_assign", "[]")
        frappe.db.commit()
        before = self._snapshot(ticket)
        self.assertEqual(before["reopening_summary"], {"classification": None, "reopen_count": 0})
        self.assertFalse(before["resolutions"])

        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=self._submission(ticket))
        self.assertEqual(code, 200, body)
        after = self._snapshot(ticket)
        event, = after["reopenings"]
        self.assertFalse(event.previous_accountable_technician)
        self.assertFalse(event.resolution_evidence)
        self.assertEqual(event.accountability, "Unknown")
        self.assertEqual(event.previous_resolution_date, before["ticket"].resolution_date)
        self.assertEqual(event.previous_resolution_time, before["ticket"].resolution_time)
        self.assertEqual(event.previous_resolution_deadline, before["ticket"].resolution_by)
        self.assertEqual(after["assignments"], before["assignments"])
        self.assertFalse(after["resolutions"])
        self.assertTrue(self._fresh(lambda: frappe.db.exists("Comment", {
            "reference_doctype": "HD Ticket", "reference_name": ticket,
            "content": ("like", "%Previous SLA resolution%"),
        })))

    def test_resolution_and_reopening_roll_back_with_native_and_request_failures(self):
        ticket = self._ticket()
        frappe.db.commit()
        before = self._snapshot(ticket)
        controller = type(frappe.get_doc("HD Ticket", ticket))
        native_cleanup = controller.on_update

        def fail_resolution(doc):
            native_cleanup(doc)
            self.assertTrue(frappe.db.exists(evidence.RESOLUTION, {"ticket": ticket}))
            raise frappe.ValidationError("Synthetic failure after the resolution write")

        with patch.object(controller, "on_update", fail_resolution):
            with self.assertRaisesRegex(frappe.ValidationError, "Synthetic failure"):
                self._resolve_technically(ticket)
        frappe.db.rollback()
        self.assertEqual(self._snapshot(ticket), before)

        self._resolve_technically(ticket)
        frappe.db.commit()
        resolved = self._snapshot(ticket)
        payload = self._submission(ticket)
        rolled_back = Event()

        def fail_reopening(*args, **kwargs):
            self.assertTrue(frappe.db.exists(evidence.REOPENING, {"ticket": ticket}))
            frappe.db.after_rollback.add(rolled_back.set)
            raise frappe.ValidationError("Synthetic failure after the reopening event")

        with patch.object(customer_followup_notifications, "capture_followup_notifications", fail_reopening):
            code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertNotEqual(code, 200, body)
        self.assertTrue(rolled_back.is_set())
        self.assertEqual(self._snapshot(ticket), resolved)
        self.assertEqual(self._request(self.actor, FOLLOWUP, method="POST", json=payload)[0], 200)
        self.assertEqual(self._snapshot(ticket)["reopening_summary"]["reopen_count"], 1)

    def test_evidence_denies_generic_access_mutation_sharing_and_anchor_removal(self):
        ticket = self._ticket()
        self._resolve_technically(ticket)
        frappe.db.commit()
        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=self._submission(ticket))
        self.assertEqual(code, 200, body)
        communication = body["message"]["communication"]
        saved = self._snapshot(ticket)

        for doctype, row in (
            (evidence.RESOLUTION, saved["resolutions"][0]),
            (evidence.REOPENING, saved["reopenings"][0]),
        ):
            code, body = self._request(
                self.actor, f"/api/resource/{quote(doctype)}/{row.name}", method="GET",
            )
            self.assertEqual(code, 403, body)
            doc = frappe.get_doc(doctype, row.name)
            with self.assertRaises(frappe.PermissionError):
                doc.db_set("ticket", "1")

            # Reload after the deliberately rejected mutation.
            doc = frappe.get_doc(doctype, row.name)

            with self.assertRaises(frappe.PermissionError):
                doc.save(ignore_permissions=True)
            with self.assertRaises(frappe.PermissionError):
                frappe.copy_doc(doc).insert(ignore_permissions=True, ignore_mandatory=True)
            with self.assertRaises(frappe.PermissionError):
                frappe.delete_doc(doctype, row.name, force=True, ignore_permissions=True)
            with self.assertRaises(frappe.PermissionError):
                frappe.get_doc({
                    "doctype": "DocShare", "share_doctype": doctype,
                    "share_name": str(row.name), "user": self.actor, "read": 1,
                }).insert(ignore_permissions=True)
            frappe.db.rollback()

        for doctype, name in (("HD Ticket", ticket), ("Communication", communication)):
            with self.assertRaises(frappe.PermissionError):
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            frappe.db.rollback()

        indexes = frappe.db.sql(
            """
            SELECT INDEX_NAME
            FROM information_schema.STATISTICS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND NON_UNIQUE = 0
            GROUP BY INDEX_NAME
            HAVING COUNT(*) = 1 AND MAX(COLUMN_NAME) = 'communication'
                AND COUNT(SUB_PART) = 0
            """,
            (f"tab{evidence.REOPENING}",),
        )
        self.assertTrue(indexes, "A full-column database unique key must protect reopening Communication")
        self.assertEqual(self._snapshot(ticket), saved)
