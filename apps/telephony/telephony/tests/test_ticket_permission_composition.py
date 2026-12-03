"""DEV list-permission regression coverage for the grouped Helpdesk hook."""

from collections import defaultdict
import unittest
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.model.db_query import DatabaseQuery
from frappe.utils import now
from helpdesk.helpdesk.doctype.hd_ticket.hd_ticket import permission_query
from helpdesk.hooks import grouped_hd_ticket_permission_query
from helpdesk.utils import get_customer
from telephony.managed_ticket_access import managed_ticket_query
from telephony.permissions import hd_ticket_query_conditions


class TestTicketPermissionComposition(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not getattr(frappe.local, "site", None):
            raise unittest.SkipTest("The permission composition tests require an initialized Frappe site")

        cls.key = uuid4().hex[:12]
        cls.subject = f"P2A fixture {cls.key}"
        cls.orders = {
            "telephony_first": ["frappe", "erpnext", "telephony", "helpdesk"],
            "helpdesk_first": ["frappe", "erpnext", "helpdesk", "telephony"],
        }
        cls.grouped_hook = "helpdesk.hooks.grouped_hd_ticket_permission_query"
        cls.telephony_hook = "telephony.permissions.hd_ticket_query_conditions"
        cls.addClassCleanup(frappe.set_user, frappe.session.user)
        cls.addClassCleanup(cls._rollback_fixtures)
        frappe.set_user("Administrator")

        def insert(doctype, name, **fields):
            doc = frappe.get_doc({
                "doctype": doctype, "name": name, "owner": "Administrator", **fields,
            })
            doc.db_insert()
            return doc

        def user(label, user_type, *roles):
            name = f"p2a-{label}-{cls.key}@example.invalid"
            insert("User", name, email=name, first_name=label, enabled=1, user_type=user_type)
            for idx, role in enumerate(roles, 1):
                insert("Has Role", f"{cls.key}-{label}-{idx}", role=role, parent=name,
                       parenttype="User", parentfield="roles", idx=idx)
            assert set(roles).issubset(frappe.get_roles(name))
            return name

        cls.customer_user = user("customer", "Website User", "Customer")
        cls.ambiguous_user = user("ambiguous", "Website User", "Customer")
        cls.partner_user = user("partner", "System User", "TELECTRO-POC Role - Partner")
        cls.technician_user = user("technician", "System User", "Agent", "TELECTRO-POC Role - Tech")
        cls.manager_user = user("manager", "System User", "System Manager")
        cls.customer = f"p2a-customer-{cls.key}"
        cls.other = f"p2a-other-{cls.key}"
        for name in (cls.customer, cls.other):
            insert("HD Customer", name, customer_name=name)
        for label, contact, organizations in (
            ("customer", cls.customer_user, [cls.customer]),
            ("ambiguous", cls.ambiguous_user, [cls.customer, cls.other]),
            ("partner", cls.partner_user, [cls.other]),
        ):
            insert("Contact", contact, first_name="Synthetic", email_id=contact)
            for idx, organization in enumerate(organizations, 1):
                insert("Dynamic Link", f"p2a-{cls.key}-{label}-{idx}", parent=contact, parenttype="Contact",
                       parentfield="links", link_doctype="HD Customer", link_name=organization, idx=idx)
            assert set(get_customer(contact)) == set(organizations)

        cls.tickets = {}

        def ticket(label, **fields):
            suffix = {"owner": "Administrator", "customer": cls.other, **fields}
            name = str(100_000_000 + int(cls.key, 16) % 800_000_000 + len(cls.tickets))
            assert not frappe.db.exists("HD Ticket", name)
            doc = frappe.get_doc({
                "doctype": "HD Ticket", "name": name,
                "subject": cls.subject, "creation": now(), "modified": now(),
                "modified_by": "Administrator", **suffix,
            })
            doc.db_insert()
            cls.tickets[label] = name

        ticket("customer-owner-other", owner=cls.customer_user)
        ticket("customer-contact-other", contact=cls.customer_user)
        ticket("customer-raised-by-other", raised_by=cls.customer_user)
        ticket("customer-own-organization", customer=cls.customer)
        ticket("partner-owner", owner=cls.partner_user)
        ticket("partner-contact", contact=cls.partner_user)
        ticket("partner-raised-by", raised_by=cls.partner_user)
        ticket("technician-owner", owner=cls.technician_user)
        ticket("unrelated")

    @classmethod
    def _rollback_fixtures(cls):
        frappe.db.rollback()
        filters = (
            ("HD Ticket", {"subject": cls.subject}),
            ("User", {"name": ["like", f"p2a-%-{cls.key}@example.invalid"]}),
            ("HD Customer", {"name": ["like", f"p2a-%-{cls.key}"]}),
            ("Contact", {"name": ["like", f"p2a-%-{cls.key}@example.invalid"]}),
            ("Dynamic Link", {"name": ["like", f"p2a-{cls.key}-%"]}),
            ("Has Role", {"name": ["like", f"{cls.key}-%"]}),
        )
        for doctype, match in filters:
            if frappe.db.exists(doctype, match):
                raise AssertionError(f"Synthetic permission fixture leaked in {doctype}")

    def call_as(self, user, fn):
        frappe.set_user(user)
        try:
            return fn()
        finally:
            frappe.set_user("Administrator")

    def verify_both_orders(self, user, expected):
        direct = []
        for label, order in self.orders.items():
            with self.subTest(user_kind=user.split("-")[1] if "-" in user else user, order=label):
                # Keep hook ordering and its cache local to each subtest.
                with (
                    patch.dict(frappe.conf, {"developer_mode": 1}),
                    patch.object(frappe, "get_installed_apps", return_value=order),
                    patch.object(frappe.local, "request_cache", defaultdict(dict)),
                ):
                    hooks = frappe.get_hooks()
                    managed_hook = "telephony.managed_ticket_access.managed_ticket_query"
                    telephony_hooks = [self.telephony_hook, managed_hook]
                    expected_hooks = (
                        [*telephony_hooks, self.grouped_hook] if label == "telephony_first"
                        else [self.grouped_hook, *telephony_hooks]
                    )
                    self.assertEqual(hooks.permission_query_conditions["HD Ticket"], expected_hooks)

                    def query():
                        native = permission_query(user)
                        grouped = grouped_hd_ticket_permission_query(user)
                        self.assertEqual(grouped, f"({native})" if native else native)
                        telephony = hd_ticket_query_conditions(user)
                        managed = managed_ticket_query(user)
                        conditions = (
                            (telephony, managed, grouped) if label == "telephony_first"
                            else (grouped, telephony, managed)
                        )
                        self.assertEqual(
                            DatabaseQuery("HD Ticket").get_permission_query_conditions(),
                            " and ".join(value for value in conditions if value),
                        )
                        rows = frappe.get_list(
                            "HD Ticket", filters={"name": ["in", list(self.tickets.values())], "subject": self.subject},
                            pluck="name", limit_page_length=20,
                        )
                        self.assertEqual({str(name) for name in rows}, {self.tickets[case] for case in expected})
                        return tuple(
                            bool(frappe.has_permission("HD Ticket", "read", doc=self.tickets[case]))
                            for case in self.tickets
                        )

                    native_permission = "helpdesk.helpdesk.doctype.hd_ticket.hd_ticket.has_permission"
                    managed_permission = "telephony.managed_ticket_access.managed_ticket_has_permission"
                    expected_permissions = (
                        [managed_permission, native_permission] if label == "telephony_first"
                        else [native_permission, managed_permission]
                    )
                    self.assertEqual(hooks.has_permission["HD Ticket"], expected_permissions)
                    direct.append(self.call_as(user, query))
        self.assertEqual(len(direct), 2)
        self.assertEqual(direct[0], direct[1])
        return direct[0]

    def test_customer_contains_all_cross_organization_native_branches(self):
        self.verify_both_orders(self.customer_user, {"customer-own-organization"})

    def test_ambiguous_customer_has_no_ticket_list_access(self):
        self.verify_both_orders(self.ambiguous_user, set())

    def test_partner_keeps_owner_and_excludes_contact_and_raised_by_only(self):
        self.verify_both_orders(self.partner_user, {"partner-owner"})

    def test_privileged_and_not_applicable_conditions(self):
        self.verify_both_orders("Administrator", set(self.tickets))
        self.verify_both_orders(self.manager_user, set())
        self.verify_both_orders(self.technician_user, set(self.tickets))

    def test_native_denial_and_technician_access_when_native_rules_apply(self):
        get_value = frappe.db.get_single_value

        def with_agent_restrictions(doctype, fieldname, *args, **kwargs):
            if doctype == "HD Settings" and fieldname == "restrict_tickets_by_agent_group":
                return 1
            if doctype == "HD Settings" and fieldname == "do_not_restrict_tickets_without_an_agent_group":
                return 0
            return get_value(doctype, fieldname, *args, **kwargs)

        with patch.object(frappe.db, "get_single_value", side_effect=with_agent_restrictions):
            direct = self.verify_both_orders(self.technician_user, {"technician-owner"})
        self.assertTrue(direct[list(self.tickets).index("technician-owner")])
        self.assertFalse(direct[list(self.tickets).index("unrelated")])
