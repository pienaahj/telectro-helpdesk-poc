"""Synthetic MIME regressions and shared scripted Intake fixtures."""

import imaplib
import json
from base64 import b64decode
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from email.message import EmailMessage
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import frappe
from frappe.core.doctype.communication.communication import Communication
from frappe.email.doctype.email_queue.email_queue import EmailQueue
from frappe.email.receive import InboundMail
from frappe.handler import download_file
from frappe.utils.response import download_private_file
from helpdesk.overrides.email_account import CustomEmailAccount
from helpdesk.search_sqlite import HelpdeskSearch
from rq.queue import Queue
from werkzeug.exceptions import Forbidden

from telephony import managed_folder_reservation as reservation
from telephony import managed_imap_capture as store
from telephony.email01_parser import parse_email01
from telephony.email01_validation import LocationFact, MailboxEnrollment, ServiceEntitlement, VerifiedSender
from telephony.email02_clarification import INTENT_DOCTYPE, SUBJECT, capture_clarification, render_clarification
from telephony.email_intake_receipts import RECEIPT
from telephony.jobs import pull_pilot_inboxes
from telephony.structured_email_intake import (
    PENDING_INTAKE,
    PendingIntakeMail,
    SyntheticIntake,
    TelectroEmailAccount,
    TicketInboundMail,
    _synthetic_intake,
)

from telephony.tests.test_email01 import CUSTOMER, GENERAL, as_html, body as submission


class ScriptedIMAP(imaplib.IMAP4):
    """Exercise the installed client parser and command encoder in memory."""

    def __init__(self, folder, *, epoch=42):
        self.folder = folder
        self.epoch = epoch
        self.messages = {}
        self.seen = set()
        self.disappear = set()
        self.bad_uid = set()
        self.incomplete = set()
        self.changed_epoch = None
        self.fail_open = False
        self.commands = []
        super().__init__()

    def open(self, host, port, timeout=None):
        self.wire = BytesIO(b"* PREAUTH fixture\r\n")

    def readline(self):
        return self.wire.readline()

    def read(self, size):
        return self.wire.read(size)

    def send(self, line):
        tag, command = line.rstrip(b"\r\n").split(b" ", 1)
        self.commands.append(command)
        if command == b"CAPABILITY":
            data = b"* CAPABILITY IMAP4rev1\r\n"
        elif command == b'EXAMINE "' + self.folder.encode("ascii") + b'"':
            data = b"* %d EXISTS\r\n" % len(self.messages)
            if self.epoch is not None:
                data += b"* OK [UIDVALIDITY %d] fixture epoch\r\n" % self.epoch
        elif command == b"UID SEARCH ALL":
            data = b"* SEARCH " + b" ".join(str(uid).encode() for uid in self.messages) + b"\r\n"
        elif command.startswith(b"UID FETCH ") and b"BODY.PEEK[]<0." in command:
            uid = int(command.split()[2])
            data = b""
            if uid in self.messages and uid not in self.disappear:
                maximum = int(command.split(b"<0.")[1].split(b">")[0])
                mime = self.messages[uid][:maximum]
                if uid in self.incomplete:
                    mime = mime[:-1]
                response_uid = uid + 1 if uid in self.bad_uid else uid
                data = (
                    b"* 1 FETCH (UID %d RFC822.SIZE %d BODY[]<0> {%d}\r\n"
                    % (response_uid, len(self.messages[uid]), len(mime))
                ) + mime + b")\r\n"
                if self.changed_epoch:
                    data += b"* OK [UIDVALIDITY %d] changed epoch\r\n" % self.changed_epoch
        else:
            raise AssertionError("Unexpected fixture command")
        self.wire = BytesIO(data + tag + b" OK fixture\r\n")

    @contextmanager
    def connection(self):
        if self.fail_open:
            raise ConnectionError("Synthetic connection unavailable")
        yield self

    @property
    def fetched(self):
        return [int(command.split()[2]) for command in self.commands if command.startswith(b"UID FETCH ")]


def configure_fixture(account, folder, transport):
    account.use_imap = 1
    account.set("imap_folder", [{"folder_name": folder, "append_to": "HD Ticket"}])
    reservation.reserve_folder(account, folder)
    facts = _synthetic_intake.get()
    return _synthetic_intake.set(replace(
        facts, receiving=(account.name, folder),
        enrollment=MailboxEnrollment(account.name, folder, GENERAL.service_areas),
        open_imap_fixture=transport.connection,
    ))


def clear_captures(account, folder):
    frappe.db.sql(
        "DELETE FROM telectro_inbound_mime_capture WHERE account = %s AND folder = %s",
        (account, folder),
    )
    keys = reservation._keys(frappe.get_doc("Email Account", account))
    frappe.db.sql("""
        DELETE FROM telectro_managed_folder_reservation
        WHERE account_key = %s AND mailbox_key = %s AND address_key = %s AND folder = %s
    """, (*keys, reservation.folder_key(folder).encode("ascii")))


@contextmanager
def delivery_containment():
    # Stop both worker handoff mechanisms and observe notification calls.
    with (
        patch.object(EmailQueue, "db_insert", side_effect=AssertionError("Unexpected email queue insert")) as queue,
        patch.object(Queue, "enqueue_call", side_effect=AssertionError("Unexpected worker enqueue")) as enqueue,
        patch.object(Communication, "send_email", autospec=True) as notify,
    ):
        yield
        queue.assert_not_called()
        enqueue.assert_not_called()
        notify.assert_not_called()


class StructuredEmailIntakeFixture(TestCase):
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
        self.commit = frappe.db.commit
        self.committed = []
        self.addCleanup(self._cleanup_committed)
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
        # Keep the assignment callbacks and ToDos. Stop their background job at
        # enqueue because workers run outside this fixture's sendmail patch.
        assignment_notification = patch("frappe.desk.form.assign_to.enqueue_create_notification")
        assignment_notification.start()
        self.addCleanup(assignment_notification.stop)
        self.addCleanup(self.sendmail.assert_not_called)

    def tearDown(self):
        frappe.set_user("Administrator")
        tickets = frappe.get_all("HD Ticket", filters={"raised_by": self.sender}, pluck="name")
        self._cleanup_committed()
        communications = frappe.get_all(
            "Communication", filters={"message_id": ["like", f"{self.key}-%"]}, pluck="name",
        )
        pending = set(frappe.get_all(PENDING_INTAKE, pluck="name")) - self.pending_before
        attachments = [
            frappe.get_doc("File", name) for name in frappe.get_all(
                "File", filters={"file_name": ["in", [f"{self.key}.{ext}" for ext in ("bin", "txt", "png")]]}, pluck="name",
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

        intents = frappe.get_all(
            INTENT_DOCTYPE, filters={"pending_intake": ["in", list(pending)]}, pluck="name",
        ) if pending else []

        receipts = frappe.get_all(RECEIPT, filters={"pending_intake": ["in", list(pending)]}, pluck="name") if pending else []
        frappe.db.rollback()
        for doctype, names in (
            (RECEIPT, receipts),
            (INTENT_DOCTYPE, intents),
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

    def _cleanup_committed(self):
        if not self.committed:
            return
        frappe.set_user("Administrator")
        frappe.db.rollback()
        pending_names = sorted({item[0] for item in self.committed})
        targets = {"pending_intake": ["in", pending_names]}
        receipts = frappe.get_all(RECEIPT, filters=targets, fields=["name", "communication"])
        communication_names = sorted({row.communication for row in receipts if row.communication} | {
            item[1] for item in self.committed
        })
        files = [
            (name, Path(frappe.get_doc("File", name).get_full_path()))
            for name in frappe.get_all("File", filters={
                "attached_to_doctype": "Communication", "attached_to_name": ["in", communication_names],
            }, pluck="name")
        ]
        for row in receipts:
            frappe.delete_doc(RECEIPT, row.name, ignore_permissions=True)
        for name in frappe.get_all(INTENT_DOCTYPE, filters=targets, pluck="name"):
            frappe.delete_doc(INTENT_DOCTYPE, name, ignore_permissions=True)
        for name in pending_names:
            frappe.db.set_value(PENDING_INTAKE, name, "original_communication", None)
        for name in communication_names:
            frappe.db.set_value("Communication", name, "in_reply_to", None)
        for name, _ in files:
            frappe.delete_doc("File", name, ignore_permissions=True)
        for name in communication_names:
            frappe.delete_doc("Communication", name, ignore_permissions=True)
        for name in pending_names:
            frappe.delete_doc(PENDING_INTAKE, name, ignore_permissions=True)
        self.commit()
        self.assertFalse(frappe.db.exists(RECEIPT, targets))
        self.assertFalse(frappe.db.exists(INTENT_DOCTYPE, targets))
        for name in pending_names:
            self.assertFalse(frappe.db.exists(PENDING_INTAKE, name))
        for name in communication_names:
            self.assertFalse(frappe.db.exists("Communication", name))
        for name, file_path in files:
            self.assertFalse(frappe.db.exists("File", name))
            self.assertFalse(file_path.exists())
        self.committed.clear()

    def _enable_fixture(self, **options):
        facts = SyntheticIntake(
            receiving=(self.account.name, None),
            enrollment=MailboxEnrollment(self.account.name, None, GENERAL.service_areas),
            sender=VerifiedSender(self.sender, (CUSTOMER,)),
            recipient=self.sender,
            allow_standard=True,
            allow_restricted_service_area=True,
            entitlements=(ServiceEntitlement(CUSTOMER.erp_customer, "CCTV", True),),
        )
        token = _synthetic_intake.set(replace(facts, **options))
        self.addCleanup(_synthetic_intake.reset, token)

    def _mime(self, *, reply_to=None, attachment=False, generated=False, body=None, html=None,
              subject=None, headers=None, attachments=(), author=None, inline=False):
        self.counter += 1
        message_id = f"{self.key}-{self.counter}@intake.example.invalid"
        message = EmailMessage()
        message["Message-ID"] = f"<{message_id}>"
        message["From"] = author or self.sender
        message["To"] = "helpdesk@example.invalid"
        message["Subject"] = subject or f"Intake fixture {self.key}"
        if reply_to:
            message["In-Reply-To"] = f"<{reply_to}>"
        if generated:
            message["X-Auto-Generated"] = "intake-fixture"
        for header, value in (headers or {}).items():
            message[header] = value
        message.set_content(body if body is not None else submission(business_impact=""))
        if html is not None:
            message.add_alternative(html, subtype="html")
        if inline:
            pixel = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jP1sAAAAASUVORK5CYII=")
            message.get_payload()[-1].add_related(
                pixel + self.key.encode(), maintype="image", subtype="png",
                cid="<intake-inline>", filename=f"{self.key}.png",
            )
        if attachment:
            message.add_attachment(
                self.key.encode(), maintype="application", subtype="octet-stream",
                filename=f"{self.key}.bin",
            )
        for item in attachments:
            message.add_attachment(item, filename=f"{self.key}.txt")
        return message_id, message.as_bytes()

    def _pending_result(self, **message_options):
        message_id, raw = self._mime(**message_options)
        mail, = self._fetch(raw)
        communication = mail.process()
        self.assertEqual(self._received(message_id), [communication.name])
        self.assertEqual(communication.reference_doctype, PENDING_INTAKE)
        pending = frappe.get_doc(PENDING_INTAKE, communication.reference_name)
        self.assertEqual(pending.original_communication, communication.name)
        if message_options.get("attachment"):
            attachment, = communication.get_attachments()
            self.assertTrue(frappe.db.get_value("File", attachment.name, "is_private"))
        self.assertFalse(mail.flags.is_new_communication)
        intents = frappe.get_all(INTENT_DOCTYPE, filters={"pending_intake": pending.name}, pluck="name")
        self.assertLessEqual(len(intents), 1)
        intent = frappe.get_doc(INTENT_DOCTYPE, intents[0]) if intents else None
        return pending, json.loads(pending.validation_payload), intent

    def _remember_commit(self, communication):
        files = [
            (item.name, Path(frappe.get_doc("File", item.name).get_full_path()))
            for item in communication.get_attachments()
        ]
        self.committed.append((communication.reference_name, communication.name, files))

    def _fetch(self, *messages):
        server = Mock()
        server.settings = {}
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

    def _enabled_role_user(self, role):
        for user in frappe.get_all("Has Role", filters={"parenttype": "User", "role": role}, pluck="parent"):
            if user == "Administrator" or not frappe.db.get_value("User", user, "enabled"):
                continue
            if role == "System Manager" or "System Manager" not in frappe.get_roles(user):
                return user
        self.fail(f"DEV needs an enabled representative for {role}")

    def _managed_counts(self):
        return tuple(frappe.db.count(doctype) for doctype in (
            "HD Ticket", "ToDo", "Email Queue", "Notification Log",
        )) + (frappe.db.count("Communication", {"sent_or_received": "Sent"}),)


class ManagedIMAPFixture(StructuredEmailIntakeFixture):
    def setUp(self):
        super().setUp()
        self._enable_fixture()
        self.folder = f"Synthetic Requests {self.key}"
        self.transport = ScriptedIMAP(self.folder)
        token = configure_fixture(self.account, self.folder, self.transport)
        self.commit()
        self.addCleanup(_synthetic_intake.reset, token)

    def tearDown(self):
        frappe.db.rollback()
        self.committed.extend(frappe.db.sql("""
            SELECT DISTINCT r.pending_intake, r.communication
            FROM telectro_inbound_mime_capture capture
            JOIN `tabTELECTRO Inbound Email Receipt` r ON r.name = capture.receipt
            WHERE capture.account = %s AND capture.folder = %s
        """, (self.account.name, self.folder)))
        clear_captures(self.account.name, self.folder)
        frappe.db.sql(
            "DELETE FROM telectro_imap_fetch_exception WHERE account = %s AND folder = %s",
            (self.account.name, self.folder),
        )
        self.commit()
        self.assertFalse(frappe.db.sql(
            "SELECT 1 FROM telectro_inbound_mime_capture WHERE account = %s AND folder = %s",
            (self.account.name, self.folder),
        ))
        self.assertFalse(store.fetch_exceptions(self.account.name, self.folder))
        self.assertNotIn(self.folder, reservation.reserved_folders(self.account))
        super().tearDown()

    def _identity(self, uid=10, epoch=42):
        return store.TransportIdentity(self.account.name, self.folder, epoch, uid)

    def _receive(self, cap=25, **options):
        with patch.object(frappe.db, "commit", side_effect=self.commit), delivery_containment():
            return self.account.receive_managed_imap(cap, **options)

class TestStructuredEmailIntake(StructuredEmailIntakeFixture):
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
        self.assertEqual(intake.original_communication, communication.name)
        self.assertEqual(intake.processing_state, "Awaiting Clarification")
        name, = frappe.get_all(INTENT_DOCTYPE, filters={"pending_intake": intake.name}, pluck="name")
        intent = frappe.get_doc(INTENT_DOCTYPE, name)
        self.assertEqual(intent.status, "Held")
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
        self.assertTrue(intent.has_permission("read"))
        self.assertFalse(intent.has_permission("write"))
        self.assertTrue(frappe.get_doc("Communication", communication.name).has_permission("read"))
        self.assertTrue(file.is_downloadable())

        for role in ("TELECTRO-POC Role - Tech", "Customer", "TELECTRO-POC Role - Partner", "Guest"):
            with self.subTest(role=role):
                frappe.set_user("Administrator")
                user = "Guest" if role == "Guest" else self._enabled_role_user(role)
                frappe.set_user(user)
                self.assertFalse(intake.has_permission("read"))
                self.assertFalse(intent.has_permission("read"))
                # The native insert returns a worker object with ignore_permissions.
                # A request loads a new document without that insert flag.
                self.assertFalse(frappe.get_doc("Communication", communication.name).has_permission("read"))
                self.assertFalse(file.is_downloadable())
                with self.assertRaises(Forbidden):
                    download_private_file(file.file_url)
                with self.assertRaises(frappe.PermissionError):
                    download_file(file.file_url)
                for doctype, name in (
                    (PENDING_INTAKE, intake.name), (INTENT_DOCTYPE, intent.name),
                    ("Communication", communication.name), ("File", file.name),
                ):
                    try:
                        rows = frappe.get_list(doctype, filters={"name": name})
                    except frappe.PermissionError:
                        continue
                    self.assertFalse(rows)

    def test_sequential_duplicate_reuses_committed_pending_communication_file_and_intent(self):
        self._enable_fixture()
        message_id, raw = self._mime(attachment=True)
        original, = self._fetch(raw)
        communication = original.process()
        attachment, = communication.get_attachments()
        self._remember_commit(communication)
        self.commit()

        filters = {"pending_intake": communication.reference_name}
        event, = frappe.get_all(INTENT_DOCTYPE, filters=filters, pluck="name")
        before = self._managed_counts()
        replay, = self._fetch(raw)
        with patch.object(PendingIntakeMail, "_finalize", side_effect=AssertionError("Replay finalized")):
            replayed = replay.process()
        self.assertEqual((replayed.name, replayed.reference_name), (communication.name, communication.reference_name))
        self.assertEqual(self._received(message_id), [communication.name])
        self.assertEqual([file.name for file in replayed.get_attachments()], [attachment.name])
        self.assertEqual(frappe.get_all(INTENT_DOCTYPE, filters=filters, pluck="name"), [event])
        self.assertEqual(self._managed_counts(), before)
        self.assertFalse(replay.flags.is_new_communication)

    def test_unmanaged_mail_in_enrolled_fixture_uses_native_ticket_creation(self):
        self._enable_fixture()
        message_id, raw = self._mime(body="Ordinary unstructured message")
        mail, = self._fetch(raw)
        before = self._pending_count()
        communication = mail.process()
        self.assertEqual(self._received(message_id), [communication.name])
        self.assertEqual(communication.reference_doctype, "HD Ticket")
        self.assertEqual(frappe.db.get_value("HD Ticket", communication.reference_name, "custom_intake_method"), "Email")
        self.assertEqual(self._pending_count(), before)

    def test_unapproved_pending_reply_keeps_separate_private_evidence(self):
        self._enable_fixture()
        original_id, raw = self._mime()
        original, = self._fetch(raw)
        first = original.process()
        target = frappe.get_doc(PENDING_INTAKE, first.reference_name)
        payload = target.validation_payload
        reply_id, reply_raw = self._mime(reply_to=original_id)
        reply, = self._fetch(reply_raw)
        held = reply.process()
        self.assertEqual(self._received(reply_id), [held.name])
        self.assertNotEqual(held.reference_name, target.name)
        self.assertEqual(target.reload().validation_payload, payload)
        self.assertEqual(frappe.db.get_value(RECEIPT, {"communication": held.name}, "disposition"), "Private Evidence")

    def test_outcome_matrix(self):
        initial_counts = self._managed_counts()
        cases = (
            ({}, submission(), "complete", "Complete Deferred", False),
            ({}, submission(business_impact=""), "incomplete", "Awaiting Clarification", True),
            ({}, submission(required_by="tomorrow"), "invalid_or_conflicting", "Awaiting Clarification", True),
            ({"sender": None}, submission(), "private_identity_triage", "Private Review", False),
            ({"entitlements": ()}, submission(), "service_entitlement_unresolved_or_denied", "Private Review", False),
            ({}, submission(request_type="Service Request", service_area="5"), "specialized_workflow_required",
             "Specialized Workflow", False),
            ({}, submission(service_area="Other"), "service_area_outside_pilot", "Outside Pilot", False),
            ({"entitlements": ()}, submission(required_by="soon"), "invalid_or_conflicting", "Private Review", False),
            ({}, submission(service_area="5"), "invalid_or_conflicting", "Private Review", False),
            ({"entitlements": (ServiceEntitlement(CUSTOMER.erp_customer, "CCTV", False),)}, submission(),
             "service_entitlement_unresolved_or_denied", "Private Review", False),
        )
        for facts, body, outcome, state, held in cases:
            with self.subTest(outcome=outcome, state=state):
                self._enable_fixture(**facts)
                pending, payload, intent = self._pending_result(body=body, attachment=True)
                self.assertEqual(pending.processing_state, state)
                self.assertEqual(payload["version"], 2)
                self.assertEqual(payload["outcome"], outcome)
                self.assertIs(bool(intent), held)
                self.assertFalse(pending.promoted_ticket)
                self.assertIsNone(pending.receiving_folder)
        self.assertEqual(initial_counts, self._managed_counts())

    def test_authorized_standard_prefill_and_entitlement_scope(self):
        self._enable_fixture(
            locations=(LocationFact(CUSTOMER.erp_customer, "campus-secret", "Workshop", is_default=True),),
            entitlements=(ServiceEntitlement(CUSTOMER.erp_customer, "CCTV", True, "campus-secret"),),
        )
        exact_description = "Camera stopped.\nThe second camera is working."
        _, payload, intent = self._pending_result(body=submission(description=exact_description, business_impact=""))
        self.assertEqual(payload["accepted_values"]["description"], exact_description)
        self.assertEqual(payload["clarification_mode"], "standard")
        self.assertEqual(payload["entitlement"], {
            "erp_customer": CUSTOMER.erp_customer, "service_area": "CCTV", "decision": "allowed", "campus": "campus-secret",
        })
        self.assertEqual(payload["established_authority"]["contact"], CUSTOMER.contact)
        parsed = parse_email01(subject=intent.rendered_subject, plain_text=intent.rendered_body)
        self.assertEqual(parsed.values["customer"], CUSTOMER.customer_labels[0])
        self.assertEqual(parsed.values["request_type"], "Fault Report")
        self.assertEqual(parsed.values["location"], "Workshop")
        self.assertEqual(parsed.values["description"], exact_description)
        self.assertEqual(parsed.values["business_impact"], "")
        self.assertIn("- Business Impact", intent.rendered_body)
        self.assertFalse(parsed.findings)
        for internal_id in (CUSTOMER.contact, CUSTOMER.erp_customer, CUSTOMER.hd_customer, "campus-secret"):
            self.assertNotIn(internal_id, intent.rendered_body)

    def test_restricted_not_sure_asks_only_for_service_area_without_customer_disclosure(self):
        self._enable_fixture(
            allow_standard=False,
            locations=(LocationFact(CUSTOMER.erp_customer, "campus-secret", "Secret site", is_default=True),),
        )
        pending, payload, intent = self._pending_result(
            body=submission(service_area="6", description="Security camera fault.", business_impact=""),
        )
        self.assertEqual(pending.processing_state, "Awaiting Clarification")
        self.assertEqual(payload["clarification_mode"], "restricted_service_area")
        self.assertEqual(payload["entitlement"], {"decision": "not_evaluated"})
        self.assertNotIn("service_area", payload["accepted_values"])
        self.assertEqual(payload["suggestions"], [{"field": "service_area", "code": "service_area_unresolved", "value": "CCTV"}])
        parsed = parse_email01(subject=SUBJECT, plain_text=intent.rendered_body)
        self.assertFalse(parsed.findings)
        self.assertEqual({key: value for key, value in parsed.values.items() if value}, {"request_type": "Fault Report"})
        self.assertIn("Advisory Service Area suggestion — CCTV", intent.rendered_body.split("--- BEGIN")[0])
        self.assertNotIn("- Business Impact", intent.rendered_body)
        for secret in ("Secret site", CUSTOMER.contact_name, CUSTOMER.callback_number, CUSTOMER.customer_labels[0],
                       CUSTOMER.contact, CUSTOMER.hd_customer, CUSTOMER.erp_customer, "loading-bay"):
            self.assertNotIn(secret, intent.rendered_body)

    def test_restricted_permission_does_not_cover_identified_service_or_unverified_authority(self):
        other = replace(CUSTOMER, contact="other-contact", erp_customer="other-customer")
        cases = (
            ({"allow_restricted_service_area": False}, {}),
            ({"recipient": "third-party@example.invalid"}, {}),
            ({"recipient": self.sender + "\r\nCc: third-party@example.invalid"}, {}),
            ({"sender": VerifiedSender(self.sender, (CUSTOMER, other))}, {}),
            ({"sender": VerifiedSender(self.sender, (CUSTOMER,), "unauthorized-delegate")}, {}),
            ({}, {"customer": "Unrelated organization"}),
            ({"entitlements": ()}, {"service_area": "CCTV"}),
        )
        for facts, values in cases:
            with self.subTest(facts=list(facts), fields=values):
                self._enable_fixture(**facts)
                pending, _, intent = self._pending_result(body=submission(**({"service_area": "Not sure"} | values)))
                self.assertEqual(pending.processing_state, "Private Review")
                self.assertIsNone(intent)

    def test_reply_to_cannot_substitute_recipient_or_authenticate_author(self):
        self._enable_fixture()
        _, _, intent = self._pending_result(headers={"Reply-To": "third-party@example.invalid"})
        self.assertEqual(intent.recipient, self.sender)
        pending, payload, intent = self._pending_result(
            author="third-party@example.invalid", headers={"Reply-To": self.sender},
        )
        self.assertIsNone(intent)
        self.assertEqual(pending.processing_state, "Private Review")
        self.assertEqual(payload["outcome"], "private_identity_triage")
        self.assertIsNone(payload["established_authority"]["sender"])

    def test_malformed_author_uses_private_review_even_with_valid_reply_to(self):
        self._enable_fixture()
        _, raw = self._mime(headers={"Reply-To": self.sender})
        raw = raw.replace(f"From: {self.sender}".encode(), b"From: <", 1)
        mail, = self._fetch(raw)
        communication = mail.process()
        self.assertEqual(communication.reference_doctype, PENDING_INTAKE)
        pending = frappe.get_doc(PENDING_INTAKE, communication.reference_name)
        payload = json.loads(pending.validation_payload)
        self.assertEqual(pending.processing_state, "Private Review")
        self.assertIsNone(payload["established_authority"]["sender"])
        self.assertFalse(frappe.db.exists(INTENT_DOCTYPE, {"pending_intake": pending.name}))

    def test_mime_attachment_forward_and_quote_are_not_submission_fields(self):
        self._enable_fixture()
        forwarded = EmailMessage()
        forwarded["From"] = "other@example.invalid"
        forwarded["Subject"] = "Forwarded form"
        forwarded.set_content(submission(business_impact="forwarded-secret"))
        for text, html in (
            (submission(business_impact=""), None),
            (submission(business_impact="") + "\n> Business Impact: quoted-secret", None),
            ("Please see the HTML form", as_html(submission(business_impact="")) + "<blockquote>quoted-secret</blockquote>"),
        ):
            _, payload, intent = self._pending_result(
                body=text, html=html, attachments=(submission(business_impact="attached-secret"), forwarded),
            )
            self.assertNotIn("business_impact", payload["accepted_values"])
            self.assertTrue(intent)
            for forbidden in ("forwarded-secret", "quoted-secret", "attached-secret"):
                self.assertNotIn(forbidden, intent.rendered_body)

    def test_native_inline_file_remains_private_and_cid_is_rewritten(self):
        self._enable_fixture()
        _, raw = self._mime(
            html=as_html(submission(business_impact="")) + '<img src="cid:intake-inline">',
            inline=True,
        )
        mail, = self._fetch(raw)
        communication = mail.process()
        self.assertEqual(communication.reference_doctype, PENDING_INTAKE)
        attachment, = communication.get_attachments()
        file = frappe.get_doc("File", attachment.name)
        self.assertTrue(file.is_private)
        self.assertEqual(file.attached_to_name, communication.name)
        self.assertIn(file.file_url, communication.content)
        self.assertNotIn("cid:intake-inline", communication.content)
        self.assertTrue(frappe.db.exists(INTENT_DOCTYPE, {"pending_intake": communication.reference_name}))

    def test_unsafe_rendering_retains_private_review(self):
        for unsafe in (
            "first\nContact Person: injected",
            "first\n--- END EMAIL-01 ---",
            "first\nOn Monday Someone wrote:",
            "first\r\nBcc: third-party@example.invalid",
        ):
            with self.subTest(value=unsafe):
                self.assertIsNone(render_clarification({"description": unsafe}, {"business_impact"}, {}))
        self._enable_fixture()
        pending, payload, intent = self._pending_result(body=submission(description="invisible\u202epayload", business_impact=""))
        self.assertEqual(payload["accepted_values"]["description"], "invisible\u202epayload")
        self.assertEqual(pending.processing_state, "Private Review")
        self.assertIsNone(intent)

    def test_automated_loop_cases_hold_no_intent(self):
        self._enable_fixture()
        for headers in (
            {"Auto-Submitted": "auto-replied"}, {"Return-Path": "<>"}, {"Precedence": "bulk"},
            {"List-Id": "list.example.invalid"}, {"X-Autoreply": "yes"}, {"isnotification": "notification"},
        ):
            with self.subTest(headers=headers):
                pending, _, intent = self._pending_result(headers=headers)
                self.assertEqual(pending.processing_state, "Private Review")
                self.assertIsNone(intent)
        _, _, intent = self._pending_result(subject="Re: " + SUBJECT)
        self.assertIsNone(intent)
        _, generated = self._mime(generated=True)
        self.assertFalse(self._fetch(generated))

    def test_held_intent_reuse_verifies_recipient_and_immutable_rendering(self):
        self._enable_fixture()
        pending, _, intent = self._pending_result()
        original_body = intent.rendered_body
        self.assertEqual(capture_clarification(pending.name, intent.recipient, original_body), intent.name)
        for recipient, body in ((self.sender, "Changed"), ("other@example.invalid", intent.rendered_body)):
            with self.assertRaisesRegex(ValueError, "conflicting identity"):
                capture_clarification(pending.name, recipient, body)
        self.assertEqual(intent.reload().rendered_body, original_body)
        self.assertEqual(intent.recipient, self.sender)

    def test_legacy_shape_and_native_references_are_readable(self):
        pending = frappe.get_doc({"doctype": PENDING_INTAKE, "email_account": self.account.name}).insert()
        _, raw = self._mime(attachment=True)
        mail = InboundMail(raw, self.account)
        mail._reference_document = pending
        communication = mail.process()
        self.assertFalse(pending.reload().processing_state)
        self.assertFalse(pending.original_communication)
        self.assertFalse(pending.validation_payload)
        self.assertEqual(communication.reference_name, pending.name)
        attachment, = communication.get_attachments()
        self.assertTrue(frappe.db.get_value("File", attachment.name, "is_private"))

    def test_native_receive_suppresses_auto_reply_and_thread_notification(self):
        self._enable_fixture()
        self.account.enable_auto_reply = 1
        _, raw = self._mime(attachment=True)
        mail, = self._fetch(raw)
        with (
            patch.object(type(self.account), "get_inbound_mails", return_value=[mail]),
            patch.object(type(self.account), "send_auto_reply") as auto_reply,
            patch("frappe.core.doctype.communication.communication.Communication.send_email") as notify,
            patch.object(frappe.db, "commit") as commit,
        ):
            self.account.receive()
        self.assertEqual(commit.call_count, 2)
        auto_reply.assert_not_called()
        notify.assert_not_called()
        self.assertFalse(mail.flags.is_new_communication)
        self.assertEqual(frappe.db.count(INTENT_DOCTYPE, {"recipient": self.sender}), 1)

    def test_telephony_poller_commits_managed_outcome_without_notification(self):
        self._enable_fixture()
        message_id, raw = self._mime(attachment=True)
        mail, = self._fetch(raw)
        lock = Mock()
        lock.acquire.return_value = True
        get_doc = frappe.get_doc

        def get_fixture_account(*args, **kwargs):
            if args == ("Email Account", self.account.name):
                return self.account
            return get_doc(*args, **kwargs)

        with (
            patch.object(pull_pilot_inboxes, "ACCOUNTS", [self.account.name]),
            patch.object(frappe, "get_doc", side_effect=get_fixture_account),
            patch.object(pull_pilot_inboxes, "_set") as breadcrumb,
            patch.object(pull_pilot_inboxes, "_dedupe_seen", return_value=True) as redis_seen,
            patch.object(pull_pilot_inboxes, "_dedupe_mark") as redis_mark,
            patch.object(frappe.cache, "lock", return_value=lock),
            patch.object(type(self.account), "get_inbound_mails", return_value=[mail]),
            patch("frappe.core.doctype.communication.communication.Communication.send_email") as notify,
            patch.object(frappe.db, "commit") as commit,
        ):
            pull_pilot_inboxes.run()
        commit.assert_called_once()
        breadcrumb.assert_any_call("processed_total", 1)
        redis_seen.assert_not_called()
        redis_mark.assert_not_called()
        notify.assert_not_called()
        self.assertFalse(mail.flags.is_new_communication)
        self.assertEqual(len(self._received(message_id)), 1)
        self.assertEqual(frappe.db.count(INTENT_DOCTYPE, {"recipient": self.sender}), 1)

    def test_native_rollback_removes_all_rows_and_bytes_after_intent_insert(self):
        self._prove_receive_rollback(shared_file=False)

    def test_native_rollback_preserves_preexisting_shared_attachment_bytes(self):
        self._prove_receive_rollback(shared_file=True)

    def _prove_receive_rollback(self, *, shared_file):
        self._enable_fixture()
        shared_path = None
        if shared_file:
            _, first = self._mime(attachment=True)
            original, = self._fetch(first)
            communication = original.process()
            self._remember_commit(communication)
            shared_path = self.committed[0][2][0][1]
            self.commit()

        message_id, raw = self._mime(attachment=True)
        mail, = self._fetch(raw)
        seen = {}

        def capture_then_fail(pending_name, recipient, body):
            event = capture_clarification(pending_name, recipient, body)
            name, = self._received(message_id)
            communication = frappe.get_doc("Communication", name)
            attachment, = communication.get_attachments()
            file = frappe.get_doc("File", attachment.name)
            path = Path(file.get_full_path())
            receipt = frappe.db.get_value(RECEIPT, {"event_key": f"M:{message_id}"}, "name")
            self.assertTrue(receipt)
            seen.update(pending=pending_name, event=event, communication=name, file=file.name, path=path, receipt=receipt)
            self.assertEqual(path.read_bytes(), self.key.encode())
            if shared_file:
                self.assertEqual(path, shared_path)
            raise RuntimeError("synthetic finalization failure")

        before = self._managed_counts()
        with (
            patch("telephony.structured_email_intake.capture_clarification", side_effect=capture_then_fail),
            patch.object(type(self.account), "get_inbound_mails", return_value=[mail]),
            patch.object(type(self.account), "log_error") as log_error,
            patch.object(frappe.db, "commit"),
        ):
            with self.assertRaisesRegex(Exception, "RuntimeError: synthetic finalization failure"):
                self.account.receive()
        log_error.assert_called_once()
        self.assertTrue(seen)
        for doctype, key in ((RECEIPT, "receipt"), (PENDING_INTAKE, "pending"), (INTENT_DOCTYPE, "event"),
                             ("Communication", "communication"), ("File", "file")):
            self.assertFalse(frappe.db.exists(doctype, seen[key]))
        self.assertEqual(self._received(message_id), [])
        if shared_file:
            self.assertEqual(seen["path"], shared_path)
            self.assertEqual(shared_path.read_bytes(), self.key.encode())
        else:
            self.assertFalse(seen["path"].exists())
        self.assertEqual(before, self._managed_counts())


class TestStructuredEmailIntakeManagedFolder(ManagedIMAPFixture):
    def test_synthetic_imap_folder_is_persisted_exactly(self):
        message_id, raw = self._mime(attachment=True)
        identity = self._identity()
        self.transport.messages[identity.uid] = raw
        before = self._managed_counts()

        with patch.object(CustomEmailAccount, "get_inbound_mails", autospec=True) as native:
            self.assertEqual(self.account.get_inbound_mails(), [])
        native.assert_not_called()
        self.assertEqual(self.transport.fetched, [])
        with self.assertRaisesRegex(store.ManagedIMAPError, "capture is missing"):
            store.load(identity.key)

        self.assertEqual(self._receive(1), 1)
        self.assertEqual(self.transport.fetched, [identity.uid])
        saved = store.load(identity.key)
        self.assertEqual((saved.identity, saved.mime), (identity, raw))
        receipt = frappe.get_doc(RECEIPT, saved.receipt)
        pending = frappe.get_doc(PENDING_INTAKE, receipt.pending_intake)
        self.assertEqual((pending.email_account, pending.receiving_folder), (self.account.name, self.folder))
        self.assertEqual(pending.processing_state, "Awaiting Clarification")
        self.assertEqual(self._received(message_id), [receipt.communication])
        communication = frappe.get_doc("Communication", receipt.communication)
        self.assertEqual((communication.reference_doctype, communication.reference_name),
                         (PENDING_INTAKE, pending.name))
        self.assertFalse(communication.timeline_links)
        attachment, = communication.get_attachments()
        self.assertTrue(frappe.db.get_value("File", attachment.name, "is_private"))
        intent, = frappe.get_all(INTENT_DOCTYPE, filters={"pending_intake": pending.name},
                                 fields=["status", "recipient"])
        self.assertEqual((intent.status, intent.recipient), ("Held", self.sender))
        self.assertEqual(self._managed_counts(), before)
