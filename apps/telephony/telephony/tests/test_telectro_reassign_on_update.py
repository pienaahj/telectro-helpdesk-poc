import unittest
from unittest import mock

from telephony import telectro_reassign_on_update as reassign


class TestPartnerFulfilmentRoutingFields(unittest.TestCase):
    def test_fulfilment_partner_is_routing_relevant(self):
        self.assertIn(
            "custom_fulfilment_partner",
            reassign.ROUTING_FIELDS,
        )


class TestReleasedTicketRouting(unittest.TestCase):
    def test_severity_only_save_keeps_released_ticket_held(self):
        old_doc = _TicketDoc(
            name="TEST-RELEASED", agent_group="SIM", custom_service_area="SIM",
            custom_contextual_assignment_hold=1, custom_severity="Sev3", _assign="[]",
        )
        doc = _TicketDoc(old_doc, custom_severity="Sev4")
        with (
            mock.patch.object(reassign, "_get_old_doc", return_value=old_doc),
            mock.patch.object(reassign, "seed_ticket_routing") as seed_routing,
            mock.patch.object(reassign, "frappe") as frappe_mock,
            mock.patch("telephony.managed_ticket_promotion.is_managed_ticket", return_value=False),
        ):
            reassign.reassign_if_routing_changed(doc)

        seed_routing.assert_not_called()
        frappe_mock.db.set_value.assert_not_called()
        self.assertEqual(doc.custom_contextual_assignment_hold, 1)
        self.assertEqual(doc._assign, "[]")


class TestNativeTeamUsersSafety(unittest.TestCase):
    def test_disabled_native_rule_returns_no_team_users(self):
        rule_name = "TEST-CCTV-ASSIGNMENT-RULE"

        with mock.patch.object(
            reassign,
            "frappe",
        ) as frappe_mock:
            frappe_mock.db.get_value.side_effect = [
                rule_name,
                1,
            ]
            frappe_mock.db.exists.return_value = True

            users = reassign._native_team_users("CCTV")

        self.assertEqual(users, [])

        self.assertEqual(
            frappe_mock.db.get_value.call_args_list,
            [
                mock.call(
                    "HD Team",
                    "CCTV",
                    "assignment_rule",
                ),
                mock.call(
                    "Assignment Rule",
                    rule_name,
                    "disabled",
                ),
            ],
        )

        frappe_mock.db.exists.assert_called_once_with(
            "Assignment Rule",
            rule_name,
        )

        frappe_mock.get_all.assert_not_called()


class _TicketDoc(dict):
    __getattr__ = dict.get

    def is_new(self):
        return False

    def get_doc_before_save(self):
        return _TicketDoc(
            name=self.name,
            custom_fulfilment_party="Partner",
            custom_fulfilment_partner="Previous Partner",
        )


class TestPartnerFulfilmentReassignment(unittest.TestCase):
    def test_partner_fulfilment_clears_contextual_hold_and_resolves_dispatch_user(self):
        doc = _TicketDoc(
            name="TEST-PARTNER-REASSIGN",
            subject="Partner reassignment proof",
            custom_fulfilment_party="Partner",
            custom_fulfilment_partner="CN Services",
            custom_contextual_assignment_hold=1,
            agent_group="Helpdesk Team",
        )

        with (
            mock.patch.object(
                reassign,
                "resolve_partner_dispatch_user",
                return_value="partner.test@local.test",
            ) as resolve_dispatch_user,
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ) as seed_ticket_routing,
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize_assignment,
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value="hendrik@local.test",
            ),
            mock.patch.object(
                reassign,
                "frappe",
            ) as frappe_mock,
        ):
            reassign.reassign_if_routing_changed(doc)

        seed_ticket_routing.assert_called_once_with(
            doc,
            method=None,
        )

        resolve_dispatch_user.assert_called_once_with(
            "CN Services"
        )

        frappe_mock.db.set_value.assert_called_once_with(
            "HD Ticket",
            "TEST-PARTNER-REASSIGN",
            "custom_contextual_assignment_hold",
            0,
            update_modified=False,
        )

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            0,
        )

        normalize_assignment.assert_called_once_with(
            "TEST-PARTNER-REASSIGN",
            "partner.test@local.test",
            note=(
                "Routing change: reassigned to Partner fulfilment | "
                "Partner reassignment proof"
            ),
        )


class TestDirectOwnerReassignment(unittest.TestCase):
    def test_direct_owner_clears_contextual_hold_when_owner_is_already_correct(self):
        target_user = "tech.owner@local.test"

        doc = _TicketDoc(
            name="TEST-DIRECT-OWNER-REASSIGN",
            subject="Direct-owner reassignment proof",
            custom_fulfilment_party="Telectro",
            custom_fulfilment_partner="",
            custom_contextual_assignment_hold=1,
            agent_group="Helpdesk Team",
        )

        with (
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ) as seed_ticket_routing,
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value={
                    "target_user": target_user,
                    "reason": "Explicit direct-owner test",
                },
            ) as resolve_policy,
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=target_user,
            ),
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize_assignment,
            mock.patch.object(
                reassign,
                "frappe",
            ) as frappe_mock,
        ):
            reassign.reassign_if_routing_changed(doc)

        seed_ticket_routing.assert_called_once_with(
            doc,
            method=None,
        )

        resolve_policy.assert_called_once_with(doc)

        frappe_mock.db.set_value.assert_called_once_with(
            "HD Ticket",
            "TEST-DIRECT-OWNER-REASSIGN",
            "custom_contextual_assignment_hold",
            0,
            update_modified=False,
        )

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            0,
        )

        normalize_assignment.assert_not_called()


class TestNativeTeamReassignment(unittest.TestCase):
    def test_routing_change_without_coverage_retires_even_a_valid_team_owner(self):
        for status in ("Open", "Closed"):
            with self.subTest(status=status):
                doc = _TicketDoc(
                    name="TEST-SIM-ROUTING-CHANGE", subject="Location changed",
                    custom_service_area="SIM", agent_group="SIM", custom_fulfilment_party="Telectro",
                    custom_site_group="New campus", status=status, custom_contextual_assignment_hold=0,
                )
                old = _TicketDoc(doc, custom_site_group="Old campus")
                with (
                    mock.patch.object(reassign, "_get_old_doc", return_value=old),
                    mock.patch.object(reassign, "seed_ticket_routing"),
                    mock.patch.object(reassign, "resolve_ticket_routing_policy", return_value=None),
                    mock.patch.object(reassign, "get_ticket_assignment_policy", return_value=None),
                    mock.patch.object(reassign, "_current_assignee", return_value="tech@example.test"),
                    mock.patch.object(reassign, "_assignment_history_capture_enabled", return_value=False),
                    mock.patch.object(reassign, "_native_team_assignment_state", return_value={}),
                    mock.patch.object(reassign, "resolve_contextual_team_assignment", return_value={}),
                    mock.patch.object(reassign, "_native_team_users") as native_users,
                    mock.patch.object(reassign, "_normalize_assignment") as assign,
                    mock.patch.object(reassign, "_advance_native_team_cursor") as advance,
                    mock.patch.object(reassign, "_release_for_native_team_assignment") as retire,
                    mock.patch.object(reassign.frappe.db, "set_value") as set_value,
                ):
                    reassign.reassign_if_routing_changed(doc)

                set_value.assert_called_once_with(
                    "HD Ticket", doc.name, "custom_contextual_assignment_hold", 1, update_modified=False,
                )
                self.assertEqual(doc.custom_contextual_assignment_hold, 1)
                self.assertEqual(doc.status, status)
                self.assertEqual(retire.call_args.args, (doc, doc.name))
                self.assertIn("without matching Service Coverage", retire.call_args.kwargs["note"])
                native_users.assert_not_called()
                assign.assert_not_called()
                advance.assert_not_called()

    def test_missing_coverage_retirement_ends_prior_assignment_episode(self):
        ticket = "TEST-RECORDED-POOL"
        owner = "tech@example.test"
        doc = _TicketDoc(
            name=ticket, custom_service_area="SIM", agent_group="SIM",
            custom_fulfilment_party="Telectro", _assign="[]",
        )
        old = _TicketDoc(doc, custom_service_area="PABX", agent_group="PABX", _assign='["tech@example.test"]')
        with (
            mock.patch.object(reassign, "_get_old_doc", return_value=old),
            mock.patch.object(reassign, "seed_ticket_routing"),
            mock.patch.object(reassign, "resolve_ticket_routing_policy", return_value=None),
            mock.patch.object(reassign, "get_ticket_assignment_policy", return_value=None),
            mock.patch.object(reassign, "_current_assignee", return_value=None),
            mock.patch.object(reassign, "_native_team_assignment_state", return_value={}),
            mock.patch.object(reassign, "resolve_contextual_team_assignment", return_value={}),
            mock.patch.object(reassign, "_assignment_history_capture_enabled", return_value=True),
            mock.patch("telephony.time_booking_assignment_history._active", return_value={"name": "EPISODE"}) as active,
            mock.patch.object(reassign, "_release_for_native_team_assignment", return_value="AUDIT") as retire,
            mock.patch.object(reassign, "_record_assignment_end") as end,
            mock.patch.object(reassign, "now_datetime", return_value="effective time"),
            mock.patch.object(reassign, "frappe") as frappe_mock,
        ):
            frappe_mock.session.user = "coordinator@example.test"
            reassign.reassign_if_routing_changed(doc)

        active.assert_called_once_with(ticket, owner)
        end.assert_called_once_with(
            ticket, owner, "EPISODE", "coordinator@example.test", "Routing Change",
            retire.call_args.kwargs["note"], "AUDIT", "effective time",
        )
        frappe_mock.db.commit.assert_not_called()

    def test_pool_retirement_cancels_all_linked_assignments_and_clears_mirror(self):
        doc = _TicketDoc(name="TEST-POOL-RETIREMENT", _assign='["previous@example.test"]')
        with (
            mock.patch.object(reassign, "_normalize_to_pool") as release,
            mock.patch.object(reassign.frappe.db, "set_value") as set_value,
        ):
            reassign._release_for_native_team_assignment(doc, doc.name, note="Routing audit")

        release.assert_called_once_with(doc.name, note="Routing audit")
        self.assertEqual(set_value.call_args_list, [
            mock.call("ToDo", {
                "reference_type": "HD Ticket", "reference_name": doc.name, "status": ("!=", "Cancelled"),
            }, "status", "Cancelled", update_modified=False),
            mock.call("HD Ticket", doc.name, "_assign", "[]", update_modified=False),
        ])
        self.assertEqual(doc._assign, "[]")

    def test_ordinary_save_preserves_manual_pool_ownership(self):
        doc = _TicketDoc(
            name="TEST-CLAIMED-POOL", custom_service_area="SIM", agent_group="SIM",
            custom_fulfilment_party="Telectro", custom_contextual_assignment_hold=1,
            _assign='["claimant@example.test"]', custom_severity="Sev4",
        )
        old = _TicketDoc(doc, custom_severity="Sev3")
        with (
            mock.patch.object(reassign, "_get_old_doc", return_value=old),
            mock.patch.object(reassign, "seed_ticket_routing") as seed,
            mock.patch.object(reassign, "_release_for_native_team_assignment") as retire,
            mock.patch.object(reassign.frappe.db, "set_value") as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)
        seed.assert_not_called()
        retire.assert_not_called()
        set_value.assert_not_called()
        self.assertEqual(doc.custom_contextual_assignment_hold, 1)
        self.assertEqual(doc._assign, '["claimant@example.test"]')

class TestContextualCoverageReassignment(unittest.TestCase):
    def test_matching_coverage_without_capable_team_member_sets_hold_and_releases_owner(
        self,
    ):
        ticket = "TEST-CONTEXTUAL-EMPTY-REASSIGN"

        doc = _TicketDoc(
            name=ticket,
            subject="Contextual empty-intersection reassignment proof",
            custom_fulfilment_party="Telectro",
            custom_fulfilment_partner="",
            custom_request_source="Customer",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="PABX",
            agent_group="PABX",
            custom_contextual_assignment_hold=0,
        )

        current_user = "tech.charlie@local.test"

        with (
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=current_user,
            ),
            # Preserve the current legacy behaviour during the RED run:
            # the present implementation sees the owner as a valid
            # native-team member and therefore keeps the assignment.
            mock.patch.object(
                reassign,
                "_native_team_users",
                return_value=[current_user],
            ),
            # These are the intended contextual integration seams.
            # create=True lets the test establish the contract before
            # the production module imports them.
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
                create=True,
                return_value={
                    "rule": "PABX - Support Rotation",
                    "users": [current_user],
                    "last_user": current_user,
                },
            ),
            mock.patch.object(
                reassign,
                "resolve_contextual_team_assignment",
                create=True,
                return_value={
                    "coverage_applies": True,
                    "coverage_rows": [
                        {
                            "user": (
                                "outside.team@telectro.co.za"
                            )
                        }
                    ],
                    "eligible_users": [],
                    "selected_user": "",
                },
            ),
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize_assignment,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_for_native_team,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            1,
        )

        normalize_assignment.assert_not_called()

        release_for_native_team.assert_called_once()

        args, kwargs = release_for_native_team.call_args

        self.assertIs(args[0], doc)
        self.assertEqual(args[1], ticket)

        self.assertIn(
            "contextual",
            kwargs["note"].lower(),
        )

    def test_contextual_coverage_replaces_native_owner_outside_eligible_population(
        self,
    ):
        ticket = "TEST-CONTEXTUAL-SELECTED-REASSIGN"

        current_user = "tech.charlie@local.test"
        selected_user = "armandt@telectro.co.za"
        rule_name = "PABX - Support Rotation"

        doc = _TicketDoc(
            name=ticket,
            subject="Contextual selected-user reassignment proof",
            custom_fulfilment_party="Telectro",
            custom_fulfilment_partner="",
            custom_request_source="Customer",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="PABX",
            agent_group="PABX",
            custom_contextual_assignment_hold=1,
        )

        with (
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=current_user,
            ),
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
                return_value={
                    "rule": rule_name,
                    "users": [
                        current_user,
                        selected_user,
                    ],
                    "last_user": current_user,
                },
            ),
            mock.patch.object(
                reassign,
                "resolve_contextual_team_assignment",
                return_value={
                    "coverage_applies": True,
                    "coverage_rows": [
                        {"user": selected_user},
                    ],
                    "eligible_users": [
                        selected_user,
                    ],
                    "selected_user": selected_user,
                },
            ),
            mock.patch.object(
                reassign,
                "_native_team_users",
                return_value=[
                    current_user,
                    selected_user,
                ],
            ),
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize_assignment,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_for_native_team,
            mock.patch.object(
                reassign,
                "_advance_native_team_cursor",
                create=True,
            ) as advance_cursor,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            0,
            update_modified=False,
        )

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            0,
        )

        normalize_assignment.assert_called_once_with(
            ticket,
            selected_user,
            note=(
                "Routing change: reassigned via contextual "
                "Service Coverage | "
                "Contextual selected-user reassignment proof"
            ),
        )

        release_for_native_team.assert_not_called()

        advance_cursor.assert_called_once_with(
            rule_name,
            selected_user,
        )

    def test_data_request_preserves_valid_native_owner_without_coverage(
        self,
    ):
        ticket = "TEST-NO-CONTEXTUAL-COVERAGE-REASSIGN"
        current_user = "tech.charlie@local.test"

        doc = _TicketDoc(
            name=ticket,
            subject="No contextual coverage reassignment proof",
            custom_fulfilment_party="Telectro",
            custom_fulfilment_partner="",
            custom_request_source="Customer",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="Data Request",
            agent_group="Data Provisioning",
            custom_contextual_assignment_hold=1,
        )

        with (
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "get_ticket_assignment_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=current_user,
            ),
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
                return_value={
                    "rule": "Data Provisioning - Support Rotation",
                    "users": [current_user],
                    "last_user": current_user,
                },
            ),
            mock.patch.object(
                reassign,
                "resolve_contextual_team_assignment",
                return_value={
                    "coverage_applies": False,
                    "coverage_rows": [],
                    "eligible_users": [],
                    "selected_user": "",
                },
            ),
            mock.patch.object(
                reassign,
                "_native_team_users",
                return_value=[current_user],
            ),
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize_assignment,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_for_native_team,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            0,
            update_modified=False,
        )

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            0,
        )

        normalize_assignment.assert_not_called()
        release_for_native_team.assert_not_called()

    def test_contextual_coverage_preserves_current_owner_when_still_eligible(
        self,
    ):
        ticket = "TEST-CONTEXTUAL-ELIGIBLE-OWNER-REASSIGN"

        current_user = "sean@telectro.co.za"
        selected_user = "armandt@telectro.co.za"
        rule_name = "PABX - Support Rotation"

        doc = _TicketDoc(
            name=ticket,
            subject="Contextual eligible-owner preservation proof",
            custom_fulfilment_party="Telectro",
            custom_fulfilment_partner="",
            custom_request_source="Customer",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="PABX",
            agent_group="PABX",
            custom_contextual_assignment_hold=1,
        )

        with (
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=current_user,
            ),
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
                return_value={
                    "rule": rule_name,
                    "users": [
                        current_user,
                        selected_user,
                    ],
                    "last_user": current_user,
                },
            ),
            mock.patch.object(
                reassign,
                "resolve_contextual_team_assignment",
                return_value={
                    "coverage_applies": True,
                    "coverage_rows": [
                        {"user": current_user},
                        {"user": selected_user},
                    ],
                    "eligible_users": [
                        current_user,
                        selected_user,
                    ],
                    "selected_user": selected_user,
                },
            ),
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize_assignment,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_for_native_team,
            mock.patch.object(
                reassign,
                "_advance_native_team_cursor",
            ) as advance_cursor,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            0,
            update_modified=False,
        )

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            0,
        )

        normalize_assignment.assert_not_called()
        release_for_native_team.assert_not_called()
        advance_cursor.assert_not_called()


class TestAssignmentPolicyRoutingTransitions(unittest.TestCase):
    def test_entering_true_pool_releases_previous_owner(self):
        ticket = "TEST-ENTER-TRUE-POOL"

        old_doc = _TicketDoc(
            name=ticket,
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_service_area="Routing",
            agent_group="Routing",
        )

        doc = _TicketDoc(
            name=ticket,
            subject="Emerald Life CCTV policy transition",
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_service_area="CCTV",
            agent_group="CCTV",
            custom_contextual_assignment_hold=0,
        )

        with (
            mock.patch.object(
                reassign,
                "_get_old_doc",
                return_value=old_doc,
            ),
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value="tech.previous@local.test",
            ),
            mock.patch.object(
                reassign,
                "get_ticket_assignment_policy",
                side_effect=[
                    {
                        "name": "TAP-EMERALD-CCTV",
                        "assignment_mode": "True Pool",
                    },
                    None,
                ],
            ) as resolve_policy,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_assignment,
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize_assignment,
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
            ) as native_state,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        self.assertEqual(
            resolve_policy.call_args_list,
            [
                mock.call(doc),
                mock.call(old_doc),
            ],
        )

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            1,
        )

        release_assignment.assert_called_once()

        args, kwargs = release_assignment.call_args

        self.assertIs(args[0], doc)
        self.assertEqual(args[1], ticket)
        self.assertIn("True Pool", kwargs["note"])

        normalize_assignment.assert_not_called()
        native_state.assert_not_called()

    def test_same_true_pool_preserves_manually_claimed_owner(self):
        ticket = "TEST-TRUE-POOL-MANUAL-OWNER"
        current_user = "tech.claimed@local.test"

        old_doc = _TicketDoc(
            name=ticket,
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="CCTV",
            custom_request_type="Fault",
            agent_group="CCTV",
            custom_contextual_assignment_hold=1,
        )

        doc = _TicketDoc(
            name=ticket,
            subject="Preserve manually claimed CCTV ticket",
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="CCTV",
            custom_request_type="Assistance",
            agent_group="CCTV",
            custom_contextual_assignment_hold=1,
        )

        policy = {
            "name": "TAP-EMERALD-CCTV",
            "assignment_mode": "True Pool",
        }

        with (
            mock.patch.object(
                reassign,
                "_get_old_doc",
                return_value=old_doc,
            ),
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=current_user,
            ),
            mock.patch.object(
                reassign,
                "get_ticket_assignment_policy",
                return_value=policy,
            ) as resolve_policy,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_assignment,
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize_assignment,
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
            ) as native_state,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        self.assertEqual(
            resolve_policy.call_args_list,
            [
                mock.call(doc),
                mock.call(old_doc),
            ],
        )

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            1,
        )

        release_assignment.assert_not_called()
        normalize_assignment.assert_not_called()
        native_state.assert_not_called()

    def test_leaving_true_pool_enters_contextual_round_robin(self):
        ticket = "TEST-TRUE-POOL-TO-ROUND-ROBIN"

        old_doc = _TicketDoc(
            name=ticket,
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_service_area="CCTV",
            agent_group="CCTV",
            custom_contextual_assignment_hold=1,
        )

        doc = _TicketDoc(
            name=ticket,
            subject="CCTV round-robin transition proof",
            custom_fulfilment_party="Telectro",
            custom_customer="Boschendal",
            custom_site_group="Boschendal",
            custom_service_area="CCTV",
            agent_group="CCTV",
            custom_contextual_assignment_hold=1,
        )

        team_users = [
            "pierre@telectro.co.za",
            "sean@telectro.co.za",
            "armandt@telectro.co.za",
            "jacques@telectro.co.za",
        ]

        selected_user = "armandt@telectro.co.za"
        rule_name = "CCTV - Support Rotation"

        with (
            mock.patch.object(
                reassign,
                "_get_old_doc",
                return_value=old_doc,
            ),
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "get_ticket_assignment_policy",
                return_value={
                    "name": "TAP-BOSCHENDAL-CCTV",
                    "assignment_mode": "Round Robin",
                },
            ) as resolve_policy,
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
                return_value={
                    "rule": rule_name,
                    "users": team_users,
                    "last_user": "sean@telectro.co.za",
                },
            ) as native_state,
            mock.patch.object(
                reassign,
                "resolve_contextual_team_assignment",
                return_value={
                    "coverage_applies": True,
                    "eligible_users": team_users,
                    "selected_user": selected_user,
                },
            ) as resolve_coverage,
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize_assignment,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_assignment,
            mock.patch.object(
                reassign,
                "_advance_native_team_cursor",
            ) as advance_cursor,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        resolve_policy.assert_called_once_with(doc)

        native_state.assert_called_once_with("CCTV")

        resolve_coverage.assert_called_once_with(
            doc,
            team_users,
            last_user="sean@telectro.co.za",
        )

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            0,
            update_modified=False,
        )

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            0,
        )

        normalize_assignment.assert_called_once_with(
            ticket,
            selected_user,
            note=(
                "Routing change: reassigned via contextual "
                "Service Coverage | "
                "CCTV round-robin transition proof"
            ),
        )

        advance_cursor.assert_called_once_with(
            rule_name,
            selected_user,
        )

        release_assignment.assert_not_called()


class TestCCTVIncompleteContextRoutingChange(unittest.TestCase):
    """Protect ownership when CCTV Customer/Campus context is incomplete."""

    def test_entering_incomplete_context_releases_previous_owner(self):
        scenarios = [
            ("NO_CUSTOMER", "", "Boschendal"),
            ("NO_CAMPUS", "Boschendal", ""),
            ("NEITHER", "", ""),
        ]

        for label, customer, campus in scenarios:
            with self.subTest(context=label):
                ticket = f"TEST-CCTV-ROUTING-{label}"

                old_doc = _TicketDoc(
                    name=ticket,
                    custom_fulfilment_party="Telectro",
                    custom_customer="Boschendal",
                    custom_site_group="Boschendal",
                    custom_service_area="CCTV",
                    agent_group="CCTV",
                )

                doc = _TicketDoc(
                    name=ticket,
                    subject="Incomplete CCTV routing proof",
                    custom_fulfilment_party="Telectro",
                    custom_customer=customer,
                    custom_site_group=campus,
                    custom_service_area="CCTV",
                    agent_group="CCTV",
                    custom_contextual_assignment_hold=0,
                )

                with (
                    mock.patch.object(
                        reassign, "_get_old_doc",
                        return_value=old_doc,
                    ),
                    mock.patch.object(
                        reassign, "seed_ticket_routing",
                    ),
                    mock.patch.object(
                        reassign, "resolve_ticket_routing_policy",
                        return_value=None,
                    ),
                    mock.patch.object(
                        reassign, "get_ticket_assignment_policy",
                        return_value=None,
                    ),
                    mock.patch.object(
                        reassign, "_current_assignee",
                        return_value="kyle@telectro.co.za",
                    ),
                    mock.patch.object(
                        reassign, "_native_team_assignment_state",
                    ) as native_state,
                    mock.patch.object(
                        reassign, "resolve_contextual_team_assignment",
                    ) as resolve_coverage,
                    mock.patch.object(
                        reassign, "_native_team_users",
                        return_value=["kyle@telectro.co.za"],
                    ),
                    mock.patch.object(
                        reassign, "_release_for_native_team_assignment",
                    ) as release_owner,
                    mock.patch.object(
                        reassign, "_normalize_assignment",
                    ) as normalize,
                    mock.patch.object(
                        reassign.frappe.db, "set_value",
                    ) as set_value,
                ):
                    reassign.reassign_if_routing_changed(doc)

                self.assertEqual(
                    doc.get("custom_contextual_assignment_hold"),
                    1,
                )

                set_value.assert_called_once_with(
                    "HD Ticket",
                    ticket,
                    "custom_contextual_assignment_hold",
                    1,
                    update_modified=False,
                )

                release_owner.assert_called_once()
                native_state.assert_not_called()
                resolve_coverage.assert_not_called()
                normalize.assert_not_called()

    def test_unchanged_incomplete_context_preserves_manual_owner(self):
        ticket = "TEST-CCTV-INCOMPLETE-MANUAL-OWNER"

        old_doc = _TicketDoc(
            name=ticket,
            custom_fulfilment_party="Telectro",
            custom_customer="Boschendal",
            custom_site_group="",
            custom_service_area="CCTV",
            custom_request_type="Fault",
            agent_group="CCTV",
            custom_contextual_assignment_hold=1,
        )

        doc = _TicketDoc(
            name=ticket,
            subject="Preserve manually claimed CCTV ticket",
            custom_fulfilment_party="Telectro",
            custom_customer="Boschendal",
            custom_site_group="",
            custom_service_area="CCTV",
            custom_request_type="Assistance",
            agent_group="CCTV",
            custom_contextual_assignment_hold=1,
        )

        with (
            mock.patch.object(
                reassign, "_get_old_doc",
                return_value=old_doc,
            ),
            mock.patch.object(
                reassign, "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign, "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign, "get_ticket_assignment_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign, "_current_assignee",
                return_value="pierre@telectro.co.za",
            ),
            mock.patch.object(
                reassign, "_native_team_assignment_state",
            ) as native_state,
            mock.patch.object(
                reassign, "resolve_contextual_team_assignment",
            ) as resolve_coverage,
            mock.patch.object(
                reassign, "_release_for_native_team_assignment",
            ) as release_owner,
            mock.patch.object(
                reassign, "_normalize_assignment",
            ) as normalize,
            mock.patch.object(
                reassign.frappe.db, "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            1,
        )

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )

        release_owner.assert_not_called()
        native_state.assert_not_called()
        resolve_coverage.assert_not_called()
        normalize.assert_not_called()


class TestCCTVRestrictedRoutingChange(unittest.TestCase):
    """CCTV routing requires approved contextual assignment."""

    def test_entering_cctv_without_approved_policy_releases_owner(self):
        ticket = "TEST-CCTV-NO-POLICY-ROUTING"
        previous_owner = "tech.charlie@local.test"

        old_doc = _TicketDoc(
            name=ticket,
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="PABX",
            agent_group="PABX",
            custom_contextual_assignment_hold=0,
        )

        doc = _TicketDoc(
            name=ticket,
            subject="PABX to restricted CCTV routing",
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="CCTV",
            agent_group="CCTV",
            custom_contextual_assignment_hold=0,
        )

        with (
            mock.patch.object(
                reassign,
                "_get_old_doc",
                return_value=old_doc,
            ),
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "get_ticket_assignment_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=previous_owner,
            ),
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
                return_value={
                    "rule": "CCTV - Support Rotation",
                    "users": [previous_owner],
                    "last_user": previous_owner,
                },
            ) as native_state,
            mock.patch.object(
                reassign,
                "resolve_contextual_team_assignment",
                return_value={
                    "coverage_applies": False,
                    "coverage_rows": [],
                    "eligible_users": [],
                    "selected_user": "",
                },
            ) as resolve_coverage,
            mock.patch.object(
                reassign,
                "_native_team_users",
                return_value=[previous_owner],
            ) as native_users,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_owner,
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        # Complete Customer/Campus context does not authorize
        # automatic CCTV assignment without an approved policy.
        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            1,
        )

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )

        # Ownership from the previous PABX routing must be retired.
        release_owner.assert_called_once()

        # Restricted CCTV must not enter contextual or native
        # technician selection.
        native_state.assert_not_called()
        resolve_coverage.assert_not_called()
        native_users.assert_not_called()
        normalize.assert_not_called()

    def test_entering_cctv_with_approved_policy_without_coverage_releases_owner(self):
        ticket = "TEST-CCTV-APPROVED-NO-COVERAGE-ROUTING"
        previous_owner = "tech.charlie@local.test"

        old_doc = _TicketDoc(
            name=ticket,
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="PABX",
            agent_group="PABX",
            custom_contextual_assignment_hold=0,
        )

        doc = _TicketDoc(
            name=ticket,
            subject="PABX to restricted CCTV routing",
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="CCTV",
            agent_group="CCTV",
            custom_contextual_assignment_hold=0,
        )

        with (
            mock.patch.object(
                reassign,
                "_get_old_doc",
                return_value=old_doc,
            ),
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "get_ticket_assignment_policy",
                return_value={
                    "name": "TAP-EMERALD-CCTV-CAMPUS",
                    "coverage_scope": "Customer/Campus",
                    "assignment_mode": "Round Robin",
                },
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=previous_owner,
            ),
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
                return_value={
                    "rule": "CCTV - Support Rotation",
                    "users": [previous_owner],
                    "last_user": previous_owner,
                },
            ) as native_state,
            mock.patch.object(
                reassign,
                "resolve_contextual_team_assignment",
                return_value={
                    "coverage_applies": False,
                    "coverage_rows": [],
                    "eligible_users": [],
                    "selected_user": "",
                },
            ) as resolve_coverage,
            mock.patch.object(
                reassign,
                "_native_team_users",
                return_value=[previous_owner],
            ) as native_users,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_owner,
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        # Complete Customer/Campus context does not authorize
        # automatic CCTV assignment without an approved policy.
        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            1,
        )

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )

        # Ownership from the previous PABX routing must be retired.
        release_owner.assert_called_once()

        # Restricted CCTV must not enter contextual or native
        # technician selection.
        native_state.assert_called_once_with("CCTV")

        resolve_coverage.assert_called_once_with(
            doc,
            [previous_owner],
            last_user=previous_owner,
        )
        native_users.assert_not_called()
        normalize.assert_not_called()

    def test_entering_cctv_with_default_policy_releases_owner(self):
        ticket = "TEST-CCTV-DEFAULT-POLICY-ROUTING"
        previous_owner = "tech.charlie@local.test"

        old_doc = _TicketDoc(
            name=ticket,
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="PABX",
            agent_group="PABX",
            custom_contextual_assignment_hold=0,
        )

        doc = _TicketDoc(
            name=ticket,
            subject="PABX to restricted CCTV routing",
            custom_fulfilment_party="Telectro",
            custom_customer="Emerald Life",
            custom_site_group="Emerald Life - Head Office",
            custom_service_area="CCTV",
            agent_group="CCTV",
            custom_contextual_assignment_hold=0,
        )

        with (
            mock.patch.object(
                reassign,
                "_get_old_doc",
                return_value=old_doc,
            ),
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "get_ticket_assignment_policy",
                return_value={
                    "name": "TAP-DEFAULT-CCTV",
                    "coverage_scope": "Default",
                    "service_area": "CCTV",
                    "assignment_mode": "Round Robin",
                },
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=previous_owner,
            ),
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
                return_value={
                    "rule": "CCTV - Support Rotation",
                    "users": [previous_owner],
                    "last_user": previous_owner,
                },
            ) as native_state,
            mock.patch.object(
                reassign,
                "resolve_contextual_team_assignment",
                return_value={
                    "coverage_applies": False,
                    "coverage_rows": [],
                    "eligible_users": [],
                    "selected_user": "",
                },
            ) as resolve_coverage,
            mock.patch.object(
                reassign,
                "_native_team_users",
                return_value=[previous_owner],
            ) as native_users,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_owner,
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        # Complete Customer/Campus context does not authorize
        # automatic CCTV assignment without an approved policy.
        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            1,
        )

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )

        # Ownership from the previous PABX routing must be retired.
        release_owner.assert_called_once()

        # Restricted CCTV must not enter contextual or native
        # technician selection.
        native_state.assert_not_called()
        resolve_coverage.assert_not_called()
        native_users.assert_not_called()
        normalize.assert_not_called()

    def test_unchanged_complete_cctv_without_policy_preserves_manual_owner(self):
        ticket = "TEST-CCTV-COMPLETE-MANUAL-OWNER"
        manual_owner = "pierre@telectro.co.za"

        old_doc = _TicketDoc(
            name=ticket,
            custom_fulfilment_party="Telectro",
            custom_customer="Boschendal",
            custom_site_group="Boschendal",
            custom_service_area="CCTV",
            custom_request_type="Fault",
            agent_group="CCTV",
            custom_contextual_assignment_hold=1,
        )

        doc = _TicketDoc(
            name=ticket,
            subject="Preserve manually claimed restricted CCTV ticket",
            custom_fulfilment_party="Telectro",
            custom_customer="Boschendal",
            custom_site_group="Boschendal",
            custom_service_area="CCTV",
            custom_request_type="Assistance",
            agent_group="CCTV",
            custom_contextual_assignment_hold=1,
        )

        with (
            mock.patch.object(
                reassign,
                "_get_old_doc",
                return_value=old_doc,
            ),
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "get_ticket_assignment_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=manual_owner,
            ) as current_assignee,
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
            ) as native_state,
            mock.patch.object(
                reassign,
                "resolve_contextual_team_assignment",
            ) as resolve_coverage,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_owner,
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        # An unchanged, previously held CCTV routing context
        # must retain its intentional manual assignment.
        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            1,
        )

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )

        current_assignee.assert_called_once_with(ticket)

        # No ownership release, reassignment or native fallback.
        release_owner.assert_not_called()
        normalize.assert_not_called()
        native_state.assert_not_called()
        resolve_coverage.assert_not_called()

    def test_unchanged_cctv_without_coverage_preserves_manual_owner(self):
        ticket = "TEST-CCTV-NO-COVERAGE-MANUAL-OWNER"
        manual_owner = "pierre@telectro.co.za"

        old_doc = _TicketDoc(
            name=ticket,
            custom_fulfilment_party="Telectro",
            custom_customer="Boschendal",
            custom_site_group="Boschendal",
            custom_service_area="CCTV",
            custom_request_type="Fault",
            agent_group="CCTV",
            custom_contextual_assignment_hold=1,
        )

        doc = _TicketDoc(
            name=ticket,
            subject="Preserve manually claimed CCTV without coverage",
            custom_fulfilment_party="Telectro",
            custom_customer="Boschendal",
            custom_site_group="Boschendal",
            custom_service_area="CCTV",
            custom_request_type="Assistance",
            agent_group="CCTV",
            custom_contextual_assignment_hold=1,
        )

        with (
            mock.patch.object(
                reassign,
                "_get_old_doc",
                return_value=old_doc,
            ),
            mock.patch.object(
                reassign,
                "seed_ticket_routing",
            ),
            mock.patch.object(
                reassign,
                "resolve_ticket_routing_policy",
                return_value=None,
            ),
            mock.patch.object(
                reassign,
                "get_ticket_assignment_policy",
                return_value={
                    "name": "TAP-BOSCHENDAL-CCTV",
                    "coverage_scope": "Customer/Campus",
                    "assignment_mode": "Round Robin",
                },
            ),
            mock.patch.object(
                reassign,
                "_current_assignee",
                return_value=manual_owner,
            ) as current_assignee,
            mock.patch.object(
                reassign,
                "_native_team_assignment_state",
                return_value={
                    "rule": "CCTV - Support Rotation",
                    "users": [manual_owner],
                    "last_user": "",
                },
            ) as native_state,
            mock.patch.object(
                reassign,
                "resolve_contextual_team_assignment",
                return_value={
                    "coverage_applies": False,
                    "coverage_rows": [],
                    "eligible_users": [],
                    "selected_user": "",
                },
            ) as resolve_coverage,
            mock.patch.object(
                reassign,
                "_release_for_native_team_assignment",
            ) as release_owner,
            mock.patch.object(
                reassign,
                "_normalize_assignment",
            ) as normalize,
            mock.patch.object(
                reassign,
                "_native_team_users",
            ) as native_users,
            mock.patch.object(
                reassign,
                "_advance_native_team_cursor",
            ) as advance_cursor,
            mock.patch.object(
                reassign.frappe.db,
                "set_value",
            ) as set_value,
        ):
            reassign.reassign_if_routing_changed(doc)

        self.assertEqual(
            doc.get("custom_contextual_assignment_hold"),
            1,
        )

        set_value.assert_called_once_with(
            "HD Ticket",
            ticket,
            "custom_contextual_assignment_hold",
            1,
            update_modified=False,
        )

        current_assignee.assert_called_once_with(ticket)

        # Approved policy is evaluated, but coverage does not apply.
        native_state.assert_called_once_with("CCTV")

        resolve_coverage.assert_called_once_with(
            doc,
            [manual_owner],
            last_user="",
        )

        # The manually claimed owner must not be released or replaced.
        release_owner.assert_not_called()
        normalize.assert_not_called()
        native_users.assert_not_called()
        advance_cursor.assert_not_called()
