"""Default-off native email adapter with synthetic-only structured intake."""

import json
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from email.headerregistry import HeaderRegistry

import frappe
from frappe.email.receive import InboundMail
from helpdesk.overrides.email_account import CustomEmailAccount

from telephony.data_request_intake import DATA_REQUEST
from telephony.email01_parser import Finding, FindingStatus, ParsedSubmission, parse_email01
from telephony.email01_validation import (
    EquipmentFact,
    LocationFact,
    MailboxEnrollment,
    Outcome,
    Requirements,
    ServiceEntitlement,
    VerifiedSender,
    validate_email01,
)
from telephony.email02_clarification import (
    capture_clarification,
    is_automated,
    is_single_address,
    render_clarification,
)
from telephony.ticket_intake_method import ticket_creation

PENDING_INTAKE = "TELECTRO Pending Email Intake"


@dataclass(frozen=True)
class SyntheticIntake:
    receiving: tuple[str, str | None]
    enrollment: MailboxEnrollment
    sender: VerifiedSender | None = None
    recipient: str | None = None
    allow_standard: bool = False
    allow_restricted_service_area: bool = False
    entitlements: tuple[ServiceEntitlement, ...] = ()
    locations: tuple[LocationFact, ...] = ()
    equipment: tuple[EquipmentFact, ...] = ()
    requirements: Requirements = Requirements()


# Only isolated DEV acceptance may inject enrollment and authorization facts.
_synthetic_intake = ContextVar("telectro_synthetic_structured_email_intake", default=None)


class TelectroEmailAccount(CustomEmailAccount):
    def get_inbound_mails(self) -> list[InboundMail]:
        mails = super().get_inbound_mails()
        intake = _synthetic_intake.get()
        for index, mail in enumerate(mails):
            append_to = mail.append_to if self.use_imap else self.append_to
            if append_to != "HD Ticket":
                continue

            if intake is not None and self.name == intake.receiving[0]:
                mail = PendingIntakeMail.from_parsed_mail(mail)
                mail._intake = intake
            else:
                mail = TicketInboundMail.from_parsed_mail(mail)

            mails[index] = mail
        return mails


class TicketInboundMail(InboundMail):
    @classmethod
    def from_parsed_mail(cls, mail):
        # Reuse native parser state, including generated attachment names
        # and content IDs, after Helpdesk has applied its mail filters.
        adapted = cls.__new__(cls)
        adapted.__dict__.update(vars(mail))
        adapted.flags = frappe._dict(mail.flags)
        return adapted

    def _create_reference_document(self, doctype):
        if doctype != "HD Ticket":
            return super()._create_reference_document(doctype)

        # Future structured promotion must establish the same Email intent
        # around its own Ticket insert.
        with ticket_creation("Email"):
            return super()._create_reference_document(doctype)


def _current_body_parts(part):
    """Select message body branches without visiting attached messages or files."""
    if part.get_content_disposition() == "attachment" or part.get_filename():
        return
    kind = part.get_content_type()
    if kind in {"text/plain", "text/html"}:
        yield part
    elif part.get_content_maintype() == "multipart" and part.is_multipart():
        children = part.get_payload()
        if kind == "multipart/alternative":
            for child in children:
                yield from _current_body_parts(child)
        elif kind == "multipart/related":
            start = part.get_param("start")
            root = next((child for child in children if child.get("Content-ID") == start), None) if start else (
                children[0] if children else None
            )
            if root is not None:
                yield from _current_body_parts(root)
        else:
            for child in children:
                body = tuple(_current_body_parts(child))
                if body:
                    yield from body
                    break


def _parse_current_submission(mail):
    bodies = {}
    for part in _current_body_parts(mail.mail):
        kind = part.get_content_type()
        if kind in bodies:
            return ParsedSubmission(findings=(
                Finding("submission", "multiple_mime_body_candidates", FindingStatus.CONFLICTING, private_triage=True),
            ))
        bodies[kind] = mail.get_payload(part)
    return parse_email01(subject=mail.subject, plain_text=bodies.get("text/plain", ""), html=bodies.get("text/html", ""))


def _authenticated_sender(mail, facts):
    sender = facts.sender
    headers = mail.mail.get_all("From", [])
    if not sender or not is_single_address(sender.address) or len(headers) != 1:
        return None
    # The fixture attests to authentication. Bind that evidence to this
    # message's author without using native from_email (which can be Reply-To).
    try:
        author = HeaderRegistry()("From", headers[0])
    except (ValueError, IndexError):
        return None
    if author.defects or len(author.addresses) != 1 or any(group.display_name for group in author.groups):
        return None
    return sender if author.addresses[0].addr_spec == sender.address else None


def _clarification(mail, facts, sender, result, suggestions):
    if (
        not sender or not result.relationship or facts.recipient != sender.address
        or result.requires_private_triage or is_automated(mail) or mail.is_sender_same_as_receiver()
        or sender.address.casefold() == (mail.email_account.email_id or "").casefold()
        or sender.address.split("@", 1)[0].lower() in {"mailer-daemon", "postmaster", "no-reply", "noreply"}
    ):
        return None, None

    values = result.accepted_values
    outstanding = {finding.field for finding in result.findings}
    decision = result.entitlement
    if (
        facts.allow_standard and decision and decision.decision == "allowed"
        and values.get("service_area") == decision.service_area != DATA_REQUEST
        and outstanding and not outstanding & {"customer", "submission"}
    ):
        relationship = result.relationship
        customer_label = next((
            label for label in relationship.customer_labels
            if label and label not in {relationship.hd_customer, relationship.erp_customer, relationship.contact}
        ), "")
        return "standard", render_clarification({**values, "customer": customer_label}, outstanding, suggestions)

    # This finding means the resolver could not identify an area at all
    # (including selection 6), so there is no service entitlement decision.
    if (
        facts.allow_restricted_service_area and result.outcome == Outcome.INCOMPLETE and decision is None
        and any(finding.code == "service_area_unresolved" for finding in result.findings)
        and not outstanding & {"customer", "submission"}
    ):
        reply_values = {"request_type": values.get("request_type", "")}
        return "restricted_service_area", render_clarification(reply_values, {"service_area"}, suggestions)
    return None, None


_FINAL_STATE = {
    Outcome.COMPLETE: "Complete Deferred",
    Outcome.PRIVATE_IDENTITY_TRIAGE: "Private Review",
    Outcome.SERVICE_ENTITLEMENT: "Private Review",
    Outcome.SPECIALIZED_WORKFLOW: "Specialized Workflow",
    Outcome.SERVICE_AREA_OUTSIDE_PILOT: "Outside Pilot",
}


class PendingIntakeMail(TicketInboundMail):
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

        facts = self._intake
        sender = _authenticated_sender(self, facts)
        result = validate_email01(
            _parse_current_submission(self), receiving=facts.receiving, enrollment=facts.enrollment,
            sender=sender, entitlements=facts.entitlements, locations=facts.locations,
            equipment=facts.equipment, requirements=facts.requirements,
        )
        if result.outcome == Outcome.OUTSIDE_MANAGED_SCOPE:
            self._reference_document = ""
            return self._reference_document

        # Native File permissions include an owner grant. Retain the accepted
        # privileged processing user for every managed disposition.
        if frappe.session.user != "Administrator":
            frappe.throw("Pending email intake requires the privileged processing user.", frappe.PermissionError)

        pending = frappe.get_doc({
            "doctype": PENDING_INTAKE, "email_account": self.email_account.name,
            "receiving_folder": facts.receiving[1],
        }).insert(ignore_permissions=True)
        self._pending_finalization = pending, sender, result
        self._reference_document = pending
        return pending

    def process(self):
        self._pending_finalization = None
        try:
            communication = super().process()
            if communication.reference_doctype == PENDING_INTAKE:
                if self._pending_finalization and self.flags.is_new_communication:
                    self._finalize(communication)
                # EmailAccount.receive checks this after its first commit.
                self.flags.is_new_communication = False
            return communication
        finally:
            if self._pending_finalization:
                self._pending_finalization = None
                self._reference_document = None

    def _finalize(self, communication):
        pending, sender, result = self._pending_finalization
        if communication.reference_name != pending.name or not communication.name:
            raise ValueError("Pending email finalization requires the original received Communication")

        suggestions = [
            {"field": item.field, "code": item.code, "value": item.suggestion}
            for item in result.findings if item.suggestion
        ]
        mode = body = None
        state = _FINAL_STATE.get(result.outcome, "Private Review")
        if result.outcome in {Outcome.INCOMPLETE, Outcome.INVALID}:
            mode, body = _clarification(
                self, self._intake, sender, result, {item["field"]: item["value"] for item in suggestions},
            )
            if body:
                state = "Awaiting Clarification"

        relationship = result.relationship
        payload = {
            "version": 1,
            "outcome": result.outcome,
            "accepted_values": result.accepted_values,
            "findings": [
                {"field": item.field, "code": item.code, "status": item.status, "private_triage": item.private_triage}
                for item in result.findings
            ],
            "suggestions": suggestions,
            "established_authority": {
                "sender": sender.address if sender else None,
                "contact": relationship.contact if relationship else None,
                "hd_customer": relationship.hd_customer if relationship else None,
                "erp_customer": relationship.erp_customer if relationship else None,
                "clarification_recipient": self._intake.recipient if body else None,
            },
            "entitlement": asdict(result.entitlement) if result.entitlement else {"decision": "not_evaluated"},
            "clarification_mode": mode if body else None,
        }
        pending.original_communication = communication.name
        pending.processing_state = state
        pending.validation_payload = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        pending.save(ignore_permissions=True)
        if body:
            capture_clarification(pending.name, self._intake.recipient, body)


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
