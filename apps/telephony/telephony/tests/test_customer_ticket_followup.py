"""Authenticated follow-up integration against synthetic, isolated DEV records."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
import json
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlencode, urlsplit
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

    def _request_here(self, user, path, *, raw=False, **kwargs):
        headers = {"X-Frappe-Site-Name": self.site}
        if user:
            headers["Authorization"] = self.credentials[user]
        response = Client(application, Response).open(path, headers=headers, **kwargs)
        return response if raw else (response.status_code, response.get_json())

    def _request(self, user, path, **kwargs):
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(self._request_here, user, path, **kwargs).result(20)

    def _projected_attachments(self, ticket):
        code, result = self._request(
            self.peer, "/api/method/helpdesk.helpdesk.doctype.hd_ticket.api.get_one",
            query_string={"name": ticket, "is_customer_portal": 1},
        )
        self.assertEqual(code, 200, result)
        self.assertNotIn(customer_ticket_followup.ATTACHMENT_MANIFEST_FIELD, json.dumps(result))
        return {
            attachment["file_id"]: attachment
            for row in result["message"]["communications"] for attachment in row["attachments"]
        }

    def _assert_download(self, attachment, user, expected):
        self.assertNotIn("file_url", attachment)
        result = self._request(user, attachment["download_url"], raw=True)
        self.assertEqual(result.status_code, 200, result.get_json(silent=True))
        self.assertEqual(result.data, expected)
        self.assertIn(attachment["file_name"], result.headers["Content-Disposition"])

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
        with authority_state._authority_root():
            self._cleanup_fixture()
            if self.users:
                frappe.db.delete(authority_state.DOCTYPE, {
                    "scope_kind": "Participant Address", "scope_key": ("in", sorted(self.users)),
                })
        frappe.db.commit()

    def _cleanup_fixture(self):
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
            if messages:
                frappe.db.delete("Comment", {"reference_doctype": "Communication",
                                            "reference_name": ("in", messages)})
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
            self.assertTrue(frappe.db.get_value(
                "Communication", _comm, customer_ticket_followup.ATTACHMENT_MANIFEST_FIELD,
            ))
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
        attachments = self._projected_attachments(ticket)
        self.assertEqual(list(attachments), [entry["name"]])
        attachment = attachments[entry["name"]]
        self._assert_download(attachment, self.peer, b"approved evidence")

        manifest_field = customer_ticket_followup.ATTACHMENT_MANIFEST_FIELD
        communication = body["message"]["communication"]

        def replace_manifest(value):
            frappe.db.set_value("Communication", communication, manifest_field, value)
            frappe.db.commit()

        # A supported synthetic historical submission retains its protected v2 fingerprint.
        self._fresh(lambda: replace_manifest(None))
        code, retry = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertEqual(code, 200, retry)
        self.assertEqual(retry["message"], {"communication": communication, "duplicate": True})
        self.assertIsNone(self._fresh(lambda: frappe.db.get_value("Communication", communication, manifest_field)))
        self._assert_download(self._projected_attachments(ticket)[entry["name"]], self.peer, b"approved evidence")
        self._fresh(lambda: replace_manifest("invalid manifest"))
        self.assertNotIn(entry["name"], self._projected_attachments(ticket))
        self.assertEqual(self._request(self.peer, attachment["download_url"], raw=True).status_code, 403)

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

        payload = self._submission(ticket, message="<p><strong>Synthetic retry</strong><br/>Two files</p>",
                                   attachments=attachments)
        code, body = self._request(self.actor, FOLLOWUP, method="POST", json=payload)
        self.assertEqual(code, 200, body)
        original = body["message"]["communication"]
        self.assertFalse(body["message"]["duplicate"])
        saved = self._snapshot(ticket)
        self.assertEqual({file.name for file in saved["linked"]}, {file["name"] for file in attachments})
        manifest_field = customer_ticket_followup.ATTACHMENT_MANIFEST_FIELD
        record = self._fresh(lambda: frappe.get_doc("Communication", original))
        manifest = record.get(manifest_field)
        expected = {file["name"]: sha256(value).hexdigest()
                    for file, value in zip(attachments, (b"first", b"second"), strict=True)}
        self.assertNotEqual(record.content, payload["message"])
        self.assertEqual(customer_ticket_followup._attachment_manifest_digests(record), expected)

        projected = self._projected_attachments(ticket)
        self.assertEqual(set(projected), set(expected))
        with patch.object(customer_ticket_followup, "_upload_receipt", side_effect=AssertionError("upload key read")):
            for file, value in zip(attachments, (b"first", b"second"), strict=True):
                self._assert_download(projected[file["name"]], self.peer, value)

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
            self.assertEqual(self._fresh(lambda: frappe.db.get_value("Communication", original, manifest_field)), manifest)

        selected = attachments[0]["name"]
        url = projected[selected]["download_url"]
        method = urlsplit(url).path
        query = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}

        other = self._ticket()
        frappe.db.commit()
        for user, overrides in (
            (None, {}), (self.foreign, {}), (self.peer, {"ticket_name": other}),
            (self.peer, {"file_id": saved["files"][0].name}),
            (self.peer, {"file_id": uuid4().hex}),
            (self.peer, {"file_id": None, "file_url": attachments[0]["file_url"]}),
        ):
            changed = {key: value for key, value in (query | overrides).items() if value is not None}
            response = self._request(user, method + "?" + urlencode(changed), raw=True)
            self.assertEqual(response.status_code, 403, response.get_json(silent=True))

        def check_document_protection():
            doc = frappe.get_doc("Communication", original)
            copied = frappe.copy_doc(doc, ignore_no_copy=False)
            self.assertIsNone(copied.get(manifest_field))
            forced_copy = frappe.copy_doc(doc, ignore_no_copy=True)
            with self.assertRaises(frappe.PermissionError):
                forced_copy.insert(ignore_permissions=True)
            forged = frappe.get_doc({"doctype": "Communication", "subject": "Synthetic forged manifest",
                                     "content": "Synthetic", manifest_field: manifest})
            with self.assertRaises(frappe.PermissionError):
                forged.insert(ignore_permissions=True)
            doc.set(manifest_field, "modified manifest")
            with self.assertRaises(frappe.PermissionError):
                doc.save(ignore_permissions=True)

        self._fresh(check_document_protection)

        def set_manifest(value):
            frappe.db.set_value("Communication", original, manifest_field, value)
            frappe.db.commit()

        # The formatted input cannot be recovered from sanitized content even with the exact File set.
        self._fresh(lambda: set_manifest(None))
        self.assertEqual(self._request(self.peer, url, raw=True).status_code, 403)
        self._fresh(lambda: set_manifest(manifest))

        # Rows created by the fixture below are deliberately outside the accepted selection.
        def write_negative_rows():
            comms = {}
            for audience in ("Internal", "Customer"):
                doc = frappe.get_doc({
                    "doctype": "Communication", "name": uuid4().hex, "reference_doctype": "HD Ticket",
                    "reference_name": ticket, "custom_telectro_audience": audience,
                    "sent_or_received": "Received", "communication_type": "Communication",
                    "communication_medium": "Email", "sender": self.actor, "content": "Synthetic negative",
                })
                BaseDocument.db_insert(doc)
                comms[audience] = doc.name
            extra = []
            for parent in (original, *comms.values()):
                row = frappe.get_doc({
                    "doctype": "File", "name": uuid4().hex, "attached_to_doctype": "Communication",
                    "attached_to_name": parent, "file_name": attachments[0]["file_name"],
                    "file_url": attachments[0]["file_url"], "is_private": 1,
                })
                BaseDocument.db_insert(row)
                extra.append(row.name)
            frappe.db.commit()
            return extra

        for substituted in self._fresh(write_negative_rows):
            response = self._request(self.peer, method + "?" + urlencode(query | {"file_id": substituted}), raw=True)
            self.assertEqual(response.status_code, 403)
            self.assertNotIn(substituted, self._projected_attachments(ticket))

        with patch.object(customer_ticket_followup, "_read_private_content", return_value=b"changed content"):
            self.assertEqual(self._request(self.peer, url, raw=True).status_code, 403)

        def change_link(parent):
            frappe.db.set_value("File", selected, "attached_to_name", parent)
            frappe.db.commit()

        self._fresh(lambda: change_link("missing-communication"))
        self.assertEqual(self._request(self.peer, url, raw=True).status_code, 403)
        self._fresh(lambda: change_link(original))

        for path in ("/api/resource/Communication/" + original,
                     "/api/v2/document/Communication/" + original,
                     "/api/v2/document/Communication/" + original + "/copy"):
            code, result = self._request(self.peer, path)
            self.assertIn(code, (200, 403))
            self.assertNotIn(manifest_field, json.dumps(result))
            self.assertNotIn(manifest, json.dumps(result))

        def revoke_customer():
            frappe.db.delete("Has Role", {"parent": self.peer, "parenttype": "User", "role": "Customer"})
            frappe.clear_cache(user=self.peer)
            frappe.db.commit()

        self._fresh(revoke_customer)
        self.assertEqual(self._request(self.peer, url, raw=True).status_code, 403)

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
                self.assertGreater(
                    int(resolution.name),
                    int(previous_evidence),
                )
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

        # Ticket timestamps use the Frappe site-local clock.
        # Exercise actual report SQL at the urgency boundaries.
        for minutes in (0, 59, 60, 239, 240):
            with self.subTest(idle_minutes=minutes):
                report_now = tech_row.modified + timedelta(minutes=minutes)

                with patch.object(
                    war_room, "now_datetime", return_value=report_now,
                ) as clock:
                    _, row = self._war_room_exception(ticket, wrong_team)

                clock.assert_called_once_with()
                self.assertIsNotNone(row)
                self.assertEqual(row.idle_minutes, minutes)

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

    def _delivery_fixture(self, action="customer_reopen_pool", *, share_only=False, prepare=None):
        ticket = self._pool_ticket()
        coordinator = action == "customer_reopen_escalation"
        if coordinator:
            recipient = self._user("System User", ("Agent", "TELECTRO-POC Role - Coordinator Ops"))
            self._share(ticket, recipient)
            details = ()
        else:
            recipient = (
                self._user("System User", ("TELECTRO-POC Role - Tech",)) if share_only else self._staff()
            )
            details = (self._pool_member(ticket, recipient),)
            if share_only:
                self._share(ticket, recipient)
        todo = None
        if action in {"customer_followup", "customer_reopen"}:
            todo = self._assign_for_resolution(ticket, recipient)
        if action != "customer_followup":
            self._resolve_technically(ticket)
        if prepare:
            prepare(recipient)
        frappe.db.commit()
        payload = self._submission(ticket, message="Never include my private correspondence or file private.pdf")
        self._submit_pool_followup(ticket, payload)
        intents = self._snapshot(ticket)["intents"]
        match, = (row for row in intents if row.recipient == recipient)
        self.assertEqual(match.action, action)
        return ticket, recipient, match.name, todo, details, payload

    def _delivery_config(self):
        return patch.dict(frappe.conf, {
            "mute_emails": 0, "host_name": "https://p22b.invalid",
            "task_notification_email": {
                "enabled": True, "eligible_since": "2000-01-01",
                "sender": "notifications@example.invalid", "relay_host": "test-relay.invalid",
            },
        })

    def _run_delivery(self, expected, send=None, *, name):
        from telephony import task_notification_email as delivery

        with self._delivery_config(), patch.object(delivery, "transmit", side_effect=send) as transport:
            result = delivery.dispatch()
        self.assertEqual(result.get(name), expected, result)
        return transport

    def _delivery_row(self, name):
        return frappe.get_doc(INTENT_DOCTYPE, name)

    def test_delivery_all_actions_minimal_and_idempotent(self):
        from email import policy
        from email.parser import BytesParser
        from hashlib import sha256

        from telephony.managed_email_delivery import TransportResult

        actions = ("customer_followup", "customer_reopen", "customer_reopen_pool", "customer_reopen_escalation")
        for action in actions:
            with self.subTest(action=action):
                with patch(
                    "frappe.desk.doctype.notification_log.notification_log.is_email_notifications_enabled_for_type",
                    return_value=True,
                ):
                    ticket, recipient, name, _, _, payload = self._delivery_fixture(action)
                self.assertTrue(self._submit_pool_followup(ticket, payload)["duplicate"])
                db_queue_before = self._fresh(lambda: frappe.db.count("Email Queue"))

                def accept(config, address, message_id, wire):
                    self.assertEqual(frappe.db.sql("SELECT @@in_transaction"), ((0,),))
                    self.assertEqual(address, recipient)
                    msg = BytesParser(policy=policy.default).parsebytes(wire)
                    self.assertEqual(msg["To"], recipient)
                    self.assertEqual(msg["Message-ID"], f"<task-{name}@example.invalid>")
                    self.assertEqual(message_id, msg["Message-ID"])
                    self.assertIsNone(msg["Cc"])
                    self.assertIsNone(msg["Bcc"])
                    self.assertFalse(msg.is_multipart())
                    self.assertIn(f"https://p22b.invalid/app/hd-ticket/{ticket}", msg.get_content())
                    for private in (payload["message"], self.label, self.actor, "private.pdf", "/private/files/",
                                    self.identity["customer"], "Synthetic technical resolution"):
                        self.assertNotIn(private, str(msg))
                    return TransportResult("Accepted", message_id, sha256(wire).hexdigest())

                calls = self._run_delivery("TransportAccepted", accept, name=name)
                calls.assert_called_once()
                row = self._delivery_row(name)
                self.assertEqual((row.status, row.email_status, row.attempt_count),
                                 ("Completed", "TransportAccepted", 1))
                self.assertTrue(row.email_transport_accepted_at)
                self.assertEqual(row.email_message_id, f"<task-{name}@example.invalid>")
                self.assertEqual(len(row.email_wire_sha256), 64)
                self.assertFalse(row.email_queue)
                self._run_delivery(None, name=name).assert_not_called()
                self.assertEqual(self._fresh(lambda: frappe.db.count("Email Queue")), db_queue_before)

    def test_delivery_recipient_loss_and_identity_substitution(self):
        for reason in ("former owner", "permission", "team", "coverage", "disabled", "website",
                       "customer", "partner", "mixed", "email"):
            with self.subTest(reason=reason):
                def coverage_prepare(recipient):
                    if reason == "coverage":
                        ticket = self.tickets[-1]
                        doc = frappe.get_doc("HD Ticket", ticket)
                        self._reopening_fixture(
                            "TELECTRO Service Coverage", enabled=1, customer=doc.custom_customer,
                            campus=doc.custom_site_group, service_area=doc.custom_service_area,
                            coverage_scope="Customer/Campus" if doc.custom_site_group else "Customer",
                            user=recipient, coverage_role="Primary",
                        )

                action = "customer_followup" if reason == "former owner" else "customer_reopen_pool"
                ticket, user, name, todo, members, _ = self._delivery_fixture(
                    action, share_only=reason == "permission", prepare=coverage_prepare,
                )
                if reason == "former owner":
                    frappe.db.set_value("ToDo", todo, "status", "Cancelled")
                    self._assign_for_resolution(ticket, self._staff())
                elif reason == "permission":
                    frappe.db.delete("DocShare", {"share_name": ticket, "user": user})
                elif reason == "team":
                    frappe.db.delete("HD Team Member", {"name": members[0]})
                elif reason == "coverage":
                    coverage = self.reopening_fixtures[-1][1]
                    frappe.db.set_value("TELECTRO Service Coverage", coverage, "user", self._staff())
                elif reason in ("disabled", "website", "email"):
                    field, value = {
                        "disabled": ("enabled", 0), "website": ("user_type", "Website User"),
                        "email": ("email", "changed@example.invalid"),
                    }[reason]
                    frappe.db.set_value("User", user, field, value)
                else:
                    if reason != "mixed":
                        frappe.db.delete("Has Role", {"parent": user, "role": "TELECTRO-POC Role - Tech"})
                    role = "Customer" if reason == "customer" else "TELECTRO-POC Role - Partner"
                    self._reopening_fixture("Has Role", parent=user, parenttype="User", parentfield="roles", role=role)
                    frappe.clear_cache(user=user)
                frappe.db.commit()
                self._run_delivery("Suppressed", name=name).assert_not_called()
                self.assertEqual(self._delivery_row(name).email_status, "Suppressed")
                if reason == "coverage":
                    frappe.db.set_value("TELECTRO Service Coverage", coverage, "enabled", 0)
                    frappe.db.commit()

    def test_delivery_claim_resolution_and_new_reopening_supersede_old_event(self):
        for next_state in ("claimed", "claim retired", "resolved", "reopened again", "closed and opened"):
            with self.subTest(next_state=next_state):
                ticket, user, name, _, _, _ = self._delivery_fixture()
                if next_state in {"claimed", "claim retired"}:
                    code, body = self._request(user, "/api/method/telephony.telectro_claim.telectro_claim_ticket",
                                               method="POST", json={"ticket": ticket})
                    self.assertEqual(code, 200, body)
                    self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "_assign"), json.dumps([user]))
                    if next_state == "claim retired":
                        from telephony.telectro_assign_sync import _mirror_assign
                        todo = frappe.db.get_value("ToDo", {"reference_name": ticket, "status": "Open"}, "name")
                        frappe.db.set_value("ToDo", todo, "status", "Cancelled")
                        _mirror_assign(ticket, [])
                elif next_state == "closed and opened":
                    doc = frappe.get_doc("HD Ticket", ticket)
                    doc.db_set({"status": "Closed", "status_category": "Closed"})
                    doc.db_set({"status": "Open", "status_category": "Open"})
                else:
                    self._resolve_technically(ticket)
                frappe.db.commit()
                newer = None
                if next_state == "reopened again":
                    event = self._submit_pool_followup(ticket)["communication"]
                    newer = frappe.db.get_value(INTENT_DOCTYPE, {"event_id": event}, "name")
                    self.assertNotEqual(newer, name)
                    # Only this test's older intent is due.
                    frappe.db.set_value(INTENT_DOCTYPE, newer, {
                        "status": "Retry", "email_status": "Retry", "next_attempt_at": "2999-01-01",
                    })
                    frappe.db.commit()
                expected = "Suppressed" if next_state in {"claimed", "claim retired"} else None
                self._run_delivery(expected, name=name).assert_not_called()
                self.assertEqual(self._delivery_row(name).email_status, "Suppressed")
                if newer:
                    self.assertEqual(self._delivery_row(newer).email_status, "Retry")

    def _submit_reopening_with_controlled_identity(self, ticket, *, name, reopened_at):
        original_db_insert = evidence.PrivateTicketEvidence.db_insert

        def controlled_db_insert(document, *args, **kwargs):
            # Frappe's autoname runs before db_insert. Set the name at the
            # insertion boundary so normal hash naming cannot overwrite it.
            if document.doctype == evidence.REOPENING:
                document.name = name
            return original_db_insert(document, *args, **kwargs)

        with patch.object(
            evidence.PrivateTicketEvidence, "db_insert", controlled_db_insert,
        ), patch.object(evidence, "now_datetime", return_value=reopened_at):
            return self._submit_pool_followup(ticket)["communication"]

    def test_delivery_repeat_reopening_uses_chronology_not_hash_order(self):
        from datetime import datetime
        from hashlib import sha256

        from telephony import task_notification_email_authority as authority
        from telephony.managed_email_delivery import TransportResult

        ticket = self._pool_ticket()
        recipient = self._staff()
        self._pool_member(ticket, recipient)
        self._resolve_technically(ticket)
        frappe.db.commit()

        older_name = "f" * 16 + uuid4().hex
        newer_name = "0" * 16 + uuid4().hex
        self.assertGreater(older_name, newer_name)
        first_comm = self._submit_reopening_with_controlled_identity(
            ticket, name=older_name, reopened_at=datetime(2026, 1, 1, 10, 0, 0),
        )
        frappe.db.commit()

        self._resolve_technically(ticket)
        frappe.db.commit()
        second_comm = self._submit_reopening_with_controlled_identity(
            ticket, name=newer_name, reopened_at=datetime(2026, 1, 1, 11, 0, 0),
        )
        frappe.db.commit()

        reopenings = {
            row.communication: row
            for row in frappe.get_all(
                evidence.REOPENING, filters={"ticket": ticket},
                fields=["name", "communication", "reopened_at", "creation"],
            )
        }
        older, newer = reopenings[first_comm], reopenings[second_comm]
        self.assertEqual((older.name, newer.name), (older_name, newer_name))
        self.assertGreater(newer.reopened_at, older.reopened_at)

        older_intent = frappe.db.get_value(INTENT_DOCTYPE, {
            "ticket": ticket, "event_id": first_comm, "recipient": recipient,
        }, "name")
        newer_intent = frappe.db.get_value(INTENT_DOCTYPE, {
            "ticket": ticket, "event_id": second_comm, "recipient": recipient,
        }, "name")
        self.assertTrue(older_intent)
        self.assertTrue(newer_intent)
        self.assertNotEqual(older_intent, newer_intent)
        self.assertEqual(self._delivery_row(older_intent).email_status, "Suppressed")
        self.assertEqual(self._delivery_row(newer_intent).email_status, "Pending")
        self.assertEqual(
            json.loads(self._delivery_row(newer_intent).email_context)["reopening"],
            newer_name,
        )

        def selected():
            with authority_state._authority_root():
                doc = frappe.get_doc("HD Ticket", ticket, for_update=True)
                return authority.episode(doc)[1].name

        self.assertEqual(self._fresh(selected), newer_name)

        def accept(config, address, message_id, wire):
            self.assertEqual(address, recipient)
            return TransportResult("Accepted", message_id, sha256(wire).hexdigest())

        transport = self._run_delivery("TransportAccepted", accept, name=newer_intent)
        transport.assert_called_once()
        self.assertEqual(self._delivery_row(newer_intent).email_status, "TransportAccepted")
        self.assertEqual(self._delivery_row(older_intent).email_status, "Suppressed")

    def test_reopening_episode_tie_breaks_on_creation(self):
        from datetime import datetime

        from telephony import task_notification_email_authority as authority

        ticket = self._ticket(custom_fulfilment_party="Telectro")
        tied_at = datetime(2026, 1, 2, 12, 0, 0)
        older_name = "f" * 16 + uuid4().hex
        newer_name = "0" * 16 + uuid4().hex
        self.assertGreater(older_name, newer_name)
        self._reopening_fixture(
            evidence.REOPENING, name=older_name, ticket=ticket,
            communication=f"tie-old-{uuid4().hex}", reopened_by=self.actor,
            reopened_at=tied_at, accountability="Unknown",
            creation=datetime(2026, 1, 1, 9, 0, 0),
            modified=datetime(2026, 1, 1, 9, 0, 0),
        )
        self._reopening_fixture(
            evidence.REOPENING, name=newer_name, ticket=ticket,
            communication=f"tie-new-{uuid4().hex}", reopened_by=self.actor,
            reopened_at=tied_at, accountability="Unknown",
            creation=datetime(2026, 1, 1, 9, 0, 1),
            modified=datetime(2026, 1, 1, 9, 0, 1),
        )
        frappe.db.commit()

        def selected():
            with authority_state._authority_root():
                doc = frappe.get_doc("HD Ticket", ticket, for_update=True)
                return authority.episode(doc)[1].name

        self.assertEqual(self._fresh(selected), newer_name)

    def test_delivery_escalation_requires_named_authority_and_still_empty_pool(self):
        for change in ("eligible technician", "named share removed"):
            with self.subTest(change=change):
                ticket, recipient, name, _, _, _ = self._delivery_fixture("customer_reopen_escalation")
                if change == "eligible technician":
                    self._pool_member(ticket, self._staff())
                else:
                    frappe.db.delete("DocShare", {"share_name": ticket, "user": recipient})
                frappe.db.commit()
                self._run_delivery("Suppressed", name=name).assert_not_called()

    def test_delivery_exclusive_reservation_and_unlocked_transport(self):
        from hashlib import sha256

        from telephony import task_notification_email as delivery
        from telephony.managed_email_delivery import TransportResult

        ticket, user, name, _, _, _ = self._delivery_fixture()
        entered, release = Event(), Event()

        def accept(config, address, message_id, wire):
            entered.set()
            self.assertTrue(release.wait(10))
            return TransportResult("Accepted", message_id, sha256(wire).hexdigest())

        def dispatch_with_double():
            with self._delivery_config():
                return delivery.dispatch()

        with patch.object(delivery, "transmit", side_effect=accept) as transport, ThreadPoolExecutor(1) as pool:
            future = pool.submit(self._fresh, dispatch_with_double)
            try:
                self.assertTrue(entered.wait(10))
                row = self._delivery_row(name)
                self.assertEqual((row.status, row.email_status), ("Processing", "InFlight"))
                self.assertIsNone(dispatch_with_double().get(name))
                # Parent and recipient updates really commit while the transport is paused.
                with authority_state._authority_root():
                    frappe.get_doc("HD Ticket", ticket, for_update=True)
                    frappe.db.set_value("User", user, "enabled", 0)
                    frappe.db.commit()
            finally:
                release.set()
            self.assertEqual(future.result(12)[name], "TransportAccepted")
            transport.assert_called_once()
        self.assertEqual(self._delivery_row(name).attempt_count, 1)

    def test_delivery_definite_failure_bounded_retry_and_stable_message_id(self):
        from telephony.managed_email_delivery import TransportResult

        _, _, name, _, _, _ = self._delivery_fixture()
        message_id = None
        for attempt in range(1, 4):
            expected = "Retry" if attempt < 3 else "Failed"
            call = self._run_delivery(expected, lambda *_: TransportResult("Failed"), name=name)
            call.assert_called_once()
            row = self._delivery_row(name)
            message_id = message_id or row.email_message_id
            self.assertEqual((row.attempt_count, row.email_message_id), (attempt, message_id))
            self.assertEqual(row.email_status, expected)
            self._run_delivery(None, name=name).assert_not_called()
            if attempt < 3:
                self.assertGreater(row.next_attempt_at, now_datetime())
                frappe.db.set_value(INTENT_DOCTYPE, name, "next_attempt_at", "2000-01-01")
                frappe.db.commit()

    def test_delivery_interrupted_reservation_recovers_but_stale_token_cannot_send(self):
        from telephony import task_notification_email as delivery

        ticket, user, name, _, _, _ = self._delivery_fixture()
        with self._delivery_config():
            config = delivery._config()
        reservation, state = delivery._reserve(name, config["since"])
        self.assertEqual(state, "Reserved")
        competing = self._fresh(lambda: delivery._reserve(name, config["since"]))
        self.assertEqual(competing, (None, "Skipped"))
        frappe.db.set_value(INTENT_DOCTYPE, name, "next_attempt_at", "2000-01-01")
        frappe.db.commit()
        self._run_delivery("Retry", name=name).assert_not_called()
        self.assertEqual(delivery._prepare(name, ticket, reservation[1], config), (None, "Skipped"))
        frappe.db.set_value(INTENT_DOCTYPE, name, "next_attempt_at", "2000-01-01")
        frappe.db.commit()
        # Reauthorization takes place after the reservation commits.
        current, _ = delivery._reserve(name, config["since"])
        frappe.db.set_value("User", user, "enabled", 0)
        frappe.db.commit()
        self.assertEqual(delivery._prepare(name, ticket, current[1], config), (None, "Suppressed"))

    def test_delivery_ambiguity_and_interrupted_transport_require_explicit_reconciliation(self):
        from telephony import task_notification_email as delivery

        for crash in (False, True):
            with self.subTest(crash=crash):
                ticket, _, name, _, _, _ = self._delivery_fixture()
                if crash:
                    with self._delivery_config():
                        config = delivery._config()
                    reservation, _ = delivery._reserve(name, config["since"])
                    self.assertEqual(delivery._prepare(name, ticket, reservation[1], config)[1], "InFlight")
                    frappe.db.set_value(INTENT_DOCTYPE, name, "next_attempt_at", "2000-01-01")
                    frappe.db.commit()
                    self._run_delivery("Ambiguous", name=name).assert_not_called()
                else:
                    def disconnect(*_):
                        raise TimeoutError

                    self._run_delivery("Ambiguous", disconnect, name=name).assert_called_once()
                self._run_delivery(None, name=name).assert_not_called()
                row = self._delivery_row(name)
                self.assertEqual(row.email_status, "Ambiguous")
                self.assertTrue(row.email_wire_sha256)
                frappe.set_user(self.actor)
                try:
                    with self.assertRaises(frappe.PermissionError):
                        delivery.reconcile(name, row.email_attempt_token, "accepted", "relay log test")
                finally:
                    frappe.set_user("Administrator")
                with self.assertRaises(frappe.ValidationError):
                    delivery.reconcile(name, "wrong", "accepted", "relay log test")
                self.assertEqual(
                    delivery.reconcile(name, row.email_attempt_token, "accepted", "relay log test"),
                    "TransportAccepted",
                )
                updated = self._delivery_row(name)
                self.assertIn("relay log test", updated.email_reconciliation)
                self.assertEqual(updated.email_status, "TransportAccepted")
                self._run_delivery(None, name=name).assert_not_called()

    def test_delivery_activation_and_server_owned_context(self):
        from telephony import task_notification_email as delivery

        _, _, name, _, _, _ = self._delivery_fixture()
        with patch.dict(frappe.conf, {"task_notification_email": None}):
            self.assertEqual(delivery.dispatch(), {"state": "Disabled"})
        with self._delivery_config(), patch.dict(frappe.conf, {"mute_emails": 1}):
            self.assertEqual(delivery.dispatch(), {"state": "Disabled"})
        with self._delivery_config(), patch.object(
            delivery, "transmit", side_effect=AssertionError("Draft intent ran"),
        ) as transmit:
            frappe.conf.task_notification_email["eligible_since"] = "2999-01-01"
            self.assertEqual(delivery.dispatch(), {})
            transmit.assert_not_called()
        row = self._delivery_row(name)
        self.assertEqual(row.attempt_count, 0)
        with self.assertRaises(frappe.PermissionError):
            row.db_set("recipient", self.actor)
        with self.assertRaises(frappe.PermissionError):
            frappe.copy_doc(row).db_insert()
        frappe.db.rollback()
        frappe.db.set_value(INTENT_DOCTYPE, name, "email_context", None)
        frappe.db.commit()
        self._run_delivery(None, name=name).assert_not_called()

    def test_delivery_open_to_replied_retires_email_and_replied_cycles_do_not_rearm(self):
        replied_category = frappe.db.get_value("HD Ticket Status", "Replied", "category")
        self.assertTrue(replied_category)
        for write_path in ("db_set", "db_update"):
            for next_state in ("open", "closed_open"):
                with self.subTest(write_path=write_path, next_state=next_state):
                    ticket, _, name, _, _, _ = self._delivery_fixture()
                    self.assertEqual(self._delivery_row(name).email_status, "Pending")
                    doc = frappe.get_doc("HD Ticket", ticket)
                    if write_path == "db_set":
                        doc.db_set({"status": "Replied", "status_category": replied_category})
                    else:
                        doc.status = "Replied"
                        doc.status_category = replied_category
                        doc.save()
                    frappe.db.commit()
                    self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "status"), "Replied")
                    retired = self._delivery_row(name)
                    self.assertEqual((retired.status, retired.email_status), ("Completed", "Suppressed"))
                    self._run_delivery(None, name=name).assert_not_called()

                    doc = frappe.get_doc("HD Ticket", ticket)
                    if next_state == "open":
                        doc.db_set({"status": "Open", "status_category": "Open"})
                        frappe.db.commit()
                        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "status"), "Open")
                        self.assertEqual(self._delivery_row(name).email_status, "Suppressed")
                        self._run_delivery(None, name=name).assert_not_called()
                    else:
                        doc.db_set({"status": "Closed", "status_category": "Closed"})
                        frappe.db.commit()
                        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "status"), "Closed")
                        self.assertEqual(self._delivery_row(name).email_status, "Suppressed")
                        self._run_delivery(None, name=name).assert_not_called()

                        doc = frappe.get_doc("HD Ticket", ticket)
                        doc.db_set({"status": "Open", "status_category": "Open"})
                        frappe.db.commit()
                        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "status"), "Open")
                        self.assertEqual(self._delivery_row(name).email_status, "Suppressed")
                        self._run_delivery(None, name=name).assert_not_called()

    def test_delivery_replied_followup_captures_fresh_customer_followup(self):
        ticket, recipient, retired_name, _, _, _ = self._delivery_fixture("customer_followup")
        self.assertEqual(self._delivery_row(retired_name).email_status, "Pending")
        replied_category = frappe.db.get_value("HD Ticket Status", "Replied", "category")
        self.assertTrue(replied_category)

        doc = frappe.get_doc("HD Ticket", ticket)
        doc.db_set({"status": "Replied", "status_category": replied_category})
        frappe.db.commit()
        self.assertEqual(self._delivery_row(retired_name).email_status, "Suppressed")

        before = self._snapshot(ticket)["intents"]
        self.assertEqual(len(before), 1)
        self.assertEqual(before[0].name, retired_name)
        self.assertEqual(before[0].email_status, "Suppressed")

        communication = self._submit_pool_followup(ticket)["communication"]
        # The follow-up request commits on a separate connection. Discard the
        # main thread's pre-request repeatable-read snapshot before reading.
        frappe.db.rollback()
        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "status"), "Open")

        fresh = frappe.get_all(
            INTENT_DOCTYPE, filters={"ticket": ticket, "event_id": communication},
            fields=["name", "event_id", "recipient", "action", "status", "email_status", "email_context"],
        )
        self.assertEqual(len(fresh), 1)
        intent, = fresh
        self.assertEqual(intent.recipient, recipient)
        self.assertEqual(intent.event_id, communication)
        self.assertEqual(intent.action, "customer_followup")
        self.assertEqual(intent.status, "Pending")
        self.assertEqual(intent.email_status, "Pending")
        self.assertTrue(intent.email_context)
        self.assertTrue(json.loads(intent.email_context))
        self.assertNotEqual(intent.name, retired_name)
        self.assertEqual(self._delivery_row(retired_name).email_status, "Suppressed")

    def test_delivery_reconcile_not_accepted_and_closed_unknown_do_not_resend(self):
        from telephony import task_notification_email as delivery

        for decision in ("not_accepted", "closed_unknown"):
            with self.subTest(decision=decision):
                _, _, name, _, _, _ = self._delivery_fixture()

                def disconnect(*_):
                    raise TimeoutError

                self._run_delivery("Ambiguous", disconnect, name=name).assert_called_once()
                ambiguous = self._delivery_row(name)
                self.assertEqual((ambiguous.status, ambiguous.email_status), ("Failed", "Ambiguous"))
                token = ambiguous.email_attempt_token
                attempt_count = ambiguous.attempt_count
                self.assertTrue(token)
                self.assertEqual(attempt_count, 1)

                reference = f"synthetic {decision} relay evidence"
                frappe.set_user(self.actor)
                try:
                    with self.assertRaises(frappe.PermissionError):
                        delivery.reconcile(name, token, decision, reference)
                finally:
                    frappe.set_user("Administrator")

                self.assertEqual(delivery.reconcile(name, token, decision, reference), "Failed")
                reconciled = self._delivery_row(name)
                self.assertEqual((reconciled.status, reconciled.email_status), ("Failed", "Failed"))
                self.assertIsNone(reconciled.next_attempt_at)
                self.assertFalse(reconciled.email_transport_accepted_at)
                self.assertEqual(reconciled.last_error, decision)
                self.assertEqual(reconciled.email_attempt_token, token)
                self.assertEqual(reconciled.attempt_count, attempt_count)
                evidence = json.loads(reconciled.email_reconciliation)
                self.assertEqual(evidence["attempt"], token)
                self.assertEqual(evidence["decision"], decision)
                self.assertEqual(evidence["reference"], reference)
                self.assertEqual(evidence["by"], "Administrator")
                self._run_delivery(None, name=name).assert_not_called()

    def test_delivery_intent_db_update_guard_preserves_authority(self):
        _, _, name, _, _, _ = self._delivery_fixture()
        fields = [
            "recipient", "action", "event_id", "status", "email_status",
            "email_context", "email_attempt_token", "next_attempt_at",
        ]
        before = dict(frappe.db.get_value(INTENT_DOCTYPE, name, fields, as_dict=True))
        row = frappe.get_doc(INTENT_DOCTYPE, name)
        row.recipient = self.actor
        row.action = "customer_reopen"
        row.event_id = "forged-event"
        row.status = "Completed"
        row.email_status = "TransportAccepted"
        row.email_context = '{"forged": true}'
        row.email_attempt_token = "forged-token"
        with self.assertRaises(frappe.PermissionError):
            row.save(ignore_permissions=True)
        # The controller must reject before any write. Read this before the
        # explicit test rollback so a silent mutation cannot be mistaken for a
        # rollback-undone write.
        rejected = dict(frappe.db.get_value(INTENT_DOCTYPE, name, fields, as_dict=True))
        self.assertEqual(rejected, before)
        frappe.db.rollback()
        after = dict(frappe.db.get_value(INTENT_DOCTYPE, name, fields, as_dict=True))
        self.assertEqual(after, before)

    def test_delivery_in_app_only_alert_realtime_contract(self):
        from frappe.desk.doctype.notification_log.notification_log import NotificationLog as NativeNotificationLog
        from telephony.telectro_notifications import _create_notification_log

        ticket = self._ticket()
        recipient = self._staff()
        doc = frappe.get_doc("HD Ticket", ticket)
        # Service-side publication contract only; this does not exercise
        # Socket.IO delivery or framework rollback behaviour.
        with (
            patch("frappe.publish_realtime") as publish,
            patch("telephony.telectro_notifications.set_notifications_as_unseen") as unseen,
            patch("frappe.desk.doctype.notification_log.notification_log.send_notification_email") as send_email,
            patch.object(NativeNotificationLog, "after_insert") as native_after,
        ):
            _create_notification_log(
                doc=doc, for_user=recipient, actor_user=self.actor,
                action_text="reopened", email_intro="Synthetic in-app alert",
                in_app_only=True,
            )
            notifications = [
                call for call in publish.call_args_list
                if call.args and call.args[0] == "notification"
            ]
            self.assertEqual(len(notifications), 1)
            self.assertEqual(notifications[0].args, ("notification",))
            self.assertEqual(notifications[0].kwargs, {"after_commit": True, "user": recipient})
            unseen.assert_called_once_with(recipient)
            native_after.assert_not_called()
            send_email.assert_not_called()

    def test_delivery_non_in_app_alert_delegates_to_native_after_insert(self):
        from frappe.desk.doctype.notification_log.notification_log import NotificationLog as NativeNotificationLog
        from telephony.telectro_notifications import _create_notification_log

        ticket = self._ticket()
        recipient = self._staff()
        doc = frappe.get_doc("HD Ticket", ticket)
        with patch.object(NativeNotificationLog, "after_insert") as native_after:
            _create_notification_log(
                doc=doc, for_user=recipient, actor_user=self.actor,
                action_text="reopened", email_intro="Synthetic native alert",
                in_app_only=False,
            )
        native_after.assert_called_once()

    def test_delivery_retirement_index_resolution_is_allowlisted(self):
        from telephony import task_notification_email_authority as authority

        # These mocked metadata cases lock the resolver contract only. They do
        # not prove physical database index compatibility.
        base = {
            "Column_name": "ticket",
            "Seq_in_index": 1,
            "Non_unique": 1,
            "Index_type": "BTREE",
            "Sub_part": None,
            "Ignored": "NO",
        }
        supported = {
            "ticket": "FORCE INDEX (`ticket`)",
            "ticket_index": "FORCE INDEX (`ticket_index`)",
        }
        for key_name, expected in supported.items():
            with self.subTest(key_name=key_name), patch(
                "frappe.db.get_column_index",
                return_value=frappe._dict(Key_name=key_name, **base),
            ) as lookup:
                self.assertEqual(authority._ticket_index_sql(), expected)
                lookup.assert_called_once_with(
                    "tabTELECTRO Task Notification Intent", "ticket", unique=False,
                )

        with self.subTest(case="missing"), patch("frappe.db.get_column_index", return_value=None):
            with self.assertRaises(frappe.ValidationError):
                authority._ticket_index_sql()

        unsuitable = (
            {"Key_name": "ticket_other"},
            {"Key_name": "ticket", "Column_name": "other"},
            {"Key_name": "ticket", "Seq_in_index": 2},
            {"Key_name": "ticket", "Index_type": "FULLTEXT"},
            {"Key_name": "ticket", "Sub_part": 8},
            {"Key_name": "ticket", "Ignored": "YES"},
        )
        for overrides in unsuitable:
            metadata = dict(base)
            metadata.update(overrides)
            metadata.setdefault("Key_name", "ticket")
            with self.subTest(unsuitable=overrides), patch(
                "frappe.db.get_column_index",
                return_value=frappe._dict(metadata),
            ):
                with self.assertRaises(frappe.ValidationError):
                    authority._ticket_index_sql()

    def test_delivery_native_portal_email_queue_containment_remains(self):
        from frappe.email.doctype.email_queue.email_queue import EmailQueue

        ticket, _, _, _, _, _ = self._delivery_fixture()
        communication = self._snapshot(ticket)["messages"][0].name
        for values in (
            {"reference_doctype": "HD Ticket", "reference_name": ticket},
            {"communication": communication},
        ):
            queue = frappe.get_doc({"doctype": "Email Queue", **values})
            with self.assertRaises(frappe.PermissionError):
                queue.validate()
            with patch.object(EmailQueue, "send", side_effect=AssertionError("Native sender reached")) as native:
                self.assertIsNone(queue.send(force_send=True))
                native.assert_not_called()

    def test_delivery_tls_adapter_distinguishes_rejection_disconnect_and_acceptance(self):
        from hashlib import sha256
        from smtplib import (
            SMTPDataError,
            SMTPHeloError,
            SMTPNotSupportedError,
            SMTPRecipientsRefused,
            SMTPSenderRefused,
            SMTPServerDisconnected,
        )

        from telephony import task_notification_email as delivery
        from telephony import task_notification_email_transport as adapter

        with self._delivery_config():
            config = delivery._config()
        wire = b"synthetic envelope"
        message_id = "<test@example.invalid>"
        address = "recipient@example.invalid"
        with patch.object(adapter, "SMTP_SSL") as connection:
            smtp = connection.return_value
            for error, expected in (
                (SMTPHeloError(500, b"Helo rejected"), "Failed"),
                (SMTPNotSupportedError("SMTPUTF8 not supported"), "Failed"),
                (SMTPSenderRefused(550, b"Sender rejected", "notifications@example.invalid"), "Failed"),
                (SMTPRecipientsRefused({address: (550, b"Recipient rejected")}), "Failed"),
                (SMTPDataError(451, b"Rejected"), "Failed"),
                (SMTPServerDisconnected("Interrupted"), "Ambiguous"),
                (OSError("Socket failed during submission"), "Ambiguous"),
                (None, "Accepted"),
            ):
                smtp.sendmail.side_effect = error
                smtp.sendmail.return_value = {}
                result = adapter.transmit(config, address, message_id, wire)
                self.assertEqual(result.state, expected)
                smtp.sendmail.assert_called_with("notifications@example.invalid", [address], wire)
            self.assertEqual((result.message_id, result.fingerprint), (message_id, sha256(wire).hexdigest()))
            smtp.sendmail.side_effect = None
            smtp.sendmail.return_value = {}
            smtp.close.side_effect = RuntimeError("close failed")
            result = adapter.transmit(config, address, message_id, wire)
            self.assertEqual(result.state, "Accepted")
            self.assertEqual((result.message_id, result.fingerprint), (message_id, sha256(wire).hexdigest()))
            connection.side_effect = OSError("Connection failed")
            self.assertEqual(adapter.transmit(config, address, message_id, wire).state, "Failed")

    def test_delivery_preserves_data_request_alert_and_queue_reconciliation(self):
        from frappe.email.doctype.email_queue.email_queue import EmailQueue

        from telephony.data_request_arrival_outbox import AREA, DOCTYPE, TEAM, capture_arrival_intents
        from telephony.data_request_notification_dispatcher import dispatch_notification_intent

        if not frappe.db.exists("HD Team", TEAM):
            self._reopening_fixture("HD Team", name=TEAM, team_name=TEAM)
        user = self._staff()
        ticket = self._ticket(agent_group=TEAM, custom_service_area=AREA, custom_intake_method="Manual")
        self._pool_member(ticket, user)
        name, = capture_arrival_intents(frappe.get_doc("HD Ticket", ticket))
        self.reopening_fixtures.append((DOCTYPE, name))

        def record_queue(**kwargs):
            self.assertEqual(kwargs["recipients"], [user])
            self.assertTrue(kwargs["delayed"])
            self.assertIsNone(kwargs["communication"])
            queue = EmailQueue.new({
                "reference_doctype": kwargs["reference_doctype"], "reference_name": kwargs["reference_name"],
                "recipients": [user], "sender": "data-request@example.invalid", "message": kwargs["message"],
                "status": "Not Sent", "attachments": "[]", "add_unsubscribe_link": 0,
            }, ignore_permissions=True)
            self.reopening_fixtures.extend(("Email Queue Recipient", row.name) for row in queue.recipients)
            self.reopening_fixtures.append(("Email Queue", queue.name))
            return queue

        with (
            patch.object(frappe, "sendmail", side_effect=record_queue) as mail,
            patch("frappe.desk.doctype.notification_log.notification_log.is_email_notifications_enabled_for_type",
                  return_value=False) as alert_preference,
        ):
            queued = dispatch_notification_intent(name)
            self.assertEqual(queued["email_state"], "Queued")
            self.assertEqual(frappe.db.get_value("Notification Log", queued["notification_log"], "for_user"), user)
            alert_preference.assert_called_once_with(user, "Alert")
            frappe.db.set_value("Email Queue", queued["email_queue"], "status", "Sent")
            sent = dispatch_notification_intent(name)
            self.assertEqual((sent["email_state"], sent["delivery_state"]), ("Sent", "Complete"))
            self.assertEqual(sent["email_queue"], queued["email_queue"])
            mail.assert_called_once()

    def test_delivery_concurrent_consumers_contend_for_one_reservation(self):
        from telephony import task_notification_email as delivery

        _, _, name, _, _, _ = self._delivery_fixture()
        with self._delivery_config():
            since = delivery._config()["since"]
        locked, release, competing = Event(), Event(), Event()
        update = delivery._update

        def hold_first(intent, **values):
            update(intent, **values)
            locked.set()
            if not release.wait(10):
                raise AssertionError("Reservation was not released")

        def reserve(*, second=False):
            if second:
                competing.set()
            return delivery._reserve(name, since)

        with patch.object(delivery, "_update", side_effect=hold_first), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self._fresh, reserve)
            try:
                self.assertTrue(locked.wait(10))
                second = pool.submit(self._fresh, lambda: reserve(second=True))
                self.assertTrue(competing.wait(10))
                self.assertFalse(second.done())
            finally:
                release.set()
            self.assertEqual(first.result(10)[1], "Reserved")
            self.assertEqual(second.result(10), (None, "Skipped"))
        self.assertEqual(self._delivery_row(name).attempt_count, 1)
