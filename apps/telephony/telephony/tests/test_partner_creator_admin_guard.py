import unittest
from unittest import mock

from telephony import partner_create


class _TicketDoc(dict):
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__

    def is_new(self):
        return True


class _ExistingTicketDoc(_TicketDoc):
    def is_new(self):
        return False


class _InsertionDenied(Exception):
    pass


def _frappe_for(user, roles):
    frappe_mock = mock.Mock()
    frappe_mock.session.user = user
    frappe_mock.get_roles.return_value = list(roles)
    frappe_mock.throw.side_effect = _InsertionDenied
    return frappe_mock


class TestPartnerCreatorAdministratorGuard(unittest.TestCase):
    def test_administrator_does_not_inherit_partner_creator_defaults(self):
        doc = _TicketDoc(
            custom_request_source="Telectro",
            custom_fulfilment_party="Telectro",
            agent_group="CCTV",
            ticket_type="Service Request",
        )

        with (
            mock.patch.object(partner_create, "frappe") as frappe_mock,
            mock.patch.object(
                partner_create,
                "_is_partner_creator",
                return_value=True,
            ) as is_partner_creator,
            mock.patch.object(
                partner_create,
                "_set_if_field_exists",
            ) as set_if_field,
        ):
            frappe_mock.session.user = "Administrator"

            partner_create.enforce_partner_create_v1(doc)

        is_partner_creator.assert_not_called()
        set_if_field.assert_not_called()

        self.assertEqual(doc.custom_request_source, "Telectro")
        self.assertEqual(doc.custom_fulfilment_party, "Telectro")
        self.assertEqual(doc.agent_group, "CCTV")

    def test_actual_partner_creator_still_receives_partner_defaults(self):
        doc = _TicketDoc(
            custom_request_source="Telectro",
            custom_fulfilment_party="Telectro",
            agent_group="CCTV",
            ticket_type="Service Request",
        )

        with (
            mock.patch.object(partner_create, "frappe") as frappe_mock,
            mock.patch.object(
                partner_create,
                "_is_partner_creator",
                return_value=True,
            ) as is_partner_creator,
            mock.patch.object(
                partner_create,
                "_set_if_field_exists",
            ),
        ):
            frappe_mock.session.user = "partner.creator@local.test"

            partner_create.enforce_partner_create_v1(doc)

        is_partner_creator.assert_called_once_with(
            "partner.creator@local.test"
        )

        self.assertEqual(doc.custom_request_source, "Partner")
        self.assertEqual(doc.custom_fulfilment_party, "Telectro")
        self.assertIsNone(doc.agent_group)

    def test_existing_ticket_is_not_redefaulted_by_partner_creator(self):
        doc = _ExistingTicketDoc(
            custom_request_source="Telectro",
            custom_fulfilment_party="Partner",
            agent_group="CCTV",
            ticket_type="Faults",
            custom_partner_acceptance_state="Accepted",
        )

        with (
            mock.patch.object(partner_create, "frappe") as frappe_mock,
            mock.patch.object(
                partner_create,
                "_is_partner_creator",
                return_value=True,
            ) as is_partner_creator,
            mock.patch.object(
                partner_create,
                "_set_if_field_exists",
            ) as set_if_field,
        ):
            frappe_mock.session.user = "partner.creator@local.test"

            partner_create.enforce_partner_create_v1(doc)

        is_partner_creator.assert_called_once_with(
            "partner.creator@local.test"
        )

        set_if_field.assert_not_called()

        self.assertEqual(doc.custom_request_source, "Telectro")
        self.assertEqual(doc.custom_fulfilment_party, "Partner")
        self.assertEqual(doc.agent_group, "CCTV")
        self.assertEqual(doc.ticket_type, "Faults")
        self.assertEqual(
            doc.custom_partner_acceptance_state,
            "Accepted",
        )

    def test_administrator_is_not_bound_by_partner_insertion_guard(self):
        doc = _TicketDoc(custom_intake_method="Manual")

        with mock.patch.object(
            partner_create,
            "frappe",
            _frappe_for("Administrator", [partner_create.PARTNER_ROLE]),
        ) as frappe_mock:
            partner_create.enforce_partner_creation_authorization(doc)

        frappe_mock.throw.assert_not_called()
        frappe_mock.get_roles.assert_not_called()

    def test_both_partner_roles_and_mixed_roles_are_denied_without_authorization(self):
        for roles in (
            {partner_create.PARTNER_ROLE},
            {partner_create.PARTNER_CREATOR_ROLE},
            {
                partner_create.PARTNER_ROLE,
                "Agent",
            },
            {
                partner_create.PARTNER_CREATOR_ROLE,
                "Agent",
                "Customer",
            },
        ):
            with self.subTest(roles=roles):
                doc = _TicketDoc(
                    custom_intake_method="Manual",
                    custom_request_source="Partner",
                    custom_fulfilment_party="Telectro",
                )

                with mock.patch.object(
                    partner_create,
                    "frappe",
                    _frappe_for("partner.user@local.test", roles),
                ):
                    with self.assertRaises(_InsertionDenied):
                        partner_create.enforce_partner_creation_authorization(
                            doc
                        )

    def test_authorization_is_bound_to_exact_user_and_document(self):
        doc = _TicketDoc()
        nested = _TicketDoc()
        frappe_mock = _frappe_for(
            "partner.creator@local.test",
            {partner_create.PARTNER_CREATOR_ROLE},
        )

        with mock.patch.object(partner_create, "frappe", frappe_mock):
            with partner_create._authorize_partner_ticket_creation(doc):
                with self.assertRaises(_InsertionDenied):
                    partner_create.enforce_partner_creation_authorization(
                        nested
                    )

                frappe_mock.session.user = "other.partner@local.test"
                with self.assertRaises(_InsertionDenied):
                    partner_create.enforce_partner_creation_authorization(
                        doc
                    )

                frappe_mock.session.user = "partner.creator@local.test"
                partner_create.enforce_partner_creation_authorization(doc)
                with self.assertRaises(_InsertionDenied):
                    partner_create.enforce_partner_creation_authorization(
                        doc
                    )

    def test_authorization_is_revoked_after_exit_and_failure(self):
        doc = _TicketDoc()
        frappe_mock = _frappe_for(
            "partner.creator@local.test",
            {partner_create.PARTNER_CREATOR_ROLE},
        )

        with mock.patch.object(partner_create, "frappe", frappe_mock):
            with partner_create._authorize_partner_ticket_creation(doc):
                pass

            with self.assertRaises(_InsertionDenied):
                partner_create.enforce_partner_creation_authorization(doc)

            with self.assertRaises(RuntimeError):
                with partner_create._authorize_partner_ticket_creation(doc):
                    raise RuntimeError("fixture failure")

            with self.assertRaises(_InsertionDenied):
                partner_create.enforce_partner_creation_authorization(doc)

    def test_non_partner_users_are_not_bound_by_partner_insertion_guard(self):
        for roles in (
            {"Agent"},
            {"Customer"},
            {"System Manager"},
            set(),
        ):
            with self.subTest(roles=roles):
                doc = _TicketDoc(custom_intake_method="Manual")

                with mock.patch.object(
                    partner_create,
                    "frappe",
                    _frappe_for("internal.user@local.test", roles),
                ):
                    partner_create.enforce_partner_creation_authorization(
                        doc
                    )
