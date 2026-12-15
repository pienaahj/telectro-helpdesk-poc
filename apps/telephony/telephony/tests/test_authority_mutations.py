"""Focused writes against the installed authority schema and native controllers."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.api import handle, v1, v2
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
        from frappe.model import delete_doc as native_delete

        insert_feed = native_delete.insert_feed

        def fixture_feed(doc):
            # The bulk worker commits. Its anonymous deletion-feed comments
            # cannot be identified by reference name after that commit.
            if (doc.doctype, doc.name) not in self.documents:
                insert_feed(doc)

        self.enterContext(patch.object(native_delete, "insert_feed", side_effect=fixture_feed))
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
            frappe.db.delete("Version", {"ref_doctype": doctype, "docname": name})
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

    def _http(self, verb, path, /, **data):
        request = Request(EnvironBuilder(path=path, method=verb).get_environ())
        previous = getattr(frappe.local, "request", None), frappe.local.form_dict
        frappe.local.request, frappe.local.form_dict = request, frappe._dict(data)
        try:
            frappe.response.docs = []
            validate_auth()
            return handle(request)
        finally:
            frappe.local.request, frappe.local.form_dict = previous

    def _rpc(self, rpc, /, **data):
        return self._http("POST", f"/api/method/{rpc}", **data)

    def _ticket(self, **values):
        ticket = frappe.get_doc({
            "doctype": "HD Ticket", "subject": self.tag, "status": "Open",
            "custom_service_area": "CCTV", **values,
        })
        ticket.set_new_name()
        ticket.db_insert()
        return ticket

    def test_framework_symbols_are_native_after_hook_loading(self):
        from importlib import import_module

        frappe.get_hooks()
        rename = import_module("frappe.model.rename_doc")
        delete = import_module("frappe.model.delete_doc")
        self.assertEqual(frappe.rename_doc.__module__, "frappe")
        self.assertEqual(rename.rename_doc.__module__, rename.__name__)
        self.assertEqual(delete.delete_doc.__module__, delete.__name__)
        for function in (frappe.rename_doc, rename.rename_doc, delete.delete_doc):
            self.assertFalse(getattr(function, "_ucc_lifecycle_guard", False))
        self.assertFalse(hasattr(mutations, "install_lifecycle_guard"))

    def test_contact_rule_references_require_explicit_authorized_removal(self):
        from frappe.model.base_document import BaseDocument

        customer = self._customer("rules")
        address = f"{self.tag}-rules@example.invalid"
        contact = self._contact("rules", address, (("Customer", customer.name),))
        old_name = contact.name
        new_name = f"{self.tag}-renamed"
        rules = [
            self._rule(customer.name, purpose, address=address, contact=old_name)
            for purpose in ("Shared Sender", "Delegate", "Disclosure")
        ]
        rules[1].decision = "Deny"
        rules[1].save(ignore_version=False)
        fields = ["contact", "decision", "modified", "modified_by"]
        snapshots = {row.name: frappe.db.get_value(row.doctype, row.name, fields) for row in rules}
        before = self._generation(mutations.PARTICIPANT, address)

        actor = f"{self.tag}-operator@example.invalid"
        user = frappe.get_doc({
            "doctype": "User", "name": actor, "email": actor, "first_name": self.tag, "enabled": 1,
            "user_type": "System User",
        })
        BaseDocument.db_insert(user)
        user.append("roles", {"role": "Sales Manager"}).db_insert()
        try:
            frappe.set_user(actor)
            self.assertTrue(frappe.has_permission("Contact", "write", doc=contact))
            self.assertFalse(frappe.has_permission(email_authority.RULE, "write", doc=rules[0]))
            with self.assertRaises(frappe.LinkExistsError):
                self._rpc("frappe.client.rename_doc", doctype="Contact", old_name=old_name, new_name=new_name)
            with self.assertRaises(frappe.PermissionError):
                self._rpc("frappe.client.delete", doctype=email_authority.RULE, name=rules[0].name)
        finally:
            frappe.set_user("Administrator")
            frappe.clear_cache(user=actor)

        with self.assertRaises(frappe.LinkExistsError):
            self._http("DELETE", f"/api/v2/document/Contact/{old_name}")
        self.assertEqual(self._generation(mutations.PARTICIPANT, address), before)
        for rule in rules:
            self.assertEqual(frappe.db.get_value(rule.doctype, rule.name, fields), snapshots[rule.name])
        self.assertTrue(frappe.db.exists("Version", {"ref_doctype": rules[1].doctype, "docname": rules[1].name}))

        for rule in rules:
            self._rpc("frappe.client.delete", doctype=rule.doctype, name=rule.name)
        removed_rules = self._generation(mutations.PARTICIPANT, address)
        self._rpc("frappe.client.rename_doc", doctype="Contact", old_name=old_name, new_name=new_name)
        self.documents.append(("Contact", new_name))
        self.assertEqual(self._generation(mutations.PARTICIPANT, address), removed_rules + 1)
        self._http("DELETE", f"/api/v2/document/Contact/{new_name}")
        self.assertFalse(frappe.db.exists("Contact", new_name))
        self.assertEqual(self._generation(mutations.PARTICIPANT, address), removed_rules + 2)

    def test_all_protected_deletions_require_controlled_entry(self):
        customer = self._customer("delete")
        other = self._customer("campus-owner")
        records = (
            self._rule(other.name),
            self._contact("delete", f"{self.tag}-delete@example.invalid"),
            customer,
            self._bridge("delete", other.name),
            self._insert("Location", location_name=f"{self.tag}-delete-campus", parent_location="Pilot Sites",
                         is_group=1, custom_customer=other.name),
            self._insert("Email Account", email_account_name=f"{self.tag}-delete",
                         email_id=f"{self.tag}-mail@example.invalid", email_server="imap.example.invalid",
                         enable_incoming=1, awaiting_password=1, use_imap=1,
                         imap_folder=[{"folder_name": "INBOX", "append_to": "HD Ticket"}]),
        )
        keys = (
            (mutations.CUSTOMER, other.name),
            (mutations.PARTICIPANT, records[1].email_id),
            (mutations.CUSTOMER, customer.name),
            (mutations.ROUTE, mutations._route_key(records[-1].name, "INBOX")),
        )
        baseline = {key: self._generation(*key) for key in keys}
        account = records[-1]
        account.set_password("password", "fixture-password")
        with state._authority_root():
            for doc in records:
                with self.subTest(doctype=doc.doctype):
                    with self.assertRaises(frappe.PermissionError), state._authority_savepoint():
                        # The owner rolls back native work done before the denial.
                        frappe.delete_doc(doc.doctype, doc.name, ignore_permissions=True)
                    self.assertTrue(frappe.db.exists(doc.doctype, doc.name))
        self.assertEqual(account.get_password("password"), "fixture-password")
        with self.assertRaises(frappe.PermissionError), state._authority_root(), state._authority_savepoint():
            frappe.delete_doc(account.doctype, account.name, ignore_permissions=True, ignore_on_trash=True)
        self.assertTrue(frappe.db.exists(account.doctype, account.name))
        self.assertEqual(account.get_password("password"), "fixture-password")
        for key in keys:
            self.assertEqual(self._generation(*key), baseline[key])

        for doc in records:
            with self.subTest(controlled=doc.doctype):
                path = f"/api/resource/{doc.doctype}/{doc.name}"
                self._http("DELETE", path)
                self.assertFalse(frappe.db.exists(doc.doctype, doc.name))

        for key in keys:
            expected = baseline[key] + (2 if key == keys[0] else 1)
            self.assertEqual(self._generation(*key), expected)

    def test_unsupported_rename_merge_validation_bypass_and_rename_tool(self):
        from frappe.model.rename_doc import rename_doc as native_rename

        contact = self._contact("blocked", f"{self.tag}-blocked@example.invalid")
        contact2 = self._contact("other")
        new_name = f"{self.tag}-blocked-rename"
        before = self._generation(mutations.PARTICIPANT, contact.email_id)
        with self.assertRaises(frappe.PermissionError):
            frappe.rename_doc("Contact", contact.name, new_name)

        frappe.db.savepoint("g1c_trusted_caller")
        try:
            with self.assertRaises(frappe.PermissionError):
                native_rename("Contact", contact.name, new_name, validate=False)
        finally:
            frappe.db.rollback(save_point="g1c_trusted_caller")
            frappe.db.release_savepoint("g1c_trusted_caller")
        with self.assertRaises(frappe.PermissionError):
            self._http("POST", f"/api/v2/document/Contact/{contact.name}/method/rename",
                       name=new_name, validate_rename=False)
        with self.assertRaises(frappe.PermissionError):
            self._http("GET", f"/api/v2/document/Contact/{contact.name}/method/rename", name=new_name)
        with self.assertRaises(frappe.PermissionError):
            self._rpc("erpnext.utilities.doctype.rename_tool.rename_tool.upload", select_doctype="Contact")

        customer, other = self._customer("merge1"), self._customer("merge2")
        hd, hd2 = self._bridge("merge1", customer.name), self._bridge("merge2", other.name)
        campuses = [self._insert("Location", location_name=f"{self.tag}-{suffix}", parent_location="Pilot Sites")
                    for suffix in ("merge-l1", "merge-l2")]
        for source, target in ((contact, contact2), (customer, other), (hd, hd2), tuple(campuses)):
            with self.subTest(doctype=source.doctype), self.assertRaises(frappe.ValidationError):
                self._rpc("frappe.client.rename_doc", doctype=source.doctype, old_name=source.name,
                          new_name=target.name, merge=True)
        self.assertTrue(frappe.db.exists("Contact", contact.name))
        self.assertFalse(frappe.db.exists("Contact", new_name))
        self.assertEqual(self._generation(mutations.PARTICIPANT, contact.email_id), before)

    def test_exact_nested_lifecycle_evidence_and_expiry(self):
        contact = self._contact("exact", f"{self.tag}-exact@example.invalid")
        other = self._contact("different")
        new_name = f"{self.tag}-exact-renamed"

        def nested(target):
            captured = mutations._lifecycle_operation.get()
            for doctype, old, new in (
                ("Contact", other.name, target), ("Contact", contact.name, f"{self.tag}-wrong"),
                ("Customer", contact.name, target),
            ):
                with self.subTest(doctype=doctype, source=old, target=new), self.assertRaises(frappe.PermissionError):
                    mutations.rename_authority_doc(doctype, old, new)
            with self.assertRaises(frappe.PermissionError):
                other.delete()
            try:
                frappe.set_user("Guest")
                with self.assertRaises(state.AuthorityScopeExpired):
                    mutations._require_lifecycle(captured, "rename", "Contact", contact.name, target)
            finally:
                frappe.set_user("Administrator")
            contact.rename(target)
            return captured

        old_name = contact.name
        before = self._generation(mutations.PARTICIPANT, contact.email_id)
        captured = mutations._controlled_rename("Contact", old_name, new_name, False, nested)
        with mutations._bind_lifecycle(captured), self.assertRaises(state.AuthorityScopeExpired):
            mutations._require_lifecycle(captured, "rename", "Contact", old_name, new_name)
        self.documents.append(("Contact", new_name))
        self.assertTrue(frappe.db.exists("Contact", new_name))
        self.assertEqual(self._generation(mutations.PARTICIPANT, contact.email_id), before + 1)

    def test_rest_evidence_expires_at_raw_and_framework_boundaries(self):
        contact = self._contact("expiry", f"{self.tag}-expiry@example.invalid")
        frappe.db.commit()
        request = Request(EnvironBuilder(path=f"/api/resource/Contact/{contact.name}", method="DELETE").get_environ())
        previous = getattr(frappe.local, "request", None), frappe.local.form_dict
        frappe.local.request, frappe.local.form_dict = request, frappe._dict()
        try:
            for boundary in (frappe.db.commit, frappe.db.rollback, lambda: frappe.db.sql("COMMIT"),
                             lambda: frappe.db.sql("ROLLBACK")):
                validate_auth()
                boundary()
                with patch.object(state, "_authority_root", side_effect=AssertionError("late root acquisition")):
                    with self.assertRaises(state.AuthorityScopeExpired):
                        handle(request)
                frappe.db.rollback()
                self.assertTrue(frappe.db.exists("Contact", contact.name))

            validate_auth()
            entry = mutations._request_lifecycle()
            handle(request)
            self.assertTrue(entry.ended)
            # Even before the enclosing commit, consumed request evidence
            # cannot be used for another execution of the same operation.
            with self.assertRaises(state.AuthorityScopeExpired):
                with mutations._lifecycle_root("delete", "Contact", contact.name):
                    self.fail("Completed REST operation was resumed")
            frappe.db.rollback()
            self.assertTrue(frappe.db.exists("Contact", contact.name))
        finally:
            frappe.local.request, frappe.local.form_dict = previous

    def test_noop_and_material_rename_preserve_native_validation_and_scopes(self):
        customer = self._customer("lifecycle")
        campus = self._insert("Location", location_name=f"{self.tag}-campus", parent_location="Pilot Sites",
                              is_group=1, custom_customer=customer.name)
        customer.custom_default_campus = campus.name
        customer.save()
        other = self._customer("unrelated")
        old_name = customer.name
        old_gen = self._generation(mutations.CUSTOMER, old_name)
        with self.assertRaisesRegex(frappe.ValidationError, "old and new name are the same"):
            self._rpc("frappe.client.rename_doc", doctype="Customer", old_name=old_name, new_name=old_name)
        self._rpc("frappe.model.rename_doc.update_document_title", doctype="Customer", docname=old_name, name=old_name)
        self.assertEqual(self._generation(mutations.CUSTOMER, old_name), old_gen)

        new_name = f"{self.tag}-new-customer"
        self._rpc("frappe.model.rename_doc.update_document_title", doctype="Customer", docname=old_name, name=new_name)
        self.documents.append(("Customer", new_name))
        self._assert_generations((mutations.CUSTOMER, old_name, old_gen + 1),
                                 (mutations.CUSTOMER, new_name, 1), (mutations.CUSTOMER, other.name, 1))
        new_campus = f"{self.tag}-new-campus"
        self._http("POST", f"/api/v2/document/Location/{campus.name}/method/rename", name=new_campus)
        self.documents.append(("Location", new_campus))
        self.assertEqual(frappe.db.get_value("Customer", new_name, "custom_default_campus"), new_campus)
        self.assertEqual(self._generation(mutations.CUSTOMER, new_name), 2)

    def test_lifecycle_rollback_including_nested_customer_delete(self):
        customer = self._customer("rollback")
        address = f"{self.tag}-rollback@example.invalid"
        contact = self._contact("rollback", address, (("Customer", customer.name),))
        second = self._contact("rollback-second", address, (("Customer", customer.name),))
        other = self._customer("rollback-other")
        retained = self._contact(
            "rollback-retained", address, (("Customer", customer.name), ("Customer", other.name)),
        )
        before = self._generation(mutations.PARTICIPANT, address)
        old_name, new_name = contact.name, f"{self.tag}-rollback-rename"
        record = state._record_material_mutation

        def fail_recorder(scopes):
            record(scopes)
            if (mutations.CUSTOMER, customer.name) in scopes or frappe.db.exists("Contact", new_name):
                raise RuntimeError("roll back lifecycle")

        with patch.object(state, "_record_material_mutation", side_effect=fail_recorder):
            for action in (lambda: contact.rename(new_name), customer.delete):
                with self.assertRaisesRegex(RuntimeError, "roll back lifecycle"):
                    action()
                self.assertTrue(frappe.db.exists("Contact", old_name))
                self.assertTrue(frappe.db.exists("Customer", customer.name))
                self.assertFalse(frappe.db.exists("Contact", new_name))
                self.assertEqual(self._generation(mutations.PARTICIPANT, address), before)

        self._http("DELETE", f"/api/v2/document/Customer/{customer.name}")
        self.assertFalse(frappe.db.exists("Contact", old_name))
        self.assertFalse(frappe.db.exists("Contact", second.name))
        self.assertEqual(
            mutations._links(frappe.get_doc("Contact", retained.name)), {("Customer", other.name)},
        )
        self.assertEqual(self._generation(mutations.PARTICIPANT, address), before + 1)

    def test_rest_lifecycle_roots_before_native_locks(self):
        contact = self._contact("contention", f"{self.tag}-contention@example.invalid")
        frappe.db.commit()
        for method, url, data in (
            ("DELETE", f"/api/resource/Contact/{contact.name}", {}),
            ("POST", "/api/v2/method/run_doc_method",
             {"method": "rename", "document": contact.as_dict(), "kwargs": {"name": f"{self.tag}-busy"}}),
        ):
            start, checked, release = Event(), Event(), Event()

            def worker():
                self.assertTrue(start.wait(10))
                with self.assertRaises(state.AuthorityRootBusy):
                    self._http(method, url, **data)
                checked.set()
                self.assertTrue(release.wait(10))

            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self._independent, worker)
                with state._authority_root():
                    start.set()
                    try:
                        self.assertTrue(checked.wait(10))
                        frappe.db.get_value("Contact", contact.name, "name", for_update=True, wait=False)
                    finally:
                        release.set()
                future.result(10)
                frappe.db.rollback()

    def test_desk_queue_and_native_rest_document_method(self):
        desk = self._contact("queued", f"{self.tag}-queued@example.invalid")
        new_name = f"{self.tag}-queued-renamed"
        generation = self._generation(mutations.PARTICIPANT, desk.email_id)
        with (
            patch("frappe.model.rename_doc.is_scheduler_inactive", return_value=False),
            patch("frappe.utils.background_jobs.enqueue") as enqueue,
        ):
            self._rpc("frappe.model.rename_doc.update_document_title", doctype="Contact", docname=desk.name,
                      name=new_name, enqueue=True)
        desk.unlock()
        self.assertTrue(frappe.db.exists("Contact", desk.name))
        self.assertEqual(self._generation(mutations.PARTICIPANT, desk.email_id), generation)
        call = next(call for call in enqueue.call_args_list if call.args == ("frappe.model.document.execute_action",))
        queued = {key: call.kwargs[key] for key in ("__doctype", "__name", "__action", "name", "merge")}
        frappe.model.document.execute_action(**queued)
        self.documents.append(("Contact", new_name))
        self.assertTrue(frappe.db.exists("Contact", new_name))
        self.assertEqual(self._generation(mutations.PARTICIPANT, desk.email_id), generation + 1)

        rest = self._contact("rest")
        rest_new = f"{self.tag}-rest-renamed"
        self._http("POST", "/api/v2/method/run_doc_method",
                   method="rename", document=rest.as_dict(), kwargs={"name": rest_new})
        self.documents.append(("Contact", rest_new))
        self.assertTrue(frappe.db.exists("Contact", rest_new))

    def test_desk_bulk_selects_controlled_delete_worker(self):
        contacts = [self._contact(f"bulk-{index}") for index in range(11)]
        with patch.object(frappe, "enqueue") as enqueue:
            self._rpc("frappe.desk.reportview.delete_items", doctype="Contact",
                      items=frappe.as_json([contact.name for contact in contacts]))
        enqueue.assert_called_once()
        call = enqueue.call_args
        self.assertIs(call.args[0], mutations.delete_authority_items)
        call.args[0](**call.kwargs)
        for contact in contacts:
            self.assertFalse(frappe.db.exists("Contact", contact.name))

    def test_ticket_ownership_and_historical_correspondence_identity(self):
        from telephony import ticket_correspondence as history

        customer = self._customer("history")
        bridge = self._bridge("history", customer.name)
        contact = self._contact("history", f"{self.tag}-history@example.invalid")
        old_contact = contact.name
        with state._authority_root():
            # The fixture takes the root before creating and locking the Ticket.
            ticket = self._ticket(customer=bridge.name)
            relation = history._establish(str(ticket.name), "Email")
            relation = history._set_recipient(str(ticket.name), contact.email_id, old_contact,
                                              expected_revision=relation.revision)
            audit = frappe.db.get_values(history.AUDIT, {"correspondence": relation.name}, "after_state", pluck=True)
            for identity in (customer, bridge):
                with self.subTest(doctype=identity.doctype):
                    with self.assertRaises(frappe.LinkExistsError):
                        identity.rename(f"{self.tag}-history-renamed")
                    with self.assertRaises(frappe.LinkExistsError):
                        identity.delete(force=True)
            self.assertEqual(frappe.db.get_value("HD Ticket", ticket.name, "customer"), bridge.name)
            new_contact = f"{self.tag}-historical-contact"
            contact.rename(new_contact)
            self.documents.append(("Contact", new_contact))
            contact.delete()
            self.assertEqual(frappe.db.get_value(history.RELATIONSHIP, relation.name, "represented_contact"), old_contact)
            self.assertEqual(
                frappe.db.get_values(history.AUDIT, {"correspondence": relation.name}, "after_state", pluck=True), audit,
            )

    def test_ordinary_contact_onboarding_and_deletion_remain_available(self):
        customer = self._customer("onboarding")
        contact = self._contact("onboarding", f"{self.tag}-onboarding@example.invalid", (("Customer", customer.name),))
        self.assertTrue(frappe.db.exists("Contact", contact.name))
        self._rpc("frappe.client.delete", doctype="Contact", name=contact.name)
        self.assertFalse(frappe.db.exists("Contact", contact.name))
        self.assertTrue(frappe.db.exists("Customer", customer.name))
