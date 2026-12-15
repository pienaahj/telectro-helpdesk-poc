import frappe
from frappe.model.document import Document

from telephony.task_notification_outbox import INTENT_DOCTYPE, _email_capture


class TELECTROTaskNotificationIntent(Document):
    def db_insert(self, *args, **kwargs):
        if self.email_context and _email_capture.get() is not self:
            self._reject_email_mutation()
        return super().db_insert(*args, **kwargs)

    @staticmethod
    def _reject_email_mutation():
        raise frappe.PermissionError("Task notification email evidence is server-owned.")

    def _guard_email_mutation(self):
        if self.email_context or frappe.db.get_value(INTENT_DOCTYPE, self.name, "email_context", for_update=True):
            self._reject_email_mutation()

    def db_update(self):
        if not self.is_new():
            self._guard_email_mutation()
        return super().db_update()

    def db_set(self, fieldname, value=None, update_modified=True, notify=False, commit=False):
        if fieldname == "email_context" or isinstance(fieldname, dict) and "email_context" in fieldname:
            self._reject_email_mutation()
        self._guard_email_mutation()
        return super().db_set(fieldname, value, update_modified, notify, commit)

    def before_rename(self, old, new, merge=False):
        self._guard_email_mutation()

    def on_trash(self):
        self._guard_email_mutation()
