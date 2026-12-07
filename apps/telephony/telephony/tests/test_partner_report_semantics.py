import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

import frappe
from frappe.desk import query_report
from frappe.model.sync import get_doc_files

from telephony.setup import report_transport_cleanup as cleanup

from telephony.ftelephony.report.first_response_missed import (
    first_response_missed,
)
from telephony.ftelephony.report.supervisor_team_snapshot import (
    supervisor_team_snapshot,
)


class TestSupervisorTeamSnapshotPartnerSemantics(unittest.TestCase):
    def test_partner_exclusion_uses_fulfilment_party(self):
        with mock.patch.object(
            supervisor_team_snapshot,
            "frappe",
        ) as frappe_mock:
            frappe_mock.db.sql.return_value = []

            supervisor_team_snapshot.get_data(
                include_partner=0,
                stale_hours=24,
            )

        sql = frappe_mock.db.sql.call_args.args[0]

        self.assertIn(
            "COALESCE(h.custom_fulfilment_party, '') != 'Partner'",
            sql,
        )
        self.assertNotIn(
            "partner@local.test",
            sql,
        )


class TestFirstResponseMissedPartnerSemantics(unittest.TestCase):
    def test_partner_bucket_has_no_legacy_dispatch_user_fallback(self):
        with mock.patch.object(
            first_response_missed,
            "frappe",
        ) as frappe_mock:
            frappe_mock.db.sql.return_value = []

            first_response_missed.get_data()

        sql = frappe_mock.db.sql.call_args.args[0]

        self.assertIn(
            "COALESCE(custom_fulfilment_party, '') = 'Partner'",
            sql,
        )
        self.assertNotIn(
            "partner@local.test",
            sql,
        )


class TestPartnerActiveTicketsRetirement(unittest.TestCase):
    legacy = "Partner Active Tickets"
    replacement = "Tickets Assigned to Partner"

    def test_migration_sources_keep_only_the_replacement(self):
        app = Path(__file__).resolve().parents[1]
        standard_reports = get_doc_files([], str(app / "ftelephony"))
        report_files = {Path(file).stem for file in standard_reports if Path(file).parent.parent.name == "report"}
        self.assertNotIn("partner_active_tickets", report_files)
        self.assertIn("tickets_assigned_to_partner", report_files)
        report_fixture = json.loads((app / "fixtures/report.json").read_text())
        names = {doc["name"] for doc in report_fixture if doc["doctype"] == "Report"}
        self.assertNotIn(self.legacy, names)
        self.assertIn(self.replacement, names)
        with mock.patch.object(frappe, "conf", frappe._dict()):
            from telephony import hooks

        report_exports = [spec for spec in hooks.fixtures if spec["dt"] == "Report"]
        self.assertNotIn(self.legacy, str(report_exports))
        self.assertIn(self.replacement, str(report_exports))
        self.assertIn("telephony.setup.report_transport_cleanup.after_migrate", hooks.after_migrate)

    def set_up_cleanup(self):
        installed = {
            name: frappe._dict(name=name, disabled=0, **fields)
            for name, fields in cleanup.CANONICAL_REPORTS.items()
        }
        installed[self.legacy] = frappe._dict(installed[self.replacement], name=self.legacy)

        def load_report(doctype, name):
            if doctype == "Report" and name in installed:
                return installed[name]
            raise frappe.DoesNotExistError(name)

        database = mock.Mock()
        database.local.site = "test"
        database.db.exists.side_effect = lambda doctype, name: doctype == "Report" and name in installed
        database.get_doc.side_effect = load_report
        database.delete_doc.side_effect = lambda doctype, name, **kwargs: installed.pop(name)
        def throw(message):
            raise ValueError(message)

        database.throw.side_effect = throw
        database.as_json.side_effect = json.dumps
        patches = (
            mock.patch.object(cleanup, "frappe", database),
            mock.patch.object(cleanup, "_tech_workspace_issues", return_value=[]),
            mock.patch.object(cleanup, "_reconcile_tech_workspace", return_value=[]),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return installed, database, load_report

    def test_post_migrate_retires_report_and_server_run_fails_before_execution(self):
        installed, database, load_report = self.set_up_cleanup()
        replacement = installed[self.replacement].copy()

        self.assertEqual(cleanup.after_migrate()["deleted_reports"], [self.legacy])
        self.assertEqual(cleanup.after_migrate()["deleted_reports"], [])
        self.assertEqual(installed[self.replacement], replacement)
        database.delete_doc.assert_called_once_with(
            "Report", self.legacy, force=1, ignore_permissions=True,
        )

        with (
            mock.patch.object(frappe, "local", SimpleNamespace(flags=frappe._dict())),
            mock.patch.object(frappe, "conf", frappe._dict()),
            mock.patch.object(frappe, "get_doc", side_effect=load_report),
            mock.patch.object(query_report, "generate_report_result") as generate,
        ):
            with self.assertRaises(frappe.DoesNotExistError):
                query_report.run(self.legacy, user="partner.test@local.test")
        generate.assert_not_called()

    def test_post_migrate_refuses_unexpected_reports(self):
        installed, database, _ = self.set_up_cleanup()
        installed[self.legacy].report_type = "Query Report"
        with self.assertRaisesRegex(ValueError, "Refusing to delete unexpected Report"):
            cleanup.after_migrate()
        database.delete_doc.assert_not_called()

    def test_dependent_report_or_scheduled_email_blocks_retirement(self):
        installed, database, _ = self.set_up_cleanup()
        for doctype, field in (("Report", "reference_report"), ("Auto Email Report", "report")):
            with self.subTest(doctype=doctype):
                def exists(kind, name):
                    return name in installed if kind == "Report" else kind == "DocType" and name == doctype

                database.db.exists.side_effect = exists
                database.get_all.return_value = [{"name": "consumer", field: self.legacy}]
                with self.assertRaisesRegex(ValueError, "Obsolete Reports are still referenced"):
                    cleanup.after_migrate()
                database.get_all.assert_called_with(
                    doctype, filters={field: ["in", [self.legacy]]}, fields=["name", field],
                )
                database.delete_doc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
