"""DEV acceptance for the server-owned Ticket creation methods."""

from contextvars import copy_context
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe import client
from frappe.core.doctype.data_import.importer import Importer
from frappe.handler import execute_cmd
from frappe.model.base_document import get_controller
from helpdesk.helpdesk.doctype.hd_ticket.api import new as legacy_create, split_ticket
from helpdesk.utils import get_customer, is_agent

from telephony import hd_ticket_manual_origin, partner_create, ticket_intake_method
from telephony.partner_identity import get_enabled_partner_names_for_user


class TestTicketIntakeMethod(TestCase):
    def setUp(self):
        self.addCleanup(frappe.set_user, frappe.session.user)
        self.addCleanup(frappe.db.rollback)
        frappe.set_user("Administrator")
        self.key = f"Intake method fixture {uuid4().hex}"
        self.campus = frappe.db.get_value("Location", {"is_group": 1, "parent_location": "Pilot Sites"})
        self.assertTrue(self.campus)
        for target in (
            "frappe.search.sqlite_search.SQLiteSearch._index_documents",
            "helpdesk.search.HelpdeskSearch.add_document",
            "frappe.desk.doctype.notification_log.notification_log.send_notification_email",
        ):
            self.enterContext(patch(target))
        self.sendmail = self.enterContext(patch.object(frappe, "sendmail"))
        self.enterContext(patch.object(frappe.db, "commit", side_effect=AssertionError("Unexpected test commit")))

    def tearDown(self):
        frappe.set_user("Administrator")
        tickets = self.ticket_names()
        associated = {
            "Communication": "reference_name",
            "ToDo": "reference_name",
            "File": "attached_to_name",
            "HD Ticket Activity": "ticket",
            "Notification Log": "document_name",
        }
        records = {"HD Ticket": tickets}
        for doctype, field in associated.items():
            if tickets and frappe.db.table_exists(doctype) and frappe.get_meta(doctype).has_field(field):
                records[doctype] = frappe.get_all(doctype, {field: ["in", tickets]}, pluck="name")
        if tickets:
            self.assertFalse(frappe.get_all("Email Queue", {"reference_name": ["in", tickets]}))
        frappe.db.rollback()
        for doctype, names in records.items():
            for name in names:
                self.assertFalse(frappe.db.exists(doctype, name), f"Fixture leaked in {doctype}")
        self.sendmail.assert_not_called()

    def ticket_names(self):
        return frappe.get_all("HD Ticket", {"subject": ["like", f"{self.key}%"]}, pluck="name")

    def payload(self, suffix, **values):
        return {
            "subject": f"{self.key} {suffix}",
            "ticket_type": "Service Request",
            "custom_request_type": "Other",
            "custom_site_group": self.campus,
            "custom_request_source": "Telectro",
            "custom_intake_method": "Email",
            **values,
        }

    def dispatch(self, operation, payload, http_method="POST"):
        with (
            patch.object(frappe.local, "request", SimpleNamespace(method=http_method), create=True),
            patch.object(frappe.local, "form_dict", frappe._dict(doc=payload), create=True),
        ):
            return execute_cmd(f"telephony.ticket_intake_method.{operation}")

    def reload_ticket(self, name, method, manual_origin=0, source="Telectro"):
        ticket = frappe.get_doc("HD Ticket", name)
        self.assertEqual(ticket.custom_intake_method or "", method)
        self.assertEqual(ticket.custom_telectro_manual_origin, manual_origin)
        self.assertEqual(ticket.custom_request_source, source)
        return ticket

    def use_user(self, role, predicate):
        candidates = frappe.get_all("Has Role", {"parenttype": "User", "role": role}, pluck="parent")
        for user in candidates:
            if user != "Administrator" and frappe.db.get_value("User", user, "enabled"):
                frappe.set_user(user)
                if predicate(user):
                    return user
        self.fail(f"DEV needs an enabled representative with {role}")

    def use_partner_creator(self):
        return self.use_user(
            partner_create.PARTNER_CREATOR_ROLE,
            lambda user: bool(get_enabled_partner_names_for_user(user)),
        )

    def use_customer(self):
        def has_campus(user):
            customers = get_customer(user)
            if len(customers) != 1 or is_agent():
                return False
            erp = frappe.db.get_value("HD Customer", customers[0], "custom_erp_customer")
            campus = frappe.db.get_value("Location", {"is_group": 1, "custom_customer": erp}) if erp else None
            if not campus:
                return False
            self.campus = campus
            return True

        return self.use_user("Customer", has_campus)

    def test_staff_desk_first_save_stamps_manual_and_keeps_authorization_marker(self):
        self.use_user("Agent", lambda user: hd_ticket_manual_origin._is_internal_staff())
        response = frappe._dict(docs=[])
        with patch.object(frappe.local, "response", response, create=True):
            hd_ticket_manual_origin.create({
                **self.payload("staff", custom_intake_method="Portal", custom_telectro_manual_origin=0),
                "doctype": "HD Ticket", "name": "new-hd-ticket-origin", "__islocal": 1,
            })
        name, = self.ticket_names()
        self.reload_ticket(name, "Manual", manual_origin=1)
        self.assertTrue(any(row.get("doctype") == "HD Ticket" and str(row.get("name")) == str(name)
                            for row in response.docs))

    def test_agent_creation_keeps_manual_provenance_and_cannot_claim_portal(self):
        self.use_user("Agent", lambda user: is_agent() and frappe.has_permission("HD Ticket", "create"))
        agent = self.dispatch("create_agent_ticket", self.payload("agent", via_customer_portal=1))
        with self.assertRaises(frappe.PermissionError):
            self.dispatch("create_portal_ticket", self.payload(
                "portal as agent", custom_intake_method="Portal", via_customer_portal=1,
            ))
        for operation in ("create_agent_ticket", "create_portal_ticket"):
            with self.assertRaises(frappe.PermissionError):
                self.dispatch(operation, self.payload("invalid HTTP method"), http_method="GET")
        legacy = legacy_create(self.payload("legacy as agent", via_customer_portal=1))
        self.reload_ticket(agent.name, "Manual")
        self.reload_ticket(legacy.name, "")
        self.assertTrue(agent.via_customer_portal)
        self.assertCountEqual(self.ticket_names(), [agent.name, legacy.name])

    def test_portal_preserves_customer_identity_isolation_and_validation(self):
        other = ticket_intake_method.create_agent_ticket(self.payload("unrelated agent"))
        customer = self.use_customer()
        portal = self.dispatch("create_portal_ticket", self.payload(
            "customer", custom_request_source="Customer", via_customer_portal=0,
            custom_telectro_manual_origin=1,
        ))
        persisted = self.reload_ticket(portal.name, "Portal", source="Customer")
        self.assertEqual(persisted.owner, customer)
        self.assertEqual(persisted.raised_by, customer)
        self.assertEqual(persisted.contact, frappe.db.get_value("Contact", {"email_id": customer}))
        self.assertEqual([persisted.customer], get_customer(customer))
        self.assertEqual(persisted.custom_customer, frappe.db.get_value(
            "HD Customer", persisted.customer, "custom_erp_customer",
        ))
        self.assertEqual(persisted.custom_site_group, self.campus)
        self.assertTrue(persisted.via_customer_portal)
        self.assertTrue(persisted.has_permission("read"))
        self.assertFalse(frappe.get_doc("HD Ticket", other.name).has_permission("read"))
        with self.assertRaises(frappe.ValidationError):
            ticket_intake_method.create_portal_ticket(self.payload("invalid portal", custom_request_type="New"))
        with self.assertRaises(frappe.PermissionError):
            ticket_intake_method.create_agent_ticket(self.payload("customer choosing agent", via_customer_portal=1))
        self.assertCountEqual(self.ticket_names(), [other.name, portal.name])

    def test_administrator_cannot_claim_portal_provenance(self):
        with self.assertRaises(frappe.PermissionError):
            self.dispatch("create_portal_ticket", self.payload(
                "administrator", custom_intake_method="Portal", via_customer_portal=1,
            ))
        self.assertEqual(self.ticket_names(), [])
        ordinary = ticket_intake_method.create_agent_ticket(self.payload("admin agent"))
        self.reload_ticket(ordinary.name, "Manual")

    def test_disabled_customer_cannot_create_portal_ticket(self):
        user = self.use_customer()
        frappe.db.set_value("User", user, "enabled", 0, update_modified=False)
        with self.assertRaises(frappe.PermissionError):
            self.dispatch("create_portal_ticket", self.payload("disabled"))
        self.assertEqual(self.ticket_names(), [])

    def test_authenticated_without_customer_role_and_mixed_internal_customer_are_denied(self):
        self.use_customer()
        roles = frappe.get_roles()
        role_sets = (
            [role for role in roles if role != "Customer"],
            [*roles, "TELECTRO-POC Role - Tech"],
        )
        for effective_roles in role_sets:
            with self.subTest(roles=effective_roles), patch.object(
                frappe, "get_roles", return_value=effective_roles,
            ):
                with self.assertRaises(frappe.PermissionError):
                    self.dispatch("create_portal_ticket", self.payload("role denied"))
        self.assertEqual(self.ticket_names(), [])

    def test_client_cannot_override_authorized_portal_identity(self):
        user = self.use_customer()
        customer, = get_customer(user)
        other = frappe.db.get_value(
            "HD Customer", {"name": ["!=", customer], "custom_erp_customer": ["is", "set"]},
            ["name", "custom_erp_customer"], as_dict=True,
        )
        self.assertTrue(other)
        for field, value in {
            "customer": other.name,
            "custom_customer": other.custom_erp_customer,
            "raised_by": "different.requester@example.invalid",
            "contact": "Different Contact",
        }.items():
            with self.subTest(field=field), self.assertRaises(frappe.PermissionError):
                self.dispatch("create_portal_ticket", self.payload("foreign context", **{field: value}))
        self.assertEqual(self.ticket_names(), [])

    def test_verified_portal_provenance_survives_ordinary_and_direct_edits(self):
        self.use_customer()
        portal = self.dispatch("create_portal_ticket", self.payload("portal provenance edit"))
        client.set_value("HD Ticket", portal.name, '{"custom_intake_method":"Manual"}')
        self.reload_ticket(portal.name, "Portal")
        with self.assertRaises(frappe.PermissionError):
            portal.db_set("custom_intake_method", "")
        self.reload_ticket(portal.name, "Portal")

    def test_portal_rechecks_identity_after_native_validation(self):
        self.use_customer()
        controller = get_controller("HD Ticket")
        before_save = controller.before_save

        def change_requester(ticket):
            before_save(ticket)
            ticket.raised_by = "different.requester@example.invalid"

        with patch.object(controller, "before_save", change_requester):
            with self.assertRaises(frappe.PermissionError):
                self.dispatch("create_portal_ticket", self.payload("late identity change"))
        self.assertEqual(self.ticket_names(), [])

    def test_partner_operation_stamps_manual_and_keeps_partner_boundaries(self):
        partner_role = partner_create.PARTNER_CREATOR_ROLE
        partner_user = self.use_user(partner_role, lambda user: bool(get_enabled_partner_names_for_user(user)))
        partner = get_enabled_partner_names_for_user(partner_user)[0]
        with self.assertRaises(frappe.PermissionError):
            ticket_intake_method.create_agent_ticket(self.payload("partner choosing agent"))
        with self.assertRaises(frappe.PermissionError):
            ticket_intake_method.create_portal_ticket(self.payload("partner choosing portal"))
        for operation in ("create_agent_ticket", "create_portal_ticket"):
            with self.assertRaises(frappe.PermissionError):
                self.dispatch(
                    operation,
                    self.payload(f"partner dispatch {operation}"),
                )
        created = partner_create.create_partner_ticket(
            subject=f"{self.key} partner", custom_site_group=self.campus,
            custom_request_type="Other", custom_request_partner=partner,
        )
        persisted = self.reload_ticket(created["name"], "Manual", source="Partner")
        self.assertEqual(persisted.owner, partner_user)
        self.assertEqual(persisted.custom_request_partner, partner)
        self.assertEqual(persisted.custom_fulfilment_party, "Telectro")
        self.assertIsNone(persisted.agent_group)
        self.use_customer()
        self.assertFalse(frappe.get_doc("HD Ticket", persisted.name).has_permission("read"))
        with self.assertRaises(frappe.PermissionError):
            partner_create.create_partner_ticket(subject=f"{self.key} customer choosing partner")

    def test_partner_creator_cannot_bypass_dedicated_creation(self):
        partner_user = self.use_partner_creator()
        partner = get_enabled_partner_names_for_user(partner_user)[0]
        forged = {
            **self.payload("partner forged"),
            "doctype": "HD Ticket",
            "custom_intake_method": "Manual",
            "custom_request_source": "Partner",
            "custom_request_partner": partner,
            "custom_fulfilment_party": "Telectro",
        }
        attempts = {
            "agent": lambda: ticket_intake_method.create_agent_ticket(
                self.payload("partner agent")
            ),
            "portal": lambda: ticket_intake_method.create_portal_ticket(
                self.payload("partner portal")
            ),
            "native": lambda: legacy_create(
                self.payload("partner native")
            ),
            "client": lambda: client.insert({
                **self.payload("partner client"),
                "doctype": "HD Ticket",
            }),
            "document": lambda: frappe.get_doc({
                **self.payload("partner document"),
                "doctype": "HD Ticket",
            }).insert(ignore_permissions=True),
            "forged": lambda: frappe.get_doc(
                forged
            ).insert(ignore_permissions=True),
        }

        for label, attempt in attempts.items():
            with self.subTest(label=label):
                with self.assertRaises(frappe.PermissionError):
                    attempt()

        self.assertEqual(self.ticket_names(), [])

    def test_partner_creation_authorization_is_consumed_once(self):
        partner_user = self.use_partner_creator()
        partner = get_enabled_partner_names_for_user(partner_user)[0]
        created = partner_create.create_partner_ticket(
            subject=f"{self.key} partner authorized",
            custom_site_group=self.campus,
            custom_request_type="Other",
            custom_request_partner=partner,
        )
        self.assertEqual(self.ticket_names(), [created["name"]])

        with self.assertRaises(frappe.PermissionError):
            frappe.get_doc({
                **self.payload("partner after authorization"),
                "doctype": "HD Ticket",
            }).insert(ignore_permissions=True)
        self.assertEqual(self.ticket_names(), [created["name"]])

        with self.assertRaises(frappe.PermissionError):
            partner_create.create_partner_ticket(
                subject=f"{self.key} partner forged request",
                custom_request_type="Other",
                custom_request_partner="Forged Partner",
            )

        retained_ticket = frappe.get_doc({
            **self.payload("partner copied context"),
            "doctype": "HD Ticket",
        })
        with partner_create._authorize_partner_ticket_creation(
            retained_ticket
        ):
            retained = copy_context()
        with self.assertRaises(frappe.PermissionError):
            retained.run(
                retained_ticket.insert,
                ignore_permissions=True,
            )
        self.assertEqual(self.ticket_names(), [created["name"]])

    def test_partner_creator_without_membership_is_denied(self):
        partner_user = self.use_partner_creator()
        frappe.db.delete("TELECTRO Partner Member", {"user": partner_user})
        self.assertFalse(get_enabled_partner_names_for_user(partner_user))

        with self.assertRaises(frappe.PermissionError):
            partner_create.create_partner_ticket(
                subject=f"{self.key} partner without membership"
            )
        with self.assertRaises(frappe.PermissionError):
            frappe.get_doc({
                **self.payload("partner without membership insert"),
                "doctype": "HD Ticket",
            }).insert(ignore_permissions=True)
        self.assertEqual(self.ticket_names(), [])

    def test_mixed_role_partner_creator_is_denied_alternative_paths(self):
        partner_user = self.use_partner_creator()
        partner = get_enabled_partner_names_for_user(partner_user)[0]

        frappe.set_user("Administrator")
        frappe.get_doc("User", partner_user).add_roles("Agent")
        frappe.set_user(partner_user)
        frappe.clear_cache(user=partner_user)
        self.assertIn("Agent", frappe.get_roles(partner_user))

        with self.assertRaises(frappe.PermissionError):
            ticket_intake_method.create_agent_ticket(
                self.payload("mixed role agent")
            )
        with self.assertRaises(frappe.PermissionError):
            ticket_intake_method.create_portal_ticket(
                self.payload("mixed role portal")
            )
        with self.assertRaises(frappe.PermissionError):
            frappe.get_doc({
                **self.payload("mixed role document"),
                "doctype": "HD Ticket",
            }).insert(ignore_permissions=True)

        created = partner_create.create_partner_ticket(
            subject=f"{self.key} mixed role partner",
            custom_site_group=self.campus,
            custom_request_type="Other",
            custom_request_partner=partner,
        )
        self.assertEqual(self.ticket_names(), [created["name"]])

    def test_partner_nested_insertion_is_denied_and_authorization_revoked(self):
        partner_user = self.use_partner_creator()
        partner = get_enabled_partner_names_for_user(partner_user)[0]
        controller = get_controller("HD Ticket")
        original = controller.before_validate

        def before_validate(ticket):
            if ticket.subject.endswith("outer"):
                frappe.get_doc({
                    **self.payload("partner nested"),
                    "doctype": "HD Ticket",
                }).insert(ignore_permissions=True)
            original(ticket)

        with patch.object(controller, "before_validate", before_validate):
            with self.assertRaises(frappe.PermissionError):
                partner_create.create_partner_ticket(
                    subject=f"{self.key} partner nested outer",
                    custom_site_group=self.campus,
                    custom_request_type="Other",
                    custom_request_partner=partner,
                )

        self.assertEqual(self.ticket_names(), [])
        created = partner_create.create_partner_ticket(
            subject=f"{self.key} partner after nested failure",
            custom_site_group=self.campus,
            custom_request_type="Other",
            custom_request_partner=partner,
        )
        self.assertEqual(self.ticket_names(), [created["name"]])

    def test_guest_is_denied_both_authenticated_endpoints(self):
        frappe.set_user("Guest")
        for operation in ("create_agent_ticket", "create_portal_ticket"):
            with self.assertRaises(frappe.PermissionError):
                self.dispatch(operation, self.payload("guest"))
            with self.assertRaises(frappe.PermissionError):
                getattr(ticket_intake_method, operation)(self.payload("guest"))
        self.assertEqual(self.ticket_names(), [])

    def test_generic_client_insert_and_actual_import_path_remain_blank(self):
        generic = client.insert({
            **self.payload("generic", custom_intake_method="Portal", via_customer_portal=1, email_account="Helpdesk"),
            "doctype": "HD Ticket",
        })
        self.reload_ticket(generic["name"], "")
        importer = Importer.__new__(Importer)
        importer.doctype = "HD Ticket"
        importer.data_import = frappe._dict(doctype="Data Import", name="intake-method-fixture")
        imported = importer.insert_record(frappe._dict(self.payload("imported")))
        self.reload_ticket(imported.name, "")

    def test_ordinary_and_direct_edits_preserve_populated_and_blank_values(self):
        ticket = ticket_intake_method.create_agent_ticket(self.payload("edit"))
        for forged in ("Portal", ""):
            ticket.reload()
            ticket.set("custom_intake_method", forged)
            ticket.save()
            self.reload_ticket(ticket.name, "Manual")
        client.set_value("HD Ticket", ticket.name, '{"custom_intake_method":"Portal"}')
        self.reload_ticket(ticket.name, "Manual")
        with self.assertRaises(frappe.PermissionError):
            ticket.db_set("custom_intake_method", "")
        self.reload_ticket(ticket.name, "Manual")

        blank = legacy_create(self.payload("legacy blank"))
        blank.reload()
        blank.set("custom_intake_method", "Email")
        blank.save()
        self.reload_ticket(blank.name, "")

    def test_copy_and_native_split_do_not_inherit_method(self):
        ticket = ticket_intake_method.create_agent_ticket(self.payload("original", description="Split fixture"))
        copied = frappe.copy_doc(ticket)
        copied.subject = f"{self.key} copied"
        copied.set("custom_intake_method", "Email")
        copied.insert()
        self.reload_ticket(copied.name, "")

        communication = frappe.db.get_value(
            "Communication", {"reference_doctype": "HD Ticket", "reference_name": ticket.name}
        )
        self.assertTrue(communication)
        # Native split moves the original thread. Suppress its outbound reply.
        with patch.object(type(ticket), "reply_via_agent"):
            name = split_ticket(f"{self.key} split", communication)
        self.assertEqual(self.reload_ticket(name, "").ticket_split_from, str(ticket.name))
        self.reload_ticket(ticket.name, "Manual")

    def test_intent_is_consumed_once_through_nested_inserts_and_revoked_on_failure(self):
        controller = get_controller("HD Ticket")
        original = controller.before_validate

        def before_validate(ticket):
            if ticket.subject.endswith("outer"):
                nested = legacy_create(self.payload("unrelated nested"))
                self.reload_ticket(nested.name, "")
            if ticket.subject.endswith("failed"):
                raise RuntimeError("fixture insert failure")
            original(ticket)

        with patch.object(controller, "before_validate", before_validate):
            outer = ticket_intake_method.create_agent_ticket(self.payload("outer"))
            self.reload_ticket(outer.name, "Manual")
            self.use_customer()
            portal = ticket_intake_method.create_portal_ticket(self.payload("portal outer"))
            self.reload_ticket(portal.name, "Portal")
            with self.assertRaisesRegex(RuntimeError, "fixture insert failure"):
                ticket_intake_method.create_portal_ticket(self.payload("failed"))
        self.reload_ticket(legacy_create(self.payload("subsequent")).name, "")

        with self.assertRaises(frappe.PermissionError):
            with ticket_intake_method.ticket_creation("Portal"):
                self.fail("Portal intent started without an authorized identity")

        with ticket_intake_method.ticket_creation("Manual"):
            retained = copy_context()
            first = legacy_create(self.payload("first consumption"))
            second = legacy_create(self.payload("second consumption"))
        self.reload_ticket(first.name, "Manual")
        self.reload_ticket(second.name, "")
        third = retained.run(legacy_create, self.payload("revoked context"))
        self.reload_ticket(third.name, "")
