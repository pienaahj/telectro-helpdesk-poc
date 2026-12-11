"""Actual MariaDB contention at the managed authority operation boundaries."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from threading import Event
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.model.base_document import BaseDocument

from telephony import authority_state, email_authority, managed_email_delivery as delivery
from telephony import managed_folder_reservation as reservation, managed_imap_capture as capture, structured_email_intake as inbound
from telephony.pending_email_replies import PENDING_INTAKE, prior_payload
from telephony.telectro_claim import telectro_claim_ticket
from telephony.tests import test_managed_ticket_promotion as promotion


class TestAuthorityOperationIntegration(TestCase):
    def setUp(self):
        self.fixture = promotion.TestManagedTicketPromotion()
        self.fixture.setUp()
        self.captures = []
        self.addCleanup(self._assert_cleanup)
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.fixture._start_delivery()
        self.site = frappe.local.site
        self.connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
        self.customer = self.fixture.relationship.erp_customer
        self.primary = self.fixture.sender

    def _assert_cleanup(self):
        for doctype, name in self.fixture.fixture_documents:
            self.assertFalse(frappe.db.exists(doctype, name), (doctype, name))
        self.assertFalse(frappe.db.exists("HD Ticket", {"custom_customer": self.customer}))
        self.assertFalse(frappe.db.exists("Email Queue Recipient", {"recipient": self.primary}))
        self.assertFalse(reservation.is_reserved(self.fixture.account, self.fixture.authority_server.folder))
        for identity, mid in self.captures:
            with self.assertRaisesRegex(capture.ManagedIMAPError, "capture is missing"):
                capture.load(identity.key)
            self.assertFalse(frappe.db.exists(promotion.RECEIPT, {"event_key": f"M:{mid}"}))
            self.assertFalse(self.fixture._received(mid))

    def _independent(self, operation, user="Administrator"):
        frappe.init(site=self.site, force=True)
        frappe.connect()
        frappe.set_user(user)
        try:
            self.assertNotEqual(frappe.db.sql("SELECT CONNECTION_ID()")[0][0], self.connection)
            self.assertEqual(frappe.db.sql("SELECT @@tx_isolation")[0][0], "REPEATABLE-READ")
            return operation()
        finally:
            frappe.db.rollback()
            frappe.destroy()

    def _stage_capture(self, *, author=None, reply_to=None, submitted=None):
        author = author or self.primary
        mid, raw = self.fixture._mime(
            author=author, reply_to=reply_to,
            body=submitted or promotion.body(customer=self.fixture.relationship.customer_labels[0]),
        )
        uid = self.fixture.counter
        return self._add_capture(uid, mid, raw, author)

    def _add_capture(self, uid, mid, raw, author):
        server = self.fixture.authority_server
        identity = capture.TransportIdentity(self.fixture.account.name, server.folder, server.epoch, uid)
        digest = sha256(raw).hexdigest()
        self.fixture.authority_evidence[identity, digest] = email_authority.SenderAuthentication(identity, digest, author)
        server.messages[uid] = raw
        self.captures.append((identity, mid))
        return identity, mid, raw

    def _poll(self):
        with promotion.delivery_containment(), patch.object(frappe.db, "commit", side_effect=self.fixture.commit):
            return self.fixture.account.receive_managed_imap(limit=1)

    def _receipt(self, identity):
        return frappe.get_doc(promotion.RECEIPT, capture.load(identity.key).receipt)

    def _assert_unprocessed(self, identity, mid):
        saved = capture.load(identity.key)
        self.assertIsNotNone(saved)
        self.assertFalse(saved.receipt)
        self.assertIn(identity.key, capture.outstanding(identity.account, identity.folder, 20))
        self.assertFalse(frappe.db.exists(promotion.RECEIPT, {"event_key": f"M:{mid}"}))
        self.assertFalse(self.fixture._received(mid))

    def test_contact_and_campus_writer_conflicts_roll_back_then_retry_exact_capture(self):
        campus = self.fixture._authority_campus("writer overlap")
        contact = self.fixture.relationship.contact

        def write_contact():
            doc = frappe.get_doc("Contact", contact)
            doc.first_name = "Synthetic native Contact edit"
            with patch("frappe.contacts.doctype.contact.contact.has_gravatar", return_value=None):
                doc.save()

        def write_campus():
            # Use the same physical Location row a native edit updates, without
            # executing nested-set callbacks that commit on their own.
            frappe.db.set_value("Location", campus.name, "location_name", f"{campus.location_name} edited")

        for label, mutate in (("Contact", write_contact), ("Campus", write_campus)):
            with self.subTest(writer=label):
                before_tickets = set(self.fixture._ticket_names())
                identity, mid, raw = self._stage_capture()
                held, release = Event(), Event()
                currency = inbound.current_authority
                root = inbound._authority_root
                conflicts = []

                @contextmanager
                def observe_root():
                    try:
                        with root():
                            yield
                    except authority_state.AuthorityRootBusy as exc:
                        conflicts.append(("root", exc.__cause__.__cause__.args[0]))
                        raise

                def worker():
                    mutate()
                    held.set()
                    self.assertTrue(release.wait(15))
                    frappe.db.rollback()

                def observe(address):
                    try:
                        return currency(address)
                    except frappe.QueryTimeoutError as exc:
                        conflicts.append(("row", exc.__cause__.args[0]))
                        raise

                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(self._independent, worker)
                    try:
                        self.assertTrue(held.wait(15))
                        with (
                            patch.object(inbound, "_authority_root", observe_root),
                            patch.object(inbound, "current_authority", side_effect=observe),
                            self.assertRaisesRegex(capture.ManagedIMAPError, "mailbox state was preserved"),
                        ):
                            self._poll()
                        self.assertEqual(conflicts, [("root" if label == "Contact" else "row", 1205)])
                        self._assert_unprocessed(identity, mid)
                        if label == "Campus":
                            # A row-only writer still owns its lock, while the
                            # failed receive has released the shared root.
                            with authority_state._authority_root():
                                pass
                            frappe.db.rollback()
                    finally:
                        release.set()
                    future.result(timeout=20)

                self.assertEqual(self._poll(), 1)
                receipt = self._receipt(identity)
                self.assertEqual(receipt.disposition, "Submission")
                ticket = frappe.db.get_value(PENDING_INTAKE, receipt.pending_intake, "promoted_ticket")
                self.assertTrue(ticket)
                self.assertEqual(self.fixture._received(mid), [receipt.communication])
                self.fixture.counter += 1
                replay, _, _ = self._add_capture(self.fixture.counter, mid, raw, self.primary)
                self.assertEqual(self._poll(), 1)
                self.assertEqual(capture.load(replay.key).receipt, receipt.name)
                self.assertEqual(frappe.db.count(promotion.RECEIPT, {"event_key": f"M:{mid}"}), 1)
                self.assertEqual(self.fixture._received(mid), [receipt.communication])
                self.assertEqual(frappe.db.get_value(PENDING_INTAKE, receipt.pending_intake, "promoted_ticket"), ticket)
                self.assertEqual(set(self.fixture._ticket_names()), before_tickets | {str(ticket)})
                self.assertFalse(self.fixture.authority_server.seen)
                print(f"MariaDB {label}: {conflicts[0][0]} NOWAIT 1205, retained capture, "
                      "whole rollback, one submission and deduplicated replay.")

    def test_reply_root_conflict_keeps_anchor_and_capture_for_a_fresh_transaction(self):
        original, pending, _ = self.fixture._authorized_message()
        identity, mid, _ = self._stage_capture(reply_to=original, submitted="Synthetic follow-up.")
        locked, release = Event(), Event()
        root = inbound._authority_root
        contention = []

        def hold_root():
            with authority_state._authority_root():
                locked.set()
                self.assertTrue(release.wait(15))

        @contextmanager
        def observe_root():
            try:
                with root():
                    yield
            except authority_state.AuthorityRootBusy:
                contention.append(True)
                raise

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self._independent, hold_root)
            try:
                self.assertTrue(locked.wait(15))
                with (
                    patch.object(inbound, "_authority_root", observe_root),
                    self.assertRaisesRegex(capture.ManagedIMAPError, "mailbox state was preserved"),
                ):
                    self._poll()
                self._assert_unprocessed(identity, mid)
                self.assertEqual(contention, [True])
                self.assertEqual(frappe.db.get_value(PENDING_INTAKE, pending.name, "validation_payload"),
                                 pending.validation_payload)
            finally:
                release.set()
            future.result(timeout=20)
        self.assertEqual(self._poll(), 1)
        receipt = self._receipt(identity)
        self.assertEqual(receipt.disposition, "Authorized Ticket Reply")
        self.assertEqual(receipt.pending_intake, pending.name)
        self.assertEqual(self.fixture._received(mid), [receipt.communication])
        self.assertEqual(self.fixture._ticket_names(), [str(pending.promoted_ticket)])
        print("MariaDB: root-busy reply retained the capture and immutable anchor, then attached once.")

    def test_missing_representation_and_service_rules_protect_insert_ranges(self):
        alias = f"new-alias-{self.fixture.key}@intake.example.invalid"
        for purpose, field, value in (("Delegate", "address", alias), ("Service", "service_area", "SIM")):
            with self.subTest(purpose=purpose):
                blocked, release = Event(), Event()
                fields = {
                    "doctype": email_authority.RULE, "purpose": purpose, "decision": "Allow",
                    "customer": self.customer, field: value,
                }
                if purpose == "Delegate":
                    fields["contact"] = self.fixture.relationship.contact

                def insert():
                    frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 0")
                    with self.assertRaises(authority_state.AuthorityRootBusy) as root_conflict:
                        frappe.get_doc(fields).insert()
                    self.assertEqual(root_conflict.exception.__cause__.__cause__.args[0], 1205)
                    frappe.db.rollback()
                    # Probe the protected range independently of the native
                    # root preflight. This synthetic row can never commit.
                    probe = frappe.get_doc({**fields, "name": f"range-probe-{self.fixture.key}"})
                    try:
                        with self.assertRaises(frappe.QueryTimeoutError) as range_conflict:
                            BaseDocument.db_insert(probe)
                        self.assertEqual(range_conflict.exception.__cause__.args[0], 1205)
                    finally:
                        frappe.db.rollback()
                    blocked.set()
                    self.assertTrue(release.wait(15))
                    doc = frappe.get_doc(fields).insert()
                    self.fixture.fixture_documents.insert(0, (doc.doctype, doc.name))
                    frappe.db.commit()
                    return doc.name

                with ThreadPoolExecutor(max_workers=1) as pool:
                    with authority_state._authority_root():
                        if purpose == "Delegate":
                            self.assertIsNone(email_authority.current_authority(alias).relationship)
                        else:
                            rules = email_authority.current_service_entitlements(self.customer, None)
                            self.assertFalse(any(rule.service_area == value for rule in rules))
                        future = pool.submit(self._independent, insert)
                        try:
                            self.assertTrue(blocked.wait(15), "Missing rule insertion did not contend")
                        finally:
                            frappe.db.rollback()
                            release.set()
                    rule_name = future.result(timeout=20)

                self.assertEqual(frappe.db.get_value(email_authority.RULE, rule_name, "decision"), "Allow")
                with authority_state._authority_root():
                    if purpose == "Delegate":
                        self.assertEqual(email_authority.current_authority(alias).relationship.erp_customer, self.customer)
                    else:
                        rules = email_authority.current_service_entitlements(self.customer, None)
                        self.assertTrue(any(rule.service_area == value and rule.allowed for rule in rules))
                frappe.db.rollback()
                print(f"MariaDB {purpose}: authority root blocked native INSERT, the range probe "
                      "hit 1205, and native INSERT succeeded after release.")

    def test_opposite_participant_order_and_delivery_transport_release(self):
        delegate = f"delegate-{self.fixture.key}@intake.example.invalid"
        self.fixture._authority_rule("Delegate", address=delegate)
        self.fixture._authority_rule("Disclosure", address=delegate)
        original, delivery_pending, _ = self.fixture._authorized_message(submitted=promotion.body(
            customer=self.fixture.relationship.customer_labels[0], business_impact="",
        ))
        self.fixture._authorized_message(
            author=delegate, reply_to=original, submitted="Business Impact: Camera outage.",
        )
        intent = self.fixture._acknowledgement(delivery_pending.name)
        self.assertEqual(intent.recipient, delegate)
        self.assertEqual(prior_payload(frappe.get_doc(PENDING_INTAKE, delivery_pending.name))["established_authority"]["sender"],
                         self.primary)
        binding = self.fixture._bind_delivery(intent)
        inbound_original, inbound_pending, _ = self.fixture._authorized_message()
        self.assertNotEqual(inbound_pending.name, delivery_pending.name)
        reply, _, _ = self._stage_capture(
            author=delegate, reply_to=inbound_original, submitted="Synthetic follow-up.",
        )

        inbound_first, deferred, inbound_done = Event(), Event(), Event()
        inbound_reads, delivery_reads = [], []
        reader = email_authority.current_authority
        scopes = []
        transport_observations = []
        dispatch = self.fixture.dispatch

        def observe_inbound(address):
            scopes.append(authority_state._active_root.get())
            inbound_reads.append(address)
            result = reader(address)
            if len(inbound_reads) == 1:
                inbound_first.set()
                self.assertTrue(deferred.wait(15))
            return result

        def observe_delivery(address):
            scopes.append(authority_state._active_root.get())
            delivery_reads.append(address)
            return reader(address)

        def observe_transport(sender, recipient, wire):
            def probe():
                with authority_state._authority_root():
                    return frappe.db.get_value(delivery.DELIVERY, binding.name, "state")

            # The transport callback is outside the authorization transaction.
            with ThreadPoolExecutor(max_workers=1) as pool:
                state_in_db = pool.submit(self._independent, probe).result(timeout=10)
            transport_observations.append((authority_state._active_root.get(), state_in_db))
            return dispatch.transmit(sender, recipient, wire)

        def send():
            token = delivery.synthetic_delivery.set(replace(dispatch, transmit=observe_transport))
            try:
                self.assertTrue(inbound_first.wait(15))
                get_value = frappe.db.get_value

                def check_early_delivery(doctype, *args, **kwargs):
                    if doctype == delivery.DELIVERY and kwargs.get("for_update"):
                        self.fail("Delivery was locked before acquiring the authority root.")
                    return get_value(doctype, *args, **kwargs)

                with (
                    patch.object(frappe.local.db, "get_value", side_effect=check_early_delivery),
                    self.assertRaises(authority_state.AuthorityRootBusy),
                ):
                    delivery.deliver(binding.queue_name)
                self.assertEqual(delivery_reads, [])
                self.assertEqual(self.fixture.transmissions, [])
                self.assertEqual(frappe.db.get_value(delivery.DELIVERY, binding.name, "state"), "Queued")
                frappe.db.rollback()
                deferred.set()
                self.assertTrue(inbound_done.wait(15))
                return delivery.deliver(binding.queue_name)
            finally:
                delivery.synthetic_delivery.reset(token)

        with (
            patch.object(inbound, "current_authority", side_effect=observe_inbound),
            patch.object(delivery, "current_authority", side_effect=observe_delivery),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(self._independent, send)
            try:
                self.assertEqual(self._poll(), 1)
                receipt = self._receipt(reply)
                self.assertEqual(receipt.disposition, "Authorized Ticket Reply")
                self.assertEqual(receipt.pending_intake, inbound_pending.name)
            finally:
                inbound_done.set()
                inbound_first.set()
            self.assertEqual(future.result(timeout=20), "Accepted")

        self.assertEqual(inbound_reads, [delegate, self.primary])
        self.assertEqual(delivery_reads, [self.primary, delegate])
        self.assertIsNotNone(scopes[0])
        self.assertIs(scopes[0], scopes[1])
        self.assertIsNot(scopes[0], scopes[2])
        self.assertIsNotNone(scopes[2])
        self.assertIs(scopes[2], scopes[3])
        self.assertEqual(transport_observations, [(None, "In Flight")])
        self.assertEqual(len(self.fixture.transmissions), 1)
        print("MariaDB: reply [delegate, original] blocked delivery [original, delegate] at the root on distinct Pending rows.")
        print("MariaDB: the failed send left the queue untouched; transport observed an available root and durable In Flight.")

    def test_binding_cannot_lock_delivery_before_root_or_reenter_after_scope_exit(self):
        _, pending, intent = self.fixture._make_outbound_intent()
        dispatch = self.fixture.dispatch

        def bind():
            token = delivery.synthetic_delivery.set(dispatch)
            get_value = frappe.db.get_value

            def check_early_delivery(doctype, *args, **kwargs):
                if doctype == delivery.DELIVERY and kwargs.get("for_update"):
                    self.fail("Binding inspected the locked Delivery before acquiring the authority root.")
                return get_value(doctype, *args, **kwargs)

            try:
                with (
                    patch.object(frappe.local.db, "get_value", side_effect=check_early_delivery),
                    self.assertRaises(authority_state.AuthorityRootBusy),
                ):
                    delivery.bind_queue(intent.doctype, intent.name)
                frappe.db.rollback()
            finally:
                delivery.synthetic_delivery.reset(token)

        with authority_state._authority_root():
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(self._independent, bind).result(timeout=10)
        # The root still belongs to this transaction, even after the context
        # has exited. Reject a separate operation before its Pending lock.
        with (
            patch.object(frappe, "get_doc", side_effect=AssertionError("Unexpected Pending lookup")),
            self.assertRaises(authority_state.AuthorityScopeExpired),
        ):
            delivery.bind_queue(intent.doctype, intent.name)
        def try_during_commit():
            with (
                patch.object(frappe, "get_doc", side_effect=AssertionError("Unexpected Pending lookup")),
                self.assertRaises(authority_state.AuthorityScopeExpired),
            ):
                delivery.bind_queue(intent.doctype, intent.name)

        frappe.db.before_commit.add(try_during_commit)
        self.fixture.commit()
        self.assertFalse(frappe.db.exists(delivery.DELIVERY, {"pending_intake": pending.name}))
        with self.assertRaises(authority_state.AuthorityScopeExpired):
            email_authority.current_authority(self.primary)
        self.assertTrue(self.fixture._bind_delivery(intent).queue_name)

    def test_claim_does_not_join_authority_root(self):
        claimant = self.fixture._technician("root-independent-claim", "CCTV")
        self.fixture.commit()
        _, pending, _ = self.fixture._authorized_message()
        ticket = str(pending.promoted_ticket)

        def claim():
            with patch.dict(frappe.conf, {"telectro_assignment_history_capture": 0}):
                return telectro_claim_ticket(ticket)

        with authority_state._authority_root():
            with ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(self._independent, claim, claimant).result(timeout=10)
            self.assertEqual(result, {"ok": 1, "ticket": ticket, "assigned_to": claimant})
        frappe.db.rollback()
        self.assertEqual(frappe.db.get_all("ToDo", filters={
            "reference_type": "HD Ticket", "reference_name": ticket, "status": "Open",
        }, pluck="allocated_to"), [claimant])
