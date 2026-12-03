import frappe
from frappe.model.document import Document

from telephony.email03_acknowledgement import IMMUTABLE_FIELDS


class TELECTROEmailAcknowledgementIntent(Document):
    def validate(self):
        self.before_change()

    def before_change(self):
        previous = self.get_doc_before_save()
        if self.status != "Held" or (
            previous and any(self.get(field) != previous.get(field) for field in IMMUTABLE_FIELDS)
        ):
            frappe.throw("The EMAIL-03 intent is immutable.", frappe.PermissionError)
