"""Validate EMAIL-01 against trusted read-only intake facts."""

import re
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from functools import partial

import frappe

from telephony.customer_identity_sync import _hd_customers_for
from telephony.customer_portal_ticket_type import DEFAULT_REQUEST_TYPE, SERVICE_REQUEST
from telephony.data_request_intake import DATA_REQUEST
from telephony.email01_parser import (
    CANONICAL_SERVICE_AREAS,
    Finding,
    FindingStatus,
    ParsedSubmission,
    normalized_text,
    select_service_area,
    select_ticket_type,
)
from telephony.permissions import _get_contact_names_for_user
from telephony.telectro_site_guard import ASSET_ONLY_CATS


class Outcome(StrEnum):
    OUTSIDE_MANAGED_SCOPE = "outside_managed_scope"
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    INVALID = "invalid_or_conflicting"
    PRIVATE_IDENTITY_TRIAGE = "private_identity_triage"
    SERVICE_ENTITLEMENT = "service_entitlement_unresolved_or_denied"
    SPECIALIZED_WORKFLOW = "specialized_workflow_required"
    SERVICE_AREA_OUTSIDE_PILOT = "service_area_outside_pilot"


@dataclass(frozen=True)
class MailboxEnrollment:
    account: str
    folder: str | None
    service_areas: frozenset[str]
    dedicated_service_area: str | None = None


@dataclass(frozen=True)
class CustomerRelationship:
    contact: str
    hd_customer: str | None
    erp_customer: str | None
    customer_labels: tuple[str, ...] = ()
    contact_name: str = ""
    callback_number: str = ""


@dataclass(frozen=True)
class VerifiedSender:
    """Evidence supplied only after sender authentication by the caller."""

    address: str
    relationships: tuple[CustomerRelationship, ...]
    authorized_contact: str | None = None
    authorized_campus: str | None = None
    current_policy: bool = False


@dataclass(frozen=True)
class ServiceEntitlement:
    erp_customer: str
    service_area: str
    allowed: bool
    campus: str | None = None


@dataclass(frozen=True)
class LocationFact:
    """A Customer-owned campus or one of its verified dispatch locations."""

    erp_customer: str
    campus: str
    label: str
    site: str | None = None
    fault_asset: str | None = None
    fault_category: str = ""
    terminal_campus: bool = False
    is_default: bool = False


@dataclass(frozen=True)
class EquipmentFact:
    erp_customer: str
    location: str
    name: str
    label: str
    customer_visibility: str
    ticket_selectability: str


@dataclass(frozen=True)
class Requirements:
    """Additional conditions from an applicable existing business rule."""

    location: bool = False
    dispatch_anchor: bool = False
    equipment_description: bool = False
    callback_number: bool = False


@dataclass(frozen=True)
class EntitlementDecision:
    erp_customer: str
    service_area: str
    campus: str | None
    decision: str


@dataclass(frozen=True)
class ValidationResult:
    outcome: Outcome
    findings: tuple[Finding, ...] = ()
    accepted_values: dict[str, str] = field(default_factory=dict)
    ticket_fields: dict[str, str] | None = None
    relationship: CustomerRelationship | None = None
    entitlement: EntitlementDecision | None = None
    location: LocationFact | None = None
    equipment_name: str | None = None

    @property
    def requires_private_triage(self) -> bool:
        return any(finding.private_triage for finding in self.findings)


def _is_usable_phone(value: str) -> bool:
    match = re.fullmatch(r"(\+?[0-9(). /-]+?)(?:\s*(?:ext\.?|x)\s*[0-9]+)?", value, re.IGNORECASE)
    return bool(match and 7 <= sum(character.isdigit() for character in match[1]) <= 15)


def _read_contact_relationships(contact: str, *, for_update=False) -> list[CustomerRelationship]:
    get_value = partial(frappe.db.get_value, for_update=True, wait=False) if for_update else frappe.db.get_value

    def get_rows(doctype, filters, *, fields=None, pluck=None):
        if for_update:
            return frappe.db.get_values(
                doctype, filters, fields or pluck, as_dict=bool(fields), pluck=bool(pluck), for_update=True, wait=False,
            )
        if fields:
            return frappe.get_all(doctype, filters=filters, fields=fields)
        return frappe.get_all(doctype, filters=filters, pluck=pluck)

    details = get_value("Contact", contact, ["full_name", "phone", "mobile_no"], as_dict=True)
    links = get_rows(
        "Dynamic Link",
        filters={
            "parenttype": "Contact",
            "parentfield": "links",
            "parent": contact,
            "link_doctype": ["in", ["HD Customer", "Customer"]],
        },
        fields=["link_doctype", "link_name"],
    )
    if not details or not links:
        return [CustomerRelationship(contact, None, None)]

    numbers = [details.phone, details.mobile_no]
    numbers.extend(get_rows(
        "Contact Phone", filters={"parenttype": "Contact", "parent": contact}, pluck="phone",
    ))
    phone = next((number for number in numbers if number and _is_usable_phone(number.strip())), "")
    relationships = {}
    bridge = partial(_hd_customers_for, for_update=True) if for_update else _hd_customers_for
    for link in links:
        if link.link_doctype == "HD Customer":
            hd_customer = link.link_name
            erp_customer = get_value("HD Customer", hd_customer, "custom_erp_customer")
        else:
            hd_customer = None
            erp_customer = link.link_name
        candidates = bridge(erp_customer) if erp_customer else []
        if len(candidates) != 1 or (hd_customer and hd_customer != candidates[0]):
            relationships[(hd_customer, None)] = CustomerRelationship(contact, hd_customer, None)
            continue
        hd_customer = candidates[0]
        erp_label = get_value("Customer", erp_customer, "customer_name")
        if not erp_label:
            relationships[(hd_customer, None)] = CustomerRelationship(contact, hd_customer, None)
            continue
        relationships[(hd_customer, erp_customer)] = CustomerRelationship(
            contact, hd_customer, erp_customer, (hd_customer, erp_label), details.full_name or "", phone.strip(),
        )
    return list(relationships.values())


def read_verified_sender(
    address: str, *, authorized_contact: str | None = None, for_update=False,
) -> VerifiedSender:
    """Read exact Contact relationships for an already verified sender.

    An explicitly authorized Contact may be supplied for a shared or delegated
    address. The caller is responsible for independently establishing that grant.
    """
    address = address.strip()
    if not address:
        return VerifiedSender("", ())
    if for_update and authorized_contact:
        contacts = {authorized_contact}
    else:
        directory = partial(_get_contact_names_for_user, for_update=True) if for_update else _get_contact_names_for_user
        contacts = set(directory(address))
        if authorized_contact:
            contacts.add(authorized_contact)
    read_relationships = partial(_read_contact_relationships, for_update=True) if for_update else _read_contact_relationships
    return VerifiedSender(address, tuple(
        relationship for contact in sorted(contacts) for relationship in read_relationships(contact)
    ), authorized_contact)


def _resolve_customer(
    sender: VerifiedSender | None, declared_customer: str,
) -> tuple[CustomerRelationship | None, Finding | None]:
    if not sender or not sender.address.strip():
        return None, Finding("customer", "sender_unverified", FindingStatus.INVALID, private_triage=True)
    relationships = {
        (relationship.contact, relationship.hd_customer, relationship.erp_customer): relationship
        for relationship in sender.relationships
        if not sender.authorized_contact or relationship.contact == sender.authorized_contact
    }
    if len(relationships) > 1:
        return None, Finding("customer", "customer_relationship_ambiguous", FindingStatus.CONFLICTING, private_triage=True)
    relationship = next(iter(relationships.values()), None)
    if not relationship or not relationship.hd_customer or not relationship.erp_customer:
        return None, Finding("customer", "customer_relationship_unresolved", FindingStatus.MISSING, private_triage=True)
    labels = (*relationship.customer_labels, relationship.hd_customer, relationship.erp_customer)
    if declared_customer and normalized_text(declared_customer) not in {normalized_text(label) for label in labels}:
        return None, Finding("customer", "customer_declaration_conflicts", FindingStatus.CONFLICTING, private_triage=True)
    return relationship, None


_SUGGESTION_TERMS = {
    "PABX": re.compile(r"\b(?:telephone extension|desk phone|switchboard|pabx)\b"),
    "Internet Connection": re.compile(r"\b(?:internet outage|internet connection|broadband outage)\b"),
    "CCTV": re.compile(r"\b(?:camera recording|security camera|cctv)\b"),
    "SIM": re.compile(r"\b(?:sim card|mobile data|cellular data)\b"),
}


def _resolve_area(
    value: str, description: str, enrollment: MailboxEnrollment,
) -> tuple[str | None, Finding | None]:
    area, issue = select_service_area(value)
    if issue:
        return None, issue
    dedicated = enrollment.dedicated_service_area
    if dedicated and dedicated not in CANONICAL_SERVICE_AREAS:
        return None, Finding("service_area", "mailbox_service_area_unresolved", FindingStatus.INVALID, private_triage=True)
    if dedicated and area and area != dedicated:
        return None, Finding("service_area", "mailbox_service_area_conflict", FindingStatus.CONFLICTING)
    if dedicated or area:
        return dedicated or area, None
    possible = [
        area for area, terms in _SUGGESTION_TERMS.items() if terms.search(normalized_text(description))
    ]
    suggestion = possible[0] if len(possible) == 1 and possible[0] in enrollment.service_areas else None
    return None, Finding("service_area", "service_area_unresolved", FindingStatus.MISSING, suggestion)


def _resolve_location(
    value: str, locations: tuple[LocationFact, ...], erp_customer: str,
) -> tuple[LocationFact | None, Finding | None]:
    owned = [location for location in locations if location.erp_customer == erp_customer]
    if value:
        matches = {location for location in owned if normalized_text(location.label) == normalized_text(value)}
    else:
        matches = {location for location in owned if location.is_default}
    if len(matches) > 1:
        return None, Finding("location", "location_ambiguous", FindingStatus.CONFLICTING)
    if value and not matches:
        return None, Finding("location", "location_unresolved", FindingStatus.INVALID)
    return next(iter(matches), None), None


def _evaluate_entitlement(
    rules: tuple[ServiceEntitlement, ...], erp_customer: str, area: str, campus: str | None,
) -> tuple[EntitlementDecision, Finding | None]:
    applicable = [rule for rule in rules if rule.erp_customer == erp_customer and rule.service_area == area]
    scoped = [rule for rule in applicable if rule.campus is not None and rule.campus == campus]
    customer_wide = [rule for rule in applicable if rule.campus is None]
    if campus is None and any(rule.campus is not None for rule in applicable):
        return (
            EntitlementDecision(erp_customer, area, None, "location_required"),
            Finding("location", "location_required_for_entitlement", FindingStatus.MISSING),
        )
    decisions = {rule.allowed for rule in (scoped or customer_wide)}
    scope = campus if scoped or not customer_wide else None
    if decisions == {True}:
        return EntitlementDecision(erp_customer, area, scope, "allowed"), None
    if decisions == {False}:
        decision, status = "denied", FindingStatus.INVALID
    elif decisions:
        decision, status = "conflicting", FindingStatus.CONFLICTING
    else:
        decision, status = "unresolved", FindingStatus.MISSING
    return (
        EntitlementDecision(erp_customer, area, scope, decision),
        Finding("service_area", f"service_entitlement_{decision}", status, private_triage=True),
    )


def _equipment_link(
    value: str, equipment: tuple[EquipmentFact, ...], customer: str, location: LocationFact | None,
) -> tuple[str | None, Finding | None]:
    if not value:
        return None, None
    owned_matches = {
        item for item in equipment
        if item.erp_customer == customer and normalized_text(item.label) == normalized_text(value)
        and item.customer_visibility == "Customer-safe" and item.ticket_selectability == "Selectable"
    }
    if not owned_matches:
        # A customer-facing description remains useful even without a record.
        return None, None
    anchor = (location.site or location.fault_asset) if location else None
    matches = {item.name for item in owned_matches if item.location == anchor}
    if len(matches) == 1:
        return next(iter(matches)), None
    if len(matches) > 1:
        return None, Finding("equipment", "equipment_ambiguous", FindingStatus.CONFLICTING)
    return None, Finding("equipment", "equipment_location_unresolved", FindingStatus.INVALID)


def _validate_fields(
    values: dict[str, str], accepted: dict[str, str], findings: list[Finding],
    *, ticket_type: str | None, customer: CustomerRelationship, location: LocationFact | None,
    requirements: Requirements,
) -> None:
    blocked = {finding.field for finding in findings}
    required = {
        "description": True,
        "business_impact": ticket_type == "Faults",
        "equipment": requirements.equipment_description,
    }
    for key, is_required in required.items():
        if key in blocked:
            continue
        if values.get(key):
            accepted[key] = values[key]
        elif is_required:
            findings.append(Finding(key, f"{key}_required", FindingStatus.MISSING))

    if "location" not in blocked and (requirements.location or requirements.dispatch_anchor):
        if not location:
            findings.append(Finding("location", "location_required", FindingStatus.MISSING))
        elif requirements.dispatch_anchor and not location.terminal_campus:
            asset_based = normalized_text(location.fault_category) in ASSET_ONLY_CATS
            if not (location.fault_asset if asset_based else location.site):
                findings.append(Finding("location", "dispatch_anchor_required", FindingStatus.MISSING))

    required_by = values.get("required_by", "")
    if required_by and "required_by" not in blocked:
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", required_by):
                raise ValueError
            accepted["required_by"] = date.fromisoformat(required_by).isoformat()
        except ValueError:
            findings.append(Finding("required_by", "invalid_required_by", FindingStatus.INVALID))

    if "contact_number" not in blocked:
        number = values.get("contact_number", "") or customer.callback_number
        if number and _is_usable_phone(number):
            accepted["contact_number"] = number
        elif values.get("contact_number"):
            findings.append(Finding("contact_number", "invalid_contact_number", FindingStatus.INVALID))
        elif requirements.callback_number:
            findings.append(Finding("contact_number", "contact_number_required", FindingStatus.MISSING))
    if "contact_person" not in blocked:
        contact_person = values.get("contact_person", "") or customer.contact_name
        if contact_person:
            accepted["contact_person"] = contact_person
    if values.get("additional_information") and "additional_information" not in blocked:
        accepted["additional_information"] = values["additional_information"]


def _candidate_fields(
    accepted: dict[str, str], ticket_type: str, customer: CustomerRelationship,
    location: LocationFact | None, equipment_name: str | None,
) -> dict[str, str]:
    labels = {
        "equipment": "Affected Equipment / Service",
        "business_impact": "Business Impact",
        "contact_person": "Contact Person",
        "contact_number": "Contact Number",
        "additional_information": "Additional Information",
    }
    # Description is plain text. A future writer must safely render it for HD Ticket.
    description = "\n\n".join([
        accepted["description"], *(f"{label}: {accepted[key]}" for key, label in labels.items() if key in accepted),
    ])
    fields = {
        "ticket_type": ticket_type,
        "customer": customer.hd_customer,
        "custom_customer": customer.erp_customer,
        "contact": customer.contact,
        "custom_service_area": accepted.get("service_area") or "",
        "description": description,
    }
    if ticket_type == SERVICE_REQUEST:
        fields["custom_request_type"] = DEFAULT_REQUEST_TYPE
    if location:
        fields.update({
            key: value for key, value in {
                "custom_site_group": location.campus, "custom_site": location.site,
                "custom_fault_asset": location.fault_asset, "custom_fault_category": location.fault_category,
            }.items() if value
        })
    if "required_by" in accepted:
        fields["custom_due_date"] = accepted["required_by"]
    if equipment_name:
        fields["custom_affected_equipment"] = equipment_name
    return fields


def ticket_candidate(result: ValidationResult) -> dict[str, str]:
    """Build Ticket fields from a result the intake has found actionable."""
    if result.ticket_fields is not None:
        return dict(result.ticket_fields)
    return _candidate_fields(
        result.accepted_values, result.accepted_values["request_type"],
        result.relationship, result.location, result.equipment_name,
    )


def validate_email01(
    submission: ParsedSubmission,
    *,
    receiving: tuple[str, str | None],
    enrollment: MailboxEnrollment | None,
    sender: VerifiedSender | None,
    entitlements: tuple[ServiceEntitlement, ...] = (),
    locations: tuple[LocationFact, ...] = (),
    equipment: tuple[EquipmentFact, ...] = (),
    requirements: Requirements = Requirements(),
) -> ValidationResult:
    """Resolve an EMAIL-01 candidate from trusted facts without writing anything."""
    if enrollment is None or receiving != (enrollment.account, enrollment.folder):
        return ValidationResult(Outcome.OUTSIDE_MANAGED_SCOPE)
    if not submission.recognized:
        # A scan limit can leave scope indeterminate on an enrolled mailbox.
        # Surface that result for private review even when no marker was read.
        if submission.findings:
            return ValidationResult(Outcome.INVALID, submission.findings)
        return ValidationResult(Outcome.OUTSIDE_MANAGED_SCOPE)

    values = submission.values
    customer, identity_issue = _resolve_customer(sender, values.get("customer", ""))
    if identity_issue:
        return ValidationResult(Outcome.PRIVATE_IDENTITY_TRIAGE, (identity_issue,))

    findings = list(submission.findings)
    blocked = {finding.field for finding in findings}
    accepted = {"customer": customer.hd_customer}
    ticket_type = None
    if "request_type" not in blocked:
        ticket_type, issue = select_ticket_type(values.get("request_type", ""))
        if ticket_type:
            accepted["request_type"] = ticket_type
        else:
            findings.append(issue or Finding("request_type", "request_type_required", FindingStatus.MISSING))

    area = None
    area_outside_pilot = False
    if "service_area" not in blocked:
        area, issue = _resolve_area(values.get("service_area", ""), values.get("description", ""), enrollment)
        if issue:
            findings.append(issue)
        elif area not in enrollment.service_areas:
            area_outside_pilot = True
        if area == DATA_REQUEST and ticket_type and ticket_type != SERVICE_REQUEST:
            findings.append(Finding("request_type", "data_request_requires_service_request", FindingStatus.CONFLICTING))

    location = None
    if "location" not in blocked:
        location, issue = _resolve_location(values.get("location", ""), locations, customer.erp_customer)
        if issue:
            if sender.current_policy:
                issue = Finding(issue.field, issue.code, issue.status, private_triage=True)
            findings.append(issue)
        elif location:
            accepted["location"] = location.label
    if sender.authorized_campus and (not location or location.campus != sender.authorized_campus):
        return ValidationResult(Outcome.PRIVATE_IDENTITY_TRIAGE, (
            Finding("location", "sender_campus_outside_authority", FindingStatus.INVALID, private_triage=True),
        ))

    equipment_name = None
    if "equipment" not in blocked:
        equipment_name, issue = _equipment_link(values.get("equipment", ""), equipment, customer.erp_customer, location)
        if issue:
            findings.append(issue)

    _validate_fields(
        values, accepted, findings, ticket_type=ticket_type, customer=customer,
        location=location, requirements=requirements,
    )

    entitlement = entitlement_issue = None
    if area and not area_outside_pilot and area != DATA_REQUEST and "location" not in {item.field for item in findings}:
        entitlement, entitlement_issue = _evaluate_entitlement(
            entitlements, customer.erp_customer, area, location.campus if location else None,
        )
        if not entitlement_issue:
            accepted["service_area"] = area

    if entitlement_issue:
        findings.append(entitlement_issue)

    def result(outcome):
        return ValidationResult(
            outcome, tuple(findings), accepted, relationship=customer,
            entitlement=entitlement, location=location, equipment_name=equipment_name,
        )

    if area_outside_pilot:
        findings.append(Finding("service_area", "service_area_outside_pilot", FindingStatus.INVALID, private_triage=True))
        return result(Outcome.SERVICE_AREA_OUTSIDE_PILOT)
    if any(issue is not entitlement_issue and issue.status != FindingStatus.MISSING for issue in findings):
        return result(Outcome.INVALID)
    if area == DATA_REQUEST and ticket_type == SERVICE_REQUEST:
        findings.append(Finding("service_area", "authenticated_data_request_workflow_required", FindingStatus.INVALID))
        return result(Outcome.SPECIALIZED_WORKFLOW)
    if entitlement_issue:
        return result(Outcome.SERVICE_ENTITLEMENT)
    if findings:
        return result(Outcome.INCOMPLETE)
    return ValidationResult(
        Outcome.COMPLETE, accepted_values=accepted,
        ticket_fields=_candidate_fields(accepted, ticket_type, customer, location, equipment_name),
        relationship=customer,
        entitlement=entitlement,
        location=location,
        equipment_name=equipment_name,
    )
