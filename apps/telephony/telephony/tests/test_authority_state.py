"""Installed-site authority storage and transaction tests. No business records are used."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe import client, share
from frappe.model.rename_doc import rename_doc
from pymysql.err import IntegrityError

from telephony import authority_state as state


class _AbortSavepoint(Exception):
    pass


class TestAuthorityState(TestCase):
    def setUp(self):
        self.site = frappe.local.site
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user("Administrator")
        self.addCleanup(self._clean_scopes)
        self.scopes = []
        self.label = f"ucc-p3b-fixture-{uuid4().hex}"
        self.connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]

    def _scope(self, kind="Customer Policy", suffix="one"):
        identity = (kind, f"{self.label}-{suffix}")
        self.scopes.append(identity)
        return identity

    def _root_row(self):
        return frappe.db.sql("""
            SELECT name, scope_kind, scope_key, generation, creation, modified
            FROM `tabTELECTRO Authority State` WHERE name = %s
        """, state._ROOT)[0]

    def _clean_scopes(self):
        frappe.db.rollback()
        committed = [
            (state._scope_name(kind, key), kind, key) for kind, key in self.scopes
            if frappe.db.exists(state.DOCTYPE, state._scope_name(kind, key))
        ]
        if committed:
            with state._authority_root():
                for name, kind, key in committed:
                    frappe.db.sql("""
                        DELETE FROM `tabTELECTRO Authority State`
                        WHERE name = %s AND scope_kind = %s AND BINARY scope_key = BINARY %s
                    """, (name, kind, key))
            frappe.db.commit()
        for kind, key in self.scopes:
            self.assertFalse(frappe.db.exists(state.DOCTYPE, state._scope_name(kind, key)))
        self.assertEqual(self._root_row()[:4], (state._ROOT, "Root", "", 0))
        frappe.db.rollback()

    def _independent(self, work):
        frappe.init(site=self.site, force=True)
        frappe.connect()
        frappe.set_user("Administrator")
        try:
            self.assertNotEqual(frappe.db.sql("SELECT CONNECTION_ID()")[0][0], self.connection)
            return work()
        finally:
            if frappe.local.db._conn is not None:
                frappe.db.rollback()
            frappe.destroy()

    def _assert_busy(self):
        with self.assertRaises(state.AuthorityRootBusy) as conflict:
            with state._authority_root():
                self.fail("A second transaction acquired the locked authority root.")
        self.assertIsInstance(conflict.exception.__cause__, frappe.QueryTimeoutError)
        self.assertEqual(conflict.exception.__cause__.__cause__.args[0], 1205)

    def _assert_independent_busy(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(self._independent, self._assert_busy).result(timeout=10)

    def _assert_independent_available(self):
        def acquire():
            with state._authority_root():
                return state._active_root.get() is not None

        with ThreadPoolExecutor(max_workers=1) as pool:
            self.assertTrue(pool.submit(self._independent, acquire).result(timeout=10))

    def test_installed_exact_primary_key_and_idempotence(self):
        meta = frappe.get_meta(state.DOCTYPE)
        self.assertFalse(meta.issingle)
        self.assertFalse(meta.permissions)
        self.assertEqual(meta.get_field("generation").fieldtype, "Long Int")
        root = self._root_row()
        state.install_authority_root()
        state.install_authority_root()
        self.assertEqual(self._root_row(), root)
        self.assertEqual(frappe.db.count(state.DOCTYPE, {"scope_kind": "Root"}), 1)
        with self.assertRaises(IntegrityError) as duplicate:
            state._insert_state(state._ROOT.upper(), "Root", "", 0)
        self.assertEqual(duplicate.exception.args[0], 1062)

    def test_missing_incompatible_and_duplicate_root_fail_closed(self):
        # The committed root is never removed. Each alteration is rolled back.
        frappe.db.delete(state.DOCTYPE, {"name": state._ROOT})
        with self.assertRaisesRegex(state.AuthorityStateUnavailable, "missing or incompatible"):
            with state._authority_root():
                self.fail("An absent root was accepted.")
        self.assertFalse(frappe.db.exists(state.DOCTYPE, state._ROOT))
        frappe.db.rollback()

        frappe.db.set_value(state.DOCTYPE, state._ROOT, "generation", 1)
        with self.assertRaisesRegex(state.AuthorityStateUnavailable, "missing or incompatible"):
            with state._authority_root():
                self.fail("A corrupted root was accepted.")
        with self.assertRaisesRegex(state.AuthorityStateUnavailable, "missing or incompatible"):
            state.install_authority_root()
        self.assertEqual(self._root_row()[3], 1)
        frappe.db.rollback()

        state._insert_state(f"{self.label}-second-root", "Root", "", 0)
        with self.assertRaisesRegex(state.AuthorityStateUnavailable, "missing or incompatible"):
            state.install_authority_root()
        frappe.db.rollback()

    def test_private_generic_crud_mutation_and_sharing(self):
        identity = self._scope()
        with state._authority_root():
            state._establish_generation(*identity)
        name = state._scope_name(*identity)
        proposed = frappe.get_doc({
            "doctype": state.DOCTYPE, "name": name, "scope_kind": identity[0],
            "scope_key": identity[1], "generation": 0,
        })
        attempts = (
            lambda: client.get(state.DOCTYPE, name),
            lambda: client.set_value(state.DOCTYPE, name, "generation", 0),
            lambda: proposed.insert(ignore_permissions=True),
            proposed.db_insert,
            proposed.db_update,
            lambda: proposed.db_set("generation", 0, commit=True),
            lambda: frappe.delete_doc(state.DOCTYPE, name, force=True, ignore_permissions=True),
            lambda: rename_doc(state.DOCTYPE, name, name + "-other", force=True, ignore_permissions=True),
            lambda: share.add(state.DOCTYPE, name, user="Guest"),
        )
        for attempt in attempts:
            with self.subTest(attempt=attempt), self.assertRaises(frappe.PermissionError):
                attempt()
        self.assertEqual(frappe.get_list(state.DOCTYPE, pluck="name"), [])
        for role in ("Agent", "Customer", "TELECTRO-POC Role - Partner"):
            users = frappe.get_all(
                "Has Role", filters={"parenttype": "User", "role": role}, pluck="parent",
            )
            with self.subTest(role=role):
                self.assertTrue(users, f"Need an installed {role} identity")
                # Select a non-Administrator identity without modifying it.
                user = next(name for name in users if name != "Administrator")
                frappe.set_user(user)
                try:
                    self.assertFalse(frappe.has_permission(state.DOCTYPE, "read"))
                    self.assertFalse(frappe.has_permission(state.DOCTYPE, "create"))
                    self.assertFalse(frappe.has_permission(state.DOCTYPE, "write"))
                    with self.assertRaises(frappe.PermissionError):
                        client.get(state.DOCTYPE, name)
                finally:
                    frappe.set_user("Administrator")
        with state._authority_root():
            self.assertEqual(state._read_generation(*identity), 1)
        self.assertFalse(frappe.db.exists("DocShare", {"share_doctype": state.DOCTYPE, "share_name": name}))

    def test_scope_identity_and_generation_aba(self):
        customer = self._scope("Customer Policy", "MixedCase@example.invalid")
        participant = self._scope("Participant Address", "MixedCase@example.invalid")
        another_address = self._scope("Participant Address", "mixedcase@example.invalid")
        route = self._scope("Route Identity", "MixedCase@example.invalid")
        scopes = (customer, participant, another_address, route)
        self.assertEqual(len({state._scope_name(*identity) for identity in scopes}), len(scopes))
        self.assertEqual(
            state._scope_name("Customer Policy", "Acme"),
            "authority-scope-v1-c783d14d6d248097064e2f4331c7f5a0e14be089487c94c961cd2d51da2f63c0",
        )
        root = self._root_row()
        with state._authority_root():
            for identity in scopes:
                with self.assertRaises(state.AuthorityStateUnavailable):
                    state._read_generation(*identity)
                self.assertEqual(state._establish_generation(*identity), 1)
            prior_a = state._read_generation(*participant)
            self.assertEqual(state._advance_generations([participant]), {participant: 2})  # A → B
            self.assertEqual(state._advance_generations([participant]), {participant: 3})  # B → A
            self.assertNotEqual(state._read_generation(*participant), prior_a)
            with self.assertRaisesRegex(state.AuthorityStateUnavailable, "already established"):
                state._establish_generation(*participant)
            for identity in (customer, another_address, route):
                self.assertEqual(state._read_generation(*identity), 1)
        self.assertEqual(self._root_row(), root)

    def test_overflow_and_bad_multi_scope_preflight_leave_other_rows_unchanged(self):
        first, last, missing = (self._scope(suffix=suffix) for suffix in ("a", "b", "missing"))
        with state._authority_root():
            for identity in (first, last):
                state._establish_generation(*identity)
            with self.assertRaises(state.AuthorityStateUnavailable):
                state._advance_generations([first, missing])
            self.assertEqual(state._read_generation(*first), 1)
            frappe.db.set_value(state.DOCTYPE, state._scope_name(*last), "generation", state._MAX_GENERATION - 1)
            self.assertEqual(state._advance_generations([last]), {last: state._MAX_GENERATION})
            with self.assertRaisesRegex(state.AuthorityStateUnavailable, "capacity"):
                state._advance_generations([first, last])
            self.assertEqual(state._read_generation(*first), 1)
            self.assertEqual(state._read_generation(*last), state._MAX_GENERATION)

    def test_multi_scope_commit_and_rollback_preserve_other_scope(self):
        first, last, untouched = (self._scope(suffix=suffix) for suffix in ("a", "b", "other"))
        with state._authority_root():
            for identity in (first, last, untouched):
                state._establish_generation(*identity)
        frappe.db.commit()
        with state._authority_root():
            self.assertEqual(state._advance_generations([first, last, first]), {first: 2, last: 2})
        frappe.db.rollback()
        with state._authority_root():
            self.assertEqual(tuple(state._read_generation(*identity) for identity in (first, last, untouched)), (1, 1, 1))
            state._advance_generations([first, last])
        frappe.db.commit()

        def observe():
            with state._authority_root():
                return tuple(state._read_generation(*identity) for identity in (first, last, untouched))

        with ThreadPoolExecutor(max_workers=1) as pool:
            self.assertEqual(pool.submit(self._independent, observe).result(timeout=10), (2, 2, 1))

    def test_nested_scope_and_scope_exit_do_not_release_the_actual_lock(self):
        identity = self._scope()
        with state._authority_root():
            proof = state._active_root.get()
            retained = copy_context()
            with state._authority_root():
                self.assertIs(state._active_root.get(), proof)
                state._establish_generation(*identity)
            self._assert_independent_busy()
        self.assertIsNone(state._active_root.get())
        with self.assertRaises(state.AuthorityScopeExpired):
            retained.run(state._read_generation, *identity)
        self._assert_independent_busy()
        frappe.db.commit()
        self._assert_independent_available()
        print("MariaDB: nested and exited scopes leave the root held, then commit releases it.")

    def test_full_rollback_releases_and_a_new_transaction_requires_a_new_proof(self):
        identity = self._scope()
        with state._authority_root():
            proof = state._active_root.get()
            state._establish_generation(*identity)
            self._assert_independent_busy()
            frappe.db.rollback()
            self._assert_independent_available()
            with self.assertRaises(state.AuthorityScopeExpired):
                state._read_generation(*identity)
            self.assertFalse(proof.active)
        with state._authority_root():
            self.assertIsNot(state._active_root.get(), proof)
            with self.assertRaises(state.AuthorityStateUnavailable):
                state._read_generation(*identity)
        print("MariaDB: full rollback released the root and revoked old evidence.")

    def test_savepoint_after_acquisition_retains_root_but_rolls_back_generations(self):
        identity, undone = (self._scope(suffix=suffix) for suffix in ("existing", "undone"))
        with state._authority_root():
            state._establish_generation(*identity)
            with self.assertRaises(_AbortSavepoint):
                with state._authority_savepoint():
                    state._advance_generations([identity])
                    state._establish_generation(*undone)
                    self.assertEqual(state._read_generation(*identity), 2)
                    self._assert_independent_busy()
                    raise _AbortSavepoint()
            self._assert_independent_busy()
            self.assertEqual(state._read_generation(*identity), 1)
            with self.assertRaises(state.AuthorityStateUnavailable):
                state._read_generation(*undone)
            with state._authority_savepoint():
                with state._authority_savepoint():
                    state._advance_generations([identity])
                self.assertEqual(state._read_generation(*identity), 2)
            self.assertEqual(state._read_generation(*identity), 2)
        frappe.db.rollback()
        self._assert_independent_available()
        print("MariaDB: rollback to a later savepoint undid generation changes and retained the root.")

    def test_raw_transaction_boundary_cannot_reuse_proof_on_same_connection(self):
        for boundary in ("COMMIT", "ROLLBACK", "START TRANSACTION"):
            with self.subTest(boundary=boundary):
                with state._authority_root():
                    frappe.db.sql(boundary)
                    self.assertEqual(frappe.db.sql("SELECT CONNECTION_ID()")[0][0], self.connection)
                    with self.assertRaises(state.AuthorityScopeExpired):
                        state._require_root()
                frappe.db.rollback()
                self._assert_independent_available()

    def test_commit_invalidates_an_active_scope(self):
        with state._authority_root():
            proof = state._active_root.get()
            frappe.db.commit()
            self.assertFalse(proof.active)
            self._assert_independent_available()
            with self.assertRaises(state.AuthorityScopeExpired):
                with state._authority_root():
                    self.fail("An enclosing scope reused evidence after committing.")
        with state._authority_root():
            self.assertIsNot(state._active_root.get(), proof)

    def test_rejects_auto_commit_on_write_limit(self):
        with patch.object(frappe.local.db, "auto_commit_on_many_writes", True):
            with self.assertRaisesRegex(state.AuthorityStateUnavailable, "explicit transaction owner"):
                with state._authority_root():
                    self.fail("Implicit write-limit commits were permitted.")
        self._assert_independent_available()

    def test_exception_propagates_and_only_the_owner_releases_the_root(self):
        with self.assertRaisesRegex(RuntimeError, "synthetic exception"):
            with state._authority_root():
                raise RuntimeError("synthetic exception")
        self.assertIsNone(state._active_root.get())
        self._assert_independent_busy()
        frappe.db.rollback()
        self._assert_independent_available()

    def test_dedicated_connection_loss_releases_the_lock_and_revokes_evidence(self):
        locked = Event()
        disconnected = Event()
        owner_connections = []

        def lose_connection():
            with state._authority_root():
                db = frappe.local.db
                owner_connections.append(db.sql("SELECT CONNECTION_ID()")[0][0])
                locked.set()
                self.assertTrue(disconnected.wait(10))
                # Retain the old driver object until liveness verification
                # encounters the server-side disconnect.
                with self.assertRaises(state.AuthorityScopeExpired):
                    state._require_root()
                db.close()
                self.assertNotEqual(db.sql("SELECT CONNECTION_ID()")[0][0], owner_connections[0])
                with self.assertRaises(state.AuthorityScopeExpired):
                    state._require_root()
            with state._authority_root():
                self.assertTrue(state._active_root.get().active)

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(self._independent, lose_connection)
            try:
                self.assertTrue(locked.wait(10))
                self._assert_busy()
                frappe.db.rollback()
                # End only the synthetic session opened above, never a site worker.
                frappe.db.sql("KILL CONNECTION %s", (owner_connections[0],))
            finally:
                disconnected.set()
            worker.result(timeout=10)
        self._assert_independent_available()
        print("MariaDB: terminating the dedicated owner released the root; reconnect required new evidence.")

    def test_serialized_generation_advances_do_not_lose_increments(self):
        identity = self._scope()
        with state._authority_root():
            state._establish_generation(*identity)
        frappe.db.commit()
        contended = Event()
        proceed = Event()

        def advance():
            self._assert_busy()
            frappe.db.rollback()
            contended.set()
            self.assertTrue(proceed.wait(10))
            with state._authority_root():
                observed = state._read_generation(*identity)
                value = state._advance_generations([identity])[identity]
            frappe.db.commit()
            return observed, value

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                with state._authority_root():
                    self.assertEqual(state._advance_generations([identity]), {identity: 2})
                    worker = pool.submit(self._independent, advance)
                    self.assertTrue(contended.wait(10))
                frappe.db.commit()
            finally:
                proceed.set()
            self.assertEqual(worker.result(timeout=10), (2, 3))
        with state._authority_root():
            self.assertEqual(state._read_generation(*identity), 3)
        print("MariaDB: contenders serialized committed generation increments 1 → 2 → 3.")
