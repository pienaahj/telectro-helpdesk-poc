"""Synthetic received mail and independent MariaDB transaction acceptance."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.email.receive import InboundMail

from telephony.email01_validation import LocationFact, MailboxEnrollment, ServiceEntitlement, VerifiedSender
from telephony.email02_clarification import INTENT_DOCTYPE, SUBJECT
from telephony.email_intake_receipts import RECEIPT, reserve_receipt
from telephony.structured_email_intake import PENDING_INTAKE, PendingIntakeMail, _synthetic_intake
from telephony.tests import test_structured_email_intake as fixtures
from telephony.tests.test_email01 import CUSTOMER, GENERAL, body as submission


class TestPendingEmailReplies(fixtures.StructuredEmailIntakeFixture):
    def setUp(self):
        super().setUp()
        self._enable_fixture(allow_pending_reply=True)

    def _mail(self, raw, *, facts=None, account=None, uid=None):
        native = InboundMail(raw, account or self.account, uid=uid, append_to="HD Ticket")
        mail = PendingIntakeMail.from_parsed_mail(native)
        mail._intake = facts or _synthetic_intake.get()
        return mail

    def _root(self, *, body=None, attachment=False):
        message_id, raw = self._mime(body=body, attachment=attachment)
        communication = self._mail(raw).process()
        pending = frappe.get_doc(PENDING_INTAKE, communication.reference_name)
        return message_id, communication, pending

    def _state(self, pending):
        return json.loads(pending.reload().validation_payload)

    def _intent(self, pending):
        name = frappe.db.get_value(INTENT_DOCTYPE, {"pending_intake": pending.name}, "name")
        return frappe.get_doc(INTENT_DOCTYPE, name) if name else None

    def _receipt(self, communication):
        name = frappe.db.get_value(RECEIPT, {"communication": communication.name}, "name")
        return frappe.get_doc(RECEIPT, name)

    def _reply(self, message_id, text, **options):
        _, raw = self._mime(reply_to=message_id, body=text, subject=f"Re: {SUBJECT}", **options)
        return self._mail(raw).process()

    def _assert_evidence(self, communication, target):
        self.assertEqual(communication.reference_doctype, PENDING_INTAKE)
        self.assertNotEqual(communication.reference_name, target.name)
        self.assertEqual(self._receipt(communication).disposition, "Private Evidence")
        self.assertIsNone(communication.in_reply_to)
        self.assertFalse(frappe.db.exists(INTENT_DOCTYPE, {"pending_intake": communication.reference_name}))

    def _concurrent(self, messages):
        """Both connections reach receipt reservation before either can insert."""
        facts = _synthetic_intake.get()
        barrier = Barrier(len(messages))

        def synchronized_reservation(delivery):
            barrier.wait(timeout=10)
            return reserve_receipt(delivery)

        def process(raw):
            frappe.init(site="frontend", force=True)
            frappe.connect()
            frappe.set_user("Administrator")
            token = _synthetic_intake.set(facts)
            try:
                connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
                account = frappe.get_doc("Email Account", facts.receiving[0])
                account.use_imap = 0
                account.append_to = "HD Ticket"
                mail = self._mail(raw, facts=facts, account=account)
                communication = mail.process()
                frappe.db.commit()
                return connection, communication.reference_name, communication.name
            except BaseException:
                frappe.db.rollback()
                raise
            finally:
                _synthetic_intake.reset(token)
                frappe.destroy()

        try:
            with (
                patch("telephony.structured_email_intake.reserve_receipt", side_effect=synchronized_reservation),
                ThreadPoolExecutor(max_workers=len(messages)) as executor,
            ):
                futures = [executor.submit(process, raw) for raw in messages]
                return [future.result(timeout=20) for future in futures]
        finally:
            frappe.db.rollback()
            for raw in messages:
                message_id = InboundMail(raw, self.account).message_id
                for name in self._received(message_id):
                    self._remember_commit(frappe.get_doc("Communication", name))

    def test_authorized_original_and_recorded_reply_with_consistent_references(self):
        code, original, pending = self._root(attachment=True)
        first = self._reply(code, "Required By (if applicable): 2027-01-03\nBusiness Impact:")
        self.assertEqual(first.in_reply_to, original.name)
        self.assertEqual(self._state(pending)["accepted_values"]["required_by"], "2027-01-03")
        self.assertEqual(pending.processing_state, "Awaiting Clarification")
        intent = self._intent(pending)
        body = intent.rendered_body
        second = self._reply(
            first.message_id, "Business Impact: Warehouse recording is unavailable.",
            headers={"References": f"<{code}> <{first.message_id}>"},
        )
        self.assertEqual(second.in_reply_to, first.name)
        last = self._state(pending)
        self.assertEqual(last["accepted_values"]["required_by"], "2027-01-03")
        self.assertEqual(last["actionability"], "classified")
        self.assertEqual(pending.original_communication, original.name)
        attachment, = original.get_attachments()
        self.assertEqual(frappe.db.get_value("File", attachment.name, "attached_to_name"), original.name)
        self.assertEqual(intent.reload().status, "Superseded")
        self.assertEqual(intent.rendered_body, body)
        self.assertEqual(self._receipt(second).thread_revision, 3)

    def test_references_only_and_authorized_delegate(self):
        code, original, pending = self._root()
        delegate = "delegate@example.invalid"
        self._enable_fixture(
            allow_pending_reply=True, sender=VerifiedSender(delegate, (CUSTOMER,), authorized_contact=CUSTOMER.contact),
            recipient=delegate,
        )
        _, raw = self._mime(
            author=delegate, body="Business Impact: Warehouse stock cannot move.",
            headers={"References": f"<{code}>"}, subject="Re: Clarification",
        )
        received = self._mail(raw).process()
        self.assertEqual(received.reference_name, pending.name)
        self.assertEqual(received.in_reply_to, original.name)
        self.assertEqual(self._state(pending)["established_authority"]["sender"], self.sender)
        self.assertEqual(pending.processing_state, "Complete Deferred")

    def test_conflicting_anchors_held_event_and_subject_cannot_join_thread(self):
        code, _, pending = self._root()
        independent_id, _, other_pending = self._root()
        before = pending.validation_payload
        other_before = other_pending.validation_payload
        intent = self._intent(pending)
        conflicting = self._reply(
            code, "Business Impact: Emergency", headers={"References": f"<{independent_id}>"},
        )
        self._assert_evidence(conflicting, pending)
        with_held_event = self._reply(f"{intent.name}@example.invalid", "Business Impact: Emergency")
        self._assert_evidence(with_held_event, pending)
        _, raw = self._mime(subject=SUBJECT, body=submission(business_impact="Emergency"))
        subject_only = self._mail(raw).process()
        self.assertNotEqual(subject_only.reference_name, pending.name)
        self.assertFalse(frappe.db.exists(INTENT_DOCTYPE, {"pending_intake": subject_only.reference_name}))
        self.assertEqual(pending.reload().validation_payload, before)
        self.assertEqual(other_pending.reload().validation_payload, other_before)
        self.assertEqual(intent.reload().status, "Held")

    def test_wrong_sender_customer_account_and_folder_leave_target_untouched(self):
        code, _, pending = self._root()
        previous = pending.validation_payload
        facts = _synthetic_intake.get()
        other = replace(CUSTOMER, hd_customer="wrong-hd-customer", erp_customer="wrong-erp-customer")
        other_account = frappe.get_doc("Email Account", "Routing")
        other_account.use_imap = 0
        other_account.append_to = "HD Ticket"
        for context, author, account in (
            (replace(facts, sender=VerifiedSender(self.sender, (other,))), self.sender, None),
            (replace(facts, sender=VerifiedSender("stranger@example.invalid", (CUSTOMER,))), "stranger@example.invalid", None),
            (replace(facts, sender=VerifiedSender(self.sender, (CUSTOMER,), "wrong-delegate")), self.sender, None),
            (replace(facts, receiving=(self.account.name, "Wrong Folder"),
                     enrollment=MailboxEnrollment(self.account.name, "Wrong Folder", GENERAL.service_areas)), self.sender, None),
            (replace(facts, receiving=(other_account.name, None),
                     enrollment=MailboxEnrollment(other_account.name, None, GENERAL.service_areas)), self.sender, other_account),
        ):
            with self.subTest(receiving=context.receiving, author=author):
                _, raw = self._mime(author=author, reply_to=code, body="Business Impact: Service issue")
                self._assert_evidence(self._mail(raw, facts=context, account=account).process(), pending)
        self.assertEqual(pending.reload().validation_payload, previous)
        self.assertEqual(self._intent(pending).status, "Held")

    def test_current_thread_authority_is_checked_after_lock(self):
        code, _, pending = self._root()
        previous = pending.validation_payload
        get_doc = frappe.get_doc
        facts = _synthetic_intake.get()
        _, raw = self._mime(reply_to=code, body="Business Impact: No camera recording")
        locked = []

        def load(*args, **kwargs):
            if args == (PENDING_INTAKE, pending.name) and kwargs.get("for_update"):
                locked.append(True)
            return get_doc(*args, **kwargs)

        def revised_authority(*args):
            self.assertTrue(locked)
            return False

        with (
            patch.object(frappe, "get_doc", side_effect=load),
            patch("telephony.structured_email_intake.can_join", side_effect=revised_authority),
        ):
            rejected = self._mail(raw, facts=facts).process()
        self._assert_evidence(rejected, pending)
        self.assertEqual(pending.reload().validation_payload, previous)

    def test_revalidation_recovers_original_supplied_area_after_campus_correction(self):
        location = LocationFact(CUSTOMER.erp_customer, "campus-a", "Workshop")
        self._enable_fixture(
            allow_pending_reply=True, locations=(location,),
            entitlements=(ServiceEntitlement(CUSTOMER.erp_customer, "CCTV", True, "campus-a"),),
        )
        code, _, pending = self._root(body=submission())
        previous = self._state(pending)
        self.assertEqual(previous["supplied_values"]["service_area"], "3 - CCTV")
        self.assertNotIn("service_area", previous["accepted_values"])
        self._reply(code, "Site / Location: Workshop\nService Area:")
        state = self._state(pending)
        self.assertEqual(state["accepted_values"]["service_area"], "CCTV")
        self.assertEqual(state["entitlement"]["campus"], "campus-a")
        self.assertEqual(pending.processing_state, "Complete Deferred")

    def test_invalid_replacement_suspends_last_accepted_value_until_corrected(self):
        code, _, pending = self._root(body=submission(required_by="2027-01-03"))
        reply = self._reply(code, "Required By (if applicable): soon")
        state = self._state(pending)
        self.assertEqual(state["last_accepted_values"]["required_by"], "2027-01-03")
        self.assertNotIn("required_by", state["accepted_values"])
        self.assertEqual(state["supplied_values"]["required_by"], "soon")
        self.assertEqual(pending.processing_state, "Awaiting Clarification")
        self._reply(reply.message_id, "Required By (if applicable): 2027-01-04")
        self.assertEqual(self._state(pending)["accepted_values"]["required_by"], "2027-01-04")
        self.assertEqual(pending.processing_state, "Complete Deferred")

    def test_legacy_partial_is_held_and_authorized_fresh_complete_form_works(self):
        code, _, pending = self._root()
        before = {key: value for key, value in self._state(pending).items() if key not in {
            "parser_findings", "supplied_values", "revision", "field_revisions",
        }}
        before["version"] = 1
        frappe.db.set_value(PENDING_INTAKE, pending.name, "validation_payload", json.dumps(before))
        partial = self._reply(code, "Business Impact: Lost calls")
        self._assert_evidence(partial, pending)
        self.assertEqual(self._state(pending), before)
        fresh = self._reply(code, submission())
        self.assertEqual(fresh.reference_name, pending.name)
        self.assertEqual(self._state(pending)["version"], 2)
        self.assertEqual(self._state(pending)["actionability"], "classified")

    def test_not_sure_readiness_preserves_suggestions_and_defers_routing(self):
        counts = self._managed_counts()
        code, _, pending = self._root(body=submission(service_area="6", description="Security camera fault.", business_impact=""))
        intent = self._intent(pending)
        self.assertEqual(intent.status, "Held")
        self._enable_fixture(
            allow_pending_reply=True, general_support_customer=CUSTOMER.erp_customer, ordinary_support_confirmed=True,
        )
        self._reply(code, "Business Impact: Loading bay is unmonitored.")
        state = self._state(pending)
        self.assertEqual((pending.processing_state, state["actionability"]), ("Complete Deferred", "investigation"))
        self.assertNotIn("service_area", state["accepted_values"])
        self.assertEqual(state["entitlement"], {"decision": "not_evaluated"})
        self.assertEqual(state["general_support_customer"], CUSTOMER.erp_customer)
        self.assertEqual(state["suggestions"][0]["value"], "CCTV")
        self.assertEqual(intent.reload().status, "Superseded")
        self.assertFalse(pending.promoted_ticket)
        _, _, fresh = self._root(body=submission(service_area="6", description="Security camera fault."))
        self.assertEqual(self._state(fresh)["actionability"], "investigation")
        self.assertIsNone(self._intent(fresh))
        self.assertEqual(counts, self._managed_counts())

    def test_not_sure_without_general_authority_or_sufficient_data_does_not_qualify(self):
        for flags, values in (
            ({"general_support_customer": "other"}, {"service_area": "6"}),
            ({"ordinary_support_confirmed": False}, {"service_area": "6", "description": "Provide a protected recording."}),
            ({}, {"service_area": "6", "description": "please help"}),
            ({}, {"service_area": "6", "description": ""}),
            ({}, {"service_area": "5", "request_type": "Service Request"}),
        ):
            with self.subTest(flags=flags, values=values):
                self._enable_fixture(**({
                    "general_support_customer": CUSTOMER.erp_customer, "ordinary_support_confirmed": True,
                } | flags))
                _, _, pending = self._root(body=submission(**values))
                self.assertIsNone(self._state(pending)["actionability"])
                self.assertFalse(pending.promoted_ticket)
        self._enable_fixture(
            general_support_customer=CUSTOMER.erp_customer, ordinary_support_confirmed=True,
            entitlements=(ServiceEntitlement(CUSTOMER.erp_customer, "CCTV", False),),
        )
        _, _, denied = self._root(body=submission())
        self.assertEqual(denied.processing_state, "Private Review")
        self.assertIsNone(self._intent(denied))

    def test_transport_identity_holds_missing_and_malformed_ids_only_as_private_evidence(self):
        self.account.use_imap = 1
        folder = "Synthetic Replies"
        facts = replace(
            _synthetic_intake.get(), receiving=(self.account.name, folder), uidvalidity=23,
            enrollment=MailboxEnrollment(self.account.name, folder, GENERAL.service_areas),
        )
        for uid, replacement in ((41, b""), (42, b"Message-ID: <malformed>")):
            with self.subTest(uid=uid):
                mid, raw = self._mime()
                if replacement:
                    replacement += b"\n"
                raw = raw.replace(f"Message-ID: <{mid}>\n".encode(), replacement, 1)
                first = self._mail(raw, facts=facts, uid=uid).process()
                duplicate = self._mail(raw, facts=facts, uid=uid).process()
                self.assertEqual(first.name, duplicate.name)
                self.assertFalse(first.message_id)
                receipt = self._receipt(first)
                self.assertTrue(receipt.event_key.startswith("T:"))
                self.assertEqual(receipt.disposition, "Private Evidence")
                self.assertFalse(frappe.db.exists(INTENT_DOCTYPE, {"pending_intake": first.reference_name}))
        mid, raw = self._mime()
        raw = raw.replace(f"Message-ID: <{mid}>".encode(), b"Message-ID: <malformed>", 1)
        before = frappe.db.count(RECEIPT)
        with self.assertRaisesRegex(frappe.ValidationError, "requires mailbox recovery"):
            self._mail(raw, facts=facts).process()
        self.assertEqual(frappe.db.count(RECEIPT), before)

    def test_native_global_duplicate_cannot_be_adopted(self):
        mid, raw = self._mime()
        unmanaged = InboundMail(raw, self.account)
        unmanaged._reference_document = frappe.get_doc({
            "doctype": PENDING_INTAKE, "email_account": self.account.name,
        }).insert()
        existing = unmanaged.process()
        uid_before = existing.uid
        with self.assertRaisesRegex(frappe.ValidationError, "native Communication"):
            self._mail(raw, uid="94").process()
        self.assertEqual(existing.reload().uid, uid_before)
        self.assertEqual(self._received(mid), [existing.name])

    def test_concurrent_duplicate_uses_one_receipt_and_one_native_result(self):
        counts = self._managed_counts()
        _, raw = self._mime(attachment=True)
        (a, pending_a, comm_a), (b, pending_b, comm_b) = self._concurrent([raw, raw])
        self.assertNotEqual(a, b)
        self.assertEqual((pending_a, comm_a), (pending_b, comm_b))
        self.assertEqual(frappe.db.count(RECEIPT, {"pending_intake": pending_a}), 1)
        self.assertEqual(frappe.db.count("File", {"attached_to_doctype": "Communication", "attached_to_name": comm_a}), 1)
        self.assertEqual(frappe.db.count(INTENT_DOCTYPE, {"pending_intake": pending_a}), 1)
        self.assertEqual(counts, self._managed_counts())

    def test_case_sender_payload_and_receiving_scope_collisions_are_rejected(self):
        mid, raw = self._mime()
        original = self._mail(raw).process()
        receipt = self._receipt(original)
        facts = _synthetic_intake.get()
        for content, context in (
            (raw.replace(mid.encode(), mid.upper().encode(), 1), facts),
            (raw.replace(f"From: {self.sender}".encode(), b"From: changed@example.invalid", 1),
             replace(facts, sender=VerifiedSender("changed@example.invalid", (CUSTOMER,)))),
            (raw.replace(b"CCTV", b"SIM", 1), facts),
            (raw, replace(facts, receiving=(self.account.name, "Other Folder"))),
            (raw, replace(facts, sender=VerifiedSender(self.sender, (
                replace(CUSTOMER, erp_customer="different-customer"),
            )))),
        ):
            with self.assertRaisesRegex(frappe.ValidationError, "conflicts with an existing processing receipt"):
                self._mail(content, facts=context).process()
        self.assertEqual(self._receipt(original).name, receipt.name)
        self.assertEqual(self._received(mid), [original.name])

    def test_concurrent_nonconflicting_corrections_accumulate_and_stale_retry_is_inert(self):
        counts = self._managed_counts()
        code, original, pending = self._root()
        self._remember_commit(original)
        self.commit()
        _, raw_a = self._mime(reply_to=code, body="Required By (if applicable): 2027-01-03")
        _, raw_b = self._mime(reply_to=code, body="Business Impact: Dispatch cannot see loading bay.")
        results = self._concurrent([raw_a, raw_b])
        self.assertNotEqual(results[0][0], results[1][0])
        state = self._state(pending)
        self.assertEqual(state["accepted_values"]["required_by"], "2027-01-03")
        self.assertIn("Dispatch", state["accepted_values"]["business_impact"])
        self.assertEqual((state["revision"], pending.processing_state), (3, "Complete Deferred"))
        # Replay the earlier committed event after the second reply changed
        # the aggregate. Its original outcome must survive that state change.
        first = min((self._receipt(frappe.get_doc("Communication", row[2])) for row in results),
                    key=lambda row: row.thread_revision)
        earlier_raw = raw_a if first.communication == results[0][2] else raw_b
        mail = self._mail(earlier_raw)
        replay = mail.process()
        self.assertEqual(replay.name, first.communication)
        self.assertEqual(mail.flags.managed_receipt_outcome, {
            "disposition": "Authorized Reply", "state": first.result_state, "revision": 2,
        })
        self.assertEqual(self._state(pending), state)
        self.assertEqual(self._intent(pending).status, "Superseded")
        self.assertEqual(counts, self._managed_counts())

    def test_concurrent_conflicting_corrections_do_not_overwrite_each_other(self):
        code, original, pending = self._root()
        self._remember_commit(original)
        self.commit()
        raws = [self._mime(reply_to=code, body=f"Required By (if applicable): 2027-01-0{day}")[1] for day in (3, 4)]
        results = self._concurrent(raws)
        self.assertNotEqual(results[0][0], results[1][0])
        state = self._state(pending)
        self.assertEqual(state["revision"], 3)
        self.assertNotIn("required_by", state["accepted_values"])
        self.assertIn(state["last_accepted_values"]["required_by"], {"2027-01-03", "2027-01-04"})
        self.assertIn("concurrent_field_correction", {finding["code"] for finding in state["findings"]})
        self.assertEqual(len({item[2] for item in results}), 2)

    def test_rollback_after_reservation_allows_retry(self):
        mid, raw = self._mime(attachment=True)
        calls = []

        def fail_after_reservation():
            calls.append(frappe.db.exists(RECEIPT, {"event_key": f"M:{mid}"}))
            raise RuntimeError("reserved")

        with patch.object(PendingIntakeMail, "_new_pending", side_effect=fail_after_reservation):
            with self.assertRaisesRegex(RuntimeError, "reserved"):
                self._mail(raw).process()
        self.assertTrue(calls[0])
        frappe.db.rollback()
        self.assertFalse(frappe.db.exists(RECEIPT, calls[0]))
        result = self._mail(raw).process()
        self.assertEqual(self._received(mid), [result.name])
        self.assertEqual(self._receipt(result).disposition, "Submission")

    def test_readiness_and_supersession_rollback_then_retry_in_same_thread(self):
        counts = self._managed_counts()
        code, original, pending = self._root()
        self._remember_commit(original)
        self.commit()
        mid, raw = self._mime(reply_to=code, body="Business Impact: Unmonitored entrance.", attachment=True)
        paths = []

        def fail_after_readiness(receipt, target, communication, disposition, revision):
            self.assertEqual(target.processing_state, "Complete Deferred")
            self.assertFalse(target.promoted_ticket)
            self.assertEqual(self._intent(target).status, "Superseded")
            attachment, = communication.get_attachments()
            paths.append(Path(frappe.get_doc("File", attachment.name).get_full_path()))
            self.assertTrue(paths[-1].exists())
            raise RuntimeError("readiness rollback")

        with patch.object(PendingIntakeMail, "_finish_receipt", side_effect=fail_after_readiness):
            with self.assertRaisesRegex(RuntimeError, "readiness rollback"):
                self._mail(raw).process()
        frappe.db.rollback()
        self.assertFalse(paths[0].exists())
        self.assertFalse(frappe.db.exists(RECEIPT, {"event_key": f"M:{mid}"}))
        self.assertEqual(self._intent(pending).status, "Held")
        self.assertEqual(pending.reload().processing_state, "Awaiting Clarification")
        received = self._mail(raw).process()
        self.assertEqual(received.reference_name, pending.name)
        self.assertEqual(pending.reload().processing_state, "Complete Deferred")
        self.assertEqual(self._intent(pending).status, "Superseded")
        self.assertFalse(pending.promoted_ticket)
        self.assertEqual(counts, self._managed_counts())

    def test_receipt_private_permissions_and_native_records(self):
        _, communication, pending = self._root(attachment=True)
        receipt = self._receipt(communication)
        manager = self._enabled_role_user("System Manager")
        frappe.set_user(manager)
        self.assertTrue(receipt.has_permission("read"))
        self.assertFalse(receipt.has_permission("write"))
        for role in ("TELECTRO-POC Role - Tech", "Customer", "TELECTRO-POC Role - Partner", "Guest"):
            frappe.set_user("Administrator")
            frappe.set_user("Guest" if role == "Guest" else self._enabled_role_user(role))
            self.assertFalse(receipt.has_permission("read"))
            self.assertFalse(pending.has_permission("read"))
            try:
                visible = frappe.get_list(RECEIPT, filters={"name": receipt.name})
            except frappe.PermissionError:
                continue
            self.assertFalse(visible)


    def test_historical_reply_uses_stored_target_only_after_lock_and_revalidation(self):
        code, original, pending = self._root(body=submission())
        self.assertFalse(pending.promoted_ticket)
        # Exercise the future link without inserting an HD Ticket or exposing
        # the historical pending Communication as the native Ticket parent.
        target = "synthetic-future-ticket"
        frappe.db.set_value(PENDING_INTAKE, pending.name, {
            "promoted_ticket": target, "processing_state": "Promoted",
        })
        get_doc = frappe.get_doc
        ticket = frappe._dict(
            doctype="HD Ticket", name=target, customer=CUSTOMER.hd_customer,
            custom_customer=CUSTOMER.erp_customer, custom_fulfilment_party="Telectro",
            custom_service_area="CCTV",
        )
        locks = []

        def load(*args, **kwargs):
            if args == (PENDING_INTAKE, pending.name):
                self.assertTrue(kwargs.get("for_update"))
                locks.append("pending")
            if args == ("HD Ticket", target):
                self.assertTrue(kwargs.get("for_update"))
                locks.append("ticket")
                return ticket
            return get_doc(*args, **kwargs)

        get_value = frappe.db.get_value

        def visible(*args, **kwargs):
            if args == ("HD Ticket", target, "name"):
                return target
            return get_value(*args, **kwargs)

        with (
            patch.object(frappe, "get_doc", side_effect=load),
            patch.object(frappe.db, "get_value", side_effect=visible),
            patch.object(PendingIntakeMail, "_save_native", return_value=original) as native,
            patch.object(PendingIntakeMail, "_finish_receipt") as finish,
        ):
            received = self._reply(code, "Additional Information: Further investigation notes")
        self.assertEqual(locks, ["pending", "ticket"])
        native.assert_called_once_with(ticket, None)
        self.assertEqual(finish.call_args.args[2:], (original, "Authorized Ticket Reply", 1))
        self.assertEqual(received.name, original.name)
        self.assertFalse(frappe.db.exists("HD Ticket", target))


    def test_not_sure_cannot_erase_known_denied_entitlement(self):
        self._enable_fixture(
            allow_pending_reply=True, general_support_customer=CUSTOMER.erp_customer, ordinary_support_confirmed=True,
            entitlements=(ServiceEntitlement(CUSTOMER.erp_customer, "CCTV", False),),
        )
        code, _, pending = self._root(body=submission())
        self.assertEqual(self._state(pending)["entitlement"]["decision"], "denied")
        correction = self._reply(code, "Service Area: 6")
        self._reply(correction.message_id, "Additional Information: Please investigate again.")
        payload = self._state(pending)
        self.assertIsNone(payload["actionability"])
        self.assertTrue(payload["unresolved_service_authority"])
        self.assertEqual(pending.processing_state, "Private Review")
        self.assertIsNone(self._intent(pending))
