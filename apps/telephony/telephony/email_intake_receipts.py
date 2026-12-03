"""Database-owned inbound delivery identity for managed email."""

import hashlib
import json
import re
from dataclasses import dataclass

import frappe

RECEIPT = "TELECTRO Inbound Email Receipt"
_RECEIPT_FIELDS = (
    "name", "event_key", "identity", "message_fingerprint", "communication",
    "pending_intake", "disposition", "result_state", "thread_revision",
)
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_{}|~\x60-]+"
_DOT_ATOM = rf"{_ATOM}(?:\.{_ATOM})*"
_MESSAGE_ID = re.compile(rf"<({_DOT_ATOM}@(?>{_DOT_ATOM}|\[[!-Z^-~]+\]))>", re.ASCII)


def message_id(header):
    """Accept one bounded, unambiguous ID without changing its original spelling."""
    header = (header or "").strip()
    match = _MESSAGE_ID.fullmatch(header) if len(header) <= 302 else None
    return match[1] if match else None


@dataclass(frozen=True)
class Delivery:
    event_key: str
    identity: str
    fingerprint: str


def delivery_for(mail, receiving, sender, uidvalidity, *, receiver_authenticated=False, authenticated_address=None):
    headers = mail.mail.get_all("Message-ID", [])
    mid = message_id(headers[0]) if len(headers) == 1 else None
    account, folder = receiving
    identity = {
        "account": account,
        "folder": folder,
        "sender": sender.address if sender else None,
        "delegate_contact": sender.authorized_contact if sender else None,
        "relationships": sorted({
            (item.contact or "", item.hd_customer or "", item.erp_customer or "")
            for item in sender.relationships if not sender.authorized_contact or item.contact == sender.authorized_contact
        }) if sender else [],
    }
    if receiver_authenticated:
        # Attested author and delivery bytes are stable. Contact, delegation
        # and entitlements can change after the result commits.
        identity = {"account": account, "folder": folder, "authenticated_address": authenticated_address}
    if mid and mid == mail.message_id:
        # The column uses the same DB collation as native Communication.message_id.
        key = f"M:{mid}"
    elif folder and mail.email_account.use_imap and _positive_imap(uidvalidity) and _positive_imap(mail.uid):
        transport = [account, folder, int(uidvalidity), int(mail.uid)]
        identity["transport"] = transport
        key = "T:" + hashlib.sha256(json.dumps(transport, separators=(",", ":")).encode()).hexdigest()
    else:
        return None
    raw = mail.raw_message
    digest = hashlib.sha256(raw.encode() if isinstance(raw, str) else raw).hexdigest()
    return Delivery(key, json.dumps(identity, sort_keys=True, separators=(",", ":")), digest)


def _positive_imap(value):
    return bool(re.fullmatch(r"[1-9][0-9]{0,9}", str(value))) and int(value) <= 4294967295


def _locked_receipt(delivery):
    row = frappe.db.get_value(RECEIPT, {"event_key": delivery.event_key}, _RECEIPT_FIELDS, as_dict=True, for_update=True)
    if not row:
        return None
    if (
        row.event_key != delivery.event_key or row.identity != delivery.identity
        or row.message_fingerprint != delivery.fingerprint or not row.communication
        or not row.pending_intake or not row.disposition or not row.result_state
    ):
        frappe.throw("Managed email delivery conflicts with an existing processing receipt.")
    return row


def existing_receipt(delivery):
    if delivery and frappe.db.exists(RECEIPT, {"event_key": delivery.event_key}):
        return _locked_receipt(delivery)
    return None


def reserve_receipt(delivery):
    try:
        doc = frappe.get_doc({
            "doctype": RECEIPT, "event_key": delivery.event_key, "identity": delivery.identity,
            "message_fingerprint": delivery.fingerprint,
        }).insert(ignore_permissions=True)
    except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
        existing = _locked_receipt(delivery)
        if existing is None:
            raise
        return existing, False
    return doc, True
