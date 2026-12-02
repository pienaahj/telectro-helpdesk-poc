"""Pending thread evidence, accumulated corrections and deferred readiness."""

import json
import re
from dataclasses import asdict, dataclass

import frappe

from telephony.data_request_intake import DATA_REQUEST
from telephony.email01_parser import (
    Finding, FindingStatus, ParsedSubmission, merge_submission_fields, normalized_text, select_service_area,
)
from telephony.email01_validation import Outcome, validate_email01
from telephony.email_intake_receipts import RECEIPT, message_id

PENDING_INTAKE = "TELECTRO Pending Email Intake"
THREAD_DISPOSITIONS = ("Submission", "Authorized Reply", "Authorized Ticket Reply")
_MAX_ANCHORS = 32


@dataclass(frozen=True)
class Thread:
    pending: str | None = None
    parent: str | None = None
    revision: int = 0
    rejected: bool = False


def find_thread(headers):
    """Use exact stored inbound anchors. A native subject match grants no authority."""
    parents = headers.get_all("In-Reply-To", [])
    references = headers.get_all("References", [])
    raw = [item for value in (*parents, *references) for item in value.split()]
    ids = list(dict.fromkeys(mid for item in raw[:_MAX_ANCHORS] if (mid := message_id(item))))
    if not ids:
        return Thread(rejected=bool(raw))
    invalid_chain = len(parents) > 1 or (parents and not message_id(parents[0]))
    invalid_chain = invalid_chain or len(raw) > _MAX_ANCHORS or any(not message_id(item) for item in raw)
    communications = frappe.get_all(
        "Communication", filters={"message_id": ["in", ids], "sent_or_received": "Received"},
        fields=["name", "message_id", "reference_doctype", "reference_name"],
    )
    if not communications:
        return Thread(rejected=bool(invalid_chain))
    receipts = {
        row.communication: row for row in frappe.get_all(
            RECEIPT, filters={"communication": ["in", [comm.name for comm in communications]]},
            fields=["communication", "pending_intake", "disposition", "thread_revision"],
        )
    }
    anchors = {}
    unrelated = False
    for comm in communications:
        receipt = receipts.get(comm.name)
        if receipt and receipt.disposition in THREAD_DISPOSITIONS and receipt.pending_intake:
            anchor = (receipt.pending_intake, comm.name, receipt.thread_revision)
        elif not receipt and comm.reference_doctype == PENDING_INTAKE and frappe.db.exists(PENDING_INTAKE, {
            "name": comm.reference_name, "original_communication": comm.name,
        }):
            anchor = (comm.reference_name, comm.name, 1)
        elif comm.reference_doctype == PENDING_INTAKE or receipt:
            return Thread(rejected=True)
        else:
            unrelated = True
            continue
        if comm.message_id not in ids or comm.message_id in anchors:
            return Thread(rejected=True)
        anchors[comm.message_id] = anchor
    if not anchors:
        return Thread(rejected=bool(invalid_chain))
    if invalid_chain or unrelated or len({anchor[0] for anchor in anchors.values()}) != 1:
        return Thread(rejected=True)
    parent_id = message_id(parents[0]) if parents else None
    if parent_id and parent_id not in anchors:
        return Thread(rejected=True)
    pending, communication, revision = anchors[parent_id or next(mid for mid in reversed(ids) if mid in anchors)]
    return Thread(pending, communication, revision)


def prior_payload(pending):
    try:
        value = json.loads(pending.validation_payload or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def can_join(pending, payload, facts, sender):
    authority = payload.get("established_authority") or {}
    receiving = (pending.email_account, pending.receiving_folder or None)
    if (
        not facts.allow_pending_reply or not sender or receiving != facts.receiving
        or receiving != (facts.enrollment.account, facts.enrollment.folder)
    ):
        return False
    identity = (authority.get("contact"), authority.get("hd_customer"), authority.get("erp_customer"))
    if not all(identity):
        return False
    relationships = {
        (rel.contact, rel.hd_customer, rel.erp_customer) for rel in sender.relationships
        if not sender.authorized_contact or sender.authorized_contact == rel.contact
    }
    return relationships == {identity} and (
        sender.address == authority.get("sender") or sender.authorized_contact == identity[0]
    )


def resolve_submission(parsed, facts, sender):
    return validate_email01(
        parsed, receiving=facts.receiving, enrollment=facts.enrollment,
        sender=sender, entitlements=facts.entitlements, locations=facts.locations,
        equipment=facts.equipment, requirements=facts.requirements,
    )


def stored_submission(payload):
    return ParsedSubmission(True, payload["supplied_values"], tuple(
        Finding(**(item | {"status": FindingStatus(item["status"])})) for item in payload["parser_findings"]
    ))


def accumulate(previous, reply, anchor_revision):
    """Permit field corrections while retaining disputes for revalidation."""
    original = stored_submission(previous)
    updated = dict(reply.values)
    findings = list(reply.findings)
    revisions = dict(previous.get("field_revisions", {}))
    revision = previous["revision"] + 1
    if any(item.field == "submission" for item in findings):
        updated.clear()
    for field, value in list(updated.items()):
        if not value:
            continue
        if revisions.get(field, 1) > anchor_revision and original.values.get(field) != value:
            findings.append(Finding(field, "concurrent_field_correction", FindingStatus.CONFLICTING))
            updated.pop(field)
        elif original.values.get(field) != value or any(item.field == field for item in original.findings):
            revisions[field] = revision
    for item in findings:
        if item.field != "submission":
            revisions[item.field] = revision
    merged = merge_submission_fields(original, ParsedSubmission(reply.recognized, updated, tuple(findings)))
    return merged, revision, revisions


def actionability(parsed, result, facts):
    if result.outcome == Outcome.COMPLETE:
        return "classified"
    if result.requires_private_triage or not result.relationship:
        return None
    outstanding = {item.code for item in result.findings}
    if (
        result.outcome == Outcome.INVALID and outstanding == {"invalid_contact_number"}
        and result.entitlement and result.entitlement.decision == "allowed" and not facts.requirements.callback_number
    ):
        return "investigation"
    if result.outcome != Outcome.INCOMPLETE or outstanding != {"service_area_unresolved"}:
        return None
    selected = parsed.values.get("service_area", "").strip()
    area, issue = select_service_area(selected)
    description = normalized_text(result.accepted_values.get("description", ""))
    if (
        selected and area is None and issue is None and result.entitlement is None
        and facts.general_support_customer == result.relationship.erp_customer and facts.ordinary_support_confirmed
        and len(re.findall(r"\w+", description)) >= 2
        and description not in {"please help", "not sure", "need help", "no idea"}
    ):
        return "investigation"
    return None


def unresolved_service_authority(parsed, result, previous):
    """An unresolved selection cannot erase a known service restriction."""
    if result.entitlement:
        return result.entitlement.decision != "allowed"
    area, _ = select_service_area(parsed.values.get("service_area", ""))
    return (
        area == DATA_REQUEST
        or result.outcome in {Outcome.SPECIALIZED_WORKFLOW, Outcome.SERVICE_AREA_OUTSIDE_PILOT}
        or bool(previous and (
            previous.get("unresolved_service_authority")
            or previous.get("outcome") in {Outcome.SPECIALIZED_WORKFLOW, Outcome.SERVICE_AREA_OUTSIDE_PILOT}
            or (previous.get("entitlement") or {}).get("decision") in {
                "denied", "conflicting", "unresolved", "location_required",
            }
            or any(
                finding.get("code") == "data_request_requires_service_request"
                for finding in previous.get("findings", ())
            )
        ))
    )


def parser_findings(parsed):
    return [asdict(item) for item in parsed.findings]
