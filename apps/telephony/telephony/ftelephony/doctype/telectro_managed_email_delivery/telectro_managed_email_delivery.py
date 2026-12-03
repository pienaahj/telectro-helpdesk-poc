import frappe
from frappe.model.document import Document


class TELECTROManagedEmailDelivery(Document):
    def before_insert(self):
        from telephony.managed_email_delivery import creating_delivery

        if not self.event_key or creating_delivery.get() != self.event_key:
            self._reject()

    def before_change(self):
        if not self.is_new():
            self._reject()

    def on_trash(self):
        self._reject()

    @staticmethod
    def _reject():
        frappe.throw("Managed email delivery evidence is server-owned.", frappe.PermissionError)
