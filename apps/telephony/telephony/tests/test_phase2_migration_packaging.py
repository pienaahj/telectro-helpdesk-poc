"""Focused clean-install order and existing-scope migration checks."""

from contextlib import ExitStack
from hashlib import sha256
from importlib import import_module
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe import installer

from telephony.managed_folder_reservation import (
    ManagedFolderConfigurationError,
    require_legacy_folder_reservations,
)


class TestPhase2InstallOrder(TestCase):
    def _install(self, sequence):
        installed = ["frappe"]
        schemas = []
        fixtures = []
        hooks = {
            app: frappe._dict(required_apps=getattr(import_module(f"{app}.hooks"), "required_apps", []))
            for app in ("erpnext", "helpdesk", "telephony")
        }

        with ExitStack() as stack:
            for path in (
                "frappe.clear_cache", "frappe.only_for", "frappe.get_doc",
                "frappe.installer.add_module_defs", "frappe.installer.set_all_patches_as_completed",
                "frappe.core.doctype.scheduled_job_type.scheduled_job_type.sync_jobs",
                "frappe.modules.utils.sync_customizations", "frappe.installer.sync_dashboards",
            ):
                stack.enter_context(patch(path))
            stack.enter_context(patch("frappe.get_hooks", side_effect=lambda *args, app_name=None: hooks.get(app_name, [])))
            stack.enter_context(patch("frappe.get_installed_apps", side_effect=lambda: installed.copy()))
            stack.enter_context(patch("frappe.get_all_apps", return_value=["frappe", *hooks]))
            stack.enter_context(patch("frappe.installer.add_to_installed_apps", side_effect=installed.append))
            stack.enter_context(patch("frappe.model.sync.sync_for", side_effect=lambda name, **kwargs: schemas.append(name)))
            stack.enter_context(patch("frappe.utils.fixtures.sync_fixtures", side_effect=fixtures.append))
            stack.enter_context(patch.dict(frappe.flags))
            for app in sequence:
                installer.install_app(app)

        expected = ["erpnext", "helpdesk", "telephony"]
        self.assertEqual(schemas, expected)
        self.assertEqual(fixtures, expected)
        self.assertEqual(installed, ["frappe", *expected])

    def test_standard_install_and_repeated_app_are_ordered(self):
        self._install(("erpnext", "helpdesk", "telephony", "telephony"))

    def test_direct_telephony_install_resolves_prerequisites_in_order(self):
        self._install(("telephony",))


class TestLegacyFolderReservationMigration(TestCase):
    @staticmethod
    def _reservation(account, folder):
        return sha256(account.casefold().encode()).hexdigest(), folder.encode("ascii")

    def test_empty_site_requires_no_reservation(self):
        with patch.object(frappe.db, "sql", return_value=[]) as sql:
            require_legacy_folder_reservations()
        sql.assert_called_once()
        self.assertIn("telectro_inbound_mime_capture", sql.call_args.args[0])
        self.assertIn("telectro_imap_fetch_exception", sql.call_args.args[0])

    def test_existing_reservations_cover_historical_exact_folders(self):
        existing = [("Fictional Account", "inbox"), ("Fictional Account", "Other")]
        reservations = [self._reservation("Fictional Account", folder) for folder in ("INBOX", "Other")]
        with patch.object(frappe.db, "sql", side_effect=[existing, reservations, existing, reservations]) as sql:
            require_legacy_folder_reservations()
            require_legacy_folder_reservations()
        self.assertTrue(all(call.args[0].strip().startswith("SELECT") for call in sql.call_args_list))

    def test_missing_or_mismatched_reservation_holds_without_disclosing_identity(self):
        for reservations in (
            [],
            [self._reservation("Different Account", "Fictional Folder")],
            [self._reservation("Fictional Account", "fictional folder")],
        ):
            with (
                self.subTest(reservations=reservations),
                patch.object(frappe.db, "sql", side_effect=[[("Fictional Account", "Fictional Folder")], reservations]),
                self.assertRaises(ManagedFolderConfigurationError) as exc,
            ):
                require_legacy_folder_reservations()
            self.assertNotIn("Fictional", str(exc.exception))
