import frappe
from frappe.model.document import Document


class TELECTROEmailClarificationIntent(Document):
    def validate(self):
        self.before_change()

    def before_change(self):
        previous = self.get_doc_before_save()
        fields = (
            "event_key", "pending_intake", "recipient", "template_version", "rendered_subject",
            "rendered_body", "status", "inbound_receipt", "thread_revision",
        )
        if previous and any(self.get(field) != previous.get(field) for field in fields):
            frappe.throw("The EMAIL-02 draft is immutable.", frappe.PermissionError)
