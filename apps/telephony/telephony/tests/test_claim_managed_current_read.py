"""Installed-site Claim authorization under MariaDB REPEATABLE READ."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import patch

import frappe

from telephony import telectro_claim
from telephony.managed_ticket_promotion import promoted_pending
from telephony.tests import test_managed_ticket_promotion as promotion


class TestManagedClaimCurrentRead(TestCase):
    def setUp(self):
        self.fixture = promotion.TestManagedTicketPromotion()
        self.fixture.setUp()
        self.promoted_pairs = []
        self.addCleanup(self._assert_fixture_cleanup)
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
        ticket, _ = self._promote_ticket()
        return ticket, coverage, claimant, other

    def _promote_ticket(self):
        _, raw = self.fixture._message()
        pending = self.fixture._receive(raw).reference_name
        ticket = str(frappe.db.get_value(promotion.PENDING_INTAKE, pending, "promoted_ticket"))
        self.assertNotEqual(ticket, "None")
        self.promoted_pairs.append((ticket, pending))
        return ticket, pending

    def _assert_fixture_cleanup(self):
        for ticket, pending in self.promoted_pairs:
            self.assertFalse(frappe.db.exists("HD Ticket", ticket))
            self.assertFalse(frappe.db.exists(promotion.PENDING_INTAKE, pending))
            self.assertFalse(frappe.db.exists("ToDo", {"reference_type": "HD Ticket", "reference_name": ticket}))
            for doctype in (
                "TELECTRO Ticket Assignment History", "TELECTRO Assignment Capture Receipt",
                "TELECTRO Task Notification Intent",
            ):
                self.assertFalse(frappe.db.exists(doctype, {"ticket": ticket}))

    def _assert_unassigned(self, ticket):
        self.assertIn(frappe.db.get_value("HD Ticket", ticket, "_assign"), (None, "", "[]"))
        self.assertFalse(frappe.db.exists("ToDo", {
            "reference_type": "HD Ticket", "reference_name": ticket, "status": "Open",
        }))
        for doctype in (
            "TELECTRO Ticket Assignment History", "TELECTRO Assignment Capture Receipt",
            "TELECTRO Task Notification Intent",
        ):
            self.assertFalse(frappe.db.exists(doctype, {"ticket": ticket}))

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

                def pause_after_preliminary(ticket_name, user, **options):
                    decision = authorize(ticket_name, user, **options)
                    for_update = options.get("for_update", False)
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

                self._assert_unassigned(ticket)

    def test_discovered_pending_must_still_represent_the_exact_ticket(self):
        ticket, _, claimant, _ = self._ticket_and_coverage()
        other_ticket, other_pending = self._promote_ticket()
        self.assertNotEqual(ticket, other_ticket)
        frappe.set_user(claimant)
        for capture_enabled in (0, 1):
            with (
                self.subTest(capture_enabled=capture_enabled),
                patch.dict(frappe.conf, {"telectro_assignment_history_capture": capture_enabled}),
                patch("telephony.managed_ticket_promotion.promoted_pending", return_value=other_pending),
                patch.object(frappe.db, "get_value", wraps=frappe.db.get_value) as read,
                patch("telephony.time_booking_assignment_capture._lock_ticket") as recorder_lock,
            ):
                self.assertEqual(telectro_claim.telectro_claim_ticket(ticket), {
                    "ok": 0, "reason": "not_authorized",
                })
                self.assertTrue(any(
                    call.args[:2] == (promotion.PENDING_INTAKE, other_pending) and call.kwargs.get("for_update")
                    for call in read.call_args_list
                ))
                self.assertFalse(any(
                    call.args and call.args[0] == "HD Ticket" and call.kwargs.get("for_update")
                    for call in read.call_args_list
                ))
                recorder_lock.assert_not_called()
                self._assert_unassigned(ticket)

    def test_snapshot_predating_promotion_cannot_claim_ticket_as_ordinary(self):
        claimant = self.fixture._technician("before-promotion", "CCTV")
        self.fixture._employee(claimant)
        site = frappe.local.site
        snapshot_open = Event()
        promotion_committed = Event()
        self.fixture.commit()
        self.fixture.fixture_committed = True

        def claim():
            frappe.init(site=site, force=True)
            frappe.connect()
            frappe.set_user(claimant)
            try:
                self.assertEqual(frappe.db.sql("SELECT @@tx_isolation")[0][0], "REPEATABLE-READ")
                self.assertTrue(frappe.db.get_value("User", claimant, "enabled"))
                snapshot_open.set()
                self.assertTrue(promotion_committed.wait(10))
                self.assertIsNone(frappe.db.get_value("HD Ticket", ticket, "name"))
                self.assertIsNone(promoted_pending(ticket))
                with (
                    patch.dict(frappe.conf, {"telectro_assignment_history_capture": 0}),
                    patch.object(frappe.db, "get_value", wraps=frappe.db.get_value) as read,
                ):
                    result = telectro_claim.telectro_claim_ticket(ticket)
                    self.assertFalse(any(
                        call.args and call.args[0] == "HD Ticket" and call.kwargs.get("for_update")
                        for call in read.call_args_list
                    ))
                return result
            finally:
                frappe.db.rollback()
                frappe.destroy()

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(claim)
            try:
                self.assertTrue(snapshot_open.wait(10))
                ticket, pending = self._promote_ticket()
                self.fixture.commit()
            finally:
                promotion_committed.set()
            self.assertEqual(future.result(timeout=15), {"ok": 0, "reason": "not_authorized"})

        self._assert_unassigned(ticket)
        self.assertEqual(promoted_pending(ticket), pending)
        frappe.set_user(claimant)
        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 0}),
            patch.object(frappe.db, "commit", side_effect=self.fixture.commit),
        ):
            self.assertEqual(telectro_claim.telectro_claim_ticket(ticket), {
                "ok": 1, "ticket": ticket, "assigned_to": claimant,
            })

    def test_managed_pending_contention_serializes_before_ticket_in_both_modes(self):
        claimant = self.fixture._technician("pending-lock-claimant", "CCTV")
        self.fixture._employee(claimant)
        site = frappe.local.site
        parent_connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
        for capture_enabled in (0, 1):
            with self.subTest(capture_enabled=capture_enabled):
                frappe.set_user("Administrator")
                ticket, pending = self._promote_ticket()
                self.fixture.commit()
                self.fixture.fixture_committed = True
                self.assertEqual(
                    frappe.db.get_value(promotion.PENDING_INTAKE, pending, "name", for_update=True), pending,
                )
                contention = Event()
                proceed = Event()

                def claim():
                    frappe.init(site=site, force=True)
                    frappe.connect()
                    frappe.set_user(claimant)
                    try:
                        connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
                        get_value = frappe.db.get_value

                        def probe(doctype, filters=None, *args, **kwargs):
                            if (doctype == promotion.PENDING_INTAKE and filters == pending
                                    and kwargs.get("for_update")):
                                with self.assertRaises(frappe.QueryTimeoutError):
                                    get_value(doctype, filters, *args, **kwargs, wait=False)
                                contention.set()
                                self.assertTrue(proceed.wait(10))
                            return get_value(doctype, filters, *args, **kwargs)

                        with (
                            patch.dict(frappe.conf, {"telectro_assignment_history_capture": capture_enabled}),
                            patch.object(frappe.local.db, "get_value", side_effect=probe),
                        ):
                            return connection, telectro_claim.telectro_claim_ticket(ticket)
                    finally:
                        frappe.db.rollback()
                        frappe.destroy()

                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(claim)
                    try:
                        self.assertTrue(contention.wait(10), "Claim did not contend on Pending Intake")
                        self.assertEqual(str(frappe.db.get_value(
                            "HD Ticket", ticket, "name", for_update=True, wait=False,
                        )), ticket)
                    finally:
                        frappe.db.rollback()
                        proceed.set()
                    connection, result = future.result(timeout=15)
                self.assertNotEqual(connection, parent_connection)
                self.assertEqual(result, {"ok": 1, "ticket": ticket, "assigned_to": claimant})
                self.assertEqual(frappe.get_all("ToDo", filters={
                    "reference_type": "HD Ticket", "reference_name": ticket, "status": "Open",
                }, pluck="allocated_to"), [claimant])
                self.assertEqual(frappe.db.count("TELECTRO Ticket Assignment History", {"ticket": ticket}), capture_enabled)
                self.assertEqual(frappe.db.count("TELECTRO Assignment Capture Receipt", {"ticket": ticket}), capture_enabled)
                self.assertEqual(frappe.db.count("TELECTRO Task Notification Intent", {"ticket": ticket}), 1)
                print(f"Managed Claim capture={capture_enabled}: independent Pending NOWAIT contention, Ticket available, one Claim")
