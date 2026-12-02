"""Focused synthetic MIME tests for the native inbound reference adapter."""

from email.message import EmailMessage
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import frappe
from frappe.email.receive import InboundMail
from frappe.handler import download_file
from frappe.utils.response import download_private_file
from helpdesk.overrides.email_account import CustomEmailAccount
from helpdesk.search_sqlite import HelpdeskSearch
from werkzeug.exceptions import Forbidden

from telephony.structured_email_intake import (
    PENDING_INTAKE,
    PendingIntakeMail,
    TelectroEmailAccount,
    TicketInboundMail,
    _synthetic_intake,
)


class TestStructuredEmailIntake(TestCase):
    def setUp(self):
        self.addCleanup(frappe.db.rollback)
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user("Administrator")
        self.account = frappe.get_doc("Email Account", "Helpdesk")
        self.account.enable_incoming = 1
        self.account.use_imap = 0
        self.account.service = None
        self.account.append_to = "HD Ticket"
        self.key = uuid4().hex
        self.sender = f"{self.key}@intake.example.invalid"
        self.counter = 0
        self.pending_before = set(frappe.get_all(PENDING_INTAKE, pluck="name"))
        sendmail = patch.object(frappe, "sendmail")
        commit = patch.object(frappe.db, "commit", side_effect=AssertionError("Unexpected test commit"))
        self.sendmail = sendmail.start()
        commit.start()
        # Search indexing writes outside MariaDB, so fixture rollback alone
        # cannot isolate it. Keep the native callbacks and suppress their I/O.
        for target in (
            "frappe.search.sqlite_search.SQLiteSearch._index_documents",
            "helpdesk.search.HelpdeskSearch.add_document",
        ):
            search_write = patch(target)
            search_write.start()
            self.addCleanup(search_write.stop)
        self.addCleanup(sendmail.stop)
        self.addCleanup(commit.stop)
        # Assignment callbacks stay active, but their routine notification
        # email is isolated from the inbound/structured outbound assertions.
        assignment_email = patch("frappe.desk.doctype.notification_log.notification_log.send_notification_email")
        assignment_email.start()
        self.addCleanup(assignment_email.stop)
        self.addCleanup(self.sendmail.assert_not_called)

    def tearDown(self):
        frappe.set_user("Administrator")
        tickets = frappe.get_all("HD Ticket", filters={"raised_by": self.sender}, pluck="name")
        communications = frappe.get_all("Communication", filters={"sender": self.sender}, pluck="name")
        pending = set(frappe.get_all(PENDING_INTAKE, pluck="name")) - self.pending_before
        attachments = [
            frappe.get_doc("File", name) for name in frappe.get_all(
                "File", filters={"file_name": f"{self.key}.bin"}, pluck="name",
            )
        ]
        queued = frappe.get_all(
            "Email Queue Recipient", filters={"recipient": self.sender}, pluck="parent",
        )
        todos = []
        for reference_type, names in (("HD Ticket", tickets), (PENDING_INTAKE, pending)):
            if names:
                todos.extend(frappe.get_all(
                    "ToDo", filters={"reference_type": reference_type, "reference_name": ["in", list(names)]},
                    pluck="name",
                ))

        frappe.db.rollback()
        for doctype, names in (
            ("HD Ticket", tickets), ("Communication", communications), (PENDING_INTAKE, pending),
            ("File", [doc.name for doc in attachments]), ("ToDo", todos), ("Email Queue", queued),
        ):
            for name in names:
                self.assertFalse(frappe.db.exists(doctype, name), f"Fixture leaked in {doctype}")
        self.assertFalse(queued)
        for attachment in attachments:
            self.assertFalse(Path(attachment.get_full_path()).exists())

        index = HelpdeskSearch()
        if index.index_exists():
            for kind, names in (("HD Ticket", tickets), ("Communication", communications)):
                for name in names:
                    self.assertFalse(index.sql(
                        "SELECT doc_id FROM search_fts WHERE doc_id = ?", (f"{kind}:{name}",),
                        read_only=True,
                    ))

    def _enable_fixture(self):
        token = _synthetic_intake.set(
            (self.account.name, lambda mail: mail.text_content.strip() == f"Incomplete {self.key}")
        )
        self.addCleanup(_synthetic_intake.reset, token)

    def _mime(self, *, reply_to=None, attachment=False, generated=False, body=None):
        self.counter += 1
        message_id = f"{self.key}-{self.counter}@intake.example.invalid"
        message = EmailMessage()
        message["Message-ID"] = f"<{message_id}>"
        message["From"] = self.sender
        message["To"] = "helpdesk@example.invalid"
        message["Subject"] = f"P2 fixture {self.key}"
        if reply_to:
            message["In-Reply-To"] = f"<{reply_to}>"
        if generated:
            message["X-Auto-Generated"] = "p2-fixture"
        message.set_content(body or f"Incomplete {self.key}")
        if attachment:
            message.add_attachment(
                self.key.encode(), maintype="application", subtype="octet-stream",
                filename=f"{self.key}.bin",
            )
        return message_id, message.as_bytes()

    def _fetch(self, *messages):
        server = Mock()
        server.get_messages.return_value = {"latest_messages": list(messages)}
        with patch.object(type(self.account), "get_incoming_server", return_value=server):
            return self.account.get_inbound_mails()

    def _received(self, message_id):
        return frappe.get_all(
            "Communication", filters={"message_id": message_id, "sent_or_received": "Received"},
            pluck="name",
        )

    def _pending_count(self):
        return frappe.db.count(PENDING_INTAKE) if frappe.db.table_exists(PENDING_INTAKE) else 0

    def test_default_off_adapts_only_ticket_mail_and_preserves_native_parsing_and_filtering(self):
        self.assertIs(type(self.account), TelectroEmailAccount)
        self.assertIsInstance(self.account, CustomEmailAccount)
        self.assertIsNone(_synthetic_intake.get())
        message_id, raw = self._mime()
        _, generated = self._mime(generated=True)
        before = (frappe.db.count("HD Ticket"), self._pending_count(), frappe.db.count("Email Queue"))
        parsed = []

        def record_native_mail(*args):
            mail = InboundMail(*args)
            parsed.append(mail)
            return mail

        with patch("helpdesk.overrides.email_account.InboundMail", side_effect=record_native_mail) as parser:
            native_mail, = self._fetch(raw, generated)
        parser.assert_called_once()
        # HD Ticket mail needs a per-object adapter for native insert provenance.
        # Parsing still belongs to Helpdesk and the result is reused verbatim.
        self.assertIs(type(native_mail), TicketInboundMail)
        self.assertEqual(vars(native_mail), vars(parsed[0]))
        self.assertIsNot(native_mail.flags, parsed[0].flags)
        self.assertEqual(native_mail.message_id, message_id)
        self.account.append_to = "Communication"
        with patch("helpdesk.overrides.email_account.InboundMail", side_effect=record_native_mail):
            other_mail, = self._fetch(raw)
        self.assertIs(other_mail, parsed[-1])
        self.assertIs(type(other_mail), InboundMail)
        self.assertEqual(self._received(message_id), [])
        self.assertEqual(
            (frappe.db.count("HD Ticket"), self._pending_count(), frappe.db.count("Email Queue")), before
        )

    def test_default_off_creates_email_ticket_with_native_attachment_and_reuses_duplicate(self):
        self.assertIsNone(_synthetic_intake.get())
        message_id, raw = self._mime(attachment=True, body="Intake Method: Portal")
        mail, = self._fetch(raw)
        before = (frappe.db.count("HD Ticket"), self._pending_count(), frappe.db.count("Email Queue"))
        communication = mail.process()

        self.assertEqual(communication.reference_doctype, "HD Ticket")
        ticket = frappe.get_doc("HD Ticket", communication.reference_name)
        self.assertEqual(ticket.custom_intake_method, "Email")
        self.assertEqual(ticket.custom_request_source, "Customer")
        self.assertEqual(ticket.custom_telectro_manual_origin, 0)
        self.assertEqual(ticket.email_account, self.account.name)
        self.assertEqual(ticket.raised_by, self.sender)
        self.assertEqual(self._received(message_id), [communication.name])
        attachment, = communication.get_attachments()
        file = frappe.get_doc("File", attachment.name)
        self.assertEqual((file.attached_to_doctype, file.attached_to_name), ("Communication", communication.name))
        self.assertEqual(Path(file.get_full_path()).read_bytes(), self.key.encode())

        replay, = self._fetch(raw)
        self.assertEqual(replay.process().name, communication.name)
        self.assertEqual(self._received(message_id), [communication.name])
        self.assertEqual(
            (frappe.db.count("HD Ticket"), self._pending_count(), frappe.db.count("Email Queue")),
            (before[0] + 1, before[1], before[2]),
        )

        reply_id, reply_raw = self._mime(reply_to=message_id, body="Intake Method: Manual")
        reply, = self._fetch(reply_raw)
        received_reply = reply.process()
        self.assertEqual(self._received(reply_id), [received_reply.name])
        self.assertEqual(received_reply.reference_name, ticket.name)
        self.assertEqual(ticket.reload().custom_intake_method, "Email")
        self.assertEqual(frappe.db.count("HD Ticket"), before[0] + 1)

    def test_existing_ticket_reply_uses_native_thread_and_callbacks(self):
        ticket = frappe.get_doc({
            "doctype": "HD Ticket", "subject": f"P2 existing {self.key}",
            "raised_by": self.sender, "email_account": self.account.name,
        }).insert(ignore_permissions=True)
        parent_id, parent_raw = self._mime(body="Existing thread")
        native_mail = InboundMail(parent_raw, self.account)
        native_mail._reference_document = ticket
        parent = native_mail.process()
        self._enable_fixture()
        reply_id, reply_raw = self._mime(reply_to=parent_id, body="Native reply")
        reply, = self._fetch(reply_raw)
        before = (frappe.db.count("HD Ticket"), self._pending_count())
        ticket_type = type(ticket)
        callback = ticket_type.on_communication_update
        with patch.object(ticket_type, "on_communication_update", autospec=True, side_effect=callback) as update:
            communication = reply.process()
        self.assertIsInstance(reply, PendingIntakeMail)
        self.assertEqual(communication.in_reply_to, parent.name)
        self.assertEqual((communication.reference_doctype, communication.reference_name), ("HD Ticket", ticket.name))
        self.assertEqual(self._received(reply_id), [communication.name])
        self.assertFalse(ticket.reload().custom_intake_method)
        self.assertEqual((frappe.db.count("HD Ticket"), self._pending_count()), before)
        self.assertTrue(any(call.args[0].name == ticket.name for call in update.call_args_list))
        self.assertTrue(reply.flags.is_new_communication)

    def test_incomplete_message_has_private_pending_communication_and_file(self):
        self._enable_fixture()
        message_id, raw = self._mime(attachment=True)
        mail, = self._fetch(raw)
        tickets = frappe.db.count("HD Ticket")
        pending = self._pending_count()
        queue = frappe.db.count("Email Queue")
        communication = mail.process()
        self.assertEqual(communication.reference_doctype, PENDING_INTAKE)
        intake = frappe.get_doc(PENDING_INTAKE, communication.reference_name)
        self.assertEqual(intake.email_account, self.account.name)
        self.assertEqual(self._pending_count(), pending + 1)
        self.assertEqual(self._received(message_id), [communication.name])
        attachment, = communication.get_attachments()
        file = frappe.get_doc("File", attachment.name)
        self.assertTrue(file.is_private)
        self.assertEqual((file.attached_to_doctype, file.attached_to_name), ("Communication", communication.name))
        self.assertEqual(Path(file.get_full_path()).read_bytes(), self.key.encode())
        self.assertFalse(communication.timeline_links)
        self.assertEqual(frappe.db.count("HD Ticket"), tickets)
        self.assertEqual(frappe.db.count("ToDo", {"reference_type": PENDING_INTAKE, "reference_name": intake.name}), 0)
        self.assertEqual(frappe.db.count("Email Queue"), queue)
        self.assertFalse(mail.flags.is_new_communication)

        manager = self._enabled_role_user("System Manager")
        frappe.set_user(manager)
        self.assertTrue(intake.has_permission("read"))
        self.assertFalse(intake.has_permission("write"))

        for role in ("TELECTRO-POC Role - Tech", "Customer", "TELECTRO-POC Role - Partner", "Guest"):
            with self.subTest(role=role):
                frappe.set_user("Administrator")
                user = "Guest" if role == "Guest" else self._enabled_role_user(role)
                frappe.set_user(user)
                self.assertFalse(intake.has_permission("read"))
                # The native insert returns a worker object with ignore_permissions.
                # A request loads a new document without that insert flag.
                self.assertFalse(frappe.get_doc("Communication", communication.name).has_permission("read"))
                self.assertFalse(file.is_downloadable())
                with self.assertRaises(Forbidden):
                    download_private_file(file.file_url)
                with self.assertRaises(frappe.PermissionError):
                    download_file(file.file_url)
                for doctype, name in (("Communication", communication.name), ("File", file.name)):
                    try:
                        rows = frappe.get_list(doctype, filters={"name": name})
                    except frappe.PermissionError:
                        continue
                    self.assertFalse(rows)

    def _enabled_role_user(self, role):
        for user in frappe.get_all("Has Role", filters={"parenttype": "User", "role": role}, pluck="parent"):
            if user == "Administrator" or not frappe.db.get_value("User", user, "enabled"):
                continue
            if role == "System Manager" or "System Manager" not in frappe.get_roles(user):
                return user
        self.fail(f"DEV needs an enabled representative for {role}")

    def test_sequential_duplicate_reuses_communication_and_attachment(self):
        self._enable_fixture()
        message_id, raw = self._mime(attachment=True)
        original, = self._fetch(raw)
        communication = original.process()
        attachment, = communication.get_attachments()
        before = (frappe.db.count("HD Ticket"), self._pending_count(), frappe.db.count("Email Queue"))
        replay, = self._fetch(raw)
        replayed = replay.process()
        self.assertEqual((replayed.name, replayed.reference_name), (communication.name, communication.reference_name))
        self.assertEqual(self._received(message_id), [communication.name])
        self.assertEqual([file.name for file in replayed.get_attachments()], [attachment.name])
        self.assertEqual(
            (frappe.db.count("HD Ticket"), self._pending_count(), frappe.db.count("Email Queue")), before
        )
        self.assertFalse(replay.flags.is_new_communication)

    def test_unsupported_managed_message_does_not_fall_through_to_ticket_creation(self):
        self._enable_fixture()
        message_id, raw = self._mime(body="Outside the incomplete fixture")
        mail, = self._fetch(raw)
        before = (frappe.db.count("HD Ticket"), self._pending_count())
        for _ in range(2):
            with self.assertRaises(frappe.ValidationError):
                mail.process()
        self.assertEqual(self._received(message_id), [])
        self.assertEqual((frappe.db.count("HD Ticket"), self._pending_count()), before)
