"""Default-off native email adapter with synthetic-only structured intake."""

import json
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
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
    _evaluate_entitlement,
)
from telephony.email02_clarification import (
    capture_clarification,
    finish_clarification,
    is_automated,
    is_single_address,
    render_clarification,
)
from telephony.email03_acknowledgement import capture_acknowledgement, is_acknowledgement_echo
from telephony.email_intake_receipts import delivery_for, existing_receipt, reserve_receipt
from telephony.pending_email_replies import (
    PENDING_INTAKE, Thread, accumulate, actionability, can_join, find_thread, parser_findings,
    prior_payload, resolve_submission, stored_submission, unresolved_service_authority,
)
from telephony.managed_imap_capture import ManagedIMAPError, mark_processed
from telephony.managed_imap_intake import MAX_MANAGED_MAILS, receive_captured, selected_folder
from telephony.managed_ticket_promotion import is_managed_ticket, promote_pending, record_promotion
from telephony.ticket_intake_method import ticket_creation
from telephony.time_booking_assignment_history import _canonical_ticket_identity, _matches_ticket_identity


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
    allow_pending_reply: bool = False
    allow_promotion: bool = False
    general_support_customer: str | None = None
    ordinary_support_confirmed: bool = False
    uidvalidity: int | None = None
    # Separate disclosure grant for (recipient, HD Customer, ERP Customer).
    acknowledgement_authority: tuple[str, str, str] | None = None
    # Process-local fixture only. A.12.9A/C has no live enrolment or reader configuration.
    open_imap_fixture: Callable[[], AbstractContextManager] | None = None


# Only isolated DEV acceptance may inject enrollment and authorization facts.
_synthetic_intake = ContextVar("telectro_synthetic_structured_email_intake", default=None)
_receive_owner = ContextVar("telectro_managed_receive_owner", default=None)


class _PromotedTicketOutsideSnapshot(frappe.ValidationError):
    """A current locking read saw the Ticket but this message's snapshot did not."""


@contextmanager
def managed_receive_boundary():
    """Allow one message rollback only inside a receiving transaction owner."""
    token = _receive_owner.set(frappe.local.db)
    try:
        yield
    finally:
        _receive_owner.reset(token)


def _clean_receive_transaction():
    db = frappe.local.db
    return _receive_owner.get() is db and not (
        db.transaction_writes or db.before_commit._functions or db.after_commit._functions
        or db.before_rollback._functions or db.after_rollback._functions
    )


class TelectroEmailAccount(CustomEmailAccount):
    def _managed_imap_folder(self, intake):
        if intake and intake.open_imap_fixture and self.name == intake.receiving[0]:
            return selected_folder(self, intake.receiving, intake.enrollment)
        return None

    def receive_managed_imap(self, limit=MAX_MANAGED_MAILS):
        intake = _synthetic_intake.get()
        folder = self._managed_imap_folder(intake)
        if not self.enable_incoming or folder is None:
            return 0

        def process(saved):
            identity = saved.identity
            mail = PendingIntakeMail(saved.mime, self, str(identity.uid), append_to=folder.append_to)
            mail._exact_transport = True
            mail._intake = replace(intake, receiving=(identity.account, identity.folder), uidvalidity=identity.uidvalidity)
            mail.process()
            mark_processed(identity, mail.flags.get("managed_receipt_name"))

        with managed_receive_boundary():
            return receive_captured(
                self.name, folder.folder_name, limit=limit, open_client=intake.open_imap_fixture,
                process=process, clean_transaction=_clean_receive_transaction,
            )

    def receive(self):
        if self._managed_imap_folder(_synthetic_intake.get()) is not None:
            self.receive_managed_imap()
            return super().receive()
        if _synthetic_intake.get() is None:
            return super().receive()
        with managed_receive_boundary():
            return super().receive()

    def get_inbound_mails(self) -> list[InboundMail]:
        intake = _synthetic_intake.get()
        folder = self._managed_imap_folder(intake)
        if folder is None:
            mails = super().get_inbound_mails()
        else:
            # The native fetch may run for other exact folders. Never give
            # it the managed folder or let a native mail inherit its scope.
            original = self.imap_folder
            others = [row for row in original if row is not folder]
            if not others:
                return []
            self.imap_folder = others
            try:
                mails = super().get_inbound_mails()
            finally:
                self.imap_folder = original
            intake = None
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


def _parse_current_submission(mail, *, partial=False):
    bodies = {}
    for part in _current_body_parts(mail.mail):
        kind = part.get_content_type()
        if kind in bodies:
            return ParsedSubmission(findings=(
                Finding("submission", "multiple_mime_body_candidates", FindingStatus.CONFLICTING, private_triage=True),
            ))
        bodies[kind] = mail.get_payload(part)
    return parse_email01(
        subject=mail.subject, plain_text=bodies.get("text/plain", ""), html=bodies.get("text/html", ""), partial=partial,
    )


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


def _safe_response_sender(mail, address):
    return (
        is_single_address(address)
        and address.casefold() != (mail.email_account.email_id or "").casefold()
        and address.split("@", 1)[0].lower() not in {"mailer-daemon", "postmaster", "no-reply", "noreply"}
    )


def _clarification(mail, facts, sender, result, suggestions, *, authorized_reply=False):
    if (
        not sender or not result.relationship or facts.recipient != sender.address
        or result.requires_private_triage or is_automated(mail, include_echo=not authorized_reply)
        or mail.is_sender_same_as_receiver() or not _safe_response_sender(mail, sender.address)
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


def _references_document(communication, document):
    if communication.reference_doctype != document.doctype:
        return False
    if document.doctype == "HD Ticket":
        return _matches_ticket_identity(communication.reference_name, _canonical_ticket_identity(document.name))
    return communication.reference_name == document.name


def _current_route_authorized(ticket, facts):
    area = ticket.get("custom_service_area")
    if not area:
        return facts.ordinary_support_confirmed and facts.general_support_customer == ticket.custom_customer
    if (
        area == DATA_REQUEST or area not in facts.enrollment.service_areas
        or facts.enrollment.dedicated_service_area not in (None, area)
    ):
        return False
    decision, _ = _evaluate_entitlement(
        facts.entitlements, ticket.custom_customer, area, ticket.get("custom_site_group") or None,
    )
    return decision.decision == "allowed"


_FINAL_STATE = {
    Outcome.COMPLETE: "Complete Deferred",
    Outcome.PRIVATE_IDENTITY_TRIAGE: "Private Review",
    Outcome.SERVICE_ENTITLEMENT: "Private Review",
    Outcome.SPECIALIZED_WORKFLOW: "Specialized Workflow",
    Outcome.SERVICE_AREA_OUTSIDE_PILOT: "Outside Pilot",
}


class PendingIntakeMail(TicketInboundMail):
    uses_inbound_receipts = True
    _exact_transport = False

    def process(self):
        can_retry = _clean_receive_transaction()
        try:
            return self._process_once()
        except _PromotedTicketOutsideSnapshot:
            if not can_retry:
                raise

        # The first attempt only reserved a receipt. Discard its transaction
        # and all parsed state; fetch and transport metadata belong to the owner.
        frappe.db.rollback()
        attempt = type(self)(
            self.raw_message, self.email_account, self.uid, self.seen_status, self.append_to,
        )
        attempt._intake = self._intake
        attempt._exact_transport = self._exact_transport
        communication = attempt._process_once()
        self.flags = attempt.flags
        return communication

    def _process_once(self):
        facts = self._intake
        sender = _authenticated_sender(self, facts)
        delivery = delivery_for(self, facts.receiving, sender, facts.uidvalidity)
        if receipt := existing_receipt(delivery):
            return self._replay(receipt)

        private_reason = None
        transport_only = delivery and delivery.event_key.startswith("T:")
        if self._exact_transport:
            if not delivery:
                raise ManagedIMAPError("Managed IMAP message has no stable delivery identity.")
            if transport_only:
                private_reason = "missing_or_malformed_message_id"
            elif self.mail.get("X-Auto-Generated"):
                private_reason = "generated_message"

        thread = Thread() if private_reason else find_thread(self.mail)
        parsed = result = None
        if not private_reason and not thread.pending and not thread.rejected:
            native_reference = self.reference_document()
            managed_target = (
                native_reference and native_reference.doctype == "HD Ticket" and is_managed_ticket(native_reference)
            )
            if native_reference and native_reference.doctype != PENDING_INTAKE and not managed_target:
                if not self._exact_transport:
                    return super().process()
                private_reason = "unapproved_native_reference"
            elif (native_reference and not managed_target) or self.mail.get("In-Reply-To") or self.mail.get("References"):
                thread = Thread(rejected=True)
            else:
                parsed = _parse_current_submission(self)
                result = resolve_submission(parsed, facts, sender)
                if result.outcome == Outcome.OUTSIDE_MANAGED_SCOPE:
                    if not managed_target:
                        if not self._exact_transport:
                            return super().process()
                        private_reason = "unstructured_policy_unapproved"
                    else:
                        # A native subject match alone never establishes managed thread authority.
                        thread = Thread(rejected=True)

        if not delivery:
            frappe.throw("Managed email lacks a stable delivery identity and requires mailbox recovery.")
        if frappe.session.user != "Administrator":
            frappe.throw("Pending email intake requires the privileged processing user.", frappe.PermissionError)
        receipt, created = reserve_receipt(delivery)
        if not created:
            return self._replay(receipt)

        if private_reason:
            return self._hold(receipt, private_reason, transport_only=transport_only)
        if transport_only or thread.rejected:
            reason = "missing_or_malformed_message_id" if transport_only else "untrusted_thread_anchor"
            return self._hold(receipt, reason, transport_only=transport_only)
        if thread.pending:
            return self._process_reply(receipt, thread, facts, sender)

        pending = self._new_pending()
        communication = self._save_native(pending, None)
        payload = self._finalize(receipt, pending, communication, parsed, result, sender)
        self._finish_receipt(receipt, pending, communication, "Submission", payload["revision"])
        return communication

    def is_exist_in_system(self):
        if getattr(self, "_transport_only", False):
            return None
        existing = super().is_exist_in_system()
        if existing and getattr(self, "_managed_delivery", False):
            frappe.throw("Managed email conflicts with a native Communication without a matching receipt.")
        return existing

    def as_dict(self):
        data = super().as_dict()
        if getattr(self, "_transport_only", False):
            data["message_id"] = None
        return data

    def _save_native(self, reference, parent, *, transport_only=False):
        self._managed_delivery = True
        self._transport_only = transport_only
        self._reference_document = reference
        self._parent_communication = parent or ""
        self._parent_email_queue = ""
        try:
            communication = super().process()
            if not _references_document(communication, reference):
                raise ValueError("Managed mail did not persist with its authorized reference.")
            self.flags.is_new_communication = False
            return communication
        finally:
            self._managed_delivery = self._transport_only = False
            self._reference_document = self._parent_communication = self._parent_email_queue = None

    def _replay(self, receipt):
        if frappe.session.user != "Administrator":
            frappe.throw("Managed receipt replay requires the privileged processing user.", frappe.PermissionError)
        self.flags.is_new_communication = False
        self._receipt_outcome(receipt)
        return frappe.get_doc("Communication", receipt.communication, for_update=True)

    def _new_pending(self):
        return frappe.get_doc({
            "doctype": PENDING_INTAKE, "email_account": self.email_account.name,
            "receiving_folder": self._intake.receiving[1],
        }).insert(ignore_permissions=True)

    def _finish_receipt(self, receipt, pending, communication, disposition, revision=0):
        receipt.pending_intake = pending.name
        receipt.communication = communication.name
        receipt.disposition = disposition
        receipt.result_state = pending.processing_state
        receipt.thread_revision = revision
        receipt.save(ignore_permissions=True)
        self._receipt_outcome(receipt)

    def _receipt_outcome(self, receipt):
        self.flags.managed_receipt_name = receipt.name
        self.flags.managed_receipt_outcome = {
            "disposition": receipt.disposition, "state": receipt.result_state, "revision": receipt.thread_revision,
        }

    def _hold(self, receipt, reason, *, transport_only=False):
        pending = self._new_pending()
        communication = self._save_native(pending, None, transport_only=transport_only)
        pending.original_communication = communication.name
        pending.processing_state = "Private Review"
        pending.validation_payload = json.dumps({"version": 2, "outcome": reason})
        pending.save(ignore_permissions=True)
        self._finish_receipt(receipt, pending, communication, "Private Evidence")
        return communication

    def _process_reply(self, receipt, thread, facts, sender):
        pending = frappe.get_doc(PENDING_INTAKE, thread.pending, for_update=True)
        previous = prior_payload(pending)
        if not can_join(pending, previous, facts, sender) or is_automated(self, include_echo=False):
            return self._hold(receipt, "thread_authority_unresolved")

        if pending.promoted_ticket:
            return self._reply_to_promoted(receipt, pending, thread, previous, facts, sender)

        revisions = {}
        revision = previous.get("revision", 1) + 1
        if previous.get("version") == 2 and "supplied_values" in previous:
            parsed, revision, revisions = accumulate(
                previous, _parse_current_submission(self, partial=True), thread.revision,
            )
            result = resolve_submission(parsed, facts, sender)
        else:
            # P1 does not attempt to reconstruct a candidate from the native
            # display body or from normalized, previously accepted values.
            parsed = _parse_current_submission(self)
            result = resolve_submission(parsed, facts, sender)
            if result.outcome != Outcome.COMPLETE:
                return self._hold(receipt, "legacy_fresh_complete_submission_required")
        if result.outcome in {Outcome.PRIVATE_IDENTITY_TRIAGE, Outcome.OUTSIDE_MANAGED_SCOPE} or any(
            finding.field == "customer" for finding in result.findings
        ):
            return self._hold(receipt, "thread_identity_conflict")

        parent = frappe.get_doc("Communication", thread.parent, for_update=True)
        if (parent.reference_doctype, parent.reference_name) != (PENDING_INTAKE, pending.name):
            return self._hold(receipt, "untrusted_thread_anchor")
        communication = self._save_native(pending, parent)
        self._finalize(receipt, pending, communication, parsed, result, sender, previous, revision, revisions)
        self._finish_receipt(receipt, pending, communication, "Authorized Reply", revision)
        return communication

    def _reply_to_promoted(self, receipt, pending, thread, previous, facts, sender):
        ticket = frappe.get_doc("HD Ticket", pending.promoted_ticket, for_update=True)
        if not _matches_ticket_identity(ticket.name, pending.promoted_ticket):
            return self._hold(receipt, "promoted_ticket_authority_unresolved")
        authority = previous["established_authority"]
        if (ticket.customer, ticket.custom_customer, ticket.custom_fulfilment_party) != (
            authority["hd_customer"], authority["erp_customer"], "Telectro",
        ) or previous.get("version") != 2 or "supplied_values" not in previous:
            return self._hold(receipt, "promoted_ticket_authority_unresolved")
        parsed = stored_submission(previous)
        result = resolve_submission(parsed, facts, sender)
        if (
            unresolved_service_authority(parsed, result, previous)
            or not actionability(parsed, result, facts)
            or not _current_route_authorized(ticket, facts)
        ):
            return self._hold(receipt, "promoted_ticket_authority_unresolved")
        parent = frappe.get_doc("Communication", thread.parent, for_update=True)
        if not (_references_document(parent, pending) or _references_document(parent, ticket)):
            return self._hold(receipt, "untrusted_thread_anchor")
        # Native Communication reloads the parent without a lock. The locking
        # read above already distinguishes a newly committed Ticket from a
        # broken promotion link. Signal before native callbacks or File I/O.
        if not frappe.db.get_value("HD Ticket", ticket.name, "name"):
            raise _PromotedTicketOutsideSnapshot("Promoted Ticket is outside the receive transaction snapshot.")

        ticket_parent = parent if parent.reference_doctype == "HD Ticket" else None
        communication = self._save_native(ticket, ticket_parent)
        self._finish_receipt(receipt, pending, communication, "Authorized Ticket Reply", previous["revision"])
        return communication

    def _finalize(
        self, receipt, pending, communication, parsed, result, sender, previous=None, revision=1, revisions=None,
    ):
        suggestions = [
            {"field": item.field, "code": item.code, "value": item.suggestion}
            for item in result.findings if item.suggestion
        ]
        service_restricted = unresolved_service_authority(parsed, result, previous)
        ready = None if service_restricted else actionability(parsed, result, self._intake)
        if not previous and is_automated(self):
            ready = None
        mode = body = None
        state = _FINAL_STATE.get(result.outcome, "Private Review")
        if ready:
            state = "Complete Deferred"
        elif state == "Complete Deferred":
            state = "Private Review"
        elif not service_restricted and result.outcome in {Outcome.INCOMPLETE, Outcome.INVALID}:
            mode, body = _clarification(
                self, self._intake, sender, result, {item["field"]: item["value"] for item in suggestions},
                authorized_reply=bool(previous),
            )
            if body:
                state = "Awaiting Clarification"

        relationship = result.relationship
        authority = dict(previous.get("established_authority", {})) if previous else {
            "sender": sender.address if sender else None,
            "contact": relationship.contact if relationship else None,
            "hd_customer": relationship.hd_customer if relationship else None,
            "erp_customer": relationship.erp_customer if relationship else None,
            "clarification_recipient": None,
        }
        if body and not authority.get("clarification_recipient"):
            authority["clarification_recipient"] = self._intake.recipient
        blocked = {item.field for item in result.findings}
        accepted = {field: value for field, value in result.accepted_values.items() if field not in blocked}
        last_accepted = {}
        if previous:
            last_accepted = previous.get("last_accepted_values", {}) | previous.get("accepted_values", {})
        payload = {
            "version": 2,
            "revision": revision,
            "field_revisions": revisions or {},
            "outcome": result.outcome,
            "actionability": ready,
            "unresolved_service_authority": service_restricted,
            "supplied_values": parsed.values,
            "parser_findings": parser_findings(parsed),
            "accepted_values": accepted,
            "last_accepted_values": {key: value for key, value in last_accepted.items() if key not in accepted},
            "findings": [
                {"field": item.field, "code": item.code, "status": item.status, "private_triage": item.private_triage}
                for item in result.findings
            ],
            "suggestions": suggestions,
            "established_authority": authority,
            "entitlement": asdict(result.entitlement) if result.entitlement else {"decision": "not_evaluated"},
            "general_support_customer": (
                self._intake.general_support_customer if ready == "investigation" and not result.entitlement else None
            ),
            "clarification_mode": mode if body else None,
        }
        if ready and not pending.promoted_ticket:
            ticket = promote_pending(pending, parsed, self._intake, sender, previous, self.subject)
        else:
            ticket = None
        if not pending.original_communication:
            pending.original_communication = communication.name
        pending.processing_state = state
        pending.validation_payload = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if ticket:
            record_promotion(pending, ticket)
        else:
            pending.save(ignore_permissions=True)
        if previous:
            finish_clarification(pending.name, actionable=bool(ready), recipient=self._intake.recipient, body=body)
        elif body:
            capture_clarification(pending.name, self._intake.recipient, body)
        if (
            ticket and sender and relationship
            and self._intake.acknowledgement_authority == (
                sender.address, relationship.hd_customer, relationship.erp_customer,
            )
            and _safe_response_sender(self, sender.address)
            and not is_automated(self)
            and not is_acknowledgement_echo(self.subject)
        ):
            capture_acknowledgement(ticket, pending.name, receipt.name, sender.address, accepted["request_type"])
        return payload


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
