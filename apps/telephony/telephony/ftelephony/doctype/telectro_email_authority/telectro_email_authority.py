"""Private rules for managed email authority."""

import frappe
from frappe.model.document import Document

from telephony.authority_mutations import AuthorityMutationDocument
from telephony.email_authority import valid_rule


class TELECTROEmailAuthority(AuthorityMutationDocument, Document):
    def validate(self):
        if not valid_rule(self):
            frappe.throw("Managed email authority requires a valid purpose, exact scope and explicit decision.")
        previous = self.get_doc_before_save()
        if previous and any(
            (previous.get(key) or "") != (self.get(key) or "")
            for key in ("purpose", "customer", "campus", "address", "contact", "service_area")
        ):
            frappe.throw("Change the decision to revoke a rule. Create a separate rule for a different scope.")
