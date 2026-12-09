"""Focused managed-classification entry and MariaDB lock-boundary regressions."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.api import v1, v2
from frappe.client import save, set_value
from frappe.desk.form.save import savedocs

from telephony import authority_state, managed_ticket_classification as classification
from telephony.managed_ticket_promotion import PENDING_INTAKE
from telephony.structured_email_intake import PendingIntakeMail, _synthetic_intake
from telephony.telectro_claim import _normalize_assignment, telectro_handoff_ticket
from telephony.tests import test_managed_ticket_promotion as promotion


class TestManagedClassificationLock(TestCase):
    def setUp(self):
        self.fixture = promotion.TestManagedTicketPromotion()
        self.fixture.setUp()
        self.ticket = self.pending = None
        self.addCleanup(self._assert_fixture_cleanup)
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.fixture._start_email_authority()
        self.fixture._authority_rule("Service", area="CCTV")
        self.rule = self.fixture._authority_rule("Service", area="SIM")
        self.owner = self.fixture._technician("route-owner", "CCTV", "SIM")
        self.other = self.fixture._technician("other-route-user", "CCTV", "SIM")
        self.fixture.commit()
        self.submission, pending, _ = self.fixture._authorized_message()
        self.pending = pending.name
        self.ticket = str(pending.promoted_ticket)
        self.customer = self.fixture.relationship.erp_customer
        _normalize_assignment(self.ticket, self.owner)
        self.fixture.commit()
        self.facts = _synthetic_intake.get()
        self.site = frappe.local.site
        self.parent_connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]

    def _assert_fixture_cleanup(self):
        for doctype, name in self.fixture.fixture_documents:
            self.assertFalse(frappe.db.exists(doctype, name), (doctype, name))
        for member in getattr(self.fixture, "fixture_team_members", ()):
            self.assertFalse(frappe.db.exists("HD Team Member", member))
        if self.ticket:
            self.assertFalse(frappe.db.exists("HD Ticket", self.ticket))
            self.assertFalse(frappe.db.exists("ToDo", {"reference_type": "HD Ticket", "reference_name": self.ticket}))
            self.assertFalse(frappe.db.exists("Comment", {
                "reference_doctype": "HD Ticket", "reference_name": self.ticket,
            }))
            self.assertFalse(frappe.db.exists("DocShare", {"share_doctype": "HD Ticket", "share_name": self.ticket}))
            for doctype in (
                "TELECTRO Ticket Assignment History", "TELECTRO Assignment Handoff Log",
                "TELECTRO Assignment Capture Receipt", "TELECTRO Task Notification Intent",
            ):
                self.assertFalse(frappe.db.exists(doctype, {"ticket": self.ticket}))
        if self.pending:
            self.assertFalse(frappe.db.exists(PENDING_INTAKE, self.pending))
            self.assertFalse(frappe.db.exists(promotion.RECEIPT, {"pending_intake": self.pending}))
        self.assertFalse(frappe.db.exists("Email Queue Recipient", {"recipient": self.fixture.sender}))

    def _doc(self, area="SIM", *, for_update=False):
        ticket = frappe.get_doc("HD Ticket", self.ticket, for_update=for_update)
        ticket.custom_service_area = area
        return ticket

    def _area(self):
        return frappe.db.get_value("HD Ticket", self.ticket, "custom_service_area")

    def _in_connection(self, verify):
        frappe.init(site=self.site, force=True)
        frappe.connect()
        frappe.set_user(self.owner)
        token = _synthetic_intake.set(self.facts)
        try:
            self.assertEqual(frappe.db.sql("SELECT @@tx_isolation")[0][0], "REPEATABLE-READ")
            self.assertNotEqual(frappe.db.sql("SELECT CONNECTION_ID()")[0][0], self.parent_connection)
            return verify()
        finally:
            _synthetic_intake.reset(token)
            frappe.db.rollback()
            frappe.destroy()

    def test_desk_client_and_native_classification_use_one_locked_policy_read(self):
        frappe.set_user(self.owner)
        updates = (
            lambda: set_value("HD Ticket", self.ticket, {"custom_service_area": "SIM"}),
            lambda: save(self._doc().as_dict()),
            lambda: savedocs(self._doc().as_json(), "Save"),
            lambda: self._doc().save(),
        )
        for update in updates:
            with (
                self.subTest(update=update),
                patch.object(classification, "current_service_entitlements",
                             wraps=classification.current_service_entitlements) as authority,
            ):
                update()
                self.assertEqual(self._area(), "SIM")
                authority.assert_called_once_with(self.customer, None)
                self.assertIsNone(classification._preflight.get())
            frappe.db.rollback()

    def test_rest_ordinary_updates_and_gate_with_no_late_authority(self):
        frappe.set_user(self.owner)
        for endpoint in (v1.update_doc, v2.update_doc):
            with self.subTest(endpoint=endpoint):
                for values in ({"subject": "Synthetic ordinary REST edit"}, {"custom_service_area": "SIM"}):
                    with (
                        patch.object(v1, "get_request_form_data", return_value=values.copy()),
                        patch.object(frappe.local, "form_dict", frappe._dict(values), create=True),
                        patch.object(classification, "current_service_entitlements") as authority,
                    ):
                        if "subject" in values:
                            endpoint("HD Ticket", self.ticket)
                            self.assertEqual(frappe.db.get_value("HD Ticket", self.ticket, "subject"),
                                             "Synthetic ordinary REST edit")
                        else:
                            with self.assertRaisesRegex(frappe.PermissionError, "authorized preflight"):
                                endpoint("HD Ticket", self.ticket)
                        authority.assert_not_called()
                    frappe.db.rollback()
        with patch.object(classification, "current_service_entitlements") as authority:
            token = _synthetic_intake.set(None)
            try:
                with self.assertRaises(frappe.PermissionError):
                    self._doc().save()
            finally:
                _synthetic_intake.reset(token)
            authority.assert_not_called()
        with patch.object(classification, "current_service_entitlements") as authority:
            ticket = self._doc()
            ticket._original_modified = ticket.modified
            ticket.check_if_latest()  # Document-method dispatch reaches this before save.
            with self.assertRaisesRegex(frappe.PermissionError, "authorized preflight"):
                ticket.save()
            authority.assert_not_called()
        self.assertEqual(self._area(), "CCTV")

    def test_receiving_and_enrollment_gates_and_unchanged_route(self):
        frappe.set_user(self.owner)
        with patch.object(classification, "current_service_entitlements") as authority:
            self._doc("CCTV").save()
            frappe.db.rollback()
            for disabled in (
                replace(self.facts, allow_promotion=False),
                replace(self.facts, receiving=(self.fixture.account.name, "not-the-enrolled-folder")),
                replace(self.facts, enrollment=replace(self.facts.enrollment, dedicated_service_area="CCTV")),
            ):
                token = _synthetic_intake.set(disabled)
                try:
                    with self.assertRaisesRegex(frappe.PermissionError, "outside the authorized route"):
                        self._doc().save()
                finally:
                    _synthetic_intake.reset(token)
                    frappe.db.rollback()
            authority.assert_not_called()
        frappe.set_user(self.other)
        with self.assertRaises(frappe.PermissionError):
            self._doc().save()
        self.assertEqual(self._area(), "CCTV")

    def test_preflight_rejects_wrong_actor_ticket_route_and_transaction(self):
        frappe.set_user(self.owner)
        previous = self._doc("CCTV")
        proposed = self._doc()
        route = ("SIM", previous.agent_group, previous.custom_site_group)
        with classification._classification_preflight(previous, self.pending, route, document=proposed):
            evidence = classification._preflight.get()
            current = frappe.get_doc("HD Ticket", self.ticket, for_update=True)
            with self.assertRaisesRegex(frappe.PermissionError, "authorized preflight"):
                classification.eligible_destination(self._doc(), "SIM", self.owner, previous=current)
            with self.assertRaises(classification.ClassificationConflict):
                classification.eligible_destination(proposed, "CCTV", self.owner, previous=current)
            other_name = proposed.name
            proposed.name = f"other-{other_name}"
            with self.assertRaises(classification.ClassificationConflict):
                classification.eligible_destination(proposed, "SIM", self.owner, previous=current)
            proposed.name = other_name
            frappe.set_user(self.other)
            with self.assertRaisesRegex(frappe.PermissionError, "authorized preflight"):
                classification.eligible_destination(proposed, "SIM", self.owner, previous=current)
            frappe.set_user(self.owner)
            self.assertEqual(classification.eligible_destination(proposed, "SIM", self.owner, previous=current), "SIM")
            frappe.db.rollback()
            with self.assertRaisesRegex(frappe.PermissionError, "authorized preflight"):
                classification.eligible_destination(proposed, "SIM", self.owner, previous=current)
        self.assertIsNone(classification._preflight.get())
        self.assertFalse(evidence.active)

        with classification._classification_preflight(previous, self.pending, route, document=proposed):
            current = frappe.get_doc("HD Ticket", self.ticket, for_update=True)
            self.fixture.commit()
            with self.assertRaisesRegex(frappe.PermissionError, "authorized preflight"):
                classification.eligible_destination(proposed, "SIM", self.owner, previous=current)
        self.assertIsNone(classification._preflight.get())

    def test_normalized_route_mismatch_fails_before_any_mutation(self):
        original = classification.validate_classification

        def change_after_discovery(ticket):
            ticket.custom_site_group = "Pilot Sites"
            return original(ticket)

        with (
            patch.object(classification, "validate_classification", side_effect=change_after_discovery),
            patch.object(classification, "current_service_entitlements",
                         wraps=classification.current_service_entitlements) as policy,
            self.assertRaises(classification.ClassificationConflict),
        ):
            self._doc().save()
        policy.assert_called_once_with(self.customer, None)
        self.assertEqual(self._area(), "CCTV")

    def test_receiver_handoff_reuses_preflight_with_current_owner(self):
        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 0}),
            patch.object(frappe.db, "commit", side_effect=self.fixture.commit),
            patch("telephony.telectro_claim._notify_controlled_handoff_receiver") as notify,
            patch.object(classification, "current_service_entitlements",
                         wraps=classification.current_service_entitlements) as policy,
        ):
            result = telectro_handoff_ticket(self.ticket, self.other, "Synthetic receiver handoff", "SIM")
        self.assertEqual((result["ok"], result["from"], result["to"]), (1, self.owner, self.other))
        self.assertEqual(self._area(), "SIM")
        policy.assert_called_once_with(self.customer, None)
        notify.assert_called_once()
        self.assertIsNone(classification._preflight.get())

    def test_receiver_handoff_failure_rolls_back_under_the_root(self):
        def fail_after_audit(**kwargs):
            authority_state._require_root()
            self.assertEqual(self._area(), "SIM")
            self.assertEqual(frappe.db.count("TELECTRO Assignment Handoff Log", {"ticket": self.ticket}), 1)
            raise RuntimeError("Synthetic failure during receiver handoff")

        with (
            patch.dict(frappe.conf, {"telectro_assignment_history_capture": 0}),
            patch("telephony.telectro_claim._notify_controlled_handoff_receiver", side_effect=fail_after_audit),
            self.assertRaisesRegex(RuntimeError, "failure during receiver handoff"),
        ):
            telectro_handoff_ticket(self.ticket, self.other, "Synthetic rollback", "SIM")
        self.assertEqual(self._area(), "CCTV")
        self.assertFalse(frappe.db.exists("TELECTRO Assignment Handoff Log", {"ticket": self.ticket}))
        self.assertEqual(frappe.db.get_all("ToDo", filters={
            "reference_type": "HD Ticket", "reference_name": self.ticket, "status": "Open",
        }, pluck="allocated_to"), [self.owner])
        self.assertIsNone(authority_state._active_root.get())

    def test_customer_contention_then_revocation_uses_current_policy(self):
        frappe.db.get_value("Customer", self.customer, "name", for_update=True)
        contended, proceed = Event(), Event()

        def classify():
            self.assertEqual(frappe.db.get_value(promotion.RULE, self.rule.name, "decision"), "Allow")
            get_value = frappe.db.get_value

            def observe(doctype, filters=None, *args, **kwargs):
                if (doctype, filters) == ("Customer", self.customer) and kwargs.get("for_update"):
                    self.assertIs(kwargs.get("wait"), False)
                    try:
                        return get_value(doctype, filters, *args, **kwargs)
                    except frappe.QueryTimeoutError:
                        contended.set()
                        self.assertTrue(proceed.wait(15))
                        raise
                return get_value(doctype, filters, *args, **kwargs)

            with (
                patch.object(frappe.local.db, "get_value", side_effect=observe),
                self.assertRaises(frappe.QueryTimeoutError),
            ):
                self._doc().save()
            self.assertEqual(frappe.db.get_value(promotion.RULE, self.rule.name, "decision"), "Allow")
            frappe.db.rollback()
            with self.assertRaisesRegex(frappe.PermissionError, "outside the authorized route"):
                self._doc().save()
            self.assertEqual(get_value(promotion.RULE, self.rule.name, "decision", for_update=True), "Deny")

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self._in_connection, classify)
            try:
                self.assertTrue(contended.wait(15), "Classification did not reach the Customer lock")
                with self.assertRaises(frappe.QueryTimeoutError):
                    frappe.db.get_value(PENDING_INTAKE, self.pending, "name", for_update=True, wait=False)
                self.assertEqual(str(frappe.db.get_value(
                    "HD Ticket", self.ticket, "name", for_update=True, wait=False,
                )), self.ticket)
                frappe.db.set_value(promotion.RULE, self.rule.name, "decision", "Deny")
                self.fixture.commit()
            finally:
                frappe.db.rollback()
                proceed.set()
            future.result(timeout=20)
        self.assertEqual(self._area(), "CCTV")
        print("MariaDB classification: Pending held, Customer NOWAIT conflict, Ticket NOWAIT available; stale Allow, current Deny.")

    def test_concurrent_ticket_context_change_rejects_without_more_policy_locks(self):
        campus = self.fixture._authority_campus("Concurrent change")
        prepared, changed = Event(), Event()
        read_policy = classification.current_service_entitlements

        def pause(customer, requested_campus):
            rules = read_policy(customer, requested_campus)
            prepared.set()
            self.assertTrue(changed.wait(15))
            return rules

        def classify():
            with self.assertRaises(classification.ClassificationConflict):
                self._doc().save()

        with (
            patch.object(classification, "current_service_entitlements", side_effect=pause) as policy,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            future = executor.submit(self._in_connection, classify)
            try:
                self.assertTrue(prepared.wait(15))
                row = frappe.db.get_value("HD Ticket", self.ticket, ["name", "modified"],
                                          as_dict=True, for_update=True, wait=False)
                frappe.db.set_value("HD Ticket", self.ticket, "custom_site_group",
                                    campus.name, update_modified=False)
                self.fixture.commit()
            finally:
                frappe.db.rollback()
                changed.set()
            future.result(timeout=20)
        policy.assert_called_once_with(self.customer, None)
        self.assertEqual(frappe.db.get_value(
            "HD Ticket", self.ticket, ["modified", "custom_site_group", "custom_service_area"],
        ), (row.modified, campus.name, "CCTV"))
        print("MariaDB classification: preflight held policy, concurrent Ticket NOWAIT update committed, stale Campus rejected.")

    def test_promoted_reply_and_classification_serialize_pending_before_ticket(self):
        inbound_ready, pending_conflict, inbound_committed = Event(), Event(), Event()
        original = PendingIntakeMail._reply_to_promoted

        def reply(mail, *args, **kwargs):
            inbound_ready.set()
            self.assertTrue(pending_conflict.wait(15))
            self.assertEqual(str(frappe.db.get_value(
                "HD Ticket", self.ticket, "name", for_update=True, wait=False,
            )), self.ticket)
            return original(mail, *args, **kwargs)

        def classify():
            self.assertTrue(inbound_ready.wait(15))
            get_value = frappe.db.get_value

            def observe(doctype, filters=None, *args, **kwargs):
                if (doctype, filters) == (PENDING_INTAKE, self.pending) and kwargs.get("for_update"):
                    with self.assertRaises(frappe.QueryTimeoutError):
                        get_value(doctype, filters, *args, **kwargs, wait=False)
                    pending_conflict.set()
                    self.assertTrue(inbound_committed.wait(15))
                return get_value(doctype, filters, *args, **kwargs)

            with patch.object(frappe.local.db, "get_value", side_effect=observe):
                try:
                    self._doc().save()
                except (classification.ClassificationConflict, frappe.TimestampMismatchError):
                    frappe.db.rollback()
                    return "stale"
                self.assertEqual(self._area(), "SIM")
                return "classified"

        with patch.object(PendingIntakeMail, "_reply_to_promoted", reply), ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self._in_connection, classify)
            try:
                _, pending, receipt = self.fixture._authorized_message(
                    reply_to=self.submission, submitted="Synthetic reply for the same Ticket.",
                )
                self.assertEqual(pending.name, self.pending)
                self.assertEqual(receipt.disposition, "Authorized Ticket Reply")
            finally:
                inbound_committed.set()
                inbound_ready.set()
            outcome = future.result(timeout=20)
        self.assertEqual(self._area(), "CCTV")  # Worker deliberately rolls its save back.
        if outcome == "stale":
            frappe.set_user(self.owner)
            self._doc().save()
            self.assertEqual(self._area(), "SIM")
        print(f"MariaDB inbound and classification: shared Pending NOWAIT conflict, inbound Ticket NOWAIT available; {outcome}.")
