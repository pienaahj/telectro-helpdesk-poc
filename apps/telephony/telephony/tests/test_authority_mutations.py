"""Focused writes against the installed authority schema and native controllers."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.api import v1, v2
from frappe.auth import validate_auth
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from telephony import authority_mutations as mutations, authority_state as state, email_authority


class TestAuthorityMutations(TestCase):
    def setUp(self):
        self.actor = frappe.session.user
        self.site = frappe.local.site
        frappe.set_user("Administrator")
        self.connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
        self.tag = f"ucc-g1b-{uuid4().hex[:14]}"
        self.documents = []
        self.addCleanup(self._cleanup)
        gravatar = patch("frappe.contacts.doctype.contact.contact.has_gravatar", return_value=None)
        gravatar.start()
        self.addCleanup(gravatar.stop)

    def _cleanup(self):
        frappe.db.rollback()
        for doctype, name in reversed(self.documents):
            if frappe.db.exists(doctype, name):
                frappe.get_doc(doctype, name).delete(ignore_permissions=True, delete_permanently=True)
            frappe.db.delete("Deleted Document", {"deleted_doctype": doctype, "deleted_name": name})
        with state._authority_root():
            scopes = frappe.db.get_values(
                state.DOCTYPE, {"scope_key": ("like", f"%{self.tag}%")}, "name",
                pluck=True, for_update=True, wait=False, order_by=None,
            )
            if scopes:
                frappe.db.delete(state.DOCTYPE, {"name": ("in", scopes)})
        frappe.db.commit()
        for doctype, name in self.documents:
            self.assertFalse(frappe.db.exists(doctype, name))
            self.assertFalse(frappe.db.exists("Deleted Document", {"deleted_doctype": doctype, "deleted_name": name}))
        self.assertFalse(frappe.db.exists(state.DOCTYPE, {"scope_key": ("like", f"%{self.tag}%")}))
        self.assertEqual(frappe.db.get_value(state.DOCTYPE, state._ROOT, "generation"), 0)
        print(f"TEST_FIXTURE_CLEANUP=PASS fixture={self.tag} documents={len(self.documents)}", flush=True)
        frappe.db.rollback()
        frappe.set_user(self.actor)

    def _insert(self, doctype, **fields):
        doc = frappe.get_doc({"doctype": doctype, **fields}).insert(ignore_permissions=True)
        self.documents.append((doctype, doc.name))
        return doc

    def _customer(self, suffix, **fields):
        return self._insert(
            "Customer", customer_name=f"{self.tag}-{suffix}", customer_type="Company",
            customer_group=frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
            territory=frappe.db.get_value("Territory", {"is_group": 0}, "name"), **fields,
        )

    def _contact(self, suffix, address=None, links=()):
        return self._insert(
            "Contact", first_name=f"{self.tag}-{suffix}",
            email_ids=[{"email_id": address, "is_primary": 1}] if address else [],
            links=[{"link_doctype": doctype, "link_name": name} for doctype, name in links],
        )

    def _bridge(self, suffix, customer):
        return self._insert("HD Customer", customer_name=f"{self.tag}-{suffix}", custom_erp_customer=customer)

    def _rule(self, customer, purpose="Service", **fields):
        if purpose == "Service":
            fields.setdefault("service_area", "CCTV")
        return self._insert(email_authority.RULE, customer=customer, purpose=purpose, decision="Allow", **fields)

    def _generation(self, kind, key):
        with state._authority_root():
            return state._scope_row(state._scope_name(kind, key), kind, key, required=False)

    def _assert_generations(self, *expected):
        for kind, key, generation in expected:
            with self.subTest(kind=kind, key=key):
                self.assertEqual(self._generation(kind, key), generation)

    def _rest(self, api, method, doctype, name, **data):
        prefix = "/api/resource" if api is v1 else "/api/v2/document"
        request = Request(EnvironBuilder(path=f"{prefix}/{doctype}/{name}", method=method).get_environ())
        previous = getattr(frappe.local, "request", None), frappe.local.form_dict
        frappe.local.request, frappe.local.form_dict = request, frappe._dict(data)
        try:
            validate_auth()
            action = api.delete_doc if method == "DELETE" else api.update_doc
            return action(doctype, name)
        finally:
            frappe.local.request, frappe.local.form_dict = previous

    def _independent(self, work):
        frappe.init(site=self.site, force=True)
        frappe.connect()
        frappe.set_user("Administrator")
        try:
            self.assertNotEqual(frappe.db.sql("SELECT CONNECTION_ID()")[0][0], self.connection)
            return work()
        finally:
            frappe.db.rollback()
            frappe.destroy()

    def test_policy_rule_creation_revocation_removal_and_aba(self):
        customer = self._customer("one")
        other = self._customer("two")
        start = self._generation(mutations.CUSTOMER, customer.name)
        service = self._rule(customer.name)
        support = self._rule(customer.name, "General Support")
        self._assert_generations(
            (mutations.CUSTOMER, customer.name, start + 2), (mutations.CUSTOMER, other.name, 1),
        )
        service.save()
        self.assertEqual(self._generation(mutations.CUSTOMER, customer.name), start + 2)
        service.decision = "Deny"
        service.save(ignore_version=False)
        version = frappe.db.get_value("Version", {"ref_doctype": service.doctype, "docname": service.name}, "owner")
        self.assertEqual(version, "Administrator")
        service.decision = "Allow"
        service.save()
        self.assertEqual(self._generation(mutations.CUSTOMER, customer.name), start + 4)
        self._rest(v1, "DELETE", support.doctype, support.name)
        self.assertEqual(self._generation(mutations.CUSTOMER, customer.name), start + 5)
        self.assertEqual(self._generation(mutations.CUSTOMER, other.name), 1)

    def test_disclosure_multi_scope_rollback_and_retry(self):
        customer = self._customer("one")
        address = f"{self.tag}@example.invalid"
        contact = self._contact("sender", address)
        advance = state._advance_generations

        def fail(scopes):
            advance(scopes)
            raise RuntimeError("after both generation writes")

        with self.assertRaisesRegex(RuntimeError, "after both generation writes"):
            with patch.object(state, "_advance_generations", side_effect=fail):
                self._rule(customer.name, "Disclosure", address=address, contact=contact.name)
        self.assertFalse(frappe.db.exists(email_authority.RULE, {"customer": customer.name, "purpose": "Disclosure"}))
        self._assert_generations((mutations.CUSTOMER, customer.name, 1), (mutations.PARTICIPANT, address, 1))
        disclosure = self._rule(customer.name, "Disclosure", address=address, contact=contact.name)
        self._assert_generations((mutations.CUSTOMER, customer.name, 2), (mutations.PARTICIPANT, address, 2))
        disclosure.delete(ignore_permissions=True)
        self._assert_generations((mutations.CUSTOMER, customer.name, 3), (mutations.PARTICIPANT, address, 3))

    def test_shared_sender_rule_and_native_desk_delete(self):
        from frappe.handler import execute_cmd

        customer = self._customer("one")
        self._bridge("bridge", customer.name)
        address = f"{self.tag}@example.invalid"
        contact = self._contact("shared", address, (("Customer", customer.name),))
        shared = self._rule(customer.name, "Shared Sender", address=address, contact=contact.name)
        contact.first_name = f"{self.tag}-renamed contact label"
        contact.save()
        self._assert_generations((mutations.PARTICIPANT, address, 2))
        with state._authority_root():
            self.assertEqual(email_authority.current_authority(address).relationship.contact, contact.name)
        # Desk deletion uses a native endpoint that owns one commit per item.
        previous = getattr(frappe.local, "request", None), frappe.local.form_dict
        frappe.local.request = Request(EnvironBuilder(method="POST").get_environ())
        frappe.local.form_dict = frappe._dict(doctype=shared.doctype, items=frappe.as_json([shared.name]))
        try:
            execute_cmd("frappe.desk.reportview.delete_items")
        finally:
            frappe.local.request, frappe.local.form_dict = previous
        self.assertFalse(frappe.db.exists(shared.doctype, shared.name))
        self._assert_generations((mutations.PARTICIPANT, address, 3), (mutations.CUSTOMER, customer.name, 1))

    def test_campus_transfer_default_and_geometry_roll_back(self):
        customer = self._customer("one")
        other = self._customer("two")
        third = self._customer("three")
        campus = self._insert(
            "Location", location_name=f"{self.tag}-campus", parent_location="Pilot Sites",
            is_group=1, custom_customer=customer.name,
        )
        customer.custom_default_campus = campus.name
        customer.save()
        start = self._generation(mutations.CUSTOMER, customer.name)
        ancestor_before = frappe.db.get_value("Location", "Pilot Sites", ["location", "area", "modified"])
        with self.assertRaisesRegex(RuntimeError, "roll back transfer"):
            with patch.object(state, "_record_material_mutation", side_effect=RuntimeError("roll back transfer")):
                self._rest(v2, "PATCH", campus.doctype, campus.name, custom_customer=other.name)
        self.assertEqual(frappe.db.get_value(campus.doctype, campus.name, "custom_customer"), customer.name)
        self.assertEqual(frappe.db.get_value("Location", "Pilot Sites", ["location", "area", "modified"]), ancestor_before)
        campus = self._rest(v2, "PATCH", campus.doctype, campus.name, custom_customer=other.name)
        self._assert_generations(
            (mutations.CUSTOMER, customer.name, start + 1), (mutations.CUSTOMER, other.name, 2),
            (mutations.CUSTOMER, third.name, 1),
        )
        campus.latitude = 1.25
        campus.save()
        self.assertEqual(self._generation(mutations.CUSTOMER, other.name), 2)
        campus.is_group = 0
        campus.save()
        self.assertEqual(self._generation(mutations.CUSTOMER, other.name), 3)
        campus.is_group = 1
        campus.save()
        self.assertEqual(self._generation(mutations.CUSTOMER, other.name), 4)

    def test_participant_ambiguity_exact_address_replacement_and_removal(self):
        customer = self._customer("one")
        self._bridge("bridge", customer.name)
        address = f"{self.tag}@example.invalid"
        alias = address.upper()
        replacement = f"{self.tag}-new@example.invalid"
        links = (("Customer", customer.name),)
        self._contact("original", address, links)
        self._contact("collation-alias", alias)
        with state._authority_root():
            self.assertEqual(len(email_authority.current_authority(address).sender.relationships), 1)
        second = self._contact("ambiguous", address, links)
        with state._authority_root():
            self.assertIsNone(email_authority.current_authority(address).relationship)
        self._assert_generations((mutations.PARTICIPANT, address, 2), (mutations.PARTICIPANT, alias, 1))
        rows = [{"email_id": replacement, "is_primary": 1}]
        second = self._rest(v1, "PUT", second.doctype, second.name, email_ids=rows)
        self._assert_generations(
            (mutations.PARTICIPANT, address, 3), (mutations.PARTICIPANT, replacement, 1),
            (mutations.PARTICIPANT, alias, 1),
        )
        second.set("email_ids", [{"email_id": address, "is_primary": 1}])
        second.save()
        second.delete(ignore_permissions=True)
        self._assert_generations(
            (mutations.PARTICIPANT, address, 5), (mutations.PARTICIPANT, replacement, 2),
            (mutations.PARTICIPANT, alias, 1), (mutations.CUSTOMER, customer.name, 1),
        )

    def test_bridge_ambiguity_and_delegated_relationship_reassignment(self):
        customer = self._customer("one")
        other = self._customer("two")
        self._bridge("original", customer.name)
        self._bridge("other", other.name)
        address = f"{self.tag}-direct@example.invalid"
        delegated = f"{self.tag}-delegated@example.invalid"
        contact = self._contact("represented", address, (("Customer", customer.name),))
        rule = self._rule(customer.name, "Delegate", address=delegated, contact=contact.name)
        bridge = self._bridge("duplicate", customer.name)
        with state._authority_root():
            self.assertIsNone(email_authority.current_authority(address).relationship)
        self._assert_generations((mutations.PARTICIPANT, address, 2), (mutations.PARTICIPANT, delegated, 2))
        bridge.delete(ignore_permissions=True)
        contact.set("links", [{"link_doctype": "Customer", "link_name": other.name}])
        contact.save()
        rule.decision = "Deny"
        rule.save()
        self._assert_generations(
            (mutations.PARTICIPANT, address, 4), (mutations.PARTICIPANT, delegated, 5),
            (mutations.CUSTOMER, customer.name, 1), (mutations.CUSTOMER, other.name, 1),
        )

    def test_customer_native_contact_creation_joins_outer_atomic_write(self):
        address = f"{self.tag}-customer-contact@example.invalid"
        key = f"{self.tag}-customer-with-contact"
        real_record = state._record_material_mutation

        def fail_customer(scopes):
            real_record(scopes)
            if (mutations.CUSTOMER, key) in scopes:
                raise RuntimeError("roll back Customer and its nested Contact")

        with self.assertRaisesRegex(RuntimeError, "roll back Customer"):
            with patch.object(state, "_record_material_mutation", side_effect=fail_customer):
                self._customer("customer-with-contact", email_id=address, first_name=self.tag)
        self.assertFalse(frappe.db.exists("Customer", key))
        self.assertFalse(frappe.db.exists("Contact Email", {"email_id": address}))
        self._assert_generations((mutations.CUSTOMER, key, None), (mutations.PARTICIPANT, address, None))

        customer = self._customer("customer-with-contact", email_id=address, first_name=self.tag)
        self.documents.append(("Contact", customer.customer_primary_contact))
        self._assert_generations((mutations.CUSTOMER, key, 1), (mutations.PARTICIPANT, address, 1))

    def test_native_guest_contact_job_preserves_business_permission_and_actor(self):
        from frappe.core.doctype.user.user import create_contact

        address = f"{self.tag}-guest-contact@example.invalid"
        user = frappe.get_doc({
            "doctype": "User", "name": address, "email": address, "first_name": self.tag,
        })
        frappe.set_user("Guest")
        try:
            with self.assertRaises(frappe.PermissionError):
                with state._authority_root():
                    self.fail("Guest acquired the private reader boundary.")
            create_contact(user, ignore_links=True, ignore_mandatory=True)
        finally:
            frappe.set_user("Administrator")

        name = frappe.db.get_value("Contact", {"email_id": address}, "name")
        self.assertTrue(name)
        self.documents.append(("Contact", name))
        self.assertEqual(self._generation(mutations.PARTICIPANT, address), 1)
        scope = state._scope_name(mutations.PARTICIPANT, address)
        self.assertEqual(frappe.db.get_value(state.DOCTYPE, scope, "modified_by"), "Guest")

    def test_configured_route_identity_suspension_credential_and_folder_replacement(self):
        address = f"{self.tag}@example.invalid"
        account = self._insert(
            "Email Account", email_account_name=self.tag, email_id=address, email_server="imap.example.invalid",
            enable_incoming=1, use_imap=1, awaiting_password=1,
            imap_folder=[{"folder_name": "INBOX", "append_to": "HD Ticket"}],
        )
        key = mutations._route_key(account.name, "INBOX")
        self.assertEqual(self._generation(mutations.ROUTE, key), 1)
        account.set_password("password", "fixture-rotation-only")
        self.assertEqual(account.get_password("password"), "fixture-rotation-only")
        account.save()
        self.assertEqual(self._generation(mutations.ROUTE, key), 1)
        account.enable_incoming = 0
        account.save()
        self.assertEqual(self._generation(mutations.ROUTE, key), 2)
        account.enable_incoming = 1
        account.save()
        self.assertEqual(self._generation(mutations.ROUTE, key), 3)
        account.login_id_is_different = 1
        account.login_id = f"{self.tag}-principal@example.invalid"
        account.save()
        self.assertEqual(self._generation(mutations.ROUTE, key), 4)
        account.imap_folder[0].folder_name = "Different mailbox folder"
        account.save()
        other_key = mutations._route_key(account.name, "Different mailbox folder")
        self._assert_generations((mutations.ROUTE, key, 5), (mutations.ROUTE, other_key, 1))
        account.imap_folder[0].folder_name = "INBOX"
        account.save()
        self._assert_generations((mutations.ROUTE, key, 6), (mutations.ROUTE, other_key, 2))

    def test_root_first_native_rest_writer_and_current_reader_after_commit(self):
        customer = self._customer("one")
        self._bridge("bridge", customer.name)
        address = f"{self.tag}@example.invalid"
        contact = self._contact("contended", address, (("Customer", customer.name),))
        rule = self._rule(customer.name)
        frappe.db.commit()
        start = Event()
        checked = Event()
        release = Event()

        def writer():
            self.assertTrue(start.wait(10))
            with self.assertRaises(state.AuthorityRootBusy):
                self._rest(v1, "PUT", contact.doctype, contact.name, first_name=f"{self.tag}-changed")
            # Even after the failed writer call, its MariaDB connection still
            # holds no Contact row lock.
            checked.set()
            self.assertTrue(release.wait(10))
            return address

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self._independent, writer)
            with state._authority_root():
                start.set()
                try:
                    self.assertTrue(checked.wait(10))
                    frappe.db.get_value(contact.doctype, contact.name, "name", for_update=True, wait=False)
                finally:
                    release.set()
            self.assertEqual(future.result(10), address)
            frappe.db.commit()

            self.assertEqual(frappe.db.get_value(rule.doctype, rule.name, "decision"), "Allow")

            def revoke():
                self._rest(v1, "PUT", rule.doctype, rule.name, decision="Deny")
                frappe.db.commit()

            pool.submit(self._independent, revoke).result(10)
            self.assertEqual(frappe.db.get_value(rule.doctype, rule.name, "decision"), "Allow")
            with state._authority_root():
                current = email_authority.current_authority(address)
                self.assertEqual(current.relationship.erp_customer, customer.name)
                self.assertEqual([row.allowed for row in current.entitlements], [False])
                self.assertEqual(state._read_generation(mutations.CUSTOMER, customer.name), 3)
        frappe.db.rollback()
