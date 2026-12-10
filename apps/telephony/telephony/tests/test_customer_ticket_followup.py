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
from frappe.utils import now_datetime
from frappe.utils.password import set_encrypted_password
from werkzeug.test import Client
from werkzeug.wrappers import Response

from telephony import authority_state, customer_followup_notifications, customer_ticket_followup
from telephony import customer_reopening_assignment, ticket_correspondence
from telephony import ticket_reopening_evidence as evidence
from telephony.task_notification_outbox import INTENT_DOCTYPE
from telephony.ftelephony.report.telectro_unclaimed_war_room import telectro_unclaimed_war_room as war_room
from telephony.time_booking_assignment_capture import RECEIPT
from telephony.time_booking_assignment_history import DOCTYPE as ASSIGNMENT_HISTORY
from telephony.time_booking_assignment_history import start_assignment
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
        self.reopening_fixtures = []
        self.addCleanup(self._cleanup)
        self.capture_gate = self.enterContext(patch.object(
            customer_reopening_assignment, "_assignment_history_capture_enabled", return_value=False,
        ))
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
                "episodes": frappe.get_all(ASSIGNMENT_HISTORY, filters={"ticket": ticket},
                                           fields=["*"], order_by="effective_start, name"),
                "receipts": frappe.get_all(RECEIPT, filters={"ticket": ticket}, pluck="name", order_by="name"),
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
                (RECEIPT, {"ticket": ticket}),
                (ASSIGNMENT_HISTORY, {"ticket": ticket}),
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
        for doctype, name in reversed(self.reopening_fixtures):
            frappe.db.delete(doctype, {"name": name})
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
        collaborator, former = self._staff(), self._staff()
        ticket = self._ticket(custom_fulfilment_party="Telectro")
        tech, _, _ = self._reopening_technician(ticket)
        self._assign_for_resolution(ticket, tech)
        self._resolve_technically(ticket)
        self._reopening_fixture(
            "ToDo", reference_type="HD Ticket", reference_name=ticket, allocated_to=former,
            status="Cancelled", description=self.label,
        )
        self._share(ticket, collaborator)
        frappe.db.commit()
        baseline = self._snapshot(ticket)
        historical = self._historical_todos(ticket)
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
        self.assertEqual(json.loads(result["ticket"]["_assign"]), [tech])
        self.assertEqual(self._historical_todos(ticket), historical)
        self.assertEqual(len(result["assignments"]), len(historical) + 1)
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

    def _reopening_fixture(self, doctype, **values):
        name = (
            frappe.db.get_next_sequence_val(doctype)
            if frappe.get_meta(doctype).autoname == "autoincrement"
            else uuid4().hex
        )
        doc = frappe.get_doc({"doctype": doctype, "name": name, **values})
        BaseDocument.db_insert(doc)
        self.reopening_fixtures.append((doctype, doc.name))
        return doc.name

    def _reopening_technician(self, ticket, *, booking_identity=False):
        technician = self._staff()
        doc = frappe.get_doc("HD Ticket", ticket)
        member = self._reopening_fixture(
            "HD Team Member", parent=doc.agent_group, parenttype="HD Team", parentfield="users",
            user=technician,
        )
        if booking_identity:
            company = frappe.db.get_value("Company", {}, "name")
            self.assertTrue(company)
            self._reopening_fixture("Employee", employee_name=self.label, user_id=technician,
                                    status="Active", company=company)
        coverage = self._reopening_fixture(
            "TELECTRO Service Coverage", enabled=1, customer=doc.custom_customer,
            campus=doc.custom_site_group,
            coverage_scope="Customer/Campus" if doc.custom_site_group else "Customer",
            service_area=doc.custom_service_area, user=technician, coverage_role="Primary",
        )
        return technician, member, coverage

    def _historical_todos(self, ticket):
        return self._fresh(lambda: frappe.get_all("ToDo", filters={
            "reference_type": "HD Ticket", "reference_name": ticket,
            "status": ("in", ["Closed", "Cancelled"]),
        }, fields=["*"], order_by="name"))

    def test_reopening_restores_accountable_technician_each_cycle_and_exact_retry_is_unique(self):
        ticket = self._ticket(custom_fulfilment_party="Telectro")
        technician, _, _ = self._reopening_technician(ticket)
        todo = self._assign_for_resolution(ticket, technician)
        self.assertFalse(frappe.db.exists("Employee", {"user_id": technician}))
        communication_names = set()
        previous_evidence = None
        for cycle in range(1, 3):
            existing_history = self._historical_todos(ticket)
            self._resolve_technically(ticket)
            closed = self._reopening_fixture(
                "ToDo", reference_type="HD Ticket", reference_name=ticket, allocated_to=technician,
                status="Closed", description=self.label,
            )
            frappe.db.commit()
            before = self._snapshot(ticket)
            historical = self._historical_todos(ticket)
            by_name = {row.name: row for row in historical}
            self.assertEqual([by_name.get(row.name) for row in existing_history], existing_history)
            resolution = before["resolutions"][-1]
            self.assertEqual(len(before["resolutions"]), cycle)
            if previous_evidence is not None:
                self.assertGreater(resolution.name, previous_evidence)
            previous_evidence = resolution.name
            self.assertEqual(resolution.accountability, "Assigned")
            self.assertEqual(resolution.resolved_by, "Administrator")
            self.assertEqual(resolution.accountable_technician, technician)
            self.assertEqual(resolution.assignment_todo, todo)
            self.assertEqual({row.name: row.status for row in historical}[closed], "Closed")
            self.assertEqual({row.name: row.status for row in historical}[todo], "Cancelled")
            self.assertEqual(before["episodes"], [])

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
            self.assertEqual(event.accountability, "Assigned")
            self.assertEqual(event.previous_accountable_technician, technician)
            self.assertEqual(after["resolutions"], before["resolutions"])
            self.assertEqual(self._historical_todos(ticket), historical)
            active_todo, = (row for row in after["assignments"] if row.status == "Open")
            self.assertNotIn(active_todo.name, {row.name for row in historical})
            self.assertEqual(active_todo.allocated_to, technician)
            self.assertEqual(json.loads(after["ticket"]._assign), [technician])
            todo = active_todo.name

            self.assertEqual(after["episodes"], [])
            self.assertEqual(after["receipts"], [])
            intent, = (row for row in after["intents"] if row.event_id == communication)
            self.assertEqual((intent.action, intent.recipient), ("customer_reopen", technician))
            self.assertIn(intent.notification_log, after["alerts"])
            self.assertEqual(len(after["alerts"]), cycle)
            self.assertEqual(after["queue"] + after["linked_queue"], 0)

            code, retry = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
            self.assertEqual(code, 200, retry)
            self.assertEqual(retry["message"], {"communication": communication, "duplicate": True})
            self.assertEqual(self._snapshot(ticket), after)

    def test_ineligible_previous_technician_leaves_open_ticket_in_pool(self):
        for condition in ("disabled", "removed from team", "outside coverage"):
            with self.subTest(condition=condition):
                ticket = self._ticket(custom_fulfilment_party="Telectro")
                technician, member, coverage = self._reopening_technician(ticket)
                self._assign_for_resolution(ticket, technician)
                self._resolve_technically(ticket)
                if condition == "disabled":
                    frappe.db.set_value("User", technician, "enabled", 0)
                elif condition == "removed from team":
                    frappe.db.delete("HD Team Member", {"name": member})
                else:
                    frappe.db.set_value("TELECTRO Service Coverage", coverage, "user", self._staff())
                frappe.db.commit()

                historical = self._historical_todos(ticket)
                code, body = self._request(self.actor, FOLLOWUP, method="POST", json=self._submission(ticket))
                self.assertEqual(code, 200, body)
                self._assert_reopened_in_pool(ticket, "Assigned", historical)
                frappe.db.delete("TELECTRO Service Coverage", {"name": coverage})
                frappe.db.commit()

    def test_unknown_and_unassigned_accountability_leave_ticket_in_pool(self):
        for count, expected in ((0, "Unassigned"), (2, "Unknown")):
            with self.subTest(accountability=expected):
                ticket = self._ticket(custom_fulfilment_party="Telectro")
                technician, _, coverage = self._reopening_technician(ticket)
                for _ in range(count):
                    self._assign_for_resolution(ticket, technician)
                self._resolve_technically(ticket)
                frappe.db.commit()
                historical = self._historical_todos(ticket)

                code, body = self._request(self.actor, FOLLOWUP, method="POST", json=self._submission(ticket))
                self.assertEqual(code, 200, body)
                self._assert_reopened_in_pool(ticket, expected, historical, pool_recipient=technician)
                frappe.db.delete("TELECTRO Service Coverage", {"name": coverage})
                frappe.db.commit()

    def _assert_reopened_in_pool(self, ticket, accountability, historical, *, pool_recipient=None):
        saved = self._snapshot(ticket)
        event, = saved["reopenings"]
        self.assertEqual(event.accountability, accountability)
        self.assertEqual(saved["ticket"].status, "Open")
        self.assertEqual(saved["ticket"]._assign, "[]")
        self.assertEqual(len(saved["assignments"]), len(historical))
        self.assertEqual(self._historical_todos(ticket), historical)
        self.assertEqual(saved["episodes"], [])
        self.assertEqual(event.empty_notification_pool, int(pool_recipient is None))
        self.assertEqual(
            [(row.recipient, row.action) for row in saved["intents"]],
            [(pool_recipient, "customer_reopen_pool")] if pool_recipient else [],
        )
        self.assertEqual(len(saved["alerts"]), int(pool_recipient is not None))

    def test_assignment_failure_rolls_back_and_same_submission_can_retry(self):
        ticket = self._ticket(custom_fulfilment_party="Telectro")
        technician, _, _ = self._reopening_technician(ticket)
        self._assign_for_resolution(ticket, technician)
        self._resolve_technically(ticket)
        frappe.db.commit()
        before = self._snapshot(ticket)
        historical = self._historical_todos(ticket)
        payload = self._submission(ticket)
        normalize = customer_reopening_assignment._normalize_assignment

        def fail_after_assignment(*args, **kwargs):
            normalize(*args, **kwargs)
            self.assertEqual(len(customer_reopening_assignment._open_todos(ticket)), 1)
            raise RuntimeError("Synthetic failure after assignment write")

        with patch.object(
            customer_reopening_assignment,
            "_normalize_assignment",
            side_effect=fail_after_assignment,
        ) as writer:
            code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)

        writer.assert_called_once()
        self.assertNotEqual(code, 200, body)
        self.assertEqual(self._snapshot(ticket), before)
        self.assertEqual(self._historical_todos(ticket), historical)

        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertEqual(code, 200, body)
        saved = self._snapshot(ticket)
        self.assertEqual(len(saved["messages"]), 1)
        self.assertEqual(saved["episodes"], [])
        self.assertEqual(len(saved["reopenings"]), 1)
        self.assertEqual(len(saved["intents"]), 1)

    def test_capture_enabled_cannot_restore_using_customer_authority(self):
        ticket = self._ticket(custom_fulfilment_party="Telectro")
        technician, _, _ = self._reopening_technician(ticket, booking_identity=True)
        self._assign_for_resolution(ticket, technician)
        self._resolve_technically(ticket)
        frappe.db.commit()
        before = self._snapshot(ticket)

        self.capture_gate.return_value = True
        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=self._submission(ticket))
        self.assertNotEqual(code, 200, body)
        self.assertIn("while Time Booking capture is enabled", str(body))
        self.assertEqual(self._snapshot(ticket), before)

    def test_existing_active_episode_blocks_restore_and_pool_fallback(self):
        ticket = self._ticket(custom_fulfilment_party="Telectro")
        technician, member, _ = self._reopening_technician(ticket, booking_identity=True)
        self._assign_for_resolution(ticket, technician)
        start_assignment(ticket=ticket, user=technician, actor="Administrator", source="Fixture",
                         reason="Synthetic observed assignment", event_id=uuid4().hex, effective_start=now_datetime())
        self._resolve_technically(ticket)
        for capture_enabled, remove_membership in ((False, False), (False, True), (True, True)):
            with self.subTest(capture_enabled=capture_enabled, remove_membership=remove_membership):
                if remove_membership:
                    frappe.db.delete("HD Team Member", {"name": member})
                frappe.db.commit()
                before = self._snapshot(ticket)
                self.capture_gate.return_value = capture_enabled
                code, body = self._request(self.actor, FOLLOWUP, method="POST", json=self._submission(ticket))
                self.assertNotEqual(code, 200, body)
                self.assertIn("active Time Booking assignment episode", str(body))
                self.assertEqual(self._snapshot(ticket), before)

    def test_previously_recorded_technician_can_be_resolved_after_losing_eligibility(self):
        ticket = self._ticket(custom_fulfilment_party="Telectro")
        technician, _, _ = self._reopening_technician(ticket, booking_identity=True)
        todo = self._assign_for_resolution(ticket, technician)
        episode = start_assignment(
            ticket=ticket, user=technician, actor="Administrator", source="Fixture",
            reason="Synthetic observed assignment", event_id=uuid4().hex, effective_start=now_datetime(),
        )
        frappe.db.set_value("Employee", {"user_id": technician}, "status", "Inactive")
        frappe.db.set_value("User", technician, "enabled", 0)
        self.capture_gate.return_value = True
        self._resolve_technically(ticket)
        frappe.db.commit()

        saved = self._snapshot(ticket)
        self.assertEqual(saved["ticket"].status, "Resolved")
        resolution, = saved["resolutions"]
        self.assertEqual(resolution.accountability, "Unknown")
        self.assertEqual(saved["assignments"], [
            {"name": todo, "allocated_to": technician, "status": "Cancelled"},
        ])
        active, = saved["episodes"]
        self.assertEqual(active.name, episode)
        self.assertEqual(active.state, "Active")
        self.assertIsNone(active.effective_end)
        self.assertEqual(saved["receipts"], [])

        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=self._submission(ticket))
        self.assertNotEqual(code, 200, body)
        self.assertIn("active Time Booking assignment episode", str(body))
        self.assertEqual(self._snapshot(ticket), saved)

    def test_history_mutation_after_reassignment_rolls_back_followup(self):
        ticket = self._ticket(custom_fulfilment_party="Telectro")
        technician, _, _ = self._reopening_technician(ticket)
        cancelled = self._assign_for_resolution(ticket, technician)
        self._resolve_technically(ticket)
        frappe.db.commit()
        before = self._snapshot(ticket)
        historical = self._historical_todos(ticket)
        normalize = customer_reopening_assignment._normalize_assignment

        def mutate_history(*args, **kwargs):
            normalize(*args, **kwargs)
            frappe.db.set_value("ToDo", cancelled, "description", "Unexpected historical change")

        with patch.object(customer_reopening_assignment, "_normalize_assignment", mutate_history):
            code, body = self._request(self.actor, FOLLOWUP, method="POST", json=self._submission(ticket))
        self.assertNotEqual(code, 200, body)
        self.assertIn("change its history", str(body))
        self.assertEqual(self._snapshot(ticket), before)
        self.assertEqual(self._historical_todos(ticket), historical)

    def test_legacy_reopening_keeps_sla_evidence_and_does_not_infer_owner(self):
        technician = self._staff()
        ticket = self._ticket(
            status="Resolved", resolution_date="2026-01-07 15:16:17",
            resolution_time=7500, resolution_by="2026-01-08 16:17:18",
        )
        todo = self._assign_for_resolution(ticket, technician)
        frappe.db.set_value("ToDo", todo, "status", "Cancelled")
        stale_todo = self._assign_for_resolution(ticket, technician)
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
        self.assertEqual({row.name: row.status for row in after["assignments"]}, {
            todo: "Cancelled", stale_todo: "Cancelled",
        })
        self.assertEqual(after["ticket"]._assign, "[]")
        self.assertEqual(after["intents"], [])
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

    def _pool_team(self, suffix):
        name = f"{self.label} {suffix} {uuid4().hex[:8]}"
        return self._reopening_fixture("HD Team", name=name, team_name=name, ignore_restrictions=0)

    def _pool_ticket(self, **values):
        return self._ticket(
            agent_group=self._pool_team("pool"), custom_fulfilment_party="Telectro", ticket_type="Service Request",
            **values,
        )

    def _pool_member(self, ticket, user, *, team=None):
        return self._reopening_fixture(
            "HD Team Member", parent=team or frappe.db.get_value("HD Ticket", ticket, "agent_group"),
            parenttype="HD Team", parentfield="users", user=user,
        )

    def _submit_pool_followup(self, ticket, payload=None):
        code, body = self._request(
            self.actor, FOLLOWUP, method="POST", json=payload or self._submission(ticket),
        )
        self.assertEqual(code, 200, body)
        return body["message"]

    def _intent_actions(self, snapshot):
        return {row.recipient: row.action for row in snapshot["intents"]}

    def _war_room_exception(self, ticket, viewer):
        def read():
            frappe.set_user(viewer)
            columns, rows = war_room.execute()
            row = next((row for row in rows if str(row.ticket) == ticket), None)
            return {col["fieldname"] for col in columns}, row

        return self._fresh(read)

    def test_reopening_pool_context_deduplicates_and_uses_generic_alert(self):
        ticket = self._pool_ticket()
        technician, _, _ = self._reopening_technician(ticket)
        uncovered = self._staff()
        self._pool_member(ticket, uncovered)
        shared = self._user("System User", ("Agent", "TELECTRO-POC Role - Coordinator Ops"))
        self._share(ticket, technician)
        self._share(ticket, shared)
        self._resolve_technically(ticket)
        frappe.db.commit()

        payload = self._submission(ticket, message="Private synthetic correspondence")
        result = self._submit_pool_followup(ticket, payload)
        snapshot = self._snapshot(ticket)
        self.assertEqual(self._intent_actions(snapshot), {
            technician: "customer_reopen_pool", shared: "customer_reopen",
        })
        self.assertEqual(len(snapshot["alerts"]), 2)
        self.assertEqual(snapshot["reopenings"][0].empty_notification_pool, 0)
        pool, = (row for row in snapshot["intents"] if row.recipient == technician)
        self.assertEqual((pool.event_id, pool.in_app_status, pool.email_status),
                         (result["communication"], "Created", "Pending"))
        self.assertEqual(snapshot["queue"] + snapshot["linked_queue"], 0)
        alert = self._fresh(lambda: frappe.get_doc("Notification Log", pool.notification_log).as_dict())
        self.assertEqual((alert.type, alert.document_type, str(alert.document_name), alert.for_user),
                         ("Alert", "HD Ticket", ticket, technician))
        self.assertIn("claim", (alert.subject + alert.email_content).lower())
        for private in (self.actor, self.label, payload["message"], "Synthetic technical resolution"):
            self.assertNotIn(private, alert.subject + alert.email_content)
        self.assertEqual(self._submit_pool_followup(ticket, payload), {
            "communication": result["communication"], "duplicate": True,
        })
        self.assertEqual(self._snapshot(ticket), snapshot)
        changed = {**payload, "message": "Different reopening content"}
        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=changed)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["exc_type"], "FollowupSubmissionConflict")
        self.assertEqual(self._snapshot(ticket), snapshot)

    def test_reopening_pool_team_fallback_requires_current_internal_technician_read(self):
        ticket = self._pool_ticket(custom_service_area="Other")
        tech = self._staff()
        disabled = self._staff()
        frappe.db.set_value("User", disabled, "enabled", 0)
        denied = self._user("System User", ("TELECTRO-POC Role - Tech",))
        other_team = self._staff()
        self._pool_member(ticket, other_team, team=self._pool_team("other team"))
        candidates = (
            tech, disabled, denied, self._user("Website User", ("TELECTRO-POC Role - Tech",)),
            self._user("System User", ("Agent", "Customer", "TELECTRO-POC Role - Tech")),
            self._user("System User", ("Agent", "TELECTRO-POC Role - Partner")),
            self._user("System User", ("Agent", "TELECTRO-POC Role - Tech", "TELECTRO-POC Role - Partner Creator")),
            self._user("System User", ("Agent", "TELECTRO-POC Role - Tech", "TELECTRO-POC Role- Partner Creator")),
            self._user("System User", ("Agent", "TELECTRO-POC Role - Coordinator Ops")),
            "Administrator", "Guest",
        )
        for user in candidates:
            self._pool_member(ticket, user)
        self._resolve_technically(ticket)
        frappe.db.commit()

        self._submit_pool_followup(ticket)
        self.assertEqual(self._intent_actions(self._snapshot(ticket)), {tech: "customer_reopen_pool"})

    def test_reopening_pool_locking_reads_reject_role_membership_and_share_revocations(self):
        ticket = self._pool_ticket(custom_service_area="Other")
        role_user, member_user = self._staff(), self._staff()
        share_user = self._user("System User", ("TELECTRO-POC Role - Tech",))
        coordinator = self._user("System User", ("Agent", "TELECTRO-POC Role - Coordinator Ops"))
        for user in (role_user, member_user, share_user):
            member = self._pool_member(ticket, user)
            if user == member_user:
                member_to_revoke = member
        self._share(ticket, share_user)
        self._share(ticket, coordinator)
        frappe.db.commit()

        def revoke():
            frappe.db.delete("Has Role", {
                "parent": role_user, "parenttype": "User", "parentfield": "roles",
                "role": "TELECTRO-POC Role - Tech",
            })
            frappe.db.delete("HD Team Member", {"name": member_to_revoke})
            frappe.db.delete("DocShare", {
                "share_doctype": "HD Ticket", "share_name": ticket, "user": ("in", [share_user, coordinator]),
            })
            frappe.db.commit()

        frappe.set_user(self.actor)
        try:
            with authority_state._authority_root():
                doc = frappe.get_doc("HD Ticket", ticket, for_update=True)
                self.assertIn("TELECTRO-POC Role - Tech", frappe.get_roles(role_user))
                self.assertTrue(frappe.db.exists("HD Team Member", member_to_revoke))
                self.assertTrue(doc.has_permission("read", user=share_user))
                self._fresh(revoke)
                self.assertTrue(frappe.db.exists("HD Team Member", member_to_revoke))
                self.assertTrue(doc.has_permission("read", user=share_user))
                self.assertIn("TELECTRO-POC Role - Tech", frappe.get_roles(role_user))
                self.assertTrue(customer_followup_notifications.capture_followup_notifications(
                    doc, "stale-authority-probe", self.actor, reopened=True,
                ))
                self.assertFalse(frappe.db.exists(INTENT_DOCTYPE, {"ticket": ticket}))
                self.assertEqual(frappe.session.user, self.actor)
        finally:
            frappe.db.rollback()
            frappe.set_user("Administrator")

    def test_reopening_empty_pool_persists_and_escalates_only_to_named_staff(self):
        ticket = self._pool_ticket()
        _, _, coverage = self._reopening_technician(ticket)
        wrong_team = self._staff()
        frappe.db.set_value("TELECTRO Service Coverage", coverage, "user", wrong_team)
        coordinator = self._user("System User", ("Agent", "TELECTRO-POC Role - Coordinator Ops"))
        supervisor = self._user("System User", ("Agent", "TELECTRO-POC Role - Supervisor Governance"))
        self._share(ticket, coordinator)
        other_ticket = self._ticket(ticket_type="Service Request")
        self._reopening_fixture(
            "User Permission", user=supervisor, allow="HD Ticket", for_value=other_ticket,
            apply_to_all_doctypes=1,
        )
        self._resolve_technically(ticket)
        frappe.db.commit()

        self._submit_pool_followup(ticket)
        snapshot = self._snapshot(ticket)
        self.assertEqual(self._intent_actions(snapshot), {coordinator: "customer_reopen_escalation"})
        self.assertEqual(snapshot["reopenings"][0].empty_notification_pool, 1)
        self.assertEqual(snapshot["queue"] + snapshot["linked_queue"], 0)
        intent, = snapshot["intents"]
        alert = self._fresh(lambda: frappe.get_doc("Notification Log", intent.notification_log).as_dict())
        self.assertIn("coordinate ownership", alert.email_content)
        self.assertEqual((alert.type, str(alert.document_name)), ("Alert", ticket))
        self.assertNotIn(self.label, alert.subject + alert.email_content)
        self.assertNotIn(self.actor, alert.subject + alert.email_content)
        self.assertEqual(self._war_room_exception(ticket, coordinator)[1].reopening_exception,
                         "No eligible Technician at reopening")

        _, denied = self._war_room_exception(ticket, supervisor)
        self.assertIsNone(denied.get("reopening_exception"))
        tech_columns, tech_row = self._war_room_exception(ticket, wrong_team)
        self.assertNotIn("reopening_exception", tech_columns)
        self.assertNotIn("reopening_exception", tech_row)

    def test_reopening_empty_pool_marker_without_escalation_is_immutable(self):
        ticket = self._pool_ticket()
        self._resolve_technically(ticket)
        frappe.db.commit()

        payload = self._submission(ticket)
        self._submit_pool_followup(ticket, payload)
        saved = self._snapshot(ticket)
        event, = saved["reopenings"]
        self.assertEqual(saved["intents"], [])
        self.assertEqual(saved["alerts"], [])
        self.assertEqual(event.empty_notification_pool, 1)
        self.assertTrue(self._submit_pool_followup(ticket, payload)["duplicate"])
        doc = frappe.get_doc(evidence.REOPENING, event.name)
        with self.assertRaises(frappe.PermissionError):
            doc.db_set("empty_notification_pool", 0)
        doc = frappe.get_doc(evidence.REOPENING, event.name)
        with self.assertRaises(frappe.PermissionError):
            doc.save(ignore_permissions=True)
        frappe.db.rollback()
        url = f"/api/resource/{quote(evidence.REOPENING)}/{event.name}"
        self.assertEqual(self._request(self.actor, url, method="GET")[0], 403)
        self.assertEqual(self._request(
            self.actor, url, method="PUT", json={"empty_notification_pool": 0},
        )[0], 403)
        self.assertEqual(self._snapshot(ticket), saved)

    def test_reopening_war_room_excludes_mixed_external_viewers(self):
        from telephony.customer_communication_privacy import classify_actor_roles

        ticket = self._pool_ticket(custom_service_area="Other")

        coordinator = self._user(
            "System User",
            ("Agent", "TELECTRO-POC Role - Coordinator Ops"),
        )
        mixed_customer = self._user(
            "System User",
            ("Agent", "TELECTRO-POC Role - Coordinator Ops", "Customer"),
        )
        mixed_partner = self._user(
            "System User",
            (
                "Agent",
                "TELECTRO-POC Role - Supervisor Governance",
                "TELECTRO-POC Role - Partner",
            ),
        )

        for user in (coordinator, mixed_customer, mixed_partner):
            self._share(ticket, user)

        self._resolve_technically(ticket)
        frappe.db.commit()
        self._submit_pool_followup(ticket)

        self.assertTrue(
            self._war_room_exception(ticket, coordinator)[1].reopening_exception
        )

        for user in (mixed_customer, mixed_partner):
            with self.subTest(user=user):
                self.assertEqual(
                    classify_actor_roles(frappe.get_roles(user)),
                    "unknown",
                )
                row = self._war_room_exception(ticket, user)[1]
                self.assertFalse(row and row.get("reopening_exception"))

    def test_reopening_war_room_tracks_only_the_latest_unassigned_open_episode(self):
        ticket = self._pool_ticket(custom_service_area="Other")
        coordinator = self._user("System User", ("Agent", "TELECTRO-POC Role - Coordinator Ops"))
        self._share(ticket, coordinator)
        self._resolve_technically(ticket)
        frappe.db.commit()
        first = self._submit_pool_followup(ticket)
        self.assertTrue(self._war_room_exception(ticket, coordinator)[1].reopening_exception)

        code, body = self._request(
            coordinator, "/api/method/telephony.telectro_claim.telectro_claim_ticket",
            method="POST", json={"ticket": ticket},
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["message"]["ok"], 1, body)
        self.assertIsNone(self._war_room_exception(ticket, coordinator)[1])

        self._resolve_technically(ticket)
        frappe.db.commit()
        self.assertIsNone(self._war_room_exception(ticket, coordinator)[1])
        second = self._submit_pool_followup(ticket)
        self.assertTrue(self._war_room_exception(ticket, coordinator)[1].reopening_exception)
        self._resolve_technically(ticket)
        frappe.db.commit()
        self.assertIsNone(self._war_room_exception(ticket, coordinator)[1])

        self._pool_member(ticket, self._staff())
        frappe.db.commit()
        third = self._submit_pool_followup(ticket)
        self.assertIsNone(self._war_room_exception(ticket, coordinator)[1].get("reopening_exception"))
        events = {row.communication: row.empty_notification_pool for row in self._snapshot(ticket)["reopenings"]}
        self.assertEqual(len(events), 3)
        self.assertEqual(events, {
            first["communication"]: 1, second["communication"]: 1, third["communication"]: 0,
        })

    def test_reopening_pool_intent_alert_and_marker_failures_are_atomic(self):
        for stage in ("intent", "alert", "marker"):
            with self.subTest(stage=stage):
                ticket = self._pool_ticket(custom_service_area="Other")
                if stage == "marker":
                    recipient = self._user("System User", ("Agent", "TELECTRO-POC Role - Coordinator Ops"))
                    self._share(ticket, recipient)
                else:
                    self._pool_member(ticket, self._staff())
                self._resolve_technically(ticket)
                frappe.db.commit()
                before = self._snapshot(ticket)
                payload = self._submission(ticket)

                def fail_after(original):
                    def fail(*args, **kwargs):
                        original(*args, **kwargs)
                        raise frappe.ValidationError(f"Synthetic {stage} persistence failure")
                    return fail

                target = {
                    "intent": "capture_task_notification_intent",
                    "alert": "_create_notification_log",
                }.get(stage)
                if target:
                    original = getattr(customer_followup_notifications, target)
                    operation = patch.object(customer_followup_notifications, target, fail_after(original))
                else:
                    # Each HTTP request owns a separate DB object.
                    controller = type(frappe.local.db)
                    original = controller.set_value

                    def fail_marker(db, doctype, *args, **kwargs):
                        result = original(db, doctype, *args, **kwargs)
                        if doctype == evidence.REOPENING:
                            raise frappe.ValidationError("Synthetic marker persistence failure")
                        return result

                    operation = patch.object(controller, "set_value", fail_marker)
                with operation:
                    code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
                self.assertNotEqual(code, 200, body)
                self.assertIn(f"Synthetic {stage} persistence failure", body["exception"])
                self.assertEqual(self._snapshot(ticket), before)
                self._submit_pool_followup(ticket, payload)
                after = self._snapshot(ticket)
                self.assertEqual(len(after["intents"]), 1)
                self.assertEqual(len(after["alerts"]), 1)
                self.assertEqual(after["reopenings"][0].empty_notification_pool, int(stage == "marker"))
