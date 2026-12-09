"""Default-off native email adapter with synthetic-only structured intake."""

import json
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace

import frappe
from frappe.email.receive import InboundMail
from helpdesk.overrides.email_account import CustomEmailAccount

from telephony.authority_mutations import AuthorityMutationDocument
from telephony.authority_state import _authority_root, _require_new_authority_operation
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
from telephony.email_authority import (
    SenderAuthentication, attested_address, current_authority, matches_from,
)
from telephony.email_intake_receipts import delivery_for, existing_receipt, reserve_receipt
from telephony.pending_email_replies import (
    PENDING_INTAKE, Thread, accumulate, actionability, can_join, find_thread, parser_findings,
    prior_payload, resolve_submission, stored_submission, unresolved_service_authority,
)
from telephony.managed_folder_reservation import (
    ManagedFolderConfigurationError, folder_key, is_reserved, native_folders, reserved_folders,
)
from telephony.managed_imap_capture import ManagedIMAPError, TransportIdentity, mark_processed
from telephony.managed_imap_intake import MAX_MANAGED_MAILS, ReceiveResult, receive_captured, selected_folder
from telephony.managed_email_delivery import DELIVERY
from telephony.managed_ticket_promotion import is_managed_ticket, promote_pending, promoted_pending, record_promotion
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
    authenticate_imap_fixture: Callable[[TransportIdentity, str], SenderAuthentication | None] | None = None


# Only isolated DEV acceptance may inject enrollment and authorization facts.
_synthetic_intake = ContextVar("telectro_synthetic_structured_email_intake", default=None)
_receive_owner = ContextVar("telectro_managed_receive_owner", default=None)


def _require_receiving_scope():
    scope = _synthetic_intake.get()
    if scope is None or frappe.session.user != "Administrator":
        raise frappe.PermissionError("Structured email intake is disabled for this processing context.")
    return scope


def _require_capture_scope(account, identity, facts):
    scope = _require_receiving_scope()
    if (
        not account.enable_incoming or account.name != identity.account
        or scope.receiving != (identity.account, identity.folder)
        or replace(scope, uidvalidity=identity.uidvalidity) != facts
        or account._managed_imap_folder(scope) is None
    ):
        raise frappe.PermissionError("Captured email requires its active account and folder scope.")


def _managed_reference(doctype, name):
    return doctype in (PENDING_INTAKE, DELIVERY) or (
        doctype == "HD Ticket" and bool(promoted_pending(name))
    )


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


class TelectroEmailAccount(AuthorityMutationDocument, CustomEmailAccount):
    def _managed_imap_folder(self, intake):
        if not intake or self.name != intake.receiving[0]:
            return None
        if intake.open_imap_fixture is None and not (self.use_imap and intake.receiving[1] is not None):
            return None
        _require_receiving_scope()
        if not callable(intake.open_imap_fixture):
            raise ManagedFolderConfigurationError("Managed IMAP enrolment requires a configured reader.")
        try:
            folder = selected_folder(self, intake.receiving, intake.enrollment)
        except ManagedIMAPError as exc:
            raise ManagedFolderConfigurationError(str(exc)) from None
        if not folder.folder_name.isascii() or not is_reserved(self, folder.folder_name):
            raise ManagedFolderConfigurationError("Managed receiving requires a matching durable folder reservation.")
        return folder

    def receive_managed_imap(self, limit=MAX_MANAGED_MAILS, *, detailed=False, retry=None):
        intake = _synthetic_intake.get()
        if intake:
            _require_new_authority_operation()
        folder = self._managed_imap_folder(intake) if self.enable_incoming else None
        if folder is None:
            if retry is not None:
                raise ManagedIMAPError("Managed IMAP recovery requires an enabled enrolled folder.")
            return ReceiveResult() if detailed else 0

        def process(saved):
            identity = saved.identity
            facts = replace(intake, receiving=(identity.account, identity.folder), uidvalidity=identity.uidvalidity)
            mail = PendingIntakeMail.from_capture(saved.mime, self, identity, folder.append_to, facts)
            mail.process()
            mark_processed(identity, mail.flags.get("managed_receipt_name"))

        with managed_receive_boundary():
            result = receive_captured(
                self, folder.folder_name, limit=limit, open_client=intake.open_imap_fixture,
                process=process, clean_transaction=_clean_receive_transaction, retry=retry,
            )
        return result if detailed else result.completed

    def poll_managed_imap(self, limit=MAX_MANAGED_MAILS):
        """Let the pollers continue on safely isolated native folders."""
        try:
            return self.receive_managed_imap(limit, detailed=True)
        except ManagedFolderConfigurationError as exc:
            frappe.log_error(title="Managed email folder configuration", message=str(exc))
            return ReceiveResult()

    def receive(self):
        self.poll_managed_imap()
        if _synthetic_intake.get() is None:
            return super().receive()
        with managed_receive_boundary():
            return super().receive()

    def get_inbound_mails(self) -> list[InboundMail]:
        if not self.enable_incoming:
            return []
        intake = _synthetic_intake.get()
        excluded = reserved_folders(self)
        if intake and intake.receiving[0] == self.name and intake.receiving[1] is not None:
            # A proposed exact scope is never eligible for legacy native fallback.
            excluded.add(folder_key(intake.receiving[1]))
        if excluded:
            original = self.imap_folder
            remaining = native_folders(self, excluded)
            if not remaining:
                return []
            self.imap_folder = remaining
            try:
                mails = super().get_inbound_mails()
            finally:
                self.imap_folder = original
            intake = None
        else:
            mails = super().get_inbound_mails()
        for index, mail in enumerate(mails):
            append_to = mail.append_to if self.use_imap else self.append_to
            if append_to == "HD Ticket" and intake is not None and self.name == intake.receiving[0]:
                mail = PendingIntakeMail.from_parsed_mail(mail)
                mail._intake = intake
            elif append_to == "HD Ticket" or self.append_to == "HD Ticket" or mail.in_reply_to:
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

    def is_exist_in_system(self):
        communication = super().is_exist_in_system()
        if communication and not getattr(self, "_managed_delivery", False):
            self._reject_managed_reference(communication.reference_doctype, communication.reference_name)
        return communication

    def _build_communication_doc(self):
        if not getattr(self, "_managed_delivery", False):
            reference = self.reference_document()
            if reference:
                self._reject_managed_reference(reference.doctype, reference.name)
            parent = self.parent_communication()
            if parent:
                self._reject_managed_reference(parent.reference_doctype, parent.reference_name)
        return super()._build_communication_doc()

    @staticmethod
    def _reject_managed_reference(doctype, name):
        if _managed_reference(doctype, name):
            raise frappe.PermissionError("This email thread requires managed intake.")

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
    if facts.authenticate_imap_fixture is not None:
        address = mail._receiver_authenticated_address
        return VerifiedSender(address, ()) if address else None
    sender = facts.sender
    return sender if sender and matches_from(mail.mail, sender.address) else None


def _authority_facts(facts, authority, campus):
    if authority is None:
        return facts
    relationship = authority.relationship
    address = authority.sender.address if authority.sender and authority.allows_disclosure(campus) else None
    support = authority.allows_support(campus)
    return replace(
        facts, recipient=address,
        acknowledgement_authority=(address, relationship.hd_customer, relationship.erp_customer) if address else None,
        general_support_customer=relationship.erp_customer if support else None, ordinary_support_confirmed=support,
    )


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
    _transport_identity = None
    _receiver_authenticated_address = None

    @classmethod
    def from_capture(cls, mime, account, identity, append_to, facts):
        _require_new_authority_operation()
        _require_capture_scope(account, identity, facts)
        mail = cls.__new__(cls)
        mail._exact_transport = True
        mail._transport_identity = identity
        mail._intake = facts
        mail.__init__(mime, account, str(identity.uid), append_to=append_to)
        return mail

    def _uses_current_authority(self):
        return self._exact_transport and self._intake.authenticate_imap_fixture is not None

    def set_from(self):
        if not self._uses_current_authority():
            return super().set_from()
        self._receiver_authenticated_address = attested_address(
            self, self._transport_identity, self._intake.authenticate_imap_fixture,
        )
        self.from_email = self._receiver_authenticated_address
        self.from_real_name = ""

    def _load_authority(self, facts, sender, address):
        if not self._uses_current_authority():
            return facts, sender, None
        authority = current_authority(address)
        facts = replace(facts, entitlements=authority.entitlements, locations=authority.locations, equipment=())
        return facts, authority.sender, authority

    def process(self):
        _require_new_authority_operation()
        can_retry = _clean_receive_transaction()
        try:
            return self._process_once()
        except _PromotedTicketOutsideSnapshot:
            if not can_retry:
                raise

        # The first attempt only reserved a receipt. Discard its transaction
        # and all parsed state; fetch and transport metadata belong to the owner.
        frappe.db.rollback()
        if self._exact_transport:
            attempt = type(self).from_capture(
                self.raw_message, self.email_account, self._transport_identity, self.append_to, self._intake,
            )
        else:
            attempt = type(self)(self.raw_message, self.email_account, self.uid, self.seen_status, self.append_to)
            attempt._intake = self._intake
        communication = attempt._process_once()
        self.flags = attempt.flags
        return communication

    def _process_once(self):
        facts = self._intake
        if self._exact_transport:
            _require_capture_scope(self.email_account, self._transport_identity, facts)
        else:
            _require_receiving_scope()
        current = self._uses_current_authority()
        authenticated = _authenticated_sender(self, facts)
        address = authenticated.address if current and authenticated else None
        sender = None if current else authenticated
        delivery = delivery_for(
            self, facts.receiving, sender, facts.uidvalidity,
            receiver_authenticated=current, authenticated_address=address,
        )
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
                outside = not parsed.recognized and not parsed.findings
                if not current:
                    result = resolve_submission(parsed, facts, sender)
                    outside = result.outcome == Outcome.OUTSIDE_MANAGED_SCOPE
                if outside:
                    if not managed_target:
                        if not self._exact_transport:
                            return super().process()
                        private_reason = "unstructured_policy_unapproved"
                    else:
                        # A native subject match alone never establishes managed thread authority.
                        thread = Thread(rejected=True)

        if not delivery:
            frappe.throw("Managed email lacks a stable delivery identity and requires mailbox recovery.")
        receipt, created = reserve_receipt(delivery)
        if not created:
            return self._replay(receipt)

        if private_reason:
            return self._hold(receipt, private_reason, transport_only=transport_only)
        if transport_only or thread.rejected:
            reason = "missing_or_malformed_message_id" if transport_only else "untrusted_thread_anchor"
            return self._hold(receipt, reason, transport_only=transport_only)
        if thread.pending:
            return self._process_reply(receipt, thread, facts, sender, address)

        with _authority_root() if current and address else nullcontext():
            facts, sender, authority = self._load_authority(facts, sender, address)
            if authority is not None:
                result = resolve_submission(parsed, facts, sender)
            pending = self._new_pending()
            communication = self._save_native(pending, None)
            payload = self._finalize(receipt, pending, communication, parsed, result, sender, facts=facts, authority=authority)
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
        if self._uses_current_authority():
            # Reply-To and copied addresses remain in the private original MIME.
            data.update(recipients=self.email_account.email_id, cc=None, bcc=None)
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

    def _process_reply(self, receipt, thread, facts, sender, address=None):
        pending = frappe.get_doc(PENDING_INTAKE, thread.pending, for_update=True)
        with _authority_root() if self._uses_current_authority() and address else nullcontext():
            return self._process_locked_reply(receipt, thread, pending, facts, sender, address)

    def _process_locked_reply(self, receipt, thread, pending, facts, sender, address):
        previous = prior_payload(pending)
        facts, sender, authority = self._load_authority(facts, sender, address)
        if not can_join(pending, previous, facts, sender) or is_automated(self, include_echo=False):
            return self._hold(receipt, "thread_authority_unresolved")
        if thread.outbound_recipient and (
            not authority or sender.address != thread.outbound_recipient
            or not authority.allows_disclosure((previous.get("established_authority") or {}).get("campus"))
            or (thread.outbound_ticket and not _matches_ticket_identity(pending.promoted_ticket, thread.outbound_ticket))
        ):
            return self._hold(receipt, "outbound_anchor_authority_unresolved")
        original_scope = None
        if authority is not None:
            original = self._current_thread_authority(previous, authority)
            if original is None:
                return self._hold(receipt, "thread_authority_unresolved")
            original_scope = original.sender.authorized_campus

        if pending.promoted_ticket:
            return self._reply_to_promoted(receipt, pending, thread, previous, facts, sender, authority, original_scope)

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
            finding.field == "customer" or (authority and finding.field == "location" and finding.private_triage)
            for finding in result.findings
        ) or (original_scope and (not result.location or result.location.campus != original_scope)):
            return self._hold(receipt, "thread_identity_conflict")

        parent = frappe.get_doc("Communication", thread.parent, for_update=True)
        if (parent.reference_doctype, parent.reference_name) != (PENDING_INTAKE, pending.name):
            return self._hold(receipt, "untrusted_thread_anchor")
        communication = self._save_native(pending, parent)
        self._finalize(
            receipt, pending, communication, parsed, result, sender, previous, revision, revisions,
            facts=facts, authority=authority,
        )
        self._finish_receipt(receipt, pending, communication, "Authorized Reply", revision)
        return communication

    @staticmethod
    def _current_thread_authority(previous, authority):
        stored = previous["established_authority"]
        if stored.get("source") != "receiver" or not authority.relationship:
            return None
        campus = stored.get("campus")
        address = stored.get("sender")
        original = authority if address == authority.sender.address else current_authority(address)
        if (
            original.relationship == authority.relationship
            and original.sender.authorized_campus in (None, campus)
            and authority.sender.authorized_campus in (None, campus)
            and (not campus or campus in {row.campus for row in authority.locations})
        ):
            return original
        return None

    def _reply_to_promoted(self, receipt, pending, thread, previous, facts, sender, authority=None, original_scope=None):
        ticket = frappe.get_doc("HD Ticket", pending.promoted_ticket, for_update=True)
        if not _matches_ticket_identity(ticket.name, pending.promoted_ticket):
            return self._hold(receipt, "promoted_ticket_authority_unresolved")
        established = previous["established_authority"]
        if (ticket.customer, ticket.custom_customer, ticket.custom_fulfilment_party) != (
            established["hd_customer"], established["erp_customer"], "Telectro",
        ) or previous.get("version") != 2 or "supplied_values" not in previous:
            return self._hold(receipt, "promoted_ticket_authority_unresolved")
        parsed = stored_submission(previous)
        result = resolve_submission(parsed, facts, sender)
        campus = ticket.get("custom_site_group") or None
        facts = _authority_facts(facts, authority, campus)
        if (
            unresolved_service_authority(parsed, result, previous)
            or not actionability(parsed, result, facts)
            or not _current_route_authorized(ticket, facts)
            or (authority and (
                original_scope not in (None, campus) or sender.authorized_campus not in (None, campus)
                or (campus and campus not in {row.campus for row in authority.locations})
            ))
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
        *, facts, authority=None,
    ):
        campus = result.location.campus if result.location else None
        facts = _authority_facts(facts, authority, campus)
        suggestions = [
            {"field": item.field, "code": item.code, "value": item.suggestion}
            for item in result.findings if item.suggestion
        ]
        service_restricted = unresolved_service_authority(parsed, result, previous)
        ready = None if service_restricted else actionability(parsed, result, facts)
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
                self, facts, sender, result, {item["field"]: item["value"] for item in suggestions},
                authorized_reply=bool(previous),
            )
            if body:
                state = "Awaiting Clarification"

        relationship = result.relationship
        established = dict(previous.get("established_authority", {})) if previous else {
            "sender": sender.address if sender else None,
            "contact": relationship.contact if relationship else None,
            "hd_customer": relationship.hd_customer if relationship else None,
            "erp_customer": relationship.erp_customer if relationship else None,
            "clarification_recipient": None,
        }
        if authority is not None:
            established.update(source="receiver", campus=campus)
        if body and not established.get("clarification_recipient"):
            established["clarification_recipient"] = facts.recipient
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
            "established_authority": established,
            "entitlement": asdict(result.entitlement) if result.entitlement else {"decision": "not_evaluated"},
            "general_support_customer": (
                facts.general_support_customer if ready == "investigation" and not result.entitlement else None
            ),
            "clarification_mode": mode if body else None,
        }
        if ready and not pending.promoted_ticket:
            ticket = promote_pending(pending, parsed, facts, sender, previous, self.subject)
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
        clarification_evidence = {"receipt": receipt.name, "revision": revision} if authority is not None else {}
        if previous:
            finish_clarification(
                pending.name, actionable=bool(ready), recipient=facts.recipient, body=body, **clarification_evidence,
            )
        elif body:
            capture_clarification(pending.name, facts.recipient, body, **clarification_evidence)
        if (
            ticket and sender and relationship
            and facts.acknowledgement_authority == (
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
