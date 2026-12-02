import frappe
from frappe.model.document import Document


class TELECTROPendingEmailIntake(Document):
    def validate(self):
        self._protect_promotion(self.get_doc_before_save())

    def before_change(self):
        self._protect_promotion(self.get_doc_before_save())

    def on_trash(self):
        if self.promoted_ticket:
            frappe.throw("A promoted intake retains its evidence association.", frappe.PermissionError)

    def _protect_promotion(self, previous):
        from telephony.managed_ticket_promotion import may_establish_promotion

        old_ticket = previous.get("promoted_ticket") if previous else None
        old_promoted = bool(previous and previous.get("processing_state") == "Promoted")
        promoted = self.processing_state == "Promoted"
        if (self.promoted_ticket or None, promoted) == (old_ticket or None, old_promoted):
            return
        if not old_ticket and not old_promoted and promoted and self.promoted_ticket and may_establish_promotion(self):
            return
        frappe.throw("The Ticket promotion association is server-managed.", frappe.PermissionError)
