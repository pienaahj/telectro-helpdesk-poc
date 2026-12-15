"""Private persistence primitives. Current correspondence authority is a caller concern.

Operational integration requires durable shared route and authority generations
and reconciliation of existing Pending Intake and authority lock ordering.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from uuid import uuid4

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime

from telephony.email02_clarification import is_single_address


RELATIONSHIP = "TELECTRO Ticket Correspondence"
AUDIT = "TELECTRO Ticket Correspondence Audit"
_RELATIONSHIP_FIELDS = (
    "ticket", "channel", "recipient_email", "represented_contact", "revision", "is_invalidated",
)
_AUDIT_FIELDS = ("correspondence", "revision", "actor", "recorded_at", "before_state", "after_state")
_CUSTOMER_FIELDS = ("customer", "custom_customer")
_CONTEXT_FIELDS = (*_CUSTOMER_FIELDS, "custom_site_group", "custom_service_area", "email_account")


@dataclass
class _WriteIntent:
    document: Document | None
    ticket: str
    expected_revision: int
    actor: str
    values: dict
    consumed: bool = False


_write_intent = ContextVar("telectro_correspondence_write", default=None)


def _denied():
    raise frappe.PermissionError("Correspondence history is private and server-controlled.")


def _canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _read_values(doc, fields):
    values = {field: doc.get(field) for field in fields}
    if fields == _RELATIONSHIP_FIELDS:
        # Helpdesk's autoincrement Link is normalized to an int by Frappe.
        values["ticket"] = str(values["ticket"] or "")
        values["recipient_email"] = values["recipient_email"] or ""
        values["represented_contact"] = values["represented_contact"] or ""
    elif values["before_state"] is None:
        values["before_state"] = ""
    return values


@contextmanager
def _authorize_write(doc, *, ticket, expected_revision, actor, values):
    intent = _WriteIntent(doc, ticket, expected_revision, actor, values.copy())
    token = _write_intent.set(intent)
    try:
        yield
        if not intent.consumed:
            _denied()
    finally:
        intent.document = None
        _write_intent.reset(token)


def _consume_write(doc, *, inserting):
    intent = _write_intent.get()
    if (
        intent is None or intent.document is not doc or intent.consumed
        or frappe.session.user != intent.actor or doc.revision != intent.expected_revision + 1
    ):
        _denied()

    if doc.doctype == RELATIONSHIP:
        if (
            inserting != (intent.expected_revision == 0)
            or intent.values["ticket"] != intent.ticket
            or _read_values(doc, _RELATIONSHIP_FIELDS) != intent.values
        ):
            _denied()
        _validate_state(intent.values)
        if not inserting:
            previous = frappe.db.get_value(
                RELATIONSHIP, doc.name, ["ticket", "revision", "channel"], as_dict=True, for_update=True,
            )
            if (
                not previous or str(previous.ticket) != intent.ticket
                or previous.revision != intent.expected_revision or previous.channel != doc.channel
            ):
                _denied()
    elif doc.doctype == AUDIT:
        if not inserting or doc.actor != intent.actor or _read_values(doc, _AUDIT_FIELDS) != intent.values:
            _denied()
        after = json.loads(doc.after_state)
        _validate_state(after["relationship"])
        if (
            after["relationship"]["ticket"] != intent.ticket
            or after["relationship"]["revision"] != doc.revision
            or bool(doc.before_state) != bool(intent.expected_revision)
        ):
            _denied()
        if doc.before_state:
            before = json.loads(doc.before_state)
            _validate_state(before["relationship"])
            if (
                before["relationship"]["ticket"] != intent.ticket
                or before["relationship"]["revision"] != intent.expected_revision
            ):
                _denied()
    else:
        _denied()
    intent.consumed = True


class PrivateCorrespondenceDocument(Document):
    """Require one-use authorization at the ORM write and reject other mutations."""

    def db_insert(self, *args, **kwargs):
        _consume_write(self, inserting=True)
        return super().db_insert(*args, **kwargs)

    def db_update(self):
        _consume_write(self, inserting=False)
        return super().db_update()

    def before_change(self):
        _denied()

    def before_rename(self, *args, **kwargs):
        _denied()

    def on_trash(self):
        _denied()


def prevent_private_share(doc, method=None):
    if doc.share_doctype in (RELATIONSHIP, AUDIT):
        _denied()


def _protect_ticket_history(*names):
    if not frappe.db.table_exists(RELATIONSHIP):
        return
    tickets = []
    for name in sorted({str(name) for name in names if name}):
        if frappe.db.get_value("HD Ticket", name, "name", for_update=True) is not None:
            tickets.append(name)
    for name in tickets:
        if frappe.db.get_value(RELATIONSHIP, {"ticket": name}, "name", for_update=True):
            _denied()


def prevent_ticket_deletion(doc, method=None):
    _protect_ticket_history(doc.name)


def prevent_ticket_rename(doc, method, old, new, merge=False):
    _protect_ticket_history(old, new)


def _validate_state(state):
    channel = state["channel"]
    email, contact = state["recipient_email"], state["represented_contact"]
    revision, invalidated = state["revision"], state["is_invalidated"]
    if (
        channel not in ("Email", "Portal")
        or type(revision) is not int or revision < 1
        or type(invalidated) is not int or invalidated not in (0, 1)
        or bool(email) != bool(contact)
        or (email and (channel != "Email" or invalidated))
        or (email and not is_single_address(email))
        or (contact and (len(contact) > 140 or contact.strip() != contact))
    ):
        raise frappe.ValidationError("Invalid correspondence relationship state.")


def _ticket_context(ticket):
    # email_account is observed Ticket route evidence. It is not a shared policy generation.
    return {field: ticket.get(field) or "" for field in _CONTEXT_FIELDS}


def _locked_ticket_context(ticket):
    return frappe.db.get_value(
        "HD Ticket", ticket, [*_CONTEXT_FIELDS, "subject", "description"],
        as_dict=True, for_update=True, order_by=None,
    )


def _protect_customer_history(ticket, persisted, proposed, relationship):
    old = _ticket_context(persisted)
    if all(old[field] == proposed[field] for field in _CUSTOMER_FIELDS):
        return

    if any(old[field] and old[field] != proposed[field] for field in _CUSTOMER_FIELDS):
        raise frappe.PermissionError("Customer ownership cannot be transferred on an existing Ticket.")

    if old["customer"]:
        # Filling in the ERP identity of the same HD Customer leaves the
        # Customer-portal ownership and historical audience intact.
        bridge = frappe.db.get_value("HD Customer", old["customer"], "custom_erp_customer")
        if bridge and bridge == proposed["custom_customer"]:
            return
        raise frappe.PermissionError("The ERP Customer must match the Ticket's existing HD Customer.")

    # Do not widen the audience for historical Ticket content. Both the
    # Portal and ordinary intake can set initial ownership on insertion.
    if relationship or persisted.subject or persisted.description or any(
        frappe.db.get_value(
            doctype, {type_field: "HD Ticket", name_field: ticket}, "name",
            for_update=True, order_by=None,
        )
        for doctype, type_field, name_field in (
            ("Communication", "reference_doctype", "reference_name"),
            ("File", "attached_to_doctype", "attached_to_name"),
        )
    ):
        raise frappe.PermissionError("Customer ownership cannot be added to a Ticket with correspondence or historical content.")


@contextmanager
def _protect_ticket_context(ticket, values):
    """Keep a validated Ticket write and any resulting invalidation atomic."""
    persisted = _locked_ticket_context(ticket)
    if persisted is None:
        yield
        return
    before = _ticket_context(persisted)
    proposed = {field: (values.get(field) or "") if field in values else value for field, value in before.items()}
    if before == proposed:
        yield
        return

    relationship = _locked_relationship(ticket)
    _protect_customer_history(ticket, persisted, proposed, relationship)
    with _atomic_writes():
        yield
        current = _ticket_context(_locked_ticket_context(ticket))
        if current != proposed:
            _protect_customer_history(ticket, persisted, current, relationship)
        if relationship and current != before:
            _transition_locked(
                str(ticket), relationship, current, relationship.revision, "invalidate", previous_context=before,
            )


def _locked_relationship(ticket):
    name = frappe.db.get_value(RELATIONSHIP, {"ticket": ticket}, "name", for_update=True)
    return frappe.get_doc(RELATIONSHIP, name, for_update=True) if name else None


def _previous_snapshot(doc, state):
    payload = frappe.db.get_value(
        AUDIT, {"correspondence": doc.name, "revision": doc.revision}, "after_state", for_update=True,
    )
    if not payload or json.loads(payload)["relationship"] != state:
        raise frappe.ValidationError("Current correspondence audit evidence is unavailable.")
    return payload


def _desired_state(current, operation, *, ticket, channel, email, contact):
    if operation == "establish":
        if current is None:
            return {
                "ticket": ticket, "channel": channel, "recipient_email": "", "represented_contact": "",
                "revision": 1, "is_invalidated": 0,
            }
        if not current["is_invalidated"] and current["channel"] == channel:
            return current.copy()
    elif current is not None:
        desired = current.copy()
        if operation == "invalidate":
            desired.update(is_invalidated=1, recipient_email="", represented_contact="")
            return desired
        if operation == "reestablish" and current["is_invalidated"]:
            desired["is_invalidated"] = 0
            return desired
        if operation == "set_recipient" and current["channel"] == "Email" and not current["is_invalidated"]:
            desired.update(recipient_email=email, represented_contact=contact)
            return desired
    raise frappe.ValidationError("Invalid correspondence transition.")


@contextmanager
def _atomic_writes():
    key = f"correspondence_{uuid4().hex}"
    frappe.db.savepoint(key)
    try:
        yield
    except frappe.QueryDeadlockError:
        # InnoDB can discard the transaction (including the savepoint) on deadlock.
        frappe.db.rollback()
        raise
    except BaseException:
        frappe.db.rollback(save_point=key)
        frappe.db.release_savepoint(key)
        raise
    else:
        frappe.db.release_savepoint(key)


def _write(doc, *, ticket, expected_revision, actor, values):
    doc.flags.notify_update = False
    with _authorize_write(doc, ticket=ticket, expected_revision=expected_revision, actor=actor, values=values):
        doc.save(ignore_permissions=True)


def _transition(ticket, expected_revision, operation, *, channel=None, email="", contact=""):
    """Persist one transition. The caller owns the transaction and any Ticket mutation."""
    actor = frappe.session.user
    if not actor or actor == "Guest":
        _denied()
    if type(expected_revision) is not int or expected_revision < 0:
        raise frappe.ValidationError("Expected correspondence revision must be a non-negative integer.")

    parent = frappe.get_doc("HD Ticket", ticket, for_update=True)
    ticket = str(parent.name)
    doc = _locked_relationship(ticket)
    return _transition_locked(
        ticket, doc, _ticket_context(parent), expected_revision, operation, channel=channel, email=email, contact=contact,
    )


def _transition_locked(ticket, doc, context, expected_revision, operation, *,
                       channel=None, email="", contact="", previous_context=None):
    actor = frappe.session.user
    if not actor or actor == "Guest":
        _denied()
    current = _read_values(doc, _RELATIONSHIP_FIELDS) if doc else None
    if (current["revision"] if current else 0) != expected_revision:
        raise frappe.ValidationError("Stale correspondence revision.")

    desired = _desired_state(current, operation, ticket=ticket, channel=channel, email=email, contact=contact)
    before = _previous_snapshot(doc, current) if doc else ""
    audited_context = json.loads(before)["ticket_context"] if before else None
    if previous_context is not None and audited_context != previous_context:
        raise frappe.ValidationError("The Ticket context does not match its latest correspondence audit.")
    context_changed = audited_context is not None and audited_context != context
    if context_changed and operation not in ("invalidate", "reestablish"):
        raise frappe.ValidationError("Correspondence must be invalidated after a material Ticket change.")
    if desired == current and not context_changed:
        return doc

    desired["revision"] = expected_revision + 1
    _validate_state(desired)
    after = _canonical_json({"relationship": desired, "ticket_context": context})
    with _atomic_writes():
        if doc is None:
            doc = frappe.new_doc(RELATIONSHIP)
        doc.update(desired)
        _write(doc, ticket=ticket, expected_revision=expected_revision, actor=actor, values=desired)

        values = {
            "correspondence": doc.name, "revision": desired["revision"],
            "actor": actor, "recorded_at": now_datetime(), "before_state": before, "after_state": after,
        }
        audit = frappe.get_doc({"doctype": AUDIT, **values})
        _write(audit, ticket=ticket, expected_revision=expected_revision, actor=actor, values=values)
    return doc


def _establish(ticket, channel, *, expected_revision=0):
    return _transition(ticket, expected_revision, "establish", channel=channel)


def _set_recipient(ticket, email, contact, *, expected_revision):
    if not isinstance(email, str) or not isinstance(contact, str):
        raise frappe.ValidationError("A recipient address and represented Contact are required.")
    email, contact = email.strip(), contact.strip()
    if not is_single_address(email) or not contact or len(contact) > 140 or not frappe.db.exists("Contact", contact):
        raise frappe.ValidationError("A valid recipient address and represented Contact are required.")
    return _transition(ticket, expected_revision, "set_recipient", email=email, contact=contact)


def _invalidate(ticket, *, expected_revision):
    return _transition(ticket, expected_revision, "invalidate")


def _reestablish(ticket, *, expected_revision):
    return _transition(ticket, expected_revision, "reestablish")
