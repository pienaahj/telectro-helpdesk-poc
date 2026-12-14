"""Focused acceptance for real managed HD Ticket promotion."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, local
from unittest.mock import patch

import frappe
from frappe.email.receive import InboundMail
from frappe.email.doctype.email_queue.email_queue import EmailQueue, send_now
from frappe.email import queue as native_queue
from frappe.model.base_document import BaseDocument, get_controller
from frappe.search.sqlite_search import SQLiteSearch
from frappe.utils.response import build_response, download_private_file
from helpdesk.api import search as helpdesk_search_api
from helpdesk.helpdesk.doctype.hd_ticket.hd_ticket import HDTicket
from helpdesk.search_sqlite import HelpdeskSearch
from pymysql.err import IntegrityError
from werkzeug.exceptions import Forbidden
from werkzeug.http import parse_options_header

from telephony.authority_state import _authority_root
from telephony.email_authority import RULE, SenderAuthentication, current_authority
from telephony.email01_validation import ServiceEntitlement, VerifiedSender
from telephony.email02_clarification import INTENT_DOCTYPE
from telephony.email03_acknowledgement import INTENT_DOCTYPE as ACK_INTENT
from telephony.email03_acknowledgement import capture_acknowledgement
from telephony.email_intake_receipts import RECEIPT, message_id, reserve_receipt
from telephony import customer_ticket_api_guard, structured_email_intake
from telephony import managed_email_delivery as delivery, managed_imap_capture as imap_capture
from telephony.managed_email_queue import bulk_retry
from telephony.jobs import pull_pilot_inboxes
from telephony.managed_ticket_classification import _classification_preflight, eligible_destination
from telephony.managed_ticket_access import search_legacy_helpdesk
from telephony.managed_ticket_evidence import download_submission_attachment
from telephony.realtime_ticket_authorization import require_ticket_realtime_access
from telephony.telectro_claim import telectro_claim_ticket, telectro_handoff_ticket
from telephony.time_booking_assignment_history import _active
from telephony.time_booking_coverage import covers_booking_interval
from telephony.pending_email_replies import PENDING_INTAKE
from telephony.structured_email_intake import PendingIntakeMail, TelectroEmailAccount, _synthetic_intake
from telephony.tests.test_email01 import CUSTOMER, body
from telephony.tests.test_structured_email_intake import (
    ScriptedIMAP, StructuredEmailIntakeFixture, clear_captures, configure_fixture, delivery_containment,
)


_index_documents = SQLiteSearch._index_documents


class TestManagedTicketPromotion(StructuredEmailIntakeFixture):
    def setUp(self):
        super().setUp()
        label = f"Email promotion {self.key}"
        erp = frappe.get_doc({
            "doctype": "Customer", "customer_name": label, "customer_type": "Company",
        }).insert()
        hd = frappe.get_doc({
            "doctype": "HD Customer", "customer_name": label, "custom_erp_customer": erp.name,
        }).insert()
        contact = frappe.get_doc({
            "doctype": "Contact", "first_name": label,
            "links": [{"link_doctype": "Customer", "link_name": erp.name}],
            "email_ids": [{"email_id": self.sender, "is_primary": 1}],
        }).insert()
        self.fixture_documents = [(doc.doctype, doc.name) for doc in (contact, hd, erp)]
        self.fixture_committed = False
        self.relationship = replace(
            CUSTOMER, contact=contact.name, erp_customer=erp.name,
            hd_customer=hd.name, customer_labels=(label,),
        )
        self._enable_fixture(
            allow_promotion=True, allow_pending_reply=True,
            sender=VerifiedSender(self.sender, (self.relationship,)),
            entitlements=(ServiceEntitlement(erp.name, "CCTV", True),),
            acknowledgement_authority=(self.sender, hd.name, erp.name),
        )
        # Enrollment fixtures mutate authority. Close their transaction before
        # starting a receipt operation, as the production receiver does.
        self.commit()
        self.fixture_committed = True

    def _message(self, *, complete=True, **options):
        submission = body(
            customer=self.relationship.customer_labels[0],
            business_impact="Warehouse operations are blocked." if complete else "",
        )
        return self._mime(body=submission, attachment=True, **options)

    def _receive(self, raw):
        native = InboundMail(raw, self.account, append_to="HD Ticket")
        mail = PendingIntakeMail.from_parsed_mail(native)
        mail._intake = _synthetic_intake.get()
        try:
            communication = mail.process()
            self.commit()
            return communication
        except BaseException:
            frappe.db.rollback()
            raise

    def _native_acknowledgement_enabled(self):
        get_single_value = frappe.db.get_single_value

        def read_setting(doctype, field, *args, **kwargs):
            if (doctype, field) == ("HD Settings", "send_acknowledgement_email"):
                return 1
            return get_single_value(doctype, field, *args, **kwargs)

        return patch.object(frappe.db, "get_single_value", side_effect=read_setting)

    def _acknowledgement(self, pending):
        name, = frappe.get_all(ACK_INTENT, filters={"pending_intake": pending}, pluck="name")
        return frappe.get_doc(ACK_INTENT, name)

    def test_imap_exception_recovery_creates_one_ticket_and_acknowledgement(self):
        self._start_email_authority()
        self._authority_rule("Service", area="CCTV")
        self._authority_rule("Disclosure", address=self.sender)
        _, raw = self._message()
        server = self.authority_server
        server.messages[10] = raw
        server.incomplete.add(10)

        def identity_for(uid):
            identity = imap_capture.TransportIdentity(self.account.name, server.folder, server.epoch, uid)
            digest = sha256(raw).hexdigest()
            self.authority_evidence[(identity, digest)] = SenderAuthentication(identity, digest, self.sender)
            return identity

        first = identity_for(10)

        def cleanup_exception():
            frappe.db.sql("DELETE FROM telectro_imap_fetch_exception WHERE transport_key = %s", first.key)
            self.commit()

        self.addCleanup(cleanup_exception)
        with delivery_containment(), patch.object(frappe.db, "commit", side_effect=self.commit):
            self.assertEqual(self.account.receive_managed_imap(1), 0)
            self.assertFalse(self._ticket_names())
            self.assertFalse(frappe.db.exists(ACK_INTENT, {"recipient": self.sender}))
            server.incomplete.clear()
            self.assertEqual(self.account.receive_managed_imap(1, retry=first), 1)
            server.messages[11] = raw
            second = identity_for(11)
            self.assertEqual(self.account.receive_managed_imap(1), 1)
        self.assertEqual(imap_capture.load(first.key).receipt, imap_capture.load(second.key).receipt)
        ticket, = self._ticket_names()
        self.assertEqual(frappe.db.count(ACK_INTENT, {"ticket": ticket}), 1)

    def test_imap_capture_rollback_and_post_commit_replay_reuse_ticket_and_intent(self):
        folder = f"Synthetic Promotion {self.key}"
        server = ScriptedIMAP(folder)
        token = configure_fixture(self.account, folder, server)
        self.addCleanup(_synthetic_intake.reset, token)

        def cleanup_captures():
            clear_captures(self.account.name, folder)
            self.commit()
            self.assertFalse(frappe.db.sql(
                "SELECT 1 FROM telectro_inbound_mime_capture WHERE account = %s AND folder = %s",
                (self.account.name, folder),
            ))

        self.addCleanup(cleanup_captures)
        self.commit()
        self.fixture_committed = True
        message_id, raw = self._message()
        server.messages[10] = raw
        original = imap_capture.TransportIdentity(self.account.name, folder, 42, 10)
        before = self._managed_counts()

        def fail_completion(*args):
            self.assertEqual(len(self._ticket_names()), 1)
            raise RuntimeError("Synthetic failure before business commit")

        with (
            delivery_containment(),
            patch.object(structured_email_intake, "mark_processed", side_effect=fail_completion) as completion,
            patch.object(frappe.db, "commit", side_effect=self.commit),
            self.assertRaisesRegex(imap_capture.ManagedIMAPError, "mailbox state was preserved"),
        ):
            self.account.receive()
        completion.assert_called_once()
        self.assertEqual(self._managed_counts(), before)
        self.assertEqual(imap_capture.load(original.key).mime, raw)
        self.assertFalse(imap_capture.load(original.key).receipt)
        self.assertFalse(self._ticket_names())
        self.assertFalse(self._received(message_id))

        # The captured UID disappears before recovery. Lose control after
        # the native business commit but before any mailbox acknowledgement.
        server.messages.clear()
        server.fail_open = True

        def crash_after_commit():
            self.commit()
            raise RuntimeError("Synthetic loss after durable commit")

        with (
            delivery_containment(),
            patch.object(frappe.db, "commit", side_effect=crash_after_commit),
            self.assertRaisesRegex(imap_capture.ManagedIMAPError, "mailbox state was preserved"),
        ):
            self.account.receive_managed_imap(1)

        receipt_name = imap_capture.load(original.key).receipt
        receipt = frappe.get_doc(RECEIPT, receipt_name)
        ticket, = self._ticket_names()
        intent = self._acknowledgement(receipt.pending_intake).name
        self.assertEqual(self._received(message_id), [receipt.communication])
        self.assertEqual(server.fetched, [10])
        self.assertFalse(server.seen)

        # The original is still unacknowledged, and a different transport
        # UID presents the same MIME. The existing receipt owns replay.
        server.fail_open = False
        server.messages = {10: raw, 11: raw}
        with delivery_containment(), patch.object(frappe.db, "commit", side_effect=self.commit):
            self.assertEqual(self.account.receive_managed_imap(), 1)
        replay = imap_capture.TransportIdentity(self.account.name, folder, 42, 11)
        self.assertEqual(imap_capture.load(replay.key).receipt, receipt_name)
        self.assertEqual(self._ticket_names(), [ticket])
        self.assertEqual(self._acknowledgement(receipt.pending_intake).name, intent)
        self.assertEqual(self._received(message_id), [receipt.communication])
        self.assertEqual(server.fetched, [10, 11])
        self.assertFalse(server.seen)
        self.assertFalse(frappe.db.exists("ToDo", {"reference_type": "HD Ticket", "reference_name": ticket}))

    def _start_email_authority(self):
        folder = f"Synthetic Authority {self.key}"
        self.authority_server = ScriptedIMAP(folder)
        self.authority_evidence = {}

        def attest(identity, fingerprint):
            return self.authority_evidence.get((identity, fingerprint))

        transport_token = configure_fixture(self.account, folder, self.authority_server)
        self.addCleanup(_synthetic_intake.reset, transport_token)
        authority_token = _synthetic_intake.set(replace(_synthetic_intake.get(), authenticate_imap_fixture=attest))
        self.addCleanup(_synthetic_intake.reset, authority_token)

        def cleanup_captures():
            clear_captures(self.account.name, folder)
            self.commit()
            self.assertFalse(frappe.db.sql(
                "SELECT 1 FROM telectro_inbound_mime_capture WHERE account = %s AND folder = %s",
                (self.account.name, folder),
            ))

        self.addCleanup(cleanup_captures)
        self.commit()
        self.fixture_committed = True

    def _authority_rule(self, purpose, *, decision="Allow", address=None, area=None, campus=None):
        row = frappe.get_doc({
            "doctype": RULE, "purpose": purpose, "customer": self.relationship.erp_customer,
            "campus": campus, "decision": decision, "service_area": area, "address": address,
            "contact": self.relationship.contact if address else None,
        }).insert()
        self.fixture_documents.insert(0, (RULE, row.name))
        self.commit()
        return row

    def _authority_campus(self, suffix):
        name = f"Authority {self.key} {suffix}"
        campus = frappe.get_doc({
            "doctype": "Location", "name": name, "location_name": name,
            "is_group": 1, "parent_location": "Pilot Sites",
            "custom_customer": self.relationship.erp_customer,
        })
        # These receive/classification tests need a committed policy row.
        # The native Location tree lifecycle has its own integration tests.
        BaseDocument.db_insert(campus)
        self.fixture_documents.insert(0, (campus.doctype, campus.name))
        self.commit()
        return campus

    def _authorized_message(self, *, authenticated=True, identity_matches=True, author=None, submitted=None, **options):
        author = author or self.sender
        if submitted is None:
            submitted = body(customer=self.relationship.customer_labels[0])
        message_id, raw = self._mime(body=submitted, author=author, **options)
        uid = self.counter
        folder = self.authority_server.folder
        identity = imap_capture.TransportIdentity(self.account.name, folder, self.authority_server.epoch, uid)
        if authenticated:
            evidence_identity = identity if identity_matches else replace(identity, uidvalidity=identity.uidvalidity + 1)
            fingerprint = sha256(raw).hexdigest()
            attested = author if authenticated is True else authenticated
            self.authority_evidence[(identity, fingerprint)] = SenderAuthentication(evidence_identity, fingerprint, attested)
        self.authority_server.messages[uid] = raw
        with delivery_containment(), patch.object(frappe.db, "commit", side_effect=self.commit):
            self.account.receive()
        receipt = frappe.get_doc(RECEIPT, imap_capture.load(identity.key).receipt)
        return message_id, frappe.get_doc(PENDING_INTAKE, receipt.pending_intake), receipt

    def test_email_authority_authenticated_direct_and_explicit_disclosure(self):
        self._start_email_authority()
        self._authority_rule("Service", area="CCTV")
        self._authority_rule("Disclosure", address=self.sender)
        _, pending, receipt = self._authorized_message(headers={
            "Reply-To": "unverified@example.invalid", "Cc": "unverified@example.invalid",
            "X-Original-From": "forged@example.invalid",
        })
        ticket = frappe.get_doc("HD Ticket", pending.promoted_ticket)
        self.assertEqual((ticket.contact, ticket.custom_customer, ticket.custom_service_area, ticket.agent_group),
                         (self.relationship.contact, self.relationship.erp_customer, "CCTV", "CCTV"))
        self.assertEqual(self._acknowledgement(pending.name).recipient, self.sender)
        communication = frappe.get_doc("Communication", receipt.communication)
        self.assertEqual(communication.sender, self.sender)
        self.assertFalse(communication.cc)
        self.assertFalse(frappe.db.exists("TELECTRO Service Coverage", {"customer": self.relationship.erp_customer}))

    def test_email_authority_forged_headers_and_mismatched_attestation_are_private(self):
        self._start_email_authority()
        self._authority_rule("Service", area="CCTV")
        self._authority_rule("Disclosure", address=self.sender)
        for options in (
            {"authenticated": False, "headers": {
                "Authentication-Results": "forged.example; dmarc=pass header.from=intake.example.invalid",
                "Reply-To": self.sender, "Cc": self.sender,
            }},
            {"identity_matches": False},
            {"authenticated": "other@example.invalid"},
        ):
            with self.subTest(options=options):
                _, pending, _ = self._authorized_message(**options)
                self.assertEqual(pending.processing_state, "Private Review")
                self.assertFalse(pending.promoted_ticket)
                self.assertFalse(frappe.db.exists(INTENT_DOCTYPE, {"pending_intake": pending.name}))
                self.assertFalse(frappe.db.exists(ACK_INTENT, {"pending_intake": pending.name}))

    def test_email_authority_shared_address_and_delegate_require_current_representation(self):
        self._start_email_authority()
        shared = f"{self.key}-shared@intake.example.invalid"
        delegate = f"{self.key}-delegate@intake.example.invalid"
        contact = frappe.get_doc("Contact", self.relationship.contact)
        contact.append("email_ids", {"email_id": shared})
        contact.save()
        self._authority_rule("Shared Sender", address=shared)
        self._authority_rule("Service", area="CCTV")
        _, denied, _ = self._authorized_message(author=delegate)
        self.assertFalse(denied.promoted_ticket)
        self._authority_rule("Delegate", address=delegate)
        self._authority_rule("Disclosure", address=delegate)
        _, represented, _ = self._authorized_message(author=shared)
        self.assertTrue(represented.promoted_ticket)
        self.assertFalse(frappe.db.exists(ACK_INTENT, {"pending_intake": represented.name}))
        _, delegated, _ = self._authorized_message(author=delegate, headers={"Reply-To": shared})
        self.assertTrue(delegated.promoted_ticket)
        self.assertEqual(self._acknowledgement(delegated.name).recipient, delegate)
        self.assertEqual(frappe.db.get_value("HD Ticket", delegated.promoted_ticket, "contact"), self.relationship.contact)

    def test_email_authority_wrong_customer_ambiguous_contacts_and_wrong_campus_hold(self):
        self._start_email_authority()
        self._authority_rule("Service", area="CCTV")
        first = self._authority_campus("First")
        second = self._authority_campus("Second")
        delegate = f"{self.key}-campus@intake.example.invalid"
        self._authority_rule("Delegate", address=delegate, campus=first.name)
        self._authority_rule("Disclosure", address=delegate, campus=first.name)
        cases = (
            {"submitted": body(customer="An unrelated organisation")},
            {"author": delegate, "submitted": body(customer=self.relationship.customer_labels[0],
                                                   location=second.location_name)},
        )
        for options in cases:
            _, pending, _ = self._authorized_message(**options)
            self.assertEqual(pending.processing_state, "Private Review")
            self.assertFalse(frappe.db.exists(INTENT_DOCTYPE, {"pending_intake": pending.name}))
        _, allowed, _ = self._authorized_message(author=delegate, submitted=body(
            customer=self.relationship.customer_labels[0], location=first.location_name,
        ))
        self.assertEqual(frappe.db.get_value("HD Ticket", allowed.promoted_ticket, "custom_site_group"), first.name)
        duplicate = frappe.get_doc({
            "doctype": "Contact", "first_name": f"Ambiguous {self.key}",
            "links": [{"link_doctype": "Customer", "link_name": self.relationship.erp_customer}],
            "email_ids": [{"email_id": self.sender, "is_primary": 1}],
        }).insert()
        self.fixture_documents.insert(0, (duplicate.doctype, duplicate.name))
        self.commit()
        _, ambiguous, _ = self._authorized_message()
        self.assertEqual(ambiguous.processing_state, "Private Review")
        self.assertFalse(ambiguous.promoted_ticket)
        self.assertIn("customer_relationship_ambiguous", ambiguous.validation_payload)

    def test_email_authority_service_denial_conflict_and_campus_precedence(self):
        self._start_email_authority()
        _, absent, _ = self._authorized_message()
        self.assertEqual(absent.processing_state, "Private Review")
        self.assertIn("service_entitlement_unresolved", absent.validation_payload)
        self._authority_rule("Service", area="CCTV", decision="Deny")
        _, denied, _ = self._authorized_message()
        self.assertIn("service_entitlement_denied", denied.validation_payload)
        self._authority_rule("Service", area="CCTV")
        _, conflict, _ = self._authorized_message()
        self.assertIn("service_entitlement_conflicting", conflict.validation_payload)
        campus = self._authority_campus("Exception")
        self._authority_rule("Service", area="CCTV", campus=campus.name)
        _, allowed, _ = self._authorized_message(submitted=body(
            customer=self.relationship.customer_labels[0], location=campus.location_name,
        ))
        self.assertTrue(allowed.promoted_ticket)

    def test_email_authority_general_support_and_specialized_data_request(self):
        self._start_email_authority()
        unknown = body(customer=self.relationship.customer_labels[0], service_area="6 - Not sure")
        _, no_support, _ = self._authorized_message(submitted=unknown)
        self.assertFalse(no_support.promoted_ticket)
        self._authority_rule("General Support")
        _, ready, _ = self._authorized_message(submitted=unknown)
        ticket = frappe.get_doc("HD Ticket", ready.promoted_ticket)
        self.assertEqual((ticket.agent_group, ticket.custom_service_area or "", ticket.custom_contextual_assignment_hold),
                         ("Helpdesk Team", "", 1))
        self.assertFalse(frappe.db.exists("ToDo", {"reference_type": "HD Ticket", "reference_name": ticket.name}))
        _, denied, _ = self._authorized_message()
        self.assertFalse(denied.promoted_ticket)
        _, protected, _ = self._authorized_message(submitted=body(
            customer=self.relationship.customer_labels[0], service_area="5", request_type="Service Request",
        ))
        self.assertEqual(protected.processing_state, "Specialized Workflow")
        self.assertFalse(protected.promoted_ticket)
        self.assertFalse(frappe.db.exists(INTENT_DOCTYPE, {"pending_intake": protected.name}))

        # Classification still needs the area's actual entitlement and an owned Campus.
        def destination(campus):
            proposed = frappe.get_doc("HD Ticket", ticket.name)
            proposed.custom_site_group = campus
            route = ("CCTV", proposed.agent_group, proposed.custom_site_group)
            with _classification_preflight(ticket, ready.name, route, document=proposed):
                current = frappe.get_doc("HD Ticket", ticket.name, for_update=True)
                return eligible_destination(proposed, "CCTV", "fictional@example.invalid", previous=current)

        with patch("telephony.managed_ticket_classification.technician_eligible", return_value=True):
            self.assertIsNone(destination(None))
            self._authority_rule("Service", area="CCTV")
            campus = self._authority_campus("Classification")
            self.assertIsNone(destination("Pilot Sites"))
            frappe.db.rollback()
            self.assertEqual(destination(campus.name), "CCTV")

    def test_email_authority_representation_revoked_between_submission_and_promotion(self):
        self._start_email_authority()
        delegate = f"{self.key}-revoked@intake.example.invalid"
        grant = self._authority_rule("Delegate", address=delegate)
        self._authority_rule("Disclosure", address=delegate)
        self._authority_rule("Service", area="CCTV")
        mid, pending, receipt = self._authorized_message(author=delegate, submitted=body(
            customer=self.relationship.customer_labels[0], business_impact="",
        ))
        self.assertEqual(pending.processing_state, "Awaiting Clarification")
        old_payload = pending.validation_payload
        grant.decision = "Deny"
        grant.save()
        self.commit()
        _, rejected, _ = self._authorized_message(author=delegate, reply_to=mid, submitted="Business Impact: Floor closed.")
        self.assertNotEqual(rejected.name, pending.name)
        self.assertEqual(rejected.processing_state, "Private Review")
        self.assertEqual(pending.reload().validation_payload, old_payload)
        self.assertFalse(pending.promoted_ticket)
        self.assertFalse(frappe.db.exists(ACK_INTENT, {"pending_intake": pending.name}))

        # Re-delivery of the already committed original keeps its receipt.
        original_uid = 1
        raw = self.authority_server.messages[original_uid]
        replay_uid = self.counter + 1
        identity = imap_capture.TransportIdentity(self.account.name, self.authority_server.folder, 42, replay_uid)
        fingerprint = sha256(raw).hexdigest()
        self.authority_evidence[(identity, fingerprint)] = SenderAuthentication(identity, fingerprint, delegate)
        self.authority_server.messages[replay_uid] = raw
        with delivery_containment(), patch.object(frappe.db, "commit", side_effect=self.commit):
            self.account.receive()
        self.assertEqual(imap_capture.load(identity.key).receipt, receipt.name)
        self.assertEqual(pending.reload().validation_payload, old_payload)

    def test_email_authority_reply_rechecks_entitlement_and_disclosure(self):
        self._start_email_authority()
        service = self._authority_rule("Service", area="CCTV")
        disclosure = self._authority_rule("Disclosure", address=self.sender)
        mid, initial, _ = self._authorized_message(submitted=body(
            customer=self.relationship.customer_labels[0], business_impact="",
        ))
        self.assertEqual(initial.processing_state, "Awaiting Clarification")
        service.decision = "Deny"
        service.save()
        disclosure.decision = "Deny"
        disclosure.save()
        self.commit()
        _, held, _ = self._authorized_message(reply_to=mid, submitted="Business Impact: Floor closed.")
        self.assertEqual(held.name, initial.name)
        self.assertEqual(held.processing_state, "Private Review")
        self.assertFalse(held.promoted_ticket)
        self.assertFalse(frappe.db.exists(ACK_INTENT, {"pending_intake": held.name}))

        service.decision = "Allow"
        service.save()
        self.commit()
        _, allowed, _ = self._authorized_message(headers={"Reply-To": "unverified@example.invalid"})
        self.assertTrue(allowed.promoted_ticket)
        self.assertFalse(frappe.db.exists(ACK_INTENT, {"pending_intake": allowed.name}))

    def test_email_authority_current_locked_read_sees_revocation_through_stale_snapshot(self):
        self._start_email_authority()
        delegate = f"{self.key}-snapshot@intake.example.invalid"
        grant = self._authority_rule("Delegate", address=delegate)
        site = frappe.local.site
        self.assertEqual(frappe.db.get_value(RULE, grant.name, "decision"), "Allow")

        def revoke():
            frappe.init(site=site, sites_path=".")
            frappe.connect()
            try:
                current = frappe.get_doc(RULE, grant.name)
                current.decision = "Deny"
                current.save()
                frappe.db.commit()
            finally:
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(revoke).result(timeout=15)
        self.assertEqual(frappe.db.get_value(RULE, grant.name, "decision"), "Allow")
        with _authority_root():
            self.assertFalse(current_authority(delegate).relationship)
        frappe.db.rollback()

    def test_email_authority_authorized_partial_promotes_and_reply_uses_current_grant(self):
        self._start_email_authority()
        delegate = f"{self.key}-reply@intake.example.invalid"
        grant = self._authority_rule("Delegate", address=delegate)
        self._authority_rule("Disclosure", address=delegate)
        self._authority_rule("Service", area="CCTV")
        mid, pending, _ = self._authorized_message(author=delegate, submitted=body(
            customer=self.relationship.customer_labels[0], business_impact="",
        ))
        reply_id, promoted, receipt = self._authorized_message(
            author=delegate, reply_to=mid, submitted="Business Impact: Warehouse floor closed.",
        )
        self.assertEqual(promoted.name, pending.name)
        self.assertEqual(receipt.disposition, "Authorized Reply")
        self.assertEqual(promoted.processing_state, "Promoted")
        self.assertEqual(self._acknowledgement(promoted.name).recipient, delegate)
        _, _, follow = self._authorized_message(author=delegate, reply_to=reply_id, submitted="Restore camera service.")
        self.assertEqual(follow.disposition, "Authorized Ticket Reply")
        self.assertEqual(frappe.db.get_value("Communication", follow.communication, "reference_name"),
                         str(promoted.promoted_ticket))
        grant.decision = "Deny"
        grant.save()
        self.commit()
        _, isolated, denied = self._authorized_message(author=delegate, reply_to=reply_id, submitted="Follow up.")
        self.assertNotEqual(isolated.name, promoted.name)
        self.assertEqual(denied.disposition, "Private Evidence")

    def test_email_authority_private_permissions(self):
        self._start_email_authority()
        rule = self._authority_rule("Service", area="CCTV")
        # These roles receive no permission entry on the authority DocType.
        roles = {row.role for row in frappe.get_meta(RULE).permissions}
        self.assertEqual(roles, {"System Manager"})
        frappe.set_user("Guest")
        try:
            self.assertFalse(frappe.has_permission(RULE, doc=rule, ptype="read"))
            self.assertFalse(frappe.has_permission(RULE, doc=rule, ptype="write"))
        finally:
            frappe.set_user("Administrator")

    def _start_delivery(self):
        self._start_email_authority()
        self._authority_rule("Service", area="CCTV")
        self.disclosure = self._authority_rule("Disclosure", address=self.sender)
        self.transmissions = []
        self.wire_outcome = "Accepted"

        def transmit(sender, recipient, wire):
            msg = BytesParser(policy=policy.default).parsebytes(wire)
            self.transmissions.append((sender, recipient, wire))
            if self.wire_outcome == "Exception":
                raise ConnectionError("Synthetic connection loss")
            return delivery.TransportResult(self.wire_outcome, message_id(str(msg["Message-ID"])), sha256(wire).hexdigest())

        self.dispatch = delivery.SyntheticDelivery(
            (self.account.name, self.authority_server.folder), "support@example.invalid", "replies@example.invalid", transmit,
        )
        token = delivery.synthetic_delivery.set(self.dispatch)
        self.addCleanup(delivery.synthetic_delivery.reset, token)

    def _make_outbound_intent(self, *, complete=False):
        mid, pending, _ = self._authorized_message(submitted=body(
            customer=self.relationship.customer_labels[0], business_impact="Camera outage." if complete else "",
        ))
        doctype = ACK_INTENT if complete else INTENT_DOCTYPE
        return mid, pending, frappe.get_doc(doctype, {"pending_intake": pending.name})

    def _bind_delivery(self, intent):
        name = delivery.bind_queue(intent.doctype, intent.name)
        self.commit()
        return frappe.get_doc(delivery.DELIVERY, {"queue_name": name})

    def _send_delivery(self, binding, **options):
        with patch.object(frappe.db, "commit", side_effect=self.commit):
            return delivery.deliver(binding.queue_name, **options)

    def test_g1_native_receive_cannot_append_to_existing_managed_ticket(self):
        self._start_delivery()
        _, pending, intent = self._make_outbound_intent(complete=True)
        binding = self._bind_delivery(intent)
        self.assertEqual(self._send_delivery(binding), "Accepted")
        binding.reload()
        before = frappe.db.count("Communication", {
            "reference_doctype": "HD Ticket", "reference_name": pending.promoted_ticket,
        })
        reply_mid, reply = self._mime(reply_to=binding.actual_message_id, body="Unverified native correction.")
        self.account.append("imap_folder", {"folder_name": "Ordinary Replies", "append_to": "HD Ticket"})
        receiving_token = _synthetic_intake.set(None)
        delivery_token = delivery.synthetic_delivery.set(None)
        try:
            mail, = self._fetch(reply)
            with self.assertRaisesRegex(frappe.PermissionError, "requires managed intake"):
                mail.process()
            self.assertEqual(self._received(reply_mid), [])
            self.assertEqual(frappe.db.count("Communication", {
                "reference_doctype": "HD Ticket", "reference_name": pending.promoted_ticket,
            }), before)
            self.assertEqual(binding.reload().state, "Accepted")
            self.assertEqual(binding.actual_message_id, binding.message_id)
            self.assertEqual(binding.actual_fingerprint, binding.mime_fingerprint)
        finally:
            delivery.synthetic_delivery.reset(delivery_token)
            _synthetic_intake.reset(receiving_token)

    def test_g1_independent_scopes_and_persisted_delivery_containment(self):
        self._start_delivery()
        _, pending, clarification = self._make_outbound_intent()
        _, _, acknowledgement = self._make_outbound_intent(complete=True)
        deferred = pending.validation_payload
        correction_mid, raw = self._mime(
            reply_to=frappe.db.get_value("Communication", pending.original_communication, "message_id"),
            body="Business Impact: Synthetic correction.",
        )
        facts = _synthetic_intake.get()
        identity = imap_capture.TransportIdentity(self.account.name, self.authority_server.folder, 42, 77)
        correction = PendingIntakeMail.from_capture(
            raw, self.account, identity, "HD Ticket", replace(facts, uidvalidity=42),
        )
        held = self._bind_delivery(clarification)
        self.wire_outcome = "Failed"
        self.assertEqual(self._send_delivery(held), "Failed")
        self.assertEqual(len(self.transmissions), 1)

        failed_before = held.reload().as_dict()
        receiving_scope = _synthetic_intake.get()
        for receiving_on in (False, True):
            for delivery_on in (False, True):
                with self.subTest(receiving=receiving_on, delivery=delivery_on):
                    receive_token = _synthetic_intake.set(receiving_scope if receiving_on else None)
                    deliver_token = delivery.synthetic_delivery.set(self.dispatch if delivery_on else None)
                    try:
                        with delivery_containment(), patch.object(frappe.db, "commit", side_effect=self.commit):
                            result = self.account.receive_managed_imap(detailed=True)
                        self.assertEqual(result.attempted, 0)
                        if not receiving_on:
                            with self.assertRaisesRegex(frappe.PermissionError, "Structured email intake is disabled"):
                                correction.process()
                            self.assertEqual(self._received(correction_mid), [])
                            self.assertFalse(pending.reload().promoted_ticket)
                            self.assertEqual(pending.validation_payload, deferred)
                        if delivery_on:
                            self.assertEqual(self._bind_delivery(clarification).queue_name, held.queue_name)
                            self.assertEqual(self._send_delivery(held), "Failed")
                        else:
                            for intent in (clarification, acknowledgement):
                                with self.assertRaisesRegex(frappe.PermissionError, "delivery is disabled"):
                                    delivery.bind_queue(intent.doctype, intent.name)
                            with self.assertRaisesRegex(frappe.PermissionError, "delivery is disabled"):
                                self._send_delivery(held, retry_definite=True)
                            self.assertEqual(held.reload().as_dict(), failed_before)
                            self.assertEqual(pending.reload().validation_payload, deferred)
                        self.assertEqual(len(self.transmissions), 1)
                    finally:
                        delivery.synthetic_delivery.reset(deliver_token)
                        _synthetic_intake.reset(receive_token)

        self.wire_outcome = "Exception"
        self.assertEqual(self._send_delivery(held, retry_definite=True), "Ambiguous")
        interrupted = self._bind_delivery(acknowledgement)
        with patch.object(delivery, "_record_outcome", side_effect=RuntimeError("Synthetic interruption")):
            with self.assertRaisesRegex(RuntimeError, "interruption"):
                self._send_delivery(interrupted)
        snapshots = [binding.reload().as_dict() for binding in (held, interrupted)]
        token = delivery.synthetic_delivery.set(None)
        try:
            for binding, snapshot in zip((held, interrupted), snapshots, strict=True):
                with self.assertRaisesRegex(frappe.PermissionError, "delivery is disabled"):
                    self._send_delivery(binding, retry_definite=True)
                with self.assertRaises(frappe.PermissionError):
                    frappe.get_doc("Email Queue", binding.queue_name).retry_sending()
                send_now(binding.queue_name, force_send=True)
                self.assertEqual(binding.reload().as_dict(), snapshot)
        finally:
            delivery.synthetic_delivery.reset(token)
        self.assertEqual([row.state for row in (held, interrupted)], ["Ambiguous", "In Flight"])
        self.assertEqual(len(self.transmissions), 3)

    def test_controlled_delivery_frozen_native_queue_and_default_off(self):
        self._start_delivery()
        _, pending, intent = self._make_outbound_intent()
        binding = self._bind_delivery(intent)
        self.assertEqual(self._bind_delivery(intent).queue_name, binding.queue_name)
        queue = frappe.get_doc("Email Queue", binding.queue_name)
        self.assertEqual(queue.status, "Error")
        self.assertFalse(queue.communication)
        mime = BytesParser(policy=policy.default).parsebytes(queue.message.encode())
        self.assertEqual(str(mime["Subject"]), intent.rendered_subject)
        self.assertEqual(mime.get_content().replace("\r\n", "\n").rstrip("\n"), intent.rendered_body)
        self.assertEqual(str(mime["To"]), self.sender)
        self.assertFalse(mime["Cc"])
        self.assertFalse(mime["Bcc"])
        self.assertFalse(list(mime.iter_attachments()))
        self.assertEqual(binding.thread_revision, intent.thread_revision)
        self.assertEqual(binding.pending_intake, pending.name)

        token = delivery.synthetic_delivery.set(None)
        try:
            with self.assertRaises(frappe.PermissionError):
                delivery.deliver(queue.name)
            with self.assertRaises(frappe.PermissionError):
                delivery.bind_queue(intent.doctype, intent.name)
            queue.send(force_send=True)
        finally:
            delivery.synthetic_delivery.reset(token)
        self.assertFalse(self.transmissions)

    def test_controlled_delivery_native_manual_and_worker_paths_cannot_send(self):
        self._start_delivery()
        _, _, intent = self._make_outbound_intent()
        binding = self._bind_delivery(intent)
        queue = frappe.get_doc("Email Queue", binding.queue_name)
        with (
            patch.object(EmailQueue, "send", autospec=True) as ordinary_send,
            patch.object(native_queue, "get_queue", return_value=[frappe._dict(name=queue.name)]),
        ):
            send_now(queue.name, force_send=True)
            queue.send(force_send=True)
            bulk_retry([queue.name])
            native_queue.flush()
            ordinary_send.assert_not_called()
        self.assertEqual(queue.reload().status, "Error")
        for invalid in (
            queue.retry_sending,
            lambda: queue.get_duplicate([self.sender]),
            lambda: queue.db_set("status", "Not Sent"),
            lambda: frappe.delete_doc("Email Queue", queue.name),
        ):
            with self.assertRaises(frappe.PermissionError):
                invalid()
        frappe.db.rollback()
        self.assertFalse(self.transmissions)

        ordinary = frappe.new_doc("Email Queue")
        with patch.object(EmailQueue, "send", autospec=True) as native:
            ordinary.send(force_send=True)
            native.assert_called_once_with(ordinary, smtp_server_instance=None, force_send=True)

    def test_controlled_delivery_concurrent_binding_and_workers(self):
        self._start_delivery()
        _, _, intent = self._make_outbound_intent()
        site = frappe.local.site
        scope = self.dispatch

        def independent(start, function):
            frappe.init(site=site, sites_path=".")
            frappe.connect()
            token = delivery.synthetic_delivery.set(scope)
            try:
                start.wait(timeout=10)
                value = function()
                frappe.db.commit()
                return value
            finally:
                delivery.synthetic_delivery.reset(token)
                frappe.destroy()

        def race(function):
            start = Barrier(2)
            with ThreadPoolExecutor(max_workers=2) as pool:
                return [future.result(timeout=20) for future in
                        [pool.submit(independent, start, function) for _ in range(2)]]

        queues = race(lambda: delivery.bind_queue(intent.doctype, intent.name))
        self.assertEqual(queues[0], queues[1])
        frappe.db.rollback()
        self.assertEqual(frappe.db.count(delivery.DELIVERY, {"intent_name": intent.name}), 1)
        result = race(lambda: delivery.deliver(queues[0]))
        self.assertTrue(all(state in {"Accepted", "In Flight"} for state in result))
        self.assertEqual(len(self.transmissions), 1)
        frappe.db.rollback()
        self.assertEqual(frappe.db.get_value(delivery.DELIVERY, {"queue_name": queues[0]}, "attempt_count"), 1)

    def test_controlled_delivery_definite_failure_and_ambiguity(self):
        self._start_delivery()
        _, _, intent = self._make_outbound_intent()
        binding = self._bind_delivery(intent)
        self.wire_outcome = "Failed"
        self.assertEqual(self._send_delivery(binding), "Failed")
        self.assertEqual(self._send_delivery(binding), "Failed")
        self.assertEqual(len(self.transmissions), 1)
        self.wire_outcome = "Exception"
        self.assertEqual(self._send_delivery(binding, retry_definite=True), "Ambiguous")
        self.assertEqual(self._send_delivery(binding, retry_definite=True), "Ambiguous")
        self.assertEqual(len(self.transmissions), 2)
        binding.reload()
        self.assertFalse(binding.actual_message_id)
        self.assertFalse(binding.communication)
        self.assertEqual(binding.attempt_count, 2)

    def test_controlled_delivery_after_acceptance_recording_crash_is_held(self):
        self._start_delivery()
        _, _, intent = self._make_outbound_intent()
        binding = self._bind_delivery(intent)
        with patch.object(delivery, "_record_outcome", side_effect=RuntimeError("Synthetic worker interruption")):
            with self.assertRaisesRegex(RuntimeError, "interruption"):
                self._send_delivery(binding)
        self.assertEqual(binding.reload().state, "In Flight")
        self.assertFalse(binding.communication)
        self.assertEqual(self._send_delivery(binding, retry_definite=True), "In Flight")
        self.assertEqual(len(self.transmissions), 1)
        _, reply, _ = self._authorized_message(reply_to=binding.message_id, submitted="Business Impact: Camera outage.")
        self.assertEqual(reply.processing_state, "Private Review")

    def test_controlled_delivery_linearizes_before_transport_and_later_revocation(self):
        self._start_delivery()
        _, _, intent = self._make_outbound_intent()
        binding = self._bind_delivery(intent)
        site = frappe.local.site
        transmit = self.dispatch.transmit

        def revoke():
            frappe.init(site=site, sites_path=".")
            frappe.connect()
            try:
                durable = frappe.db.get_value(delivery.DELIVERY, binding.name, ["state", "attempt_token"], as_dict=True)
                self.assertEqual(durable.state, "In Flight")
                self.assertTrue(durable.attempt_token)
                rule = frappe.get_doc(RULE, self.disclosure.name)
                rule.decision = "Deny"
                rule.save()
                frappe.db.commit()
            finally:
                frappe.destroy()

        def after_authorization(*args):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(revoke).result(timeout=10)
            return transmit(*args)

        token = delivery.synthetic_delivery.set(replace(self.dispatch, transmit=after_authorization))
        try:
            self.assertEqual(self._send_delivery(binding), "Accepted")
        finally:
            delivery.synthetic_delivery.reset(token)
        self.assertEqual(self._send_delivery(binding, retry_definite=True), "Accepted")
        self.assertEqual(len(self.transmissions), 1)

    def test_controlled_delivery_queue_and_attempt_evidence_are_private(self):
        self._start_delivery()
        _, _, intent = self._make_outbound_intent()
        binding = self._bind_delivery(intent)
        queue = frappe.get_doc("Email Queue", binding.queue_name)
        frappe.set_user("Guest")
        try:
            self.assertFalse(frappe.has_permission(delivery.DELIVERY, doc=binding, ptype="read"))
            self.assertFalse(frappe.has_permission("Email Queue", doc=queue, ptype="read"))
        finally:
            frappe.set_user("Administrator")
        with self.assertRaises(frappe.PermissionError):
            binding.db_set("state", "Accepted")
        frappe.db.rollback()

        # Exercise housekeeping on aged fixture records and roll it back.
        ordinary = EmailQueue.new({"recipients": [self.sender], "status": "Error"}, ignore_permissions=True)
        for name in (queue.name, ordinary.name):
            frappe.db.set_value("Email Queue", name, "modified", "1970-01-01", update_modified=False)
            frappe.db.set_value("Email Queue Recipient", {"parent": name}, "modified", "1970-01-01",
                                update_modified=False)
        try:
            queue.clear_old_logs(days=20000)
            self.assertTrue(frappe.db.exists("Email Queue", queue.name))
            self.assertTrue(frappe.db.exists("Email Queue Recipient", {"parent": queue.name}))
            self.assertFalse(frappe.db.exists("Email Queue", ordinary.name))
            self.assertFalse(frappe.db.exists("Email Queue Recipient", {"parent": ordinary.name}))
        finally:
            frappe.db.rollback()

    def test_controlled_delivery_revocation_and_supersession_block_after_binding(self):
        self._start_delivery()
        mid, original, intent = self._make_outbound_intent()
        binding = self._bind_delivery(intent)
        self.disclosure.decision = "Deny"
        self.disclosure.save()
        self.commit()
        with self.assertRaises(frappe.PermissionError):
            self._send_delivery(binding)
        self.disclosure.decision = "Allow"
        self.disclosure.save()
        self.commit()
        _, promoted, _ = self._authorized_message(reply_to=mid, submitted="Business Impact: Camera outage.")
        self.assertEqual(promoted.name, original.name)
        self.assertTrue(promoted.promoted_ticket)
        self.assertEqual(intent.reload().status, "Superseded")
        with self.assertRaises(frappe.PermissionError):
            self._send_delivery(binding)
        self.assertFalse(self.transmissions)

    def test_controlled_delivery_holds_conflicting_transport_identity(self):
        self._start_delivery()
        _, pending, intent = self._make_outbound_intent()
        binding = self._bind_delivery(intent)
        transmit = self.dispatch.transmit

        def wrong_identity(*args):
            actual = transmit(*args)
            return replace(actual, message_id="another@example.invalid")

        token = delivery.synthetic_delivery.set(replace(self.dispatch, transmit=wrong_identity))
        try:
            self.assertEqual(self._send_delivery(binding), "Ambiguous")
        finally:
            delivery.synthetic_delivery.reset(token)
        self.assertFalse(binding.reload().actual_message_id)
        self.assertFalse(binding.communication)
        _, isolated, receipt = self._authorized_message(reply_to=binding.message_id, submitted="Business Impact: Outage.")
        self.assertNotEqual(isolated.name, pending.name)
        self.assertEqual(receipt.disposition, "Private Evidence")

    def test_confirmed_anchor_contains_wrong_campus_and_unauthorized_delegate(self):
        self._start_delivery()
        first = self._authority_campus("First")
        second = self._authority_campus("Second")
        address = f"{self.key}-scope@intake.example.invalid"
        self._authority_rule("Delegate", address=address, campus=first.name)
        self._authority_rule("Disclosure", address=address, campus=first.name)
        _, pending, _ = self._authorized_message(author=address, submitted=body(
            customer=self.relationship.customer_labels[0], location=first.location_name,
        ))
        self.assertEqual(pending.processing_state, "Promoted")
        self.assertEqual(json.loads(pending.validation_payload)["established_authority"]["campus"], first.name)
        binding = self._bind_delivery(self._acknowledgement(pending.name))
        self.assertEqual(self._send_delivery(binding), "Accepted")

        _, _, denied = self._authorized_message(
            author=self.sender, reply_to=binding.message_id, submitted="I can see the original request.",
        )
        self.assertEqual(denied.disposition, "Private Evidence")

        # The same recipient remains authenticated but lacks authority for
        # a Ticket whose Campus moved after acknowledgement.
        frappe.db.set_value("HD Ticket", pending.promoted_ticket, "custom_site_group", second.name)
        self.commit()
        _, isolated, denied = self._authorized_message(
            author=address, reply_to=binding.message_id, submitted="I can see the original request.",
        )
        self.assertNotEqual(isolated.name, pending.name)
        self.assertEqual(denied.disposition, "Private Evidence")

    def test_confirmed_reply_clarifies_once_then_joins_acknowledged_ticket(self):
        self._start_delivery()
        _, original, intent = self._make_outbound_intent()
        clarification = self._bind_delivery(intent)
        self.assertEqual(self._send_delivery(clarification), "Accepted")
        self.assertEqual(self._send_delivery(clarification), "Accepted")
        self.assertEqual(len(self.transmissions), 1)
        clarification.reload()
        wire = self.transmissions[0][2]
        actual = message_id(str(BytesParser(policy=policy.default).parsebytes(wire)["Message-ID"]))
        self.assertEqual((clarification.actual_message_id, clarification.actual_fingerprint), (actual, sha256(wire).hexdigest()))
        self.assertEqual(frappe.db.get_value("Communication", clarification.communication, "reference_name"), original.name)

        _, promoted, receipt = self._authorized_message(reply_to=actual, submitted="Business Impact: Camera outage.")
        self.assertEqual(promoted.name, original.name)
        ticket = str(promoted.promoted_ticket)
        self.assertEqual(self._ticket_names(), [ticket])
        self.assertEqual(intent.reload().status, "Superseded")
        self.assertEqual(receipt.disposition, "Authorized Reply")
        acknowledgement = self._bind_delivery(self._acknowledgement(promoted.name))
        self.assertEqual(self._send_delivery(acknowledgement), "Accepted")
        acknowledgement.reload()
        sent = frappe.get_doc("Communication", acknowledgement.communication)
        self.assertEqual((sent.reference_doctype, sent.reference_name, sent.custom_telectro_audience),
                         ("HD Ticket", ticket, "Customer"))
        _, joined, response = self._authorized_message(
            reply_to=acknowledgement.actual_message_id, submitted="Thank you.", subject=f"Re: {sent.subject}",
        )
        self.assertEqual(joined.name, original.name)
        self.assertEqual(response.disposition, "Authorized Ticket Reply")
        self.assertEqual(frappe.db.get_value("Communication", response.communication, "reference_name"), ticket)
        self.assertEqual(self._ticket_names(), [ticket])

        old_uid = self.counter
        uid = old_uid + 1
        raw = self.authority_server.messages[old_uid]
        identity = imap_capture.TransportIdentity(self.account.name, self.authority_server.folder, 42, uid)
        digest = sha256(raw).hexdigest()
        self.authority_evidence[(identity, digest)] = SenderAuthentication(identity, digest, self.sender)
        self.authority_server.messages[uid] = raw
        with delivery_containment(), patch.object(frappe.db, "commit", side_effect=self.commit):
            self.account.receive()
        self.assertEqual(imap_capture.load(identity.key).receipt, response.name)
        self.assertEqual(self._ticket_names(), [ticket])

    def test_unconfirmed_outbound_anchor_and_unauthorized_reply_are_private(self):
        self._start_delivery()
        _, pending, intent = self._make_outbound_intent()
        binding = self._bind_delivery(intent)
        for state in ("Queued", "Failed", "Ambiguous"):
            if state != "Queued":
                self.wire_outcome = state
                self.assertEqual(self._send_delivery(binding, retry_definite=True), state)
            _, isolated, receipt = self._authorized_message(reply_to=binding.message_id, submitted="Business Impact: Outage.")
            self.assertNotEqual(isolated.name, pending.name)
            self.assertEqual(receipt.disposition, "Private Evidence")

        _, promoted, _ = self._make_outbound_intent(complete=True)
        ack = self._bind_delivery(self._acknowledgement(promoted.name))
        self.wire_outcome = "Accepted"
        self.assertEqual(self._send_delivery(ack), "Accepted")
        _, _, denied = self._authorized_message(reply_to=ack.message_id, authenticated=False, submitted="Hello.")
        self.assertEqual(denied.disposition, "Private Evidence")
        _, _, conflict = self._authorized_message(reply_to=ack.message_id, submitted="Hello.",
                                                   headers={"References": f"<{binding.message_id}>"})
        self.assertEqual(conflict.disposition, "Private Evidence")
        _, _, wrong = self._authorized_message(reply_to=ack.message_id, author="unrelated@example.invalid", submitted="Hello.")
        self.assertEqual(wrong.disposition, "Private Evidence")
        self.disclosure.decision = "Deny"
        self.disclosure.save()
        self.commit()
        _, _, revoked = self._authorized_message(reply_to=ack.message_id, submitted="Hello.")
        self.assertEqual(revoked.disposition, "Private Evidence")

    def test_initial_acknowledgement_exact_frozen_payload_and_replay(self):
        _, raw = self._message(headers={"Reply-To": "unverified@example.invalid", "Cc": "cc@example.invalid"})
        before = self._managed_counts()
        communication = self._receive(raw)
        pending = frappe.get_doc(PENDING_INTAKE, communication.reference_name)
        intent = self._acknowledgement(pending.name)
        ticket = str(pending.promoted_ticket)
        self.assertEqual(self._ticket_names(), [ticket])
        self.assertEqual(intent.ticket, ticket)
        self.assertEqual(intent.inbound_receipt, frappe.db.get_value(RECEIPT, {"communication": communication.name}))
        self.assertEqual(intent.name, sha256(f"EMAIL-03:{ticket}".encode()).hexdigest())
        self.assertEqual((intent.status, intent.template_version, intent.recipient), ("Held", "EMAIL-03-v1", self.sender))
        self.assertEqual(intent.rendered_subject, f"Telectro Ticket #{ticket} — Request registered")
        self.assertEqual(intent.rendered_body, (
            "Thank you for contacting Telectro.\n\n"
            "Your request has been registered successfully.\n\n"
            f"Ticket reference: #{ticket}\n\n"
            "Request Type: Fault Report\n\n"
            "Your request is available to our technical team for investigation.\n\n"
            "Kind regards,\n\nTelectro Helpdesk"
        ))
        self.assertEqual(self._managed_counts()[2:], before[2:])
        self.assertFalse(frappe.db.exists("File", {"attached_to_doctype": ACK_INTENT, "attached_to_name": intent.name}))
        args = (ticket, pending.name, intent.inbound_receipt)
        self.assertEqual(capture_acknowledgement(*args, self.sender, "Faults"), intent.name)
        for recipient, kind in (("wrong@example.invalid", "Faults"), (self.sender, "Service Request")):
            with self.assertRaisesRegex(ValueError, "conflicting identity or content"):
                capture_acknowledgement(*args, recipient, kind)
        with patch.object(structured_email_intake, "capture_acknowledgement", side_effect=AssertionError("rerender")):
            self.assertEqual(self._receive(raw).name, communication.name)
        frozen_body = intent.rendered_body
        intent.rendered_body = "Changed"
        with self.assertRaisesRegex(frappe.PermissionError, "immutable"):
            intent.save(ignore_permissions=True)
        self.assertEqual(intent.reload().rendered_body, frozen_body)
        with self.assertRaisesRegex(frappe.PermissionError, "immutable"):
            intent.db_set("recipient", "wrong@example.invalid")
        self.assertEqual(intent.reload().recipient, self.sender)

    def test_acknowledgement_service_request_label(self):
        _, raw = self._mime(body=body(customer=self.relationship.customer_labels[0], request_type="Service Request"))
        communication = self._receive(raw)
        intent = self._acknowledgement(communication.reference_name)
        self.assertIn("Request Type: Service Request", intent.rendered_body)

    def test_ineligible_disclosure_preserves_registration(self):
        facts = _synthetic_intake.get()
        for grant in (None, ("someone@example.invalid", *facts.acknowledgement_authority[1:]),
                      (self.sender, self.relationship.hd_customer, "Wrong ERP Customer")):
            with self.subTest(grant=grant):
                token = _synthetic_intake.set(replace(facts, acknowledgement_authority=grant))
                try:
                    _, raw = self._message(headers={"Reply-To": "someone@example.invalid"})
                    communication = self._receive(raw)
                finally:
                    _synthetic_intake.reset(token)
                pending = frappe.get_doc(PENDING_INTAKE, communication.reference_name)
                self.assertTrue(frappe.db.exists("HD Ticket", pending.promoted_ticket))
                self.assertFalse(frappe.db.exists(ACK_INTENT, {"pending_intake": pending.name}))

    def test_ineligible_mail_exclusions_and_ordinary_native_acknowledgement(self):
        before = frappe.db.count(ACK_INTENT)
        for headers, subject in (
            ({"Auto-Submitted": "auto-replied"}, None), ({"Return-Path": "<>"}, None),
            ({"List-Id": "list.example.invalid"}, None), ({"Precedence": "bulk"}, None),
            ({"X-Auto-Generated": "fixture"}, None), ({}, "Re: EMAIL-02 | Please clarify your submission"),
            ({}, "Fwd: Telectro Ticket #1234 — Request registered"),
        ):
            with self.subTest(headers=headers, subject=subject):
                _, raw = self._message(headers=headers, subject=subject)
                self._receive(raw)
                self.assertEqual(frappe.db.count(ACK_INTENT), before)

        _, raw = self._message()
        report = BytesParser(policy=policy.default).parsebytes(raw)
        report.set_type("multipart/report")
        self._receive(report.as_bytes())
        self.assertEqual(frappe.db.count(ACK_INTENT), before)

        facts = _synthetic_intake.get()
        no_reply = f"no-reply@{self.key}.example.invalid"
        token = _synthetic_intake.set(replace(
            facts, sender=VerifiedSender(no_reply, (self.relationship,)),
            acknowledgement_authority=(no_reply, *facts.acknowledgement_authority[1:]),
        ))
        try:
            _, raw = self._message(author=no_reply)
            pending = frappe.get_doc(PENDING_INTAKE, self._receive(raw).reference_name)
            self.assertTrue(pending.promoted_ticket)
            self.assertFalse(frappe.db.exists(ACK_INTENT, {"pending_intake": pending.name}))
        finally:
            _synthetic_intake.reset(token)

        for scenario, options in (
            (facts, {"complete": False}),
            (replace(facts, sender=None), {}),
            (replace(facts, entitlements=(ServiceEntitlement(self.relationship.erp_customer, "CCTV", False),)), {}),
        ):
            token = _synthetic_intake.set(scenario)
            try:
                _, raw = self._message(**options)
                pending = frappe.get_doc(PENDING_INTAKE, self._receive(raw).reference_name)
                self.assertFalse(pending.promoted_ticket)
            finally:
                _synthetic_intake.reset(token)
            self.assertEqual(frappe.db.count(ACK_INTENT), before)

        for area, state in (("5", "Specialized Workflow"), ("Other", "Outside Pilot")):
            _, raw = self._mime(body=body(
                customer=self.relationship.customer_labels[0], request_type="Service Request", service_area=area,
            ))
            pending = frappe.get_doc(PENDING_INTAKE, self._receive(raw).reference_name)
            self.assertEqual(pending.processing_state, state)
            self.assertFalse(pending.promoted_ticket)
            self.assertEqual(frappe.db.count(ACK_INTENT), before)

        # Both managed-scope fall-through and default-off mail must use native
        # acknowledgement. Observe Helpdesk's call at its mail boundary.
        with self._native_acknowledgement_enabled(), patch.object(frappe, "sendmail") as native_send:
            _, ordinary = self._mime(subject=f"Outside template {self.key}", body="Ordinary email.")
            ordinary_communication = self._receive(ordinary)
            self.assertEqual(ordinary_communication.reference_doctype, "HD Ticket")
            token = _synthetic_intake.set(None)
            try:
                _, default_off = self._message(subject=f"Default-off structured email {self.key}")
                mail, = self._fetch(default_off)
                default_off_communication = mail.process()
                self.assertEqual(default_off_communication.reference_doctype, "HD Ticket")
                self.assertNotEqual(default_off_communication.reference_name, ordinary_communication.reference_name)
            finally:
                _synthetic_intake.reset(token)
        acknowledgements = [
            call.kwargs for call in native_send.call_args_list
            if call.kwargs.get("email_headers", {}).get("X-Auto-Generated") == "hd-acknowledgement"
        ]
        self.assertEqual(len(acknowledgements), 2)
        self.assertTrue(all(item["recipients"] == [self.sender] for item in acknowledgements))
        self.assertEqual(frappe.db.count(ACK_INTENT), before)

    def test_authorized_delegate_correction_acknowledges_only_delegate(self):
        original_id, raw = self._message(complete=False)
        original = self._receive(raw)
        facts = _synthetic_intake.get()
        delegate = f"delegate-{self.key}@example.invalid"
        token = _synthetic_intake.set(replace(
            facts, sender=VerifiedSender(delegate, (self.relationship,), authorized_contact=self.relationship.contact),
            acknowledgement_authority=(delegate, *facts.acknowledgement_authority[1:]),
        ))
        try:
            _, denied = self._mime(reply_to=original_id, author="unverified@example.invalid",
                                   body="Business Impact: Unverified correction.")
            self.assertNotEqual(self._receive(denied).reference_name, original.reference_name)
            _, raw = self._mime(reply_to=original_id, author=delegate, body="Business Impact: Cameras unavailable.",
                                headers={"Reply-To": self.sender})
            correction = self._receive(raw)
        finally:
            _synthetic_intake.reset(token)
        self.assertEqual(correction.reference_name, original.reference_name)
        intent = self._acknowledgement(original.reference_name)
        self.assertEqual(intent.recipient, delegate)
        self.assertEqual(intent.inbound_receipt, frappe.db.get_value(RECEIPT, {"communication": correction.name}))
        self.assertFalse(frappe.db.exists(ACK_INTENT, {"pending_intake": original.reference_name, "recipient": self.sender}))

    def test_actual_first_write_true_pool_native_acknowledgement_and_unique_link(self):
        assignment_policy = frappe.get_doc({
            "doctype": "TELECTRO Assignment Policy", "enabled": 1,
            "coverage_scope": "Customer", "customer": self.relationship.erp_customer,
            "service_area": "CCTV", "assignment_mode": "Round Robin",
        }).insert()
        self.fixture_documents.insert(0, (assignment_policy.doctype, assignment_policy.name))
        rule = frappe.db.get_value("HD Team", "CCTV", "assignment_rule")
        cursor = frappe.db.get_value("Assignment Rule", rule, "last_user")
        first_writes = []
        fields = ["agent_group", "custom_service_area", "custom_intake_method",
                  "custom_contextual_assignment_hold", "_assign"]
        controller = get_controller("HD Ticket")
        insert = controller.db_insert

        def capture_first_write(ticket, *args, **kwargs):
            result = insert(ticket, *args, **kwargs)
            first_writes.append(tuple(frappe.db.get_value(
                "HD Ticket", ticket.name, fields,
            )))
            return result

        _, raw = self._message()
        with (
            self._native_acknowledgement_enabled(),
            patch.object(controller, "db_insert", capture_first_write),
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 1}),
        ):
            communication = self._receive(raw)
            name = frappe.db.get_value(PENDING_INTAKE, communication.reference_name, "promoted_ticket")
            self.assertEqual(frappe.db.count("TELECTRO Ticket Assignment History", {"ticket": name}), 0)
        pending = frappe.get_doc(PENDING_INTAKE, communication.reference_name)
        self.assertEqual(pending.processing_state, "Promoted")
        self.assertEqual(len(first_writes), 1)
        self.assertEqual(first_writes[0][:4], ("CCTV", "CCTV", "Email", 1))
        self.assertIn(first_writes[0][4], (None, "", "[]"))
        ticket = frappe.get_doc("HD Ticket", pending.promoted_ticket)
        self.assertEqual(ticket.custom_customer, self.relationship.erp_customer)
        self.assertEqual(ticket.customer, self.relationship.hd_customer)
        self.assertEqual(ticket.raised_by, self.sender)
        self.assertEqual(ticket.email_account, self.account.name)
        self.assertEqual(ticket.custom_request_source, "Customer")
        self.assertIn(ticket.get("_assign"), (None, "", "[]"))
        self.assertEqual(frappe.db.get_value("Assignment Rule", rule, "last_user"), cursor)
        self.assertFalse(frappe.db.exists("ToDo", {"reference_type": "HD Ticket", "reference_name": ticket.name}))
        self.assertFalse(frappe.db.exists("HD Notification", {"reference_ticket": ticket.name}))
        self.assertFalse(frappe.db.exists("Communication", {"reference_doctype": "HD Ticket", "reference_name": ticket.name}))
        self.assertEqual(frappe.db.get_value(RECEIPT, {"communication": communication.name}, "result_state"), "Promoted")
        self.assertEqual(pending.original_communication, communication.name)
        file, = communication.get_attachments()
        self.assertEqual(frappe.db.get_value("File", file.name, ("attached_to_name", "is_private")), (communication.name, 1))
        first, second = [
            frappe.get_doc({"doctype": PENDING_INTAKE, "email_account": self.account.name}).insert()
            for _ in range(2)
        ]
        with self.assertRaises(frappe.PermissionError):
            first.db_set({"processing_state": "Promoted", "promoted_ticket": ticket.name})
        with self.assertRaises(IntegrityError) as duplicate:
            frappe.db.set_value(PENDING_INTAKE, second.name, "promoted_ticket", ticket.name)
        self.assertEqual(duplicate.exception.args[0], 1062)
        with self.assertRaises(frappe.PermissionError):
            pending.db_set("promoted_ticket", None)

    def test_authorized_correction_promotes_existing_pending(self):
        message_id, raw = self._message(complete=False)
        original = self._receive(raw)
        pending = frappe.get_doc(PENDING_INTAKE, original.reference_name)
        self.assertEqual(pending.processing_state, "Awaiting Clarification")
        _, reply = self._mime(reply_to=message_id, body="Business Impact: Cameras unavailable.")
        correction = self._receive(reply)
        self.assertEqual(correction.reference_name, pending.name)
        self.assertEqual(pending.reload().processing_state, "Promoted")
        self.assertTrue(frappe.db.exists("HD Ticket", pending.promoted_ticket))
        self.assertEqual(self._receive(raw).name, original.name)
        self.assertEqual(frappe.db.get_value(RECEIPT, {"communication": original.name}, "result_state"),
                         "Awaiting Clarification")
        intent = self._acknowledgement(pending.name)
        self.assertEqual(intent.recipient, self.sender)
        self.assertEqual(intent.inbound_receipt, frappe.db.get_value(RECEIPT, {"communication": correction.name}))
        _, follow_up = self._mime(reply_to=message_id, body="More context for the technical team.")
        self.assertEqual(str(self._receive(follow_up).reference_name), intent.ticket)
        self.assertEqual(self._acknowledgement(pending.name).name, intent.name)

    def _cleanup_committed(self):
        # Native teardown still runs its authorization and deletion hooks.
        # The global activity feed is outside this fixture's lifecycle assertions.
        with patch("frappe.model.delete_doc.insert_feed"):
            self._delete_committed_fixture()

    def _delete_committed_fixture(self):
        if not self.fixture_committed:
            return super()._cleanup_committed()
        from telephony.authority_mutations import delete_authority_doc
        from telephony.authority_state import DOCTYPE as AUTHORITY_STATE, _authority_root

        frappe.set_user("Administrator")
        frappe.db.rollback()
        communications = frappe.get_all("Communication", filters={
            "message_id": ["like", f"{self.key}-%"],
        }, fields=["name", "reference_name", "reference_doctype"])
        receipts = frappe.get_all(RECEIPT, filters={
            "communication": ["in", [row.name for row in communications]],
        }, fields=["name", "pending_intake", "communication"]) if communications else []
        pendings = {row.pending_intake for row in receipts} | {
            row.reference_name for row in communications if row.reference_doctype == PENDING_INTAKE
        }
        for binding in frappe.get_all(delivery.DELIVERY, filters={"pending_intake": ["in", list(pendings)]},
                                      fields=["name", "queue_name", "communication"]) if pendings and frappe.db.exists("DocType", delivery.DELIVERY) else ():
            frappe.db.delete(delivery.DELIVERY, {"name": binding.name})
            frappe.db.delete("Email Queue Recipient", {"parent": binding.queue_name})
            frappe.db.delete("Email Queue", {"name": binding.queue_name})
            if binding.communication:
                comm = frappe.get_doc("Communication", binding.communication)
                communications.append(frappe._dict(name=comm.name, reference_name=comm.reference_name))
        tickets = {
            str(name) for name in frappe.get_all("HD Ticket", filters={"raised_by": self.sender}, pluck="name")
        }
        tickets.update(
            str(ticket) for name in pendings
            if (ticket := frappe.db.get_value(PENDING_INTAKE, name, "promoted_ticket"))
        )
        evidence_names = {row.name for row in communications}
        for kind, names in ((PENDING_INTAKE, pendings), ("HD Ticket", tickets)):
            if names:
                for row in frappe.get_all("Communication", filters={
                    "sender": "support@example.invalid", "sent_or_received": "Sent",
                    "reference_doctype": kind, "reference_name": ["in", list(names)],
                }, fields=["name", "reference_name"]):
                    if row.name not in evidence_names:
                        communications.append(row)
        for name in pendings:
            for kind in (ACK_INTENT, INTENT_DOCTYPE):
                for intent in frappe.get_all(kind, filters={"pending_intake": name}, pluck="name"):
                    frappe.delete_doc(kind, intent, ignore_permissions=True, delete_permanently=True)
        for row in receipts:
            frappe.delete_doc(RECEIPT, row.name, ignore_permissions=True, delete_permanently=True)
        for name in pendings:
            frappe.db.set_value(PENDING_INTAKE, name, {"original_communication": None, "promoted_ticket": None})
        for row in communications:
            frappe.db.set_value("Communication", row.name, "in_reply_to", None)
        for row in communications:
            for name in frappe.get_all("File", filters={
                "attached_to_doctype": "Communication", "attached_to_name": row.name,
            }, pluck="name"):
                frappe.delete_doc("File", name, ignore_permissions=True, delete_permanently=True)
            frappe.delete_doc("Communication", row.name, ignore_permissions=True, delete_permanently=True)
            frappe.db.delete("Comment", {"reference_doctype": "Communication", "reference_name": row.name})
            frappe.db.delete("Version", {"ref_doctype": "Communication", "docname": row.name})
        for name in pendings:
            frappe.delete_doc(PENDING_INTAKE, name, ignore_permissions=True, delete_permanently=True)
        for name in tickets:
            history_type = "TELECTRO Ticket Assignment History"
            history = frappe.get_all(history_type, {"ticket": str(name)}, pluck="name")
            if history:
                frappe.db.delete("Version", {"ref_doctype": history_type, "docname": ("in", history)})
            for doctype in (
                "TELECTRO Assignment Capture Receipt", "TELECTRO Ticket Assignment History",
                "TELECTRO Task Notification Intent", "TELECTRO Assignment Handoff Log",
            ):
                frappe.db.delete(doctype, {"ticket": str(name)})
            frappe.db.delete("ToDo", {"reference_type": "HD Ticket", "reference_name": str(name)})
            frappe.delete_doc("HD Ticket", name, ignore_permissions=True, delete_permanently=True)
            frappe.db.delete("Comment", {"reference_doctype": "HD Ticket", "reference_name": str(name)})
            frappe.db.delete("Version", {"ref_doctype": "HD Ticket", "docname": str(name)})
        for name in getattr(self, "fixture_team_members", []):
            frappe.db.delete("HD Team Member", {"name": name})
        for doctype, name in self.fixture_documents:
            if not frappe.db.exists(doctype, name):
                continue
            if doctype == "Employee":
                worker = frappe.db.get_value("Employee", name, "user_id")
                for permission in frappe.get_all("User Permission", filters={"user": worker}, pluck="name"):
                    frappe.delete_doc("User Permission", permission, ignore_permissions=True, delete_permanently=True)
            if doctype == "Location":
                campus = frappe.get_doc(doctype, name)
                self.assertEqual(campus.custom_customer, self.relationship.erp_customer)
                self.assertFalse(campus.lft or campus.rgt)
                self.assertFalse(frappe.db.exists("Location", {"parent_location": name}))
                frappe.db.delete(doctype, {"name": name})
            else:
                delete_authority_doc(doctype, name, ignore_permissions=True, delete_permanently=True)
            frappe.db.delete("Version", {"ref_doctype": doctype, "docname": name})
            if doctype == "User":
                frappe.db.delete("Comment", {"reference_doctype": "User", "reference_name": name})
                frappe.db.delete("Deleted Document", {"deleted_doctype": "Notification Settings", "deleted_name": name})
        with _authority_root():
            # These scopes belong to this UUID's committed synthetic records.
            frappe.db.delete(AUTHORITY_STATE, {"scope_key": ("like", f"%{self.key}%")})
        self.commit()
        self.fixture_committed = False
        for name in pendings:
            self.assertFalse(frappe.db.exists(ACK_INTENT, {"pending_intake": name}))

    def _ticket_names(self):
        names = frappe.get_all("HD Ticket", filters={"raised_by": self.sender}, pluck="name")
        return [str(name) for name in names]

    def _concurrent(self, *messages):
        facts = _synthetic_intake.get()
        barrier = Barrier(len(messages))

        def reserve(delivery):
            barrier.wait(timeout=10)
            return reserve_receipt(delivery)

        def receive(raw):
            frappe.init(site="frontend", force=True)
            frappe.connect()
            frappe.set_user("Administrator")
            token = _synthetic_intake.set(facts)
            try:
                connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
                mail = PendingIntakeMail.from_parsed_mail(InboundMail(raw, self.account, append_to="HD Ticket"))
                mail._intake = facts
                result = mail.process()
                frappe.db.commit()
                return connection, result.name, result.reference_doctype, result.reference_name
            except BaseException:
                frappe.db.rollback()
                raise
            finally:
                _synthetic_intake.reset(token)
                frappe.destroy()

        with (
            patch("telephony.structured_email_intake.reserve_receipt", side_effect=reserve),
            ThreadPoolExecutor(max_workers=len(messages)) as executor,
        ):
            futures = [executor.submit(receive, raw) for raw in messages]
            results = [future.result(timeout=25) for future in futures]
        frappe.db.rollback()
        self.assertEqual(len({result[0] for result in results}), len(messages))
        return [result[1:] for result in results]

    def test_concurrent_initial_delivery_inserts_one_real_ticket_and_preserves_receipt(self):
        self.commit()
        self.fixture_committed = True
        _, raw = self._message()
        first, second = self._concurrent(raw, raw)
        self.assertEqual(first, second)
        communication, doctype, pending = first
        self.assertEqual(self._acknowledgement(pending).inbound_receipt,
                         frappe.db.get_value(RECEIPT, {"communication": communication}))
        self.assertEqual(doctype, PENDING_INTAKE)
        ticket = frappe.db.get_value(PENDING_INTAKE, pending, "promoted_ticket")
        self.assertEqual(self._ticket_names(), [str(ticket)])
        self.assertEqual(frappe.db.count(RECEIPT, {"pending_intake": pending}), 1)
        self.assertEqual(frappe.db.count("File", {"attached_to_doctype": "Communication", "attached_to_name": communication}), 1)
        with self.assertRaisesRegex(frappe.ValidationError, "conflicts with an existing processing receipt"):
            self._receive(raw.replace(b"Warehouse operations are blocked.", b"Changed evidence."))
        self.assertEqual(self._receive(raw).name, communication)


    def _race_receivers(self, messages, second_owner):
        facts = _synthetic_intake.get()
        snapshots = Event()
        winner_committed = Event()
        worker = local()
        observations = {}
        get_doc = frappe.get_doc
        ticket_class = get_controller("HD Ticket")
        native_callback = ticket_class.on_communication_update

        def reserve(delivery):
            observations[worker.index]["reservations"] += 1
            if worker.index == 1 and observations[1]["reservations"] == 1:
                # B already performed the receipt and thread consistent reads.
                snapshots.set()
                self.assertTrue(winner_committed.wait(10))
            return reserve_receipt(delivery)

        def fixture_account(*args, **kwargs):
            doc = get_doc(*args, **kwargs)
            if args == ("Email Account", facts.receiving[0]):
                doc.enable_incoming = 1
                doc.use_imap = 0
                doc.append_to = "HD Ticket"
            return doc

        def fetch(account):
            observations[worker.index]["fetches"] += 1
            mail = PendingIntakeMail.from_parsed_mail(InboundMail(
                messages[worker.index], account, append_to="HD Ticket",
            ))
            mail._intake = facts
            return [mail]

        def run_callback(ticket, communication):
            response = native_callback(ticket, communication)
            observations[worker.index]["callbacks"].append(
                (str(ticket.name), communication.name, ticket.status),
            )
            return response

        def receive(index, owner):
            frappe.init(site="frontend", force=True)
            frappe.connect()
            frappe.set_user("Administrator")
            worker.index = index
            db = frappe.local.db
            isolation = "SELECT @@session.tx_isolation, @@global.tx_isolation"
            observations[index] = {
                "connection": db.sql("SELECT CONNECTION_ID()")[0][0],
                "before": db.sql(isolation)[0],
                "commits": [], "rollbacks": 0, "reservations": 0,
                "callbacks": [], "fetches": 0,
            }
            entry = observations[index]
            commit, rollback = db.commit, db.rollback
            account = fixture_account("Email Account", facts.receiving[0])

            def commit_message():
                if not entry["commits"]:
                    self.assertTrue(frappe.db.exists(RECEIPT, {
                        "event_key": "M:" + InboundMail(messages[index], account).message_id,
                        "result_state": "Promoted",
                    }))
                commit()
                entry["commits"].append(db.sql(isolation)[0])
                if index == 0:
                    winner_committed.set()

            def rollback_message():
                entry["rollbacks"] += 1
                rollback()

            token = _synthetic_intake.set(facts)
            try:
                if index == 0:
                    self.assertTrue(snapshots.wait(10))
                with patch.object(db, "commit", commit_message), patch.object(db, "rollback", rollback_message):
                    if owner == "native":
                        account.receive()
                    else:
                        pull_pilot_inboxes.run()
                entry["after"] = db.sql(isolation)[0]
            finally:
                _synthetic_intake.reset(token)
                rollback()
                frappe.destroy()

        with (
            patch("telephony.structured_email_intake.reserve_receipt", side_effect=reserve),
            patch.object(TelectroEmailAccount, "get_inbound_mails", fetch),
            patch.object(ticket_class, "on_communication_update", run_callback),
            patch.object(frappe, "get_doc", side_effect=fixture_account),
            patch.object(pull_pilot_inboxes, "ACCOUNTS", (facts.receiving[0],)),
            patch.object(pull_pilot_inboxes, "BASE", f"telectro:promotion-test:{self.key}"),
            patch.object(pull_pilot_inboxes, "_set"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            futures = (executor.submit(receive, 0, "native"), executor.submit(receive, 1, second_owner))
            for future in futures:
                future.result(timeout=25)
        frappe.db.rollback()
        return observations

    def _assert_concurrent_corrections(self, second_owner):
        mid, raw = self._message(complete=False)
        original = self._receive(raw)
        self.commit()
        self.fixture_committed = True
        receipts = [
            self._mime(reply_to=mid, body="Business Impact: Cameras unavailable.", attachment=True)
            for _ in range(2)
        ]
        observations = self._race_receivers([raw for _, raw in receipts], second_owner)
        winner, other = observations[0], observations[1]
        self.assertNotEqual(winner["connection"], other["connection"])
        self.assertEqual((winner["rollbacks"], other["rollbacks"]), (0, 1))
        self.assertEqual((winner["reservations"], other["reservations"]), (1, 2))
        for entry in observations.values():
            self.assertEqual(entry["fetches"], 1)
            self.assertEqual(entry["before"], entry["after"])
            self.assertTrue(all(value == entry["before"] for value in entry["commits"]))
        self.assertEqual(len(winner["commits"]), 2)  # native post-delivery completion
        self.assertEqual(len(other["commits"]), 2 if second_owner == "native" else 1)

        pending = frappe.get_doc(PENDING_INTAKE, original.reference_name)
        ticket = str(pending.promoted_ticket)
        self.assertEqual(pending.processing_state, "Promoted")
        self.assertEqual(self._ticket_names(), [ticket])
        self.assertEqual(frappe.db.count(RECEIPT, {"pending_intake": pending.name}), 3)
        self.assertEqual(self._receive(raw).name, original.name)
        self.assertEqual(frappe.db.get_value(RECEIPT, {"communication": original.name}, "result_state"),
                         "Awaiting Clarification")
        acknowledgement = self._acknowledgement(pending.name)
        self.assertEqual(acknowledgement.inbound_receipt, frappe.db.get_value(RECEIPT, {"event_key": f"M:{receipts[0][0]}"}))
        for (message_id, _), disposition, reference in zip(
            receipts, ("Authorized Reply", "Authorized Ticket Reply"), (pending.name, ticket),
        ):
            communication, = self._received(message_id)
            self.assertEqual(str(frappe.db.get_value("Communication", communication, "reference_name")), reference)
            receipt = frappe.db.get_value(RECEIPT, {"communication": communication},
                                          ("disposition", "result_state"))
            self.assertEqual(receipt, (disposition, "Promoted"))
            self.assertTrue(frappe.db.exists("File", {
                "attached_to_doctype": "Communication", "attached_to_name": communication,
            }))
        self.assertTrue(other["callbacks"])
        self.assertTrue(all(item[0] == ticket and item[2] == "Open" for item in other["callbacks"]))
        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, ("custom_service_area", "agent_group")),
                         ("CCTV", "CCTV"))
        self.assertFalse(frappe.db.exists("ToDo", {"reference_type": "HD Ticket", "reference_name": ticket}))
        self.assertFalse(frappe.db.exists("HD Notification", {"reference_ticket": ticket}))

    def test_concurrent_corrections_native_receiver(self):
        self._assert_concurrent_corrections("native")

    def test_concurrent_corrections_pilot_poller(self):
        self._assert_concurrent_corrections("poller")


    def _file(self, communication):
        file, = communication.get_attachments()
        return frappe.get_doc("File", file.name)

    def _assert_rollback_and_retry(self, stage):
        mid, raw = self._message(complete=False)
        original = self._receive(raw)
        pending_name = original.reference_name
        original_file = self._file(original)
        original_path = Path(original_file.get_full_path())
        original_bytes = original_path.read_bytes()
        self.commit()
        self.fixture_committed = True
        intent_name = frappe.db.get_value(INTENT_DOCTYPE, {"pending_intake": pending_name}, "name")
        reply_id, reply = self._mime(
            reply_to=mid, body="Business Impact: Camera monitoring is down.", attachment=True,
        )
        seen = {}
        functions = {
            "evidence": (PendingIntakeMail, "_save_native"),
            "ticket": (structured_email_intake, "promote_pending"),
            "association": (structured_email_intake, "record_promotion"),
            "intent": (structured_email_intake, "finish_clarification"),
            "acknowledgement": (structured_email_intake, "capture_acknowledgement"),
        }
        module, name = functions[stage]
        original_function = getattr(module, name)

        def fail(*args, **kwargs):
            value = original_function(*args, **kwargs)
            received, = self._received(reply_id)
            file = self._file(frappe.get_doc("Communication", received))
            seen.update(communication=received, file=file.name, tickets=self._ticket_names())
            self.assertEqual(Path(file.get_full_path()), original_path)
            self.assertEqual(original_path.read_bytes(), original_bytes)
            if stage in {"association", "intent", "acknowledgement"}:
                self.assertEqual(frappe.db.get_value(PENDING_INTAKE, pending_name, "processing_state"), "Promoted")
            if stage in {"intent", "acknowledgement"}:
                self.assertEqual(frappe.db.get_value(INTENT_DOCTYPE, intent_name, "status"), "Superseded")
            if stage == "acknowledgement":
                seen["acknowledgement"] = self._acknowledgement(pending_name).name
            raise RuntimeError(f"synthetic failure after {stage}")

        def fetch(account):
            mail = PendingIntakeMail.from_parsed_mail(InboundMail(reply, account, append_to="HD Ticket"))
            mail._intake = _synthetic_intake.get()
            return [mail]

        with (
            patch.object(module, name, fail),
            patch.object(TelectroEmailAccount, "get_inbound_mails", fetch),
            patch.object(TelectroEmailAccount, "log_error"),
            patch.object(frappe.db, "commit", side_effect=self.commit),
            patch.object(HDTicket, "update_search_index", autospec=True) as index,
        ):
            with self.assertRaisesRegex(Exception, f"synthetic failure after {stage}"):
                self.account.receive()
            index.assert_not_called()

        self.assertTrue(seen)
        self.assertFalse(self._ticket_names())
        self.assertFalse(frappe.db.exists(ACK_INTENT, {"pending_intake": pending_name}))
        if stage == "acknowledgement":
            self.assertFalse(frappe.db.exists(ACK_INTENT, seen["acknowledgement"]))
        for ticket in seen["tickets"]:
            self.assertFalse(frappe.db.exists("HD Ticket", ticket))
        self.assertFalse(frappe.db.exists("Communication", seen["communication"]))
        self.assertFalse(frappe.db.exists("File", seen["file"]))
        self.assertFalse(frappe.db.exists(RECEIPT, {"event_key": f"M:{reply_id}"}))
        self.assertEqual(frappe.db.get_value(PENDING_INTAKE, pending_name, ("processing_state", "promoted_ticket")),
                         ("Awaiting Clarification", None))
        self.assertEqual(frappe.db.get_value(INTENT_DOCTYPE, intent_name, "status"), "Held")
        self.assertEqual(self._received(mid), [original.name])
        self.assertTrue(frappe.db.exists("File", original_file.name))
        self.assertEqual(original_path.read_bytes(), original_bytes)

        with (
            patch.object(TelectroEmailAccount, "get_inbound_mails", fetch),
            patch.object(frappe.db, "commit", side_effect=self.commit),
        ):
            self.account.receive()
        self.assertEqual(len(self._ticket_names()), 1)
        self.assertEqual(frappe.db.get_value(INTENT_DOCTYPE, intent_name, "status"), "Superseded")
        reply, = self._received(reply_id)
        self.assertEqual(self._acknowledgement(pending_name).inbound_receipt,
                         frappe.db.get_value(RECEIPT, {"communication": reply}))
        self.assertEqual(original_path.read_bytes(), original_bytes)

    def test_rollback_after_native_evidence(self):
        self._assert_rollback_and_retry("evidence")

    def test_rollback_after_actual_ticket(self):
        self._assert_rollback_and_retry("ticket")

    def test_rollback_after_promotion_association(self):
        self._assert_rollback_and_retry("association")

    def test_rollback_after_intent_transition(self):
        self._assert_rollback_and_retry("intent")

    def test_rollback_after_acknowledgement_insert(self):
        self._assert_rollback_and_retry("acknowledgement")

    def test_post_commit_index_failure_preserves_one_ticket_and_one_receipt(self):
        mid, raw = self._message()
        self.commit()
        self.fixture_committed = True

        def fetch(account):
            mail = PendingIntakeMail.from_parsed_mail(InboundMail(raw, account, append_to="HD Ticket"))
            mail._intake = _synthetic_intake.get()
            return [mail]

        def fail_index(ticket):
            self.assertEqual(str(ticket.name), self._ticket_names()[0])
            self.assertEqual(frappe.db.get_value(RECEIPT, {"event_key": f"M:{mid}"}, "result_state"), "Promoted")
            raise RuntimeError("synthetic indexing failure after commit")

        with (
            patch.object(TelectroEmailAccount, "get_inbound_mails", fetch),
            patch.object(frappe.db, "commit", side_effect=self.commit),
            patch.object(HDTicket, "update_search_index", autospec=True, side_effect=fail_index) as index,
        ):
            self.account.receive()
            self.account.receive()
            index.assert_called_once()
        self.assertEqual(len(self._ticket_names()), 1)
        self.assertEqual(len(self._received(mid)), 1)
        self.assertEqual(frappe.db.count(RECEIPT, {"event_key": f"M:{mid}"}), 1)


    def _technician(self, label, *teams):
        user = frappe.get_doc({
            "doctype": "User",
            "email": f"{label}-{self.key}@example.invalid",
            "first_name": label,
            "user_type": "System User",
            "send_welcome_email": 0,
            "roles": [{"role": role} for role in ("Agent", "TELECTRO-POC Role - Tech")],
        }).insert()
        self.fixture_documents.insert(0, ("User", user.name))
        for team in teams:
            doc = frappe.get_doc({
                "doctype": "HD Team Member", "user": user.name,
                "parent": team, "parenttype": "HD Team", "parentfield": "users",
            })
            doc.set_new_name()
            doc.db_insert()
            if not hasattr(self, "fixture_team_members"):
                self.fixture_team_members = []
            self.fixture_team_members.append(doc.name)
        self.assertNotIn("System Manager", frappe.get_roles(user.name))
        return user.name

    def _fallback_message(self):
        facts = _synthetic_intake.get()
        token = _synthetic_intake.set(replace(
            facts, ordinary_support_confirmed=True, general_support_customer=self.relationship.erp_customer,
        ))
        self.addCleanup(_synthetic_intake.reset, token)
        _, raw = self._mime(body=body(
            customer=self.relationship.customer_labels[0], service_area="6",
            description="The security camera recording is unavailable.",
        ), attachment=True)
        comm = self._receive(raw)
        return frappe.get_doc(PENDING_INTAKE, comm.reference_name).promoted_ticket

    def _assert_managed_read(self, ticket):
        self.assertEqual([str(name) for name in frappe.get_list(
            "HD Ticket", filters={"name": ticket}, pluck="name",
        )], [str(ticket)])
        self.assertTrue(frappe.has_permission("HD Ticket", "read", doc=ticket))
        self.assertEqual(str(customer_ticket_api_guard.get_one(ticket)["name"]), str(ticket))

    def _assert_managed_search(self, ticket, users):
        with TemporaryDirectory() as directory:
            index = HelpdeskSearch()
            index.db_path = str(Path(directory) / "helpdesk.db")
            index._ensure_fts_table()
            _index_documents(index, [index.prepare_document(frappe.get_doc("HD Ticket", ticket))])
            with patch("helpdesk.search_sqlite.HelpdeskSearch", return_value=index):
                for user, allowed in users:
                    with self.subTest(search_user=user):
                        frappe.set_user(user)
                        result = helpdesk_search_api.search("recording")
                        self.assertEqual(any(str(row["name"]) == str(ticket) for row in result["results"]), allowed)
                        legacy = [{"title": "Tickets", "items": [{"name": ticket}]}]
                        with patch("helpdesk.search.search", return_value=legacy):
                            self.assertEqual(bool(search_legacy_helpdesk("recording")[0]["items"]), allowed)

    def _assert_cannot_work_managed_ticket(self, ticket, user, eligible):
        frappe.set_user(user)
        self.assertEqual(telectro_claim_ticket(ticket), {"ok": 0, "reason": "not_authorized"})
        self.assertFalse(frappe.has_permission("HD Ticket", "write", doc=ticket))
        original, = frappe.get_all("HD Ticket", filters={"name": ticket}, fields=[
            "subject", "agent_group", "custom_service_area", "_assign",
        ])
        for change in (
            {"subject": "Unauthorized mutation"},
            {"custom_service_area": "Routing", "agent_group": "Routing"},
            {"_assign": json.dumps([user])},
        ):
            with self.subTest(change=change), self.assertRaises(frappe.PermissionError):
                frappe.get_doc("HD Ticket", ticket).update(change).save()
        self.assertEqual(telectro_handoff_ticket(ticket, eligible, "Unauthorized handoff"),
                         {"ok": 0, "reason": "not_permitted"})
        frappe.set_user("Administrator")
        self.assertEqual(telectro_handoff_ticket(ticket, user, "Ineligible destination"),
                         {"ok": 0, "reason": "destination_not_eligible"})
        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, tuple(original), as_dict=True), original)
        self.assertFalse(frappe.db.exists("ToDo", {
            "reference_type": "HD Ticket", "reference_name": ticket, "status": "Open",
        }))

    def test_fallback_list_and_detail_are_scoped_to_non_privileged_team_members(self):
        """Both Technicians can read. The existing team restriction governs ownership."""
        eligible = self._technician("eligible", "Helpdesk Team")
        unrelated = self._technician("unrelated", "CCTV")
        ticket = str(self._fallback_message())
        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, (
            "agent_group", "custom_service_area", "custom_contextual_assignment_hold",
        )), ("Helpdesk Team", "", 1))
        for user in (eligible, unrelated):
            with self.subTest(user=user):
                frappe.set_user(user)
                self._assert_managed_read(ticket)
        self._assert_managed_search(ticket, ((eligible, True), (unrelated, True)))
        self._assert_cannot_work_managed_ticket(ticket, unrelated, eligible)

        get_value = frappe.db.get_single_value

        def restrict_native_team(doctype, fieldname, *args, **kwargs):
            if (doctype, fieldname) == ("HD Settings", "restrict_tickets_by_agent_group"):
                return 1
            return get_value(doctype, fieldname, *args, **kwargs)

        # The Managed Promotion hook must defer even when native policy denies.
        frappe.set_user(unrelated)
        with patch.object(frappe.db, "get_single_value", side_effect=restrict_native_team):
            self.assertFalse(frappe.get_list("HD Ticket", filters={"name": ticket}, pluck="name"))
            self.assertFalse(frappe.has_permission("HD Ticket", "read", doc=ticket))
            with self.assertRaises(frappe.PermissionError):
                customer_ticket_api_guard.get_one(ticket)

    def _cover_cctv(self, technician):
        coverage = frappe.get_doc({
            "doctype": "TELECTRO Service Coverage", "enabled": 1, "coverage_scope": "Customer",
            "customer": self.relationship.erp_customer, "service_area": "CCTV", "user": technician,
            "coverage_role": "Eligible",
        }).insert()
        self.fixture_documents.insert(0, (coverage.doctype, coverage.name))

    def test_classified_coverage_restricts_team_members_consistently(self):
        eligible = self._technician("covered", "CCTV")
        other = self._technician("not-covered", "CCTV")
        self._cover_cctv(eligible)
        _, raw = self._message()
        name = self._receive(raw).reference_name
        ticket = str(frappe.db.get_value(PENDING_INTAKE, name, "promoted_ticket"))
        for user in (eligible, other):
            frappe.set_user(user)
            self._assert_managed_read(ticket)
        self._assert_managed_search(ticket, ((eligible, True), (other, True)))
        self._assert_cannot_work_managed_ticket(ticket, other, eligible)
        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 0}),
            patch.object(frappe.db, "commit") as completion,
        ):
            frappe.set_user(eligible)
            self.assertEqual(telectro_claim_ticket(ticket)["assigned_to"], eligible)
            completion.assert_called_once()


    def _employee(self, user):
        employee = frappe.get_doc({
            "doctype": "Employee",
            "first_name": user.split("@")[0],
            "gender": frappe.db.get_value("Gender", {}, "name"),
            "company": frappe.db.get_value("Company", {}, "name"),
            "date_of_birth": "1990-01-01",
            "date_of_joining": "2020-01-01",
            "user_id": user,
            "create_user_permission": 0,
            "status": "Active",
        }).insert()
        self.fixture_documents.insert(0, ("Employee", employee.name))
        return employee

    def test_non_privileged_fallback_claim_captures_one_active_episode(self):
        user = self._technician("claimant", "Helpdesk Team")
        employee = self._employee(user)
        ticket = str(self._fallback_message())
        frappe.set_user(user)
        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 1}),
            patch.object(frappe.db, "commit") as completion,
        ):
            result = telectro_claim_ticket(ticket)
        self.assertEqual(result, {"ok": 1, "ticket": ticket, "assigned_to": user})
        completion.assert_called_once()
        self.assertEqual(frappe.get_all("ToDo", filters={
            "reference_type": "HD Ticket", "reference_name": ticket, "status": "Open",
        }, pluck="allocated_to"), [user])
        history = frappe.get_all("TELECTRO Ticket Assignment History", filters={
            "ticket": ticket, "state": "Active",
        }, fields=["ticket", "technician_user", "employee", "company"])
        self.assertEqual(history, [{
            "ticket": ticket, "technician_user": user, "employee": employee.name, "company": employee.company,
        }])


    def _assert_temporal_episode(self, ticket, worker, employee):
        episode = _active(ticket, worker)
        self.assertIsNotNone(episode)
        self.assertEqual((episode.ticket, episode.technician_user, episode.employee, episode.company),
                         (ticket, worker, employee.name, employee.company))
        start = episode.effective_start
        end = start + timedelta(minutes=1)
        self.assertTrue(covers_booking_interval(start, end, [(start, end)], evaluated_at=end))
        self.assertFalse(covers_booking_interval(
            start - timedelta(seconds=1), end, [(start, end)], evaluated_at=end,
        ))
        return episode

    def test_first_claim_wins_across_independent_connections_and_preserves_episode(self):
        for capture_enabled in (0, 1):
            with self.subTest(capture_enabled=capture_enabled):
                self._assert_first_claim_wins(capture_enabled)

    def _assert_first_claim_wins(self, capture_enabled):
        first = self._technician(f"first-{capture_enabled}", "Helpdesk Team")
        second = self._technician(f"second-{capture_enabled}", "Helpdesk Team")
        employees = {worker: self._employee(worker) for worker in (first, second)}
        ticket = str(self._fallback_message())
        self.commit()
        self.fixture_committed = True
        barrier = Barrier(2)

        def claim(user):
            frappe.init(site="frontend", force=True)
            frappe.connect()
            frappe.set_user(user)
            try:
                connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
                with patch.dict(frappe.conf, {"telectro_assignment_history_capture": capture_enabled}):
                    barrier.wait(timeout=10)
                    return connection, telectro_claim_ticket(ticket)
            finally:
                frappe.db.rollback()
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(claim, worker) for worker in (first, second)]
            results = [future.result(timeout=25) for future in futures]
        self.assertEqual(len({connection for connection, _ in results}), 2)
        frappe.db.rollback()
        successes = [result for _, result in results if result["ok"]]
        self.assertEqual(len(successes), 1)
        owner = successes[0]["assigned_to"]
        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "_assign"), json.dumps([owner]))
        self.assertEqual(frappe.get_all("ToDo", filters={
            "reference_type": "HD Ticket", "reference_name": ticket, "status": "Open",
        }, pluck="allocated_to"), [owner])
        self.assertEqual(frappe.db.count("TELECTRO Ticket Assignment History", {"ticket": ticket}), capture_enabled)
        self.assertEqual(frappe.db.count("TELECTRO Assignment Capture Receipt", {"ticket": ticket}), capture_enabled)
        self.assertEqual(frappe.db.count("TELECTRO Task Notification Intent", {"ticket": ticket}), 1)
        if capture_enabled:
            self._assert_temporal_episode(ticket, owner, employees[owner])

    def test_ordinary_capture_enabled_claim_uses_same_numeric_ticket_contract(self):
        worker = self._technician("ordinary", "PABX")
        employee = self._employee(worker)
        frappe.get_doc({
            "doctype": "TELECTRO Assignment Policy", "enabled": 1, "coverage_scope": "Customer",
            "customer": self.relationship.erp_customer, "service_area": "PABX",
            "assignment_mode": "True Pool",
        }).insert()
        for capture_enabled in (0, 1):
            with self.subTest(capture_enabled=capture_enabled):
                frappe.set_user("Administrator")
                ticket = frappe.get_doc({
                    "doctype": "HD Ticket", "subject": f"Synthetic ordinary Claim {capture_enabled}",
                    "raised_by": self.sender, "email_account": "PABX",
                    "custom_customer": self.relationship.erp_customer,
                    "customer": self.relationship.hd_customer, "contact": self.relationship.contact,
                    "custom_fulfilment_party": "Telectro", "ticket_type": "Service Request",
                }).insert()
                name = str(ticket.name)
                self.assertFalse(frappe.db.exists(PENDING_INTAKE, {"promoted_ticket": name}))
                frappe.set_user(worker)
                with (
                    patch.dict(frappe.conf, {"telectro_assignment_history_capture": capture_enabled}),
                    patch.object(frappe.db, "commit") as completion,
                ):
                    self.assertEqual(telectro_claim_ticket(name), {"ok": 1, "ticket": name, "assigned_to": worker})
                completion.assert_called_once()
                if capture_enabled:
                    self._assert_temporal_episode(name, worker, employee)
                else:
                    self.assertFalse(_active(name, worker))

    def test_classification_preserves_claim_and_controlled_transfer_changes_owner(self):
        owner = self._technician("classifying", "Helpdesk Team", "CCTV", "PABX")
        replacement = self._technician("replacement", "SIM")
        employees = {worker: self._employee(worker) for worker in (owner, replacement)}
        ticket = str(self._fallback_message())
        facts = _synthetic_intake.get()
        token = _synthetic_intake.set(replace(facts, entitlements=(
            *facts.entitlements,
            ServiceEntitlement(self.relationship.erp_customer, "SIM", True),
            ServiceEntitlement(self.relationship.erp_customer, "PABX", False),
        )))
        self.addCleanup(_synthetic_intake.reset, token)

        def classify(area):
            doc = frappe.get_doc("HD Ticket", ticket)
            doc.custom_service_area = area
            doc.save()

        def assignment():
            return frappe.db.get_value("HD Ticket", ticket, ("_assign", "agent_group", "custom_service_area"))

        def open_todos():
            return frappe.get_all("ToDo", filters={
                "reference_type": "HD Ticket", "reference_name": ticket, "status": "Open",
            }, fields=["name", "allocated_to"])

        frappe.set_user(owner)
        with self.assertRaisesRegex(frappe.PermissionError, "Claim the managed Ticket"):
            classify("CCTV")
        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 1}),
            patch.object(frappe.db, "commit") as completion,
            patch("telephony.telectro_claim._notify_controlled_handoff_receiver"),
        ):
            self.assertEqual(telectro_claim_ticket(ticket)["ok"], 1)
            started = self._assert_temporal_episode(ticket, owner, employees[owner])
            todos = open_todos()
            self.assertEqual(len(todos), 1)
            classify("CCTV")
            self.assertEqual(assignment(), (json.dumps([owner]), "CCTV", "CCTV"))
            self.assertEqual(open_todos(), todos)
            self.assertEqual(self._assert_temporal_episode(ticket, owner, employees[owner]), started)
            for area in ("SIM", "PABX", "Data Request"):
                with self.subTest(area=area), self.assertRaises(frappe.PermissionError):
                    classify(area)
                self.assertEqual(assignment(), (json.dumps([owner]), "CCTV", "CCTV"))
                self.assertEqual(open_todos(), todos)
            frappe.set_user("Administrator")
            self.assertEqual(telectro_handoff_ticket(ticket, owner, "Test ineligible destination", "SIM"),
                             {"ok": 0, "reason": "destination_not_eligible"})
            cursors = self._rule_cursors("CCTV", "SIM")
            self.assertEqual(telectro_handoff_ticket(ticket, replacement, "Test approved transfer", "SIM")["ok"], 1)
            self.assertEqual(assignment(), (json.dumps([replacement]), "SIM", "SIM"))
            self.assertEqual([row.allocated_to for row in open_todos()], [replacement])
            self.assertEqual(frappe.db.get_value("ToDo", todos[0].name, "status"), "Cancelled")
            ended = frappe.get_doc("TELECTRO Ticket Assignment History", started.name)
            self.assertEqual(ended.state, "Closed")
            following = self._assert_temporal_episode(ticket, replacement, employees[replacement])
            self.assertEqual((ended.effective_end, ended.end_event_id),
                             (following.effective_start, following.start_event_id))
            self.assertTrue(covers_booking_interval(
                ended.effective_start, ended.effective_end,
                [(ended.effective_start, ended.effective_end)], evaluated_at=ended.effective_end,
            ))
            self.assertEqual(frappe.db.count("TELECTRO Ticket Assignment History", {"ticket": ticket}), 2)
            self.assertEqual(frappe.db.count("TELECTRO Assignment Capture Receipt", {"ticket": ticket}), 1)
            self.assertEqual(frappe.db.count("TELECTRO Assignment Handoff Log", {"ticket": ticket}), 1)
            self.assertEqual(self._rule_cursors("CCTV", "SIM"), cursors)
            self.assertEqual(telectro_handoff_ticket(ticket, replacement, "Repeated handoff", "SIM"),
                             {"ok": 0, "reason": "already_assigned_to_user", "ticket": ticket,
                              "to_user": replacement})
            self.assertEqual(frappe.db.count("TELECTRO Assignment Handoff Log", {"ticket": ticket}), 1)
        self.assertEqual(completion.call_count, 2)

    def _rule_cursors(self, *teams):
        return tuple(frappe.db.get_value(
            "Assignment Rule", frappe.db.get_value("HD Team", team, "assignment_rule"), "last_user",
        ) for team in teams)

    def _assert_transfer_state(self, ticket, owner, team, area, removed=None):
        row = frappe.db.get_value("HD Ticket", ticket, ("_assign", "agent_group", "custom_service_area"))
        self.assertEqual(row, (json.dumps([owner]), team, area))
        todos = frappe.get_all("ToDo", filters={
            "reference_type": "HD Ticket", "reference_name": ticket,
        }, fields=["name", "allocated_to", "status"])
        self.assertEqual([todo.allocated_to for todo in todos if todo.status == "Open"], [owner])
        if removed:
            self.assertEqual([todo.status for todo in todos if todo.allocated_to == removed], ["Cancelled"])
        return todos

    def test_failed_transfer_after_handoff_log_restores_original_owner_classification_and_history(self):
        owner = self._technician("rollback-owner", "Helpdesk Team")
        recipient = self._technician("rollback-recipient", "CCTV")
        employee = self._employee(owner)
        self._employee(recipient)
        ticket = str(self._fallback_message())

        def fail_after_handoff(**kwargs):
            self._assert_transfer_state(ticket, recipient, "CCTV", "CCTV", removed=owner)
            self.assertEqual(frappe.db.count("TELECTRO Assignment Handoff Log", {"ticket": ticket}), 1)
            self.assertEqual(frappe.db.count("TELECTRO Ticket Assignment History", {"ticket": ticket}), 2)
            raise RuntimeError("synthetic failure after handoff")

        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 1}),
            patch.object(frappe.db, "commit", side_effect=self.commit) as completion,
            patch("telephony.telectro_claim._notify_controlled_handoff_receiver", side_effect=fail_after_handoff),
        ):
            frappe.set_user(owner)
            self.assertEqual(telectro_claim_ticket(ticket)["ok"], 1)
            self.fixture_committed = True
            before = self._assert_transfer_state(ticket, owner, "Helpdesk Team", "")
            episode = self._assert_temporal_episode(ticket, owner, employee)
            self.assertEqual(telectro_handoff_ticket(ticket, recipient, "Unauthorized", "CCTV"),
                             {"ok": 0, "reason": "not_permitted"})
            frappe.set_user("Administrator")
            with self.assertRaisesRegex(RuntimeError, "synthetic failure after handoff"):
                telectro_handoff_ticket(ticket, recipient, "Inject rollback", "CCTV")
            completion.assert_called_once()
            self.assertEqual(self._assert_transfer_state(ticket, owner, "Helpdesk Team", ""), before)
            self.assertEqual(self._assert_temporal_episode(ticket, owner, employee), episode)
            self.assertEqual(frappe.db.count("TELECTRO Ticket Assignment History", {"ticket": ticket}), 1)
            self.assertEqual(frappe.db.count("TELECTRO Assignment Capture Receipt", {"ticket": ticket}), 1)
            self.assertEqual(frappe.db.count("TELECTRO Assignment Handoff Log", {"ticket": ticket}), 0)

    def test_capture_disabled_managed_and_ordinary_handoffs_stay_single_owner_on_native_save(self):
        first = self._technician("ordinary-first", "Helpdesk Team", "PABX")
        second = self._technician("ordinary-second", "Helpdesk Team", "PABX")
        managed = str(self._fallback_message())
        frappe.get_doc({
            "doctype": "TELECTRO Assignment Policy", "enabled": 1, "coverage_scope": "Customer",
            "customer": self.relationship.erp_customer, "service_area": "PABX",
            "assignment_mode": "True Pool",
        }).insert()
        ordinary = str(frappe.get_doc({
            "doctype": "HD Ticket", "subject": "Synthetic ordinary transfer", "raised_by": self.sender,
            "email_account": "PABX", "customer": self.relationship.hd_customer,
            "custom_customer": self.relationship.erp_customer, "contact": self.relationship.contact,
            "custom_fulfilment_party": "Telectro", "ticket_type": "Service Request",
        }).insert().name)
        for ticket, team, area in ((managed, "Helpdesk Team", ""), (ordinary, "PABX", "PABX")):
            with (
                self.subTest(team=team),
                patch.dict(frappe.conf, {"telectro_assignment_history_capture": 0}),
                patch.object(frappe.db, "commit") as completion,
                patch("telephony.telectro_claim._notify_controlled_handoff_receiver"),
            ):
                frappe.set_user(first)
                self.assertEqual(telectro_claim_ticket(ticket)["ok"], 1)
                frappe.set_user("Administrator")
                self._assert_transfer_state(ticket, first, team, area)
                self.assertEqual(telectro_handoff_ticket(ticket, second, "Test transfer")["ok"], 1)
                frappe.get_doc("HD Ticket", ticket).save()
                self._assert_transfer_state(ticket, second, team, area, removed=first)
                self.assertEqual(completion.call_count, 2)
                self.assertEqual(frappe.db.count("TELECTRO Ticket Assignment History", {"ticket": ticket}), 0)
                self.assertEqual(frappe.db.count("TELECTRO Assignment Handoff Log", {"ticket": ticket}), 1)

    def _external_user(self, role, email):
        user = frappe.get_doc({
            "doctype": "User", "email": email, "first_name": role,
            "user_type": "Website User", "send_welcome_email": 0, "roles": [{"role": role}],
        }).insert()
        self.fixture_documents.append((user.doctype, user.name))
        return user.name

    def test_external_users_cannot_claim_but_own_customer_keeps_ticket_access(self):
        ticket = str(self._fallback_message())
        customer = self._external_user("Customer", self.sender)
        unrelated_customer = self._external_user("Customer", f"unrelated-{self.sender}")
        partner = self._external_user("TELECTRO-POC Role - Partner", f"partner-{self.sender}")
        contact = frappe.get_doc("Contact", self.relationship.contact)
        contact.append("links", {"link_doctype": "HD Customer", "link_name": self.relationship.hd_customer})
        contact.save()
        for user in (customer, unrelated_customer, partner):
            frappe.set_user(user)
            self.assertEqual(telectro_claim_ticket(ticket), {"ok": 0, "reason": "not_authorized"})
            actual = frappe.get_list("HD Ticket", filters={"name": ticket}, pluck="name")
            self.assertEqual(bool(actual), user == customer)
            if user == customer:
                self.assertEqual(str(customer_ticket_api_guard.get_one(ticket, is_customer_portal=True)["name"]), ticket)
            else:
                with self.assertRaises(frappe.PermissionError):
                    customer_ticket_api_guard.get_one(ticket, is_customer_portal=True)

    def test_acknowledgement_privacy_not_sure_and_held_anchor_denial(self):
        ticket = str(self._fallback_message())
        pending = frappe.db.get_value(PENDING_INTAKE, {"promoted_ticket": ticket})
        intent = self._acknowledgement(pending)
        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, ("custom_service_area", "agent_group")),
                         ("", "Helpdesk Team"))
        for text in ("Service Area", "CCTV", "Not sure", "assigned"):
            self.assertNotIn(text, intent.rendered_body)
        _, raw = self._mime(reply_to=f"{intent.name}@intake.example.invalid", subject=intent.rendered_subject,
                            body="A held intent does not authorize this reply.")
        private = self._receive(raw)
        self.assertEqual(private.reference_doctype, PENDING_INTAKE)
        self.assertNotEqual(private.reference_name, pending)
        self.assertEqual(self._acknowledgement(pending).name, intent.name)
        manager = self._enabled_role_user("System Manager")
        technician = self._technician("ack-privacy", "Helpdesk Team")
        customer = self._external_user("Customer", self.sender)
        partner = self._external_user("TELECTRO-POC Role - Partner", f"partner-{self.sender}")
        contact = frappe.get_doc("Contact", self.relationship.contact)
        contact.append("links", {"link_doctype": "HD Customer", "link_name": self.relationship.hd_customer})
        contact.save()
        try:
            for user in (manager, technician, customer, partner, "Guest"):
                with self.subTest(user=user):
                    frappe.set_user(user)
                    self.assertEqual(bool(intent.has_permission("read")), user == manager)
                    if user == manager:
                        self.assertEqual(frappe.get_list(ACK_INTENT, filters={"name": intent.name}, pluck="name"),
                                         [intent.name])
                        self.assertFalse(intent.has_permission("write"))
                    else:
                        with self.assertRaises(frappe.PermissionError):
                            intent.check_permission("read")
                    if user == customer:
                        self.assertEqual(str(customer_ticket_api_guard.get_one(ticket, is_customer_portal=True)["name"]),
                                         ticket)
        finally:
            frappe.set_user("Administrator")

    def _evidence_ticket(self, *, text_attachment=None, binary_attachment=None):
        original_id, raw = self._message(complete=False)
        if text_attachment is not None:
            message = BytesParser(policy=policy.default).parsebytes(raw)
            for part in list(message.iter_attachments()):
                message.get_payload().remove(part)
            message.add_attachment(text_attachment, filename=f"{self.key}.txt")
            raw = message.as_bytes()
        original = self._receive(raw)
        correction_id, correction = self._mime(
            reply_to=original_id, body="Business Impact: A necessary camera is unavailable.",
            attachment=True,
        )
        if binary_attachment is not None:
            message = BytesParser(policy=policy.default).parsebytes(correction)
            for part in list(message.iter_attachments()):
                message.get_payload().remove(part)
            message.add_attachment(binary_attachment, maintype="application", subtype="octet-stream",
                                   filename=f"{self.key}.bin")
            correction = message.as_bytes()
        accepted = self._receive(correction)
        pending = frappe.get_doc(PENDING_INTAKE, original.reference_name)
        return str(pending.promoted_ticket), pending, original, accepted, original_id, correction_id

    def test_ticket_activity_and_download_scope_preserve_private_original_evidence(self):
        authorized = self._technician("evidence", "CCTV")
        unrelated = self._technician("no-evidence", "Helpdesk Team")
        uncovered = self._technician("no-coverage-evidence", "CCTV")
        self._cover_cctv(authorized)
        customer = self._external_user("Customer", self.sender)
        partner = self._external_user("TELECTRO-POC Role - Partner", f"partner-{self.sender}")
        contact = frappe.get_doc("Contact", self.relationship.contact)
        contact.append("links", {"link_doctype": "HD Customer", "link_name": self.relationship.hd_customer})
        contact.save()
        self.commit()
        text_body = f"Original submission café {self.key}\n"
        binary_body = b"\x00\xff\x80\xfe\r\n" + self.key.encode()
        ticket, pending, original, correction, _, _ = self._evidence_ticket(
            text_attachment=text_body, binary_attachment=binary_body,
        )
        files = [self._file(communication) for communication in (original, correction)]
        _, unrelated_raw = self._message(complete=False)
        other_file = self._file(self._receive(unrelated_raw))
        _, denied_raw = self._mime(reply_to=original.message_id, author="unverified@example.invalid",
                                   body="Private review attachment.", attachment=True)
        denied = self._receive(denied_raw)
        self.assertEqual(frappe.db.get_value(
            RECEIPT, {"communication": denied.name}, "disposition",
        ), "Private Evidence")
        private_review_file = self._file(denied)
        self.assertEqual(len({file.name for file in files}), 2)

        frappe.set_user(customer)
        customer_message = frappe.get_doc({
            "doctype": "Communication", "communication_type": "Communication",
            "communication_medium": "Email", "sent_or_received": "Received", "sender": customer,
            "subject": "Customer-visible follow-up", "content": "Customer-visible follow-up.",
            "reference_doctype": "HD Ticket", "reference_name": ticket,
        }).insert(ignore_permissions=True)
        self.assertEqual(customer_message.custom_telectro_audience, "Customer")

        frappe.set_user(authorized)
        activity = customer_ticket_api_guard.get_ticket_activities(ticket)
        evidence = activity["managed_submission"]
        self.assertEqual({row.file_id for row in evidence["attachments"]}, {file.name for file in files})
        self.assertIn({"label": "Business impact", "value": "A necessary camera is unavailable."},
                      evidence["fields"])
        self.assertNotIn("/private/", str(evidence))
        self.assertNotIn(pending.name, str(evidence))
        self.assertFalse(frappe.has_permission(PENDING_INTAKE, "read", doc=pending.name))
        receipt = frappe.db.get_value(RECEIPT, {"communication": original.name}, "name")
        self.assertFalse(frappe.has_permission(RECEIPT, "read", doc=receipt))
        self.assertFalse(frappe.has_permission("Communication", "read", doc=original.name))
        self.assertFalse(frappe.has_permission("File", "read", doc=files[0].name))
        self.assertEqual(frappe.get_list("File", filters={"name": files[0].name}, pluck="name"), [])
        self.assertTrue(require_ticket_realtime_access(ticket, "helpdesk_ticket"))
        self.assertTrue(require_ticket_realtime_access(ticket, "native_doc"))
        with patch.dict(frappe.form_dict, {"fid": files[0].name}), self.assertRaises(Forbidden):
            download_private_file(files[0].file_url)
        for original_file, expected, mime in zip(files, (text_body.encode(), binary_body),
                                                  ("text/plain", "application/octet-stream")):
            download_submission_attachment(ticket, original_file.name)
            response = build_response()
            self.assertEqual(response.status_code, 200)
            disposition, options = parse_options_header(response.headers["Content-Disposition"])
            self.assertEqual((disposition, options["filename"]), ("attachment", original_file.file_name))
            self.assertEqual(response.mimetype, mime)
            self.assertEqual(response.content_length, len(expected))
            self.assertEqual(sha256(response.get_data()).hexdigest(), sha256(expected).hexdigest())
            self.assertEqual(response.get_data(), expected)
            self.assertEqual(Path(original_file.get_full_path()).read_bytes(), expected)
        for disallowed_file in (other_file, private_review_file):
            with self.assertRaises(frappe.PermissionError):
                download_submission_attachment(ticket, disallowed_file.name)

        for outsider in (unrelated, uncovered, customer, partner, "Guest"):
            with self.subTest(outsider=outsider):
                frappe.set_user(outsider)
                with self.assertRaises(frappe.PermissionError):
                    download_submission_attachment(ticket, files[0].name)
                if outsider in (unrelated, uncovered, customer):
                    self.assertTrue(require_ticket_realtime_access(ticket, "helpdesk_ticket"))
                    detail = customer_ticket_api_guard.get_one(ticket)
                    self.assertNotIn("managed_submission", detail)
                    activities = customer_ticket_api_guard.get_ticket_activities(ticket)
                    self.assertNotIn("managed_submission", activities)
                    self.assertNotIn(original.name, [row["name"] for row in activities["communications"]])
                else:
                    with self.assertRaises(frappe.PermissionError):
                        require_ticket_realtime_access(ticket, "helpdesk_ticket")
                if outsider in (unrelated, uncovered):
                    self.assertTrue(require_ticket_realtime_access(ticket, "native_doc"))
                    for doctype, name in (
                        (PENDING_INTAKE, pending.name), (RECEIPT, receipt),
                        ("Communication", original.name), ("File", files[0].name),
                    ):
                        self.assertFalse(frappe.has_permission(doctype, "read", doc=name))
                else:
                    with self.assertRaises(frappe.PermissionError):
                        require_ticket_realtime_access(ticket, "native_doc")
                if outsider == customer:
                    self.assertEqual([row["name"] for row in activities["communications"]], [customer_message.name])
        self.assertEqual(frappe.db.get_value("Communication", original.name, "reference_name"), pending.name)
        self.assertEqual(frappe.db.get_value("File", files[0].name, "attached_to_name"), original.name)

    def test_historical_anchors_current_authority_and_managed_search(self):
        owner = self._technician("reply-owner", "CCTV")
        unrelated = self._technician("reply-unrelated", "Helpdesk Team")
        disabled = self._technician("reply-disabled", "CCTV")
        mixed = self._technician("reply-mixed", "CCTV")
        frappe.db.set_value("User", disabled, "enabled", 0)
        frappe.get_doc("User", mixed).append("roles", {"role": "TELECTRO-POC Role - Partner"}).db_insert()
        frappe.clear_cache(user=mixed)
        ticket, pending, original, correction, original_id, correction_id = self._evidence_ticket()
        frappe.set_user(owner)
        with patch.object(frappe.db, "commit"):
            self.assertEqual(telectro_claim_ticket(ticket)["ok"], 1)
        frappe.set_user("Administrator")
        before = self._assert_transfer_state(ticket, owner, "CCTV", "CCTV")
        first_id, first_raw = self._mime(
            reply_to=original_id, body="Private operational reply.",
        )
        ticket_doc = frappe.get_doc("HD Ticket", ticket)
        waiting = frappe.db.get_value("HD Ticket Status", {"category": "Paused"}, "name")
        self.assertTrue(waiting)
        frappe.db.set_value("HD Ticket", ticket, {"status": waiting, "status_category": "Paused"})
        first = self._receive(first_raw)
        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "status"), ticket_doc.default_open_status)
        self.assertEqual(self._receive(first_raw).name, first.name)
        self.assertEqual(str(first.reference_name), ticket)
        self.assertFalse(first.in_reply_to)
        _, raw = self._mime(
            reply_to=correction_id, body="More details.", headers={"References": f"<{original_id}>"},
        )
        follow = self._receive(raw)
        self.assertEqual(str(follow.reference_name), ticket)
        self.assertFalse(follow.in_reply_to)
        _, raw = self._mime(
            reply_to=first_id, body="Reply to the promoted Ticket.", headers={"References": f"<{correction_id}>"},
        )
        chained = self._receive(raw)
        self.assertEqual((str(chained.reference_name), chained.in_reply_to), (ticket, first.name))
        _, next_raw = self._mime(
            body="References-only follow-up.", headers={"References": f"<{chained.message_id}>"},
        )
        subsequent = self._receive(next_raw)
        self.assertEqual((str(subsequent.reference_name), subsequent.in_reply_to), (ticket, chained.name))
        self.assertEqual(self._ticket_names(), [ticket])
        self.assertEqual(self._assert_transfer_state(ticket, owner, "CCTV", "CCTV"), before)
        self.assertNotEqual(first.custom_telectro_audience, "Customer")
        self.assertEqual(frappe.db.get_value(RECEIPT, {"communication": original.name}, "result_state"),
                         "Awaiting Clarification")
        self.assertEqual(frappe.db.get_value(RECEIPT, {"communication": correction.name}, "result_state"),
                         "Promoted")

        facts = _synthetic_intake.get()
        token = _synthetic_intake.set(replace(facts, entitlements=(
            ServiceEntitlement(self.relationship.erp_customer, "CCTV", False),
        )))
        try:
            _, denied_raw = self._mime(reply_to=original_id, body="Denied reply.")
            denied = self._receive(denied_raw)
        finally:
            _synthetic_intake.reset(token)
        self.assertEqual(denied.reference_doctype, PENDING_INTAKE)
        self.assertNotEqual(denied.reference_name, pending.name)
        self.assertEqual(self._assert_transfer_state(ticket, owner, "CCTV", "CCTV"), before)

        index = HelpdeskSearch()
        self.assertIsNone(index.prepare_document(frappe.get_doc("Communication", first.name)))
        self._assert_managed_search(ticket, ((owner, True), (unrelated, True), (disabled, False), (mixed, False)))
        for user in (disabled, mixed):
            frappe.set_user(user)
            self.assertFalse(frappe.get_list("HD Ticket", filters={"name": ticket}, pluck="name"))
            self.assertFalse(frappe.has_permission("HD Ticket", "read", doc=ticket))


    def test_managed_reply_rejects_wrong_parent_type_identity_and_conflicting_anchors(self):
        ticket, pending, _, _, original_id, _ = self._evidence_ticket()
        other_ticket, _, _, _, other_id, _ = self._evidence_ticket()
        self.assertNotEqual(other_ticket, ticket)
        self.assertEqual(frappe.db.get_value("HD Ticket", ticket, "subject"),
                         frappe.db.get_value("HD Ticket", other_ticket, "subject"))
        _, unanchored = self._mime(body="Unanchored follow-up.")
        private_evidence = self._receive(unanchored)
        self.assertEqual(private_evidence.reference_doctype, PENDING_INTAKE)
        self.assertNotEqual(private_evidence.reference_name, pending.name)

        first_id, first_raw = self._mime(reply_to=original_id, body="Authorized reply.")
        first = self._receive(first_raw)
        original_reference = {"reference_doctype": first.reference_doctype, "reference_name": ticket}
        for doctype, target in (("HD Ticket", other_ticket), ("HD Ticket", f"0{ticket}"),
                                ("HD Ticket", f"{ticket}-invalid"), (PENDING_INTAKE, ticket)):
            with self.subTest(doctype=doctype, target=target):
                frappe.db.set_value("Communication", first.name, {
                    "reference_doctype": doctype, "reference_name": target,
                })
                try:
                    _, raw = self._mime(reply_to=first_id, body="Wrong parent.")
                    communication = self._receive(raw)
                    self.assertEqual(communication.reference_doctype, PENDING_INTAKE)
                    self.assertNotEqual(communication.reference_name, pending.name)
                    self.assertFalse(communication.in_reply_to)
                finally:
                    frappe.db.set_value("Communication", first.name, original_reference)
        _, raw = self._mime(reply_to=first_id, body="Conflicting anchors.",
                            headers={"References": f"<{original_id}> <{other_id}>"})
        communication = self._receive(raw)
        self.assertEqual(communication.reference_doctype, PENDING_INTAKE)
        self.assertNotEqual(communication.reference_name, pending.name)
        self.assertEqual(set(self._ticket_names()), {ticket, other_ticket})

    def test_managed_reply_rechecks_delegation_customer_and_receiving_scope(self):
        ticket, pending, _, _, original_id, _ = self._evidence_ticket()
        facts = _synthetic_intake.get()
        delegate = f"delegate-{self.key}@example.invalid"
        valid_sender = VerifiedSender(delegate, (self.relationship,), authorized_contact=self.relationship.contact)
        mismatched_customer = replace(self.relationship, hd_customer="different-hd-customer")
        cases = (
            (replace(facts, sender=valid_sender), delegate, True),
            (replace(facts, sender=replace(valid_sender, authorized_contact=None)), delegate, False),
            (replace(facts, sender=replace(valid_sender, relationships=(mismatched_customer,))), delegate, False),
            (facts, delegate, False),
            (replace(facts, receiving=(facts.receiving[0], "wrong folder"),
                     enrollment=replace(facts.enrollment, folder="wrong folder")), self.sender, False),
        )
        for scenario, author, allowed in cases:
            with self.subTest(allowed=allowed, author=author):
                token = _synthetic_intake.set(scenario)
                try:
                    _, raw = self._mime(reply_to=original_id, author=author, body="Additional context.")
                    communication = self._receive(raw)
                finally:
                    _synthetic_intake.reset(token)
                if allowed:
                    self.assertEqual((communication.reference_doctype, str(communication.reference_name)),
                                     ("HD Ticket", ticket))
                else:
                    self.assertEqual(communication.reference_doctype, PENDING_INTAKE)
                    self.assertNotEqual(communication.reference_name, pending.name)
                    self.assertFalse(communication.in_reply_to)
        self.assertEqual(self._ticket_names(), [ticket])
