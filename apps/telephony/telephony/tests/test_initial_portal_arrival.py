"""Focused disposable-site regressions for initial Portal Ticket arrival."""

from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.model.base_document import get_controller

from telephony import initial_portal_arrival as arrival
from telephony import task_notification_email as delivery
from telephony import telectro_claim, ticket_intake_method
from telephony.managed_email_delivery import TransportResult
from telephony.task_notification_outbox import INTENT_DOCTYPE
from telephony.task_notification_policy import INITIAL_ARRIVAL, task_notification_event_key
from telephony.tests import test_customer_ticket_followup

_Fixtures = test_customer_ticket_followup.TestCustomerTicketFollowup
_TECH_ROLE = "TELECTRO-POC Role - Tech"


class TestInitialPortalArrival(TestCase):
    # Use the accepted synthetic identities, independent DB reads and cleanup.
    setUp = _Fixtures.setUp
    _user = _Fixtures._user
    _staff = _Fixtures._staff
    _pool_member = _Fixtures._pool_member
    _reopening_fixture = _Fixtures._reopening_fixture
    _cleanup = _Fixtures._cleanup
    _fresh = _Fixtures._fresh
    _snapshot = _Fixtures._snapshot
    _delivery_config = _Fixtures._delivery_config
    _share = _Fixtures._share

    def _cleanup_fixture(self):
        history_doctype = "TELECTRO Ticket Assignment History"
        if self.tickets:
            histories = frappe.get_all(history_doctype, {"ticket": ("in", self.tickets)}, pluck="name")
            if histories:
                frappe.db.delete("Version", {"ref_doctype": history_doctype, "docname": ("in", histories)})
        _Fixtures._cleanup_fixture(self)

    def _payload(self, area, **values):
        return {
            "subject": f"{self.label} confidential subject",
            "description": "Private Customer details and attachment private.pdf",
            "ticket_type": "Service Request",
            "custom_request_type": "Other",
            "custom_request_source": "Customer",
            "custom_service_area": area,
            "custom_site_group": frappe.db.get_value("Location", {
                "is_group": 1, "custom_customer": self.identity["custom_customer"],
            }),
            **values,
        }

    def _create(self, area="Routing", **values):
        payload = self._payload(area, **values)
        self.assertTrue(payload["custom_site_group"])
        frappe.set_user(self.actor)
        try:
            result = ticket_intake_method.create_portal_ticket(payload)
        finally:
            frappe.set_user("Administrator")
        self.tickets.append(result.name)
        frappe.db.commit()
        return result.name

    def _technician(self, area="Routing", **roles):
        user = self._staff() if not roles else self._user(roles["user_type"], roles["roles"])
        self._pool_member(None, user, team=area)
        return user

    def _coverage(self, user, area="Routing"):
        return self._reopening_fixture(
            "TELECTRO Service Coverage", enabled=1, customer=self.identity["custom_customer"],
            campus=self._payload(area)["custom_site_group"], coverage_scope="Customer/Campus",
            service_area=area, user=user, coverage_role="Primary",
        )

    def _intents(self, ticket):
        return [row for row in self._snapshot(ticket)["intents"] if row.action == INITIAL_ARRIVAL]

    def _assert_arrival(self, ticket, expected):
        state = self._snapshot(ticket)
        intents = self._intents(ticket)
        self.assertEqual({row.recipient for row in intents}, set(expected))
        self.assertEqual(len(intents), len(expected))
        self.assertCountEqual(state["alerts"], [row.notification_log for row in intents])
        self.assertEqual(state["ticket"]["status"], "Open")
        self.assertIn(state["ticket"]["_assign"], (None, "", "[]"))
        self.assertFalse(state["assignments"])
        self.assertFalse(state["ticket"]["first_responded_on"])
        self.assertFalse(state["resolutions"] or state["reopenings"])
        self.assertEqual(state["queue"] + state["linked_queue"], 0)
        self.assertEqual(len(state["messages"]), 1)
        self.assertEqual(state["messages"][0].custom_telectro_audience, "Customer")
        for row in intents:
            self.assertEqual((row.in_app_status, row.email_status), ("Created", "Pending"))
            self.assertEqual(row.name, task_notification_event_key(
                ticket=str(ticket), action=INITIAL_ARRIVAL, event_id=row.event_id, recipient=row.recipient,
            ))
            alert = self._fresh(lambda: frappe.get_doc("Notification Log", row.notification_log))
            self.assertEqual(alert.for_user, row.recipient)
            self.assertIn("New Ticket is ready to claim", alert.subject)
            self.assertNotIn("confidential", alert.subject)
            self.assertNotIn("private.pdf", alert.email_content)
            self.assertNotIn(self.actor, alert.email_content)

    def _dispatch(self, *, enabled, transport, cutoff="2000-01-01"):
        with self._delivery_config(), patch.object(delivery, "transmit", side_effect=transport) as transmit:
            if enabled:
                frappe.conf.task_notification_email[INITIAL_ARRIVAL] = {"enabled": True, "eligible_since": cutoff}
            states = delivery.dispatch()
            return states, transmit

    def _one(self):
        user = self._technician()
        ticket = self._create()
        name, = [row.name for row in self._intents(ticket) if row.recipient == user]
        return ticket, user, name

    def _worker_config(self):
        with self._delivery_config():
            frappe.conf.task_notification_email[INITIAL_ARRIVAL] = {
                "enabled": True, "eligible_since": "2000-01-01",
            }
            return delivery._config()

    def _claim(self, ticket, user, *, history, release=False):
        frappe.set_user(user)
        try:
            with patch.object(telectro_claim, "_assignment_history_capture_enabled", return_value=history):
                result = telectro_claim.telectro_claim_ticket(str(ticket))
                self.assertEqual(result.get("ok"), 1, result)
                if release:
                    result = telectro_claim.telectro_release_ticket(str(ticket), "Synthetic test release")
                    self.assertEqual(result.get("ok"), 1, result)
                    frappe.db.commit()
        finally:
            frappe.set_user("Administrator")

    def test_routing_and_pabx_fan_out_from_native_portal_creation(self):
        alfa, bravo = self._technician(), self._technician()
        charlie = self._technician("PABX")
        for area, recipients in (("Routing", (alfa, bravo)), ("PABX", (charlie,))):
            with self.subTest(area=area):
                with patch("frappe.realtime.emit_via_redis") as realtime:
                    ticket = self._create(area)
                rooms = [args[2] for args, _ in realtime.call_args_list if args[0] == "notification"]
                self.assertCountEqual(rooms, [f"user:{user}" for user in recipients])
                self._assert_arrival(ticket, recipients)

    def test_coverage_restricts_team_and_empty_pool_is_valid(self):
        eligible = self._technician()
        self._technician()
        wrong_team = self._technician("PABX")
        match = self._coverage(eligible)
        self._coverage(wrong_team)
        self._assert_arrival(self._create(), (eligible,))
        frappe.db.set_value("TELECTRO Service Coverage", match, "enabled", 0)
        self._assert_arrival(self._create(), ())

    def test_pool_excludes_disabled_external_mixed_and_non_technicians(self):
        eligible = self._technician()
        disabled = self._technician()
        frappe.db.set_value("User", disabled, "enabled", 0)
        self._technician(user_type="System User", roles=(_TECH_ROLE,))
        self._technician(user_type="System User", roles=("Agent",))
        self._technician(user_type="Website User", roles=("Customer", _TECH_ROLE))
        self._technician(user_type="System User", roles=("Agent", _TECH_ROLE, "Customer"))
        self._technician(user_type="System User", roles=("Agent", _TECH_ROLE, "TELECTRO-POC Role - Partner"))
        for user in ("Guest", "Administrator"):
            self._pool_member(None, user, team="Routing")
        self._assert_arrival(self._create(), (eligible,))

    def test_late_assignment_and_inconsistent_mirror_prevent_capture(self):
        user = self._technician()
        native_create = ticket_intake_method.native_create
        for mode in ("ToDo", "mirror"):
            with self.subTest(mode=mode):
                def create_and_assign(*args):
                    result = native_create(*args)
                    if mode == "ToDo":
                        telectro_claim._normalize_assignment(str(result.name), user, note="Late native ownership")
                    else:
                        frappe.db.set_value("HD Ticket", result.name, "_assign", "malformed")
                    return result

                with patch.object(ticket_intake_method, "native_create", side_effect=create_and_assign):
                    ticket = self._create()
                self.assertEqual(self._intents(ticket), [])
                self.assertTrue(self._snapshot(ticket)["ticket"]["_assign"])

    def test_direct_owner_and_unsupported_context_do_not_capture(self):
        user = self._technician()
        with patch("telephony.telectro_round_robin.resolve_ticket_routing_policy",
                   return_value={"target_user": user, "reason": "Synthetic direct owner"}):
            ticket = self._create()
        self.assertEqual(self._intents(ticket), [])
        self.assertTrue(self._snapshot(ticket)["assignments"])
        self.assertEqual(self._intents(self._create(agent_group="PABX")), [])
        self.assertEqual(self._intents(self._create("Other")), [])

    def test_partner_fulfilment_and_contextual_assignment_do_not_capture(self):
        user = self._technician()
        partner = frappe.db.get_value("TELECTRO Partner", {"enabled": 1}, "name")
        self.assertTrue(partner)
        ticket = self._create(custom_fulfilment_party="Partner", custom_fulfilment_partner=partner)
        self.assertEqual(self._intents(ticket), [])
        self.assertTrue(self._snapshot(ticket)["assignments"])

        self._coverage(user)
        with (
            patch("telephony.telectro_round_robin.get_ticket_assignment_policy",
                  return_value={"assignment_mode": "Round Robin", "coverage_scope": "Customer"}),
            patch("telephony.telectro_round_robin._native_team_assignment_state",
                  return_value={"users": [user], "last_user": ""}),
        ):
            ticket = self._create()
        self.assertEqual(self._intents(ticket), [])
        self.assertEqual([row.allocated_to for row in self._snapshot(ticket)["assignments"]], [user])

    def test_manual_intake_preserves_unrelated_native_email_notification(self):
        from frappe.email.doctype.notification import notification

        self._technician()
        manual = ticket_intake_method.create_agent_ticket(self._payload("Routing", custom_request_source="Telectro"))
        self.tickets.append(manual.name)
        native = f"{self.label} unrelated native Email Notification"
        manual.flags.notifications = [frappe._dict(name=native, event="New")]
        with patch.object(notification, "evaluate_alert") as evaluate:
            manual.run_notifications("after_insert")
        evaluate.assert_called_once()
        self.assertEqual(evaluate.call_args.args[1], native)
        frappe.db.commit()
        self.assertEqual(self._intents(manual.name), [])

    def test_nested_native_save_and_repeated_capture_are_idempotent(self):
        user = self._technician()
        capture = arrival._capture_initial_arrival
        controller = get_controller("HD Ticket")
        update = controller.db_update
        nested = []

        def observe_update(ticket, *args, **kwargs):
            if ticket.custom_intake_method == "Portal":
                nested.append(ticket.name)
            return update(ticket, *args, **kwargs)

        def repeat(doc, actor):
            self.assertIn(doc.name, nested)
            fields = ("sla", "response_by", "resolution_by", "agreement_status", "first_responded_on")

            def sla_state():
                persisted = frappe.get_doc("HD Ticket", doc.name, for_update=True)
                return tuple(persisted.get(field) for field in fields)

            before = sla_state()
            capture(doc, actor)
            capture(doc, actor)
            self.assertEqual(sla_state(), before)

        with (
            patch.object(controller, "db_update", observe_update),
            patch.object(arrival, "_capture_initial_arrival", side_effect=repeat) as finalizer,
        ):
            ticket = self._create()
        finalizer.assert_called_once()
        self._assert_arrival(ticket, (user,))

    def test_partial_fan_out_failure_rolls_back_native_creation_and_alerts(self):
        recipients = (self._technician(), self._technician())
        payload = self._payload("Routing")
        original_log = arrival._create_notification_log
        created, logs = [], []

        def fail_after_first(**kwargs):
            ticket = kwargs["doc"].name
            if created:
                self.assertEqual(len(frappe.get_all(INTENT_DOCTYPE, {"ticket": ticket})), 2)
                raise RuntimeError("Synthetic second alert persistence failure")
            created.append(ticket)
            logs.append(original_log(**kwargs))
            return logs[-1]

        with patch("frappe.realtime.emit_via_redis") as realtime:
            frappe.set_user(self.actor)
            try:
                with patch.object(arrival, "_create_notification_log", side_effect=fail_after_first):
                    with self.assertRaisesRegex(RuntimeError, "second alert"):
                        ticket_intake_method.create_portal_ticket(payload)
            finally:
                frappe.set_user("Administrator")
            frappe.db.commit()
        rooms = {f"user:{user}" for user in recipients}
        self.assertFalse(any(args[0] == "notification" and args[2] in rooms
                             for args, _ in realtime.call_args_list))
        ticket, = created
        self.assertIsNone(self._snapshot(ticket)["ticket"])
        self.assertEqual(self._intents(ticket), [])
        self.assertFalse(self._fresh(lambda: frappe.db.exists("Notification Log", logs[0])))

    def test_separate_email_gate_and_generic_transport(self):
        ticket, user, name = self._one()
        for enabled, cutoff in ((False, "2000-01-01"), (True, "2999-01-01"), (True, "malformed")):
            states, transport = self._dispatch(enabled=enabled, transport=AssertionError, cutoff=cutoff)
            transport.assert_not_called()
            self.assertNotIn(name, states)
            self.assertEqual(self._intents(ticket)[0].email_status, "Pending")

        def accept(config, address, message_id, wire):
            self.assertEqual(address, user)
            self.assertIn(b"A new Ticket is ready to claim", wire)
            self.assertNotIn(b"confidential", wire)
            self.assertNotIn(b"private.pdf", wire)
            return TransportResult("Accepted", message_id, sha256(wire).hexdigest())

        states, transport = self._dispatch(enabled=True, transport=accept)
        transport.assert_called_once()
        self.assertEqual(states.get(name), "TransportAccepted", states)
        self.assertEqual(self._intents(ticket)[0].email_status, "TransportAccepted")

    def test_claim_before_reservation_and_release_with_both_capture_modes(self):
        user = self._technician()
        self._reopening_fixture("Employee", employee_name=self.label, user_id=user,
                                status="Active", company=frappe.db.get_value("Company", {}, "name"))
        for history in (False, True):
            with self.subTest(history=history):
                ticket = self._create()
                intent, = self._intents(ticket)
                self._claim(ticket, user, history=history, release=True)
                row, = self._intents(ticket)
                self.assertEqual(row.email_status, "Suppressed")
                self.assertIn(self._snapshot(ticket)["ticket"]["_assign"], (None, "", "[]"))
                states, transport = self._dispatch(enabled=True, transport=AssertionError)
                transport.assert_not_called()
                self.assertNotIn(intent.name, states)

    def test_competing_claim_between_reservation_and_preparation(self):
        ticket, _, name = self._one()
        claimant = self._technician()
        frappe.db.commit()
        config = self._worker_config()
        reservation, state = delivery._reserve(name, config["since"], initial_arrival_since=config["initial_arrival_since"])
        self.assertEqual(state, "Reserved")
        self._claim(ticket, claimant, history=False)
        self.assertEqual(delivery._prepare(name, *reservation, config), (None, "Skipped"))
        row, = self._intents(ticket)
        self.assertEqual(row.email_status, "Suppressed")

    def test_route_reversal_and_terminal_transition_retire_email(self):
        self._technician()
        for transition in ("route", "terminal"):
            with self.subTest(transition=transition):
                ticket = self._create()
                doc = frappe.get_doc("HD Ticket", ticket)
                if transition == "route":
                    doc.db_set({"custom_service_area": "PABX", "agent_group": "PABX"})
                    frappe.db.commit()
                    doc.db_set({"custom_service_area": "Routing", "agent_group": "Routing"})
                else:
                    doc.db_set({"status": "Closed", "status_category": "Closed"})
                frappe.db.commit()
                row, = self._intents(ticket)
                self.assertEqual(row.email_status, "Suppressed")
                states, transport = self._dispatch(enabled=True, transport=AssertionError)
                transport.assert_not_called()
                self.assertNotIn(row.name, states)

    def test_recipient_membership_role_account_coverage_and_read_revocation(self):
        for reason in ("membership", "role", "account", "coverage", "read"):
            with self.subTest(reason=reason):
                user = self._technician()
                covered = self._coverage(user)
                # A matching row for a non-member keeps coverage constraining the pool.
                self._coverage(self._staff())
                if reason == "read":
                    read = arrival._capture_initial_arrival

                    def share_then_capture(doc, actor):
                        self._share(doc.name, user)
                        read(doc, actor)

                    frappe.db.delete("Has Role", {"parent": user, "role": "Agent"})
                    frappe.clear_cache(user=user)
                    with patch.object(arrival, "_capture_initial_arrival", side_effect=share_then_capture):
                        ticket = self._create()
                else:
                    ticket = self._create()
                intent, = self._intents(ticket)
                if reason == "membership":
                    frappe.db.delete("HD Team Member", {"parent": "Routing", "user": user})
                elif reason == "role":
                    frappe.db.delete("Has Role", {"parent": user, "role": _TECH_ROLE})
                elif reason == "account":
                    frappe.db.set_value("User", user, "enabled", 0)
                elif reason == "coverage":
                    frappe.db.set_value("TELECTRO Service Coverage", covered, "enabled", 0)
                else:
                    frappe.db.delete("DocShare", {"share_doctype": "HD Ticket", "share_name": ticket, "user": user})
                frappe.clear_cache(user=user)
                frappe.db.commit()
                states, transport = self._dispatch(enabled=True, transport=AssertionError)
                transport.assert_not_called()
                self.assertEqual(states.get(intent.name), "Suppressed", states)
                frappe.db.set_value("TELECTRO Service Coverage", covered, "enabled", 0)
                frappe.db.commit()

    def test_committed_inflight_survives_claim_and_ambiguity_is_not_retried(self):
        for accepted in (True, False):
            with self.subTest(accepted=accepted):
                area = "Routing" if accepted else "PABX"
                user = self._technician(area)
                ticket = self._create(area)
                row, = self._intents(ticket)

                def send(config, address, message_id, wire):
                    self.assertEqual(self._intents(ticket)[0].email_status, "InFlight")
                    self._claim(ticket, user, history=False)
                    return TransportResult("Accepted", message_id, sha256(wire).hexdigest()) if accepted else None

                states, transport = self._dispatch(enabled=True, transport=send)
                transport.assert_called_once()
                self.assertEqual(states.get(row.name), "TransportAccepted" if accepted else "Ambiguous", states)
                _, repeated = self._dispatch(enabled=True, transport=AssertionError)
                repeated.assert_not_called()
