"""Trusted inbound authentication evidence and current managed email policy."""

from dataclasses import dataclass
from email.headerregistry import HeaderRegistry
from hashlib import sha256

import frappe

from telephony.authority_state import _require_root
from telephony.data_request_intake import DATA_REQUEST
from telephony.email01_parser import CANONICAL_SERVICE_AREAS
from telephony.email01_validation import (
    CustomerRelationship,
    LocationFact,
    ServiceEntitlement,
    VerifiedSender,
    _evaluate_entitlement,
    _resolve_customer,
    read_verified_sender,
)
from telephony.email02_clarification import is_single_address
from telephony.managed_imap_capture import TransportIdentity

RULE = "TELECTRO Email Authority"
REPRESENTATION = ("Shared Sender", "Delegate")
DISCLOSURE = "Disclosure"
SERVICE = "Service"
GENERAL_SUPPORT = "General Support"
_FIELDS = ("purpose", "decision", "customer", "campus", "address", "contact", "service_area")


@dataclass(frozen=True)
class SenderAuthentication:
    """An attestation from the trusted receiver outside the MIME header namespace."""

    transport: TransportIdentity
    fingerprint: str
    address: str


def matches_from(headers, address):
    supplied = headers.get_all("From", [])
    if not isinstance(address, str) or not is_single_address(address) or len(supplied) != 1:
        return False
    try:
        author = HeaderRegistry()("From", supplied[0])
    except (ValueError, IndexError):
        return False
    return (
        not author.defects and len(author.addresses) == 1 and not any(group.display_name for group in author.groups)
        and author.addresses[0].addr_spec == address
    )


def attested_address(mail, transport, authenticate):
    if type(transport) is not TransportIdentity or type(mail.raw_message) is not bytes:
        return None
    fingerprint = sha256(mail.raw_message).hexdigest()
    evidence = authenticate(transport, fingerprint)
    if (
        type(evidence) is SenderAuthentication
        and evidence.transport == transport and evidence.fingerprint == fingerprint
        and matches_from(mail.mail, evidence.address)
    ):
        return evidence.address
    return None


def valid_rule(row):
    if not row.customer or row.decision not in {"Allow", "Deny"}:
        return False
    if row.purpose in (*REPRESENTATION, DISCLOSURE):
        return isinstance(row.address, str) and is_single_address(row.address) and bool(row.contact) and not row.service_area
    if row.purpose == SERVICE:
        return row.service_area in CANONICAL_SERVICE_AREAS and row.service_area != DATA_REQUEST and not (
            row.address or row.contact
        )
    return row.purpose == GENERAL_SUPPORT and not (row.address or row.contact or row.service_area)


def _rules(filters):
    return frappe.db.get_values(RULE, filters, _FIELDS, as_dict=True, for_update=True, wait=False, order_by=None)


def _campus_facts(customer):
    default = frappe.db.get_value("Customer", customer, "custom_default_campus", for_update=True, wait=False)
    rows = frappe.db.get_values(
        "Location", {"parent_location": "Pilot Sites", "is_group": 1, "custom_customer": customer},
        ["name", "location_name"], as_dict=True, for_update=True, wait=False, order_by=None,
    )
    return tuple(LocationFact(customer, row.name, row.location_name or row.name, is_default=row.name == default)
                 for row in rows)


def _represented_sender(address):
    grants = [row for row in _rules({"address": address, "purpose": ["in", REPRESENTATION]}) if row.address == address]
    if not grants:
        sender = read_verified_sender(address, for_update=True)
        return VerifiedSender(address, sender.relationships, current_policy=True)
    scopes = {(row.purpose, row.contact, row.customer, row.campus or None) for row in grants}
    if len(scopes) != 1 or any(not valid_rule(row) or row.decision != "Allow" for row in grants):
        return VerifiedSender(address, (), current_policy=True)
    purpose, contact, customer, campus = next(iter(scopes))
    sender = read_verified_sender(
        address, authorized_contact=contact if purpose == "Delegate" else None, for_update=True,
    )
    relationships = tuple(
        row for row in sender.relationships if row.contact == contact and row.erp_customer == customer
    )
    return VerifiedSender(address, relationships, contact, campus, current_policy=True)


@dataclass(frozen=True)
class EmailAuthority:
    sender: VerifiedSender | None = None
    relationship: CustomerRelationship | None = None
    locations: tuple[LocationFact, ...] = ()
    entitlements: tuple[ServiceEntitlement, ...] = ()
    support: tuple[ServiceEntitlement, ...] = ()
    disclosure: tuple[ServiceEntitlement, ...] = ()

    def allows_support(self, campus):
        return self._allows(self.support, GENERAL_SUPPORT, campus)

    def allows_disclosure(self, campus):
        return self._allows(self.disclosure, DISCLOSURE, campus)

    def _allows(self, rules, purpose, campus):
        if not self.relationship or (
            self.sender.authorized_campus and self.sender.authorized_campus != campus
        ):
            return False
        decision, _ = _evaluate_entitlement(rules, self.relationship.erp_customer, purpose, campus)
        return decision.decision == "allowed"


def _entitlements(rows, purpose):
    return tuple(ServiceEntitlement(row.customer, row.service_area or purpose, row.decision == "Allow", row.campus or None)
                 for row in rows if row.purpose == purpose)


def _customer_policy(customer, address=None, contact=None):
    locations = _campus_facts(customer)
    campuses = {location.campus for location in locations}
    rows = [
        row for row in _rules({"customer": customer, "purpose": ["in", (SERVICE, GENERAL_SUPPORT, DISCLOSURE)]})
        if row.customer == customer and (row.purpose != DISCLOSURE or (row.address, row.contact) == (address, contact))
    ]
    if any(not valid_rule(row) or (row.campus and row.campus not in campuses) for row in rows):
        return locations, ()
    return locations, rows


def current_authority(address):
    if not address:
        return EmailAuthority()
    _require_root()
    sender = _represented_sender(address)
    relationship, _ = _resolve_customer(sender, "")
    if not relationship:
        return EmailAuthority(sender)
    locations, rows = _customer_policy(relationship.erp_customer, address, relationship.contact)
    if sender.authorized_campus and sender.authorized_campus not in {row.campus for row in locations}:
        return EmailAuthority(VerifiedSender(address, (), current_policy=True))
    return EmailAuthority(
        sender, relationship, locations, _entitlements(rows, SERVICE),
        _entitlements(rows, GENERAL_SUPPORT), _entitlements(rows, DISCLOSURE),
    )


def current_service_entitlements(customer, campus):
    _require_root()
    locations, rows = _customer_policy(customer)
    if campus and campus not in {location.campus for location in locations}:
        return ()
    return _entitlements(rows, SERVICE)
