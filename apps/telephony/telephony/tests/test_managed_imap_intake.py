"""Focused scripted IMAP and MariaDB acceptance. Opens no mail socket."""

import imaplib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from threading import Barrier
from unittest.mock import Mock, patch

import frappe
import frappe.client
from frappe.core.doctype.communication.communication import Communication
from frappe.email.doctype.email_account.email_account import pull_from_email_account
from frappe.email.doctype.email_queue.email_queue import EmailQueue
from helpdesk.overrides.email_account import CustomEmailAccount
from pymysql.err import IntegrityError
from rq.queue import Queue

from telephony import managed_imap_capture as store
from telephony import managed_imap_intake
from telephony.email01_validation import MailboxEnrollment
from telephony.email_intake_receipts import RECEIPT
from telephony.jobs import pull_pilot_inboxes
from telephony.structured_email_intake import (
    PENDING_INTAKE, PendingIntakeMail, _PromotedTicketOutsideSnapshot, _synthetic_intake,
)
from telephony.tests.test_email01 import GENERAL
from telephony.tests.test_structured_email_intake import StructuredEmailIntakeFixture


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


class TestManagedIMAP(StructuredEmailIntakeFixture):
    def setUp(self):
        super().setUp()
        self._enable_fixture()
        self.folder = f"Synthetic Requests {self.key}"
        self.transport = ScriptedIMAP(self.folder)
        token = configure_fixture(self.account, self.folder, self.transport)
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
        super().tearDown()

    def _identity(self, uid=10, epoch=42):
        return store.TransportIdentity(self.account.name, self.folder, epoch, uid)

    def _receive(self, cap=25, **options):
        with patch.object(frappe.db, "commit", side_effect=self.commit), delivery_containment():
            return self.account.receive_managed_imap(cap, **options)

    def _exceptions(self):
        return store.fetch_exceptions(self.account.name, self.folder)

    def _stage(self, raw, uid=10):
        identity = self._identity(uid)
        store.capture(identity, raw)
        self.commit()
        return identity

    def test_exact_scope_default_off_and_unmanaged_native_folder(self):
        other = "Unmanaged"
        self.account.append("imap_folder", {"folder_name": other, "append_to": "Communication"})
        native_folders = []

        def native(account):
            native_folders.append([row.folder_name for row in account.imap_folder])
            return []

        with patch.object(CustomEmailAccount, "get_inbound_mails", native):
            self.account.get_inbound_mails()
            self.assertEqual(native_folders[-1], [other])
            self.assertEqual([row.folder_name for row in self.account.imap_folder], [self.folder, other])

            facts = _synthetic_intake.get()
            token = _synthetic_intake.set(None)
            try:
                self.account.receive()
            finally:
                _synthetic_intake.reset(token)
            self.assertEqual(native_folders[-1], [self.folder, other])

            token = _synthetic_intake.set(replace(facts, receiving=(self.account.name, self.folder.lower())))
            try:
                with self.assertRaisesRegex(store.ManagedIMAPError, "exact account and folder"):
                    self.account.receive()
            finally:
                _synthetic_intake.reset(token)
            token = _synthetic_intake.set(replace(facts, open_imap_fixture=None))
            try:
                with self.assertRaisesRegex(store.ManagedIMAPError, "configured reader"):
                    self.account.receive()
            finally:
                _synthetic_intake.reset(token)
            self.assertEqual(len(native_folders), 2)
        self.assertEqual(self.transport.commands, [b"CAPABILITY"])

    def test_g1_disabled_receive_cannot_resume_captured_mail_through_parsed_object(self):
        mid, raw = self._mime()
        identity = self._stage(raw)
        facts = replace(_synthetic_intake.get(), uidvalidity=identity.uidvalidity)
        mail = PendingIntakeMail.from_capture(raw, self.account, identity, "HD Ticket", facts)
        self.transport.messages[11] = raw
        self.transport.incomplete.add(11)
        with delivery_containment():
            store.record_fetch_exception(self._identity(uid=11), "incomplete_mime")
            self.commit()
            commands = self.transport.commands[:]
            token = _synthetic_intake.set(None)
            try:
                self.assertEqual(self.account.receive_managed_imap(detailed=True).attempted, 0)
                with self.assertRaisesRegex(store.ManagedIMAPError, "enabled enrolled folder"):
                    self.account.receive_managed_imap(retry=self._identity(uid=11))
                with self.assertRaisesRegex(frappe.PermissionError, "Structured email intake is disabled"):
                    managed_imap_intake.receive_captured(
                        self.account.name, self.folder, limit=1, open_client=self.transport.connection,
                        process=mail.process, clean_transaction=lambda: True,
                    )
                with self.assertRaisesRegex(frappe.PermissionError, "Structured email intake is disabled"):
                    mail.process()
                with self.assertRaisesRegex(frappe.PermissionError, "Structured email intake is disabled"):
                    PendingIntakeMail.from_capture(raw, self.account, identity, "HD Ticket", facts)

                account = self.account
                get_doc = frappe.get_doc

                def fixture_account(*args, **kwargs):
                    return account if args == ("Email Account", account.name) else get_doc(*args, **kwargs)

                lock = Mock()
                lock.acquire.return_value = True
                with (
                    patch.object(frappe, "get_doc", side_effect=fixture_account),
                    patch.object(CustomEmailAccount, "get_inbound_mails", return_value=[]) as native,
                    patch.object(pull_pilot_inboxes, "ACCOUNTS", [account.name]),
                    patch.object(frappe.cache, "lock", return_value=lock),
                    patch.object(pull_pilot_inboxes, "_set") as breadcrumb,
                ):
                    pull_from_email_account(account.name)
                    pull_pilot_inboxes.run()
                self.assertEqual(native.call_count, 2)
                breadcrumb.assert_any_call("processed_total", 0)
                self.assertEqual(self._received(mid), [])
                self.assertIsNone(store.load(identity.key).receipt)
                self.assertEqual(len(self._exceptions()), 1)
                self.assertEqual(self.transport.commands, commands)
            finally:
                _synthetic_intake.reset(token)

    def test_fetch_cap_exact_mime_seen_and_durable_progress(self):
        first_mid, first = self._mime()
        _, second = self._mime()
        self.transport.messages = {11: second, 10: first}
        self.transport.seen.add(10)
        self.assertEqual(self._receive(1), 1)
        identity = self._identity()
        saved = store.load(identity.key)
        self.assertEqual((saved.identity, saved.mime), (identity, first))
        self.assertTrue(saved.receipt)
        self.assertEqual(self.transport.fetched, [10])
        pending = frappe.db.get_value(RECEIPT, saved.receipt, "pending_intake")
        self.assertEqual(frappe.db.get_value(PENDING_INTAKE, pending, "receiving_folder"), self.folder)
        self.assertEqual(len(self._received(first_mid)), 1)
        self.assertEqual(self._receive(1), 1)
        self.assertEqual(self.transport.fetched, [10, 11])
        self.assertEqual(self._receive(1), 0)
        self.assertEqual(self.transport.fetched, [10, 11])
        self.assertEqual(self.transport.seen, {10})

    def test_binary_capture_uniqueness_and_conflict(self):
        raw = b"headers\r\n\r\n\x00\xff\x80\r\n"
        identity = self._stage(raw)
        self.assertEqual(store.capture(identity, raw).mime, raw)
        maximum = bytes(range(256)) * (store.MAX_MIME_BYTES // 256)
        self.assertEqual(store.capture(self._identity(uid=11), maximum).mime, maximum)
        self.commit()
        with self.assertRaisesRegex(store.ManagedIMAPError, "conflicts"):
            store.capture(identity, raw + b"modified")
        frappe.db.rollback()
        self.assertEqual(store.load(identity.key).mime, raw)
        self.assertNotIn(repr(raw), repr(store.load(identity.key)))
        with self.assertRaises(IntegrityError):
            frappe.db.sql("""
                INSERT INTO telectro_inbound_mime_capture
                  (transport_key, scope_key, account, folder, uidvalidity, uid, mime, byte_length, fingerprint)
                SELECT transport_key, scope_key, account, folder, uidvalidity, uid, mime, byte_length, fingerprint
                FROM telectro_inbound_mime_capture WHERE transport_key = %s
            """, identity.key)
        frappe.db.rollback()

    def test_concurrent_duplicate_capture(self):
        identity = self._identity()
        mime = b"binary\r\n\x00\xff"
        barrier = Barrier(2)
        site = frappe.local.site

        def stage():
            frappe.init(site=site, sites_path=".")
            frappe.connect()
            try:
                barrier.wait(timeout=10)
                captured = store.capture(identity, mime)
                frappe.db.commit()
                return captured
            finally:
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(stage) for _ in range(2)]
            self.assertEqual([job.result(timeout=15).mime for job in jobs], [mime, mime])
        # Refresh the test connection's snapshot after both independent commits.
        frappe.db.rollback()
        self.assertEqual(store.outstanding(self.account.name, self.folder, 3), [identity.key])

    def test_capture_failure_never_processes_or_advances_mailbox(self):
        _, raw = self._mime()
        self.transport.messages[10] = raw
        with (
            patch.object(managed_imap_intake, "capture", side_effect=RuntimeError("synthetic capture failure")),
            patch.object(PendingIntakeMail, "process") as process,
            self.assertRaisesRegex(store.ManagedIMAPError, "mailbox state was preserved"),
        ):
            self._receive()
        process.assert_not_called()
        self.assertEqual(store.outstanding(self.account.name, self.folder, 1), [])
        self.assertEqual(self.transport.fetched, [10])
        self.assertEqual(self._receive(), 1)
        self.assertEqual(self.transport.fetched, [10, 10])

    def test_fetch_loss_bad_uid_and_oversize_do_not_capture(self):
        self.transport.messages[10] = b"Content-Type: text/plain\r\n\r\n" + b"x" * 260
        self.transport.disappear.add(10)
        with self.assertRaisesRegex(store.ManagedIMAPError, "disappeared"):
            self._receive()
        self.transport.disappear.clear()
        self.transport.bad_uid.add(10)
        with self.assertRaisesRegex(store.ManagedIMAPError, "requested UID"):
            self._receive()
        self.transport.bad_uid.clear()
        with patch.object(managed_imap_intake, "MAX_MIME_BYTES", 256):
            self.assertEqual(self._receive(detailed=True), managed_imap_intake.ReceiveResult(1, 0, 1))
        self.assertEqual(store.outstanding(self.account.name, self.folder, 1), [])
        self.assertEqual(self.transport.fetched, [10, 10, 10])
        self.assertFalse(self.transport.seen)
        row, = self._exceptions()
        self.assertEqual(row.failure_code, "oversized_mime")
        self.assertFalse(row.mime_captured or row.resolved_at or row.processed)

    def test_parse_failure_retains_capture_and_recovery_needs_no_fetch(self):
        mid, raw = self._mime()
        self.transport.messages[10] = raw
        with (
            patch.object(PendingIntakeMail, "__init__", side_effect=ValueError("sensitive fixture content")),
            self.assertRaisesRegex(store.ManagedIMAPError, "^Managed IMAP receive failed; mailbox state was preserved\\.$"),
        ):
            self._receive()
        self.assertEqual(store.load(self._identity().key).mime, raw)
        self.assertFalse(self._received(mid))
        self.transport.messages.clear()
        self.transport.fail_open = True
        self.assertEqual(self._receive(1), 1)
        self.assertTrue(store.load(self._identity().key).receipt)
        self.assertEqual(self.transport.fetched, [10])

    def test_old_epoch_capture_recovers_and_reused_uid_is_new_identity(self):
        old_mid, old = self._mime()
        new_mid, new = self._mime()
        old_identity = self._stage(old)
        self.transport.epoch = 43
        self.transport.messages[10] = new
        self.assertEqual(self._receive(), 2)
        self.assertTrue(store.load(old_identity.key).receipt)
        self.assertEqual(store.load(self._identity(epoch=43).key).mime, new)
        self.assertEqual(self.transport.fetched, [10])
        self.assertEqual(len(self._received(old_mid)), 1)
        self.assertEqual(len(self._received(new_mid)), 1)

    def test_exception_budget_and_persistent_forward_progress(self):
        _, mail = self._mime()
        self.transport.messages = {10: b"x" * (store.MAX_MIME_BYTES + 1), 11: mail, 12: self._mime()[1]}
        self.transport.incomplete.add(11)
        self.assertEqual(self._receive(1, detailed=True), managed_imap_intake.ReceiveResult(1, 0, 1))

        # A new instance and process-local reader have no skip list.
        restarted = ScriptedIMAP(self.folder)
        restarted.messages = self.transport.messages.copy()
        restarted.incomplete.add(11)
        token = _synthetic_intake.set(replace(_synthetic_intake.get(), open_imap_fixture=restarted.connection))
        try:
            self.assertEqual(self._receive(1, detailed=True), managed_imap_intake.ReceiveResult(1, 0, 1))
            self.assertEqual(self._receive(1, detailed=True), managed_imap_intake.ReceiveResult(1, 1, 0))
            self.assertEqual(self._receive(1, detailed=True), managed_imap_intake.ReceiveResult())
        finally:
            _synthetic_intake.reset(token)
        self.assertEqual(self.transport.fetched, [10])
        self.assertEqual(restarted.fetched, [11, 12])
        rows = self._exceptions()
        self.assertEqual([(row.uid, row.attempts, row.mime_captured) for row in rows], [(10, 1, 0), (11, 1, 0)])
        self.assertTrue(store.load(self._identity(12).key).receipt)
        for uid in (10, 11):
            with self.assertRaisesRegex(store.ManagedIMAPError, "capture is missing"):
                store.load(self._identity(uid).key)

    def test_incomplete_mime_retry_and_success_preserve_receipt_identity(self):
        mid, mail = self._mime(attachment=True)
        self.transport.messages[10] = mail
        self.transport.incomplete.add(10)
        self.assertEqual(self._receive(1), 0)
        self.assertFalse(self._received(mid))
        identity = self._identity()
        self.assertEqual(self._receive(1, retry=identity), 0)
        self.assertEqual(self._exceptions()[0].attempts, 2)
        self.transport.incomplete.clear()
        self.assertEqual(self._receive(1, retry=identity), 1)
        recovered = store.load(identity.key)
        self.assertEqual(recovered.mime, mail)
        row, = self._exceptions()
        self.assertTrue(row.mime_captured and row.resolved_at and row.processed)
        self.assertEqual(row.attempts, 2)
        self.assertEqual(len(self._received(mid)), 1)
        with self.assertRaisesRegex(store.ManagedIMAPError, "no outstanding"):
            self._receive(1, retry=identity)
        self.transport.messages[11] = mail
        self.assertEqual(self._receive(1), 1)
        self.assertEqual(store.load(self._identity(11).key).receipt, recovered.receipt)
        self.assertEqual(len(self._received(mid)), 1)

    def test_epoch_change_refuses_stale_exception_and_stops_mid_fetch(self):
        self.transport.messages[10] = self._mime()[1]
        self.transport.incomplete.add(10)
        self.assertEqual(self._receive(1), 0)
        self.transport.epoch = 43
        with self.assertRaisesRegex(store.ManagedIMAPError, "prior UIDVALIDITY"):
            self._receive(1, retry=self._identity())
        self.assertEqual(self.transport.fetched, [10])
        self.transport.incomplete.clear()
        self.transport.changed_epoch = 44
        self.transport.messages[11] = self._mime()[1]
        with self.assertRaisesRegex(store.ManagedIMAPError, "UIDVALIDITY changed"):
            self._receive(2)
        self.assertEqual(self.transport.fetched, [10, 10])
        self.assertEqual(len(self._exceptions()), 1)
        self.transport.changed_epoch = None
        self.assertEqual(self._receive(2), 2)
        self.assertIsNone(self._exceptions()[0].resolved_at)

    def test_exception_persistence_failure_stops_before_later_uid(self):
        self.transport.messages = {uid: self._mime()[1] for uid in (10, 11)}
        self.transport.incomplete.add(10)
        with (
            patch.object(managed_imap_intake, "record_fetch_exception", side_effect=OSError("fixture write failure")),
            self.assertRaisesRegex(store.ManagedIMAPError, "mailbox state was preserved"),
        ):
            self._receive(2)
        self.assertEqual(self.transport.fetched, [10])
        self.assertEqual(self._exceptions(), [])
        self.assertFalse(self.transport.seen)

    def test_concurrent_exceptions_are_one_private_record(self):
        identity = self._identity()
        barrier = Barrier(2)
        site = frappe.local.site

        def record():
            frappe.init(site=site, sites_path=".")
            frappe.connect()
            try:
                barrier.wait(timeout=10)
                store.record_fetch_exception(identity, "incomplete_mime")
                frappe.db.commit()
            finally:
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(record) for _ in range(2)]
            for job in jobs:
                job.result(timeout=15)
        frappe.db.rollback()
        row, = self._exceptions()
        self.assertEqual((row.uid, row.attempts, row.failure_code), (10, 2, "incomplete_mime"))
        self.assertFalse(frappe.db.exists("DocType", store.EXCEPTION_TABLE))
        frappe.set_user("Guest")
        try:
            with self.assertRaises(frappe.PermissionError):
                self._exceptions()
        finally:
            frappe.set_user("Administrator")

    def test_no_stable_uidvalidity_holds_without_fetch(self):
        self.transport.epoch = None
        self.transport.messages[10] = self._mime()[1]
        with self.assertRaisesRegex(store.ManagedIMAPError, "invalid transport number"):
            self._receive()
        self.assertFalse(self.transport.fetched)

    def test_ordinary_malformed_and_missing_id_stay_private(self):
        mid, ordinary = self._mime()
        malformed_mid, malformed = self._mime(body="--- BEGIN EMAIL-01 ---\nRequest Type: Fault Report")
        missing_mid, missing = self._mime()
        missing = missing.replace(f"Message-ID: <{missing_mid}>".encode(), b"Message-ID: malformed")
        no_id_mid, no_id = self._mime()
        header = f"Message-ID: <{no_id_mid}>".encode()
        no_id = b"".join(line for line in no_id.splitlines(keepends=True) if line.rstrip(b"\r\n") != header)
        self.transport.messages = {10: ordinary, 11: malformed, 12: missing, 13: no_id}
        self.assertEqual(self._receive(), 4)
        self.assertFalse(frappe.db.exists("HD Ticket", {"raised_by": self.sender}))
        for uid in self.transport.messages:
            receipt = frappe.get_doc(RECEIPT, store.load(self._identity(uid).key).receipt)
            self.assertTrue(receipt.pending_intake)
            self.assertNotEqual(receipt.result_state, "Promoted")
            if uid in {12, 13}:
                self.assertTrue(receipt.event_key.startswith("T:"))
                self.assertEqual(receipt.disposition, "Private Evidence")
        self.assertEqual(len(self._received(mid)), 1)
        self.assertEqual(len(self._received(malformed_mid)), 1)

    def test_no_document_api_or_file_can_read_capture(self):
        raw = b"Private original MIME"
        identity = self._stage(raw)
        self.assertFalse(frappe.db.exists("DocType", store.TABLE))
        self.assertFalse(frappe.db.exists("File", {"attached_to_name": identity.key}))
        self.assertNotIn(store.load, frappe.whitelisted)
        with self.assertRaises(ImportError):
            frappe.client.get(store.TABLE, identity.key)

    def test_whole_message_retry_reparses_captured_bytes_without_refetch(self):
        _, raw = self._mime()
        self.transport.messages[10] = raw
        post_parse = PendingIntakeMail._process_once
        parsed = []

        def first_snapshot_miss(mail):
            parsed.append(mail)
            if len(parsed) == 1:
                raise _PromotedTicketOutsideSnapshot("Synthetic locked parent is outside snapshot")
            return post_parse(mail)

        with patch.object(PendingIntakeMail, "_process_once", first_snapshot_miss):
            self.assertEqual(self._receive(), 1)
        self.assertEqual(len(parsed), 2)
        self.assertIsNot(parsed[0].mail, parsed[1].mail)
        self.assertEqual([item.raw_message for item in parsed], [raw, raw])
        self.assertEqual(self.transport.fetched, [10])
        self.assertTrue(store.load(self._identity().key).receipt)

    def test_native_receiver_and_poller_share_managed_path_before_redis(self):
        _, first = self._mime()
        _, second = self._mime()
        self.transport.messages[10] = first
        with patch.object(frappe.db, "commit", side_effect=self.commit), delivery_containment():
            self.account.receive()
        account = self.account
        get_doc = frappe.get_doc

        def fixture_account(*args, **kwargs):
            return account if args == ("Email Account", account.name) else get_doc(*args, **kwargs)

        lock = Mock()
        lock.acquire.return_value = True
        self.transport.messages[11] = second
        with (
            delivery_containment(),
            patch.object(pull_pilot_inboxes, "ACCOUNTS", [account.name]),
            patch.object(frappe, "get_doc", side_effect=fixture_account),
            patch.object(frappe.cache, "lock", return_value=lock),
            patch.object(frappe.db, "commit", side_effect=self.commit),
            patch.object(pull_pilot_inboxes, "_set") as breadcrumb,
            patch.object(pull_pilot_inboxes, "_dedupe_seen", return_value=True) as dedupe,
        ):
            pull_pilot_inboxes.run()
        self.assertEqual(self.transport.fetched, [10, 11])
        breadcrumb.assert_any_call("processed_total", 1)
        dedupe.assert_not_called()
        self.assertTrue(store.load(self._identity(11).key).receipt)
