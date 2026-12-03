"""Installed-site Claim authorization under MariaDB REPEATABLE READ."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import patch

import frappe

from telephony import telectro_claim
from telephony.tests import test_managed_ticket_promotion as promotion


class TestManagedClaimCurrentRead(TestCase):
    def setUp(self):
        self.fixture = promotion.TestManagedTicketPromotion()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)

    def _ticket_and_coverage(self):
        claimant = self.fixture._technician("covered", "CCTV")
        other = self.fixture._technician("other-coverage", "CCTV")
        self.fixture._employee(claimant)
        coverage = frappe.get_doc({
            "doctype": "TELECTRO Service Coverage",
            "enabled": 1,
            "coverage_scope": "Customer",
            "customer": self.fixture.relationship.erp_customer,
            "service_area": "CCTV",
            "user": claimant,
            "coverage_role": "Eligible",
        }).insert()
        self.fixture.fixture_documents.insert(0, (coverage.doctype, coverage.name))
        _, raw = self.fixture._message()
        pending = self.fixture._receive(raw).reference_name
        ticket = str(frappe.db.get_value(promotion.PENDING_INTAKE, pending, "promoted_ticket"))
        return ticket, coverage, claimant, other

    def test_ineligible_agent_is_rejected_before_either_ticket_lock(self):
        ticket, _, _, other = self._ticket_and_coverage()
        frappe.set_user(other)
        for capture_enabled in (0, 1):
            with (
                self.subTest(capture_enabled=capture_enabled),
                patch.dict(frappe.conf, {"telectro_assignment_history_capture": capture_enabled}),
                patch.object(frappe.db, "get_value", wraps=frappe.db.get_value) as read,
                patch("telephony.time_booking_assignment_capture._lock_ticket") as recorder_lock,
            ):
                self.assertEqual(telectro_claim.telectro_claim_ticket(ticket), {
                    "ok": 0, "reason": "not_authorized",
                })
                recorder_lock.assert_not_called()
                self.assertFalse(any(
                    call.args and call.args[0] == "HD Ticket" and call.kwargs.get("for_update")
                    for call in read.call_args_list
                ))

    def test_coverage_revocation_after_snapshot_is_seen_in_both_capture_modes(self):
        ticket, coverage, claimant, other = self._ticket_and_coverage()
        self.fixture.commit()
        self.fixture.fixture_committed = True
        authorize = telectro_claim._require_claim_authorization
        site = frappe.local.site

        for capture_enabled in (0, 1):
            with self.subTest(capture_enabled=capture_enabled):
                frappe.db.set_value(coverage.doctype, coverage.name, "user", claimant)
                self.fixture.commit()
                preliminary_passed = Event()
                revocation_committed = Event()

                def pause_after_preliminary(ticket_name, user, *, for_update=False):
                    decision = authorize(ticket_name, user, for_update=for_update)
                    if not for_update:
                        self.assertIsNotNone(decision)
                        preliminary_passed.set()
                        self.assertTrue(revocation_committed.wait(15))
                    return decision

                def claim():
                    frappe.init(site=site, force=True)
                    frappe.connect()
                    frappe.set_user(claimant)
                    try:
                        isolation = frappe.db.sql("SELECT @@tx_isolation")[0][0]
                        self.assertEqual(isolation, "REPEATABLE-READ")
                        with patch.dict(frappe.conf, {"telectro_assignment_history_capture": capture_enabled}):
                            return telectro_claim.telectro_claim_ticket(ticket)
                    finally:
                        frappe.db.rollback()
                        frappe.destroy()

                with patch.object(telectro_claim, "_require_claim_authorization", side_effect=pause_after_preliminary):
                    with ThreadPoolExecutor(max_workers=1) as executor:
                        future = executor.submit(claim)
                        try:
                            self.assertTrue(preliminary_passed.wait(15))
                            frappe.db.set_value(coverage.doctype, coverage.name, "user", other)
                            self.fixture.commit()
                        finally:
                            revocation_committed.set()
                        self.assertEqual(future.result(timeout=20), {"ok": 0, "reason": "not_authorized"})

                self.assertIn(frappe.db.get_value("HD Ticket", ticket, "_assign"), (None, "", "[]"))
                self.assertFalse(frappe.db.exists("ToDo", {
                    "reference_type": "HD Ticket", "reference_name": ticket, "status": "Open",
                }))
                for doctype in (
                    "TELECTRO Ticket Assignment History", "TELECTRO Assignment Capture Receipt",
                    "TELECTRO Task Notification Intent",
                ):
                    self.assertFalse(frappe.db.exists(doctype, {"ticket": ticket}))
