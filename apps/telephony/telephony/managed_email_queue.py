"""Keep managed queues out of native send, retry and edit paths."""

import json

import frappe
from frappe.email.doctype.email_queue.email_queue import EmailQueue, bulk_retry as native_bulk_retry

from telephony.customer_communication_privacy import portal_ticket_reference
from telephony.managed_email_delivery import DELIVERY, creating_delivery


def managed_queue(name, reference_doctype=None):
    return reference_doctype == DELIVERY or bool(name and frappe.db.get_value(
        DELIVERY, {"queue_name": name}, "name", ignore=True,
    ))


def _portal_queue(doc):
    return (
        portal_ticket_reference(doc.get("reference_doctype"), doc.get("reference_name"))
        or portal_ticket_reference("Communication", doc.get("communication"))
    )


class TelectroEmailQueue(EmailQueue):
    def _managed(self):
        return managed_queue(self.name, self.reference_doctype)

    @staticmethod
    def _reject():
        frappe.throw("This Email Queue is managed by a private delivery intent.", frappe.PermissionError)

    def _reject_portal_email(self):
        previous = self.get_doc_before_save()
        if _portal_queue(self) or (previous and _portal_queue(previous)):
            frappe.throw("Email cannot be queued for Portal Ticket correspondence.", frappe.PermissionError)

    def validate(self):
        self._reject_portal_email()
        expected = creating_delivery.get()
        if self._managed() and not (expected and self.is_new() and self.reference_name == expected):
            self._reject()

    def before_change(self):
        self._reject_portal_email()
        if self._managed() and not self.is_new():
            self._reject()

    def on_trash(self):
        if self._managed():
            self._reject()
        return super().on_trash()

    def get_duplicate(self, recipients):
        self._reject_portal_email()
        if self._managed():
            self._reject()
        return super().get_duplicate(recipients)

    def send(self, smtp_server_instance=None, force_send=False):
        if self._managed() or _portal_queue(self):
            return None
        return super().send(smtp_server_instance=smtp_server_instance, force_send=force_send)

    def update_status(self, status, commit=False, **kwargs):
        if self._managed():
            return None
        return super().update_status(status, commit=commit, **kwargs)

    def update_db(self, commit=False, **kwargs):
        if self._managed():
            self._reject()
        return super().update_db(commit=commit, **kwargs)

    @staticmethod
    def clear_old_logs(days=30):
        if not frappe.db.table_exists(DELIVERY):
            return EmailQueue.clear_old_logs(days)
        days = days or 31
        # Preserve native cleanup of ordinary rows. Managed evidence has
        # its own retention approval.
        frappe.db.sql(
            """DELETE FROM `tabEmail Queue`
               WHERE modified < NOW() - INTERVAL %s DAY
                 AND COALESCE(reference_doctype, '') <> %s
                 AND name NOT IN (SELECT queue_name FROM `tabTELECTRO Managed Email Delivery`
                                  WHERE queue_name IS NOT NULL)""",
            (days, DELIVERY),
        )
        frappe.db.sql(
            """DELETE FROM `tabEmail Queue Recipient`
               WHERE modified < NOW() - INTERVAL %s DAY
                 AND parent NOT IN (SELECT name FROM `tabEmail Queue` WHERE reference_doctype = %s)
                 AND parent NOT IN (SELECT queue_name FROM `tabTELECTRO Managed Email Delivery`
                                    WHERE queue_name IS NOT NULL)""",
            (days, DELIVERY),
        )

    @frappe.whitelist()
    def retry_sending(self):
        self._reject_portal_email()
        if self._managed():
            self._reject()
        return super().retry_sending()


@frappe.whitelist()
def bulk_retry(queues):
    frappe.only_for("System Manager")
    if isinstance(queues, str):
        queues = json.loads(queues)
    rows = frappe.get_all(
        "Email Queue", filters={"name": ["in", queues or []]}, fields=["name", "reference_doctype", "reference_name", "communication"],
    )
    return native_bulk_retry([
        row.name for row in rows
        if not managed_queue(row.name, row.reference_doctype) and not _portal_queue(row)
    ])
