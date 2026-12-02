"""Default-off native inbound email adapter for the synthetic intake proof."""

from contextvars import ContextVar

import frappe
from frappe.email.receive import InboundMail
from helpdesk.overrides.email_account import CustomEmailAccount

PENDING_INTAKE = "TELECTRO Pending Email Intake"

# P2 has no live enrollment or submission classifier. Only the isolated test
# can provide a synthetic account and an incomplete-submission predicate.
_synthetic_intake = ContextVar("telectro_synthetic_structured_email_intake", default=None)


class TelectroEmailAccount(CustomEmailAccount):
    def get_inbound_mails(self) -> list[InboundMail]:
        mails = super().get_inbound_mails()
        intake = _synthetic_intake.get()
        if intake is None:
            return mails

        account, is_incomplete_submission = intake
        if self.name != account:
            return mails

        for index, mail in enumerate(mails):
            append_to = mail.append_to if self.use_imap else self.append_to
            if append_to == "HD Ticket":
                mails[index] = PendingIntakeMail.from_parsed_mail(mail, is_incomplete_submission)
        return mails


class PendingIntakeMail(InboundMail):
    @classmethod
    def from_parsed_mail(cls, mail, is_incomplete_submission):
        # Reuse the exact native parser state, including generated attachment
        # names and content IDs. Helpdesk has already applied its mail filters.
        adapted = cls.__new__(cls)
        adapted.__dict__.update(vars(mail))
        adapted.flags = frappe._dict(mail.flags)
        adapted._is_incomplete_submission = is_incomplete_submission
        return adapted

    def reference_document(self):
        if self._reference_document is not None:
            return self._reference_document

        reference = super().reference_document()
        if reference and reference.doctype != PENDING_INTAKE:
            return reference

        # A failed decision must also fail if the caller retries this object.
        self._reference_document = None
        if reference or self.is_reply() or self.mail.get("References"):
            frappe.throw("Managed pending or unresolved email replies are outside this intake slice.")
        if not self._is_incomplete_submission(self):
            frappe.throw("Only the synthetic incomplete submission is supported by this intake slice.")

        # Native File downloads grant access to the file owner. Create this
        # synthetic intake only under the isolated Administrator test session.
        if frappe.session.user != "Administrator":
            frappe.throw("Pending email intake requires the privileged processing user.", frappe.PermissionError)

        self._reference_document = frappe.get_doc(
            {"doctype": PENDING_INTAKE, "email_account": self.email_account.name}
        ).insert(ignore_permissions=True)
        return self._reference_document

    def process(self):
        communication = super().process()
        if communication.reference_doctype == PENDING_INTAKE:
            # EmailAccount.receive uses this flag to send native automatic
            # replies and thread notifications after its first commit.
            self.flags.is_new_communication = False
        return communication


def keep_pending_communication_private(doc, method=None):
    if doc.reference_doctype == PENDING_INTAKE:
        # Native recipient/contact timeline links can expose the message from
        # another DocType. The pending reference is its only timeline.
        doc.set("timeline_links", [])


def pending_communication_query(user=None):
    if "System Manager" in frappe.get_roles(user):
        return None
    doctype = frappe.db.escape(PENDING_INTAKE)
    return f"COALESCE(`tabCommunication`.`reference_doctype`, '') != {doctype}"


def pending_attachment_query(user=None):
    if "System Manager" in frappe.get_roles(user):
        return None
    doctype = frappe.db.escape(PENDING_INTAKE)
    return f"""
        NOT EXISTS (
            SELECT 1 FROM `tabCommunication` AS pending_comm
            WHERE `tabFile`.`attached_to_doctype` = 'Communication'
                AND `tabFile`.`attached_to_name` = pending_comm.name
                AND pending_comm.reference_doctype = {doctype}
        )
    """
