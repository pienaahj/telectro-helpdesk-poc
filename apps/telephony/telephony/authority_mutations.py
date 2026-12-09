"""Generation writers at the native document and authenticated REST boundaries."""

import json
from contextlib import contextmanager
from contextvars import ContextVar

import frappe
from erpnext.assets.doctype.location.location import Location
from erpnext.selling.doctype.customer.customer import Customer
from frappe.contacts.doctype.contact.contact import Contact
from frappe.utils import cint
from helpdesk.helpdesk.doctype.hd_customer.hd_customer import HDCustomer
from werkzeug.exceptions import HTTPException

from telephony import authority_state as state
from telephony.email01_parser import normalized_text
from telephony.email02_clarification import is_single_address
from telephony.email_authority import DISCLOSURE, REPRESENTATION, RULE, _FIELDS
from telephony.managed_imap_capture import valid_scope


CUSTOMER = "Customer Policy"
PARTICIPANT = "Participant Address"
ROUTE = "Route Identity"
_DOCTYPES = {RULE, "Contact", "Customer", "HD Customer", "Location", "Email Account"}
_geometry_update = ContextVar("ucc_location_geometry_update", default=False)


def _value(doc, field):
    return (doc.get(field) or "") if doc else ""


def _addresses(contact):
    if not contact:
        return set()
    return {address for address in [contact.email_id, *(row.email_id for row in contact.email_ids)]
            if is_single_address(address)}


def _links(contact):
    return {(row.link_doctype, row.link_name) for row in contact.links
            if row.link_doctype in ("Customer", "HD Customer")} if contact else set()


def _represented_addresses(contacts):
    if not contacts:
        return set()
    return set(frappe.db.get_values(
        RULE, {"contact": ("in", tuple(contacts)), "purpose": ("in", REPRESENTATION)},
        "address", pluck=True, for_update=True, wait=False, order_by=None,
    ))


def _participant_scopes(addresses):
    return {(PARTICIPANT, address) for address in addresses if is_single_address(address)}


def _contact_scopes(before, after):
    old, new = _addresses(before), _addresses(after)
    changed = old ^ new
    if not before or not after or _links(before) != _links(after):
        changed |= old | new | _represented_addresses({(before or after).name})
    return _participant_scopes(changed)


def _bridge_scopes(before, after):
    old, new = _value(before, "custom_erp_customer"), _value(after, "custom_erp_customer")
    if old == new:
        return set()

    # A second HD Customer can make the existing bridge ambiguous. Include both
    # kinds of links and use the same database comparisons as the bridge lookup.
    customers = tuple({key for key in (old, new) if key})
    bridges = set(frappe.db.get_values(
        "HD Customer", {"custom_erp_customer": ("in", customers)}, "name",
        pluck=True, for_update=True, wait=False, order_by=None,
    ))
    bridges.add((before or after).name)
    contacts = frappe.db.sql("""
        SELECT link.parent
        FROM `tabDynamic Link` link
        WHERE link.parenttype = 'Contact' AND link.parentfield = 'links'
          AND (
            (link.link_doctype = 'Customer' AND link.link_name IN %(customers)s)
            OR (link.link_doctype = 'HD Customer' AND link.link_name IN %(bridges)s)
          )
        FOR UPDATE NOWAIT
    """, {"customers": customers, "bridges": tuple(bridges)}, pluck=True)
    if not contacts:
        return set()

    addresses = _represented_addresses(set(contacts))
    for doctype, filters in (
        ("Contact", {"name": ("in", contacts)}),
        ("Contact Email", {"parent": ("in", contacts), "parenttype": "Contact", "parentfield": "email_ids"}),
    ):
        addresses.update(frappe.db.get_values(
            doctype, filters, "email_id", pluck=True, for_update=True, wait=False, order_by=None,
        ))
    return _participant_scopes(addresses)


def _rule_scopes(before, after):
    if before and after and all(_value(before, field) == _value(after, field) for field in _FIELDS):
        return set()
    scopes = set()
    for rule in (before, after):
        if rule and rule.purpose not in REPRESENTATION and rule.customer:
            scopes.add((CUSTOMER, rule.customer))
        if rule and rule.purpose in (*REPRESENTATION, DISCLOSURE):
            scopes.update(_participant_scopes({rule.address}))
    return scopes


def _campus(doc):
    if not doc or not doc.custom_customer or not cint(doc.is_group):
        return None
    # The reader's parent filter uses the Location column's SQL collation.
    campus = frappe.db.get_value(
        "Location", doc.parent_location, "name",
        for_update=True, wait=False,
    ) if doc.parent_location else None
    pilot = frappe.db.get_value("Location", "Pilot Sites", "name", for_update=True, wait=False)
    if not pilot or campus != pilot:
        return None
    customer = frappe.db.get_value("Customer", doc.custom_customer, "name", for_update=True, wait=False)
    return (customer, doc.name, normalized_text(doc.location_name or doc.name)) if customer else None


def _campus_scopes(before, after):
    old, new = _campus(before), _campus(after)
    if old == new:
        return set()
    return {(CUSTOMER, campus[0]) for campus in (old, new) if campus}


def _customer_scopes(before, after):
    old = (_value(before, "custom_default_campus"), normalized_text(_value(before, "customer_name")))
    new = (_value(after, "custom_default_campus"), normalized_text(_value(after, "customer_name")))
    return {(CUSTOMER, (before or after).name)} if old != new else set()


def _route_key(account, folder):
    return json.dumps([account, folder], ensure_ascii=False, separators=(",", ":"))


def _routes(account):
    if not account or not account.use_imap or account.service == "Frappe Mail":
        return {}
    identity = (
        (account.email_id or "").strip(),
        (account.host or "").strip().rstrip(".").casefold(),
        (account.username or "").strip(),
        account.incoming_port, bool(account.use_ssl), bool(account.use_starttls),
        bool(account.enable_incoming), account.auth_method,
        (account.connected_app, account.connected_user, bool(account.backend_app_flow))
        if account.auth_method == "OAuth" else None,
    )
    folders = [row.folder_name for row in account.imap_folder if row.folder_name]
    return {
        _route_key(account.name, row.folder_name): (
            identity, folders.count(row.folder_name),
            sum(folder.upper() == "INBOX" for folder in folders) if row.folder_name.upper() == "INBOX" else 0,
        )
        for row in account.imap_folder
        if row.append_to == "HD Ticket" and valid_scope(account.name, row.folder_name) and row.folder_name.isascii()
    }


def _route_scopes(before, after):
    old, new = _routes(before), _routes(after)
    return {(ROUTE, key) for key in old.keys() | new.keys() if old.get(key) != new.get(key)}


_SCOPE_CHANGES = {
    RULE: _rule_scopes, "Contact": _contact_scopes, "HD Customer": _bridge_scopes,
    "Location": _campus_scopes, "Customer": _customer_scopes, "Email Account": _route_scopes,
}


class AuthorityMutationDocument:
    """Run native saves and their generation writes in the same transaction."""

    def _authority_write_root(self):
        # Frappe's server-side User job can create or update a Contact while
        # carrying the Guest actor. Native document permissions still apply.
        return state._authority_root(guest_contact_write=self.doctype == "Contact")

    def insert(self, *args, **kwargs):
        with self._authority_write_root(), state._authority_savepoint():
            result = super().insert(*args, **kwargs)
            if result is not None and not self.is_new():
                current = frappe.get_doc(self.doctype, self.name, for_update=True)
                state._record_material_mutation(_SCOPE_CHANGES[self.doctype](None, current))
            return result

    def _save(self, *args, **kwargs):
        if self.is_new() or not self.name:
            return super()._save(*args, **kwargs)
        with self._authority_write_root(), state._authority_savepoint():
            previous = frappe.get_doc(self.doctype, self.name, for_update=True)
            result = super()._save(*args, **kwargs)
            if result is not None:
                current = frappe.get_doc(self.doctype, self.name, for_update=True)
                state._record_material_mutation(_SCOPE_CHANGES[self.doctype](previous, current))
            return result

    def delete(self, *args, **kwargs):
        with state._authority_root(), state._authority_savepoint():
            return super().delete(*args, **kwargs)


class AuthorityContact(AuthorityMutationDocument, Contact):
    pass


class AuthorityCustomer(AuthorityMutationDocument, Customer):
    pass


class AuthorityHDCustomer(AuthorityMutationDocument, HDCustomer):
    pass


@contextmanager
def _location_geometry():
    token = _geometry_update.set(True)
    try:
        yield
    finally:
        _geometry_update.reset(token)


class AuthorityLocation(AuthorityMutationDocument, Location):
    def update_ancestor_location_features(self):
        with _location_geometry():
            return super().update_ancestor_location_features()

    def remove_ancestor_location_features(self):
        with _location_geometry():
            return super().remove_ancestor_location_features()

    def db_set(self, fieldname, value=None, update_modified=True, notify=False, commit=False):
        # The native geometry helpers update ancestors during validate/on_trash.
        # Those updates must stay in the caller's Location transaction.
        if _geometry_update.get() and fieldname in ("location", "area"):
            commit = False
        return super().db_set(fieldname, value, update_modified, notify, commit)


def _request_owns_root():
    entry = getattr(frappe.local, "ucc_rest_authority_root", None)
    return (
        entry is not None and not entry.complete and entry.database is frappe.local.db
        and entry.connection is frappe.local.db._conn and entry.actor == frappe.session.user
    )


def before_authority_delete(doc, method=None):
    # Native server-side frappe.delete_doc() and bulk jobs can bypass the
    # controlled entry points. Never acquire the root after their native lock.
    if state._active_root.get() is None and not _request_owns_root():
        return
    with state._authority_root():
        current = frappe.get_doc(doc.doctype, doc.name, for_update=True)
        doc.flags.ucc_deleted_scopes = _SCOPE_CHANGES[doc.doctype](current, None)


def after_authority_delete(doc, method=None):
    scopes = doc.flags.get("ucc_deleted_scopes")
    if scopes:
        with state._authority_root():
            state._record_material_mutation(scopes)


@frappe.whitelist(methods=["DELETE", "POST"])
def delete(doctype, name):
    from frappe.client import delete as native_delete

    if doctype in _DOCTYPES:
        with state._authority_root(), state._authority_savepoint():
            return native_delete(doctype, name)
    return native_delete(doctype, name)


@frappe.whitelist(methods=["POST", "DELETE"])
def delete_items():
    from frappe.desk.reportview import delete_items as native_delete_items

    doctype = frappe.form_dict.get("doctype")
    if doctype not in _DOCTYPES:
        return native_delete_items()
    items = sorted(json.loads(frappe.form_dict.get("items")), reverse=True)
    if len(items) > 10:
        return frappe.enqueue(delete_authority_items, doctype=doctype, items=items)
    return delete_authority_items(doctype, items)


def delete_authority_items(doctype, items):
    from frappe.desk.reportview import delete_bulk

    if doctype not in _DOCTYPES:
        return delete_bulk(doctype, items)
    failed = []
    for index, name in enumerate(items, start=1):
        try:
            with state._authority_root(), state._authority_savepoint():
                frappe.delete_doc(doctype, name)
                if len(items) >= 5:
                    frappe.publish_realtime(
                        "progress", dict(progress=[index, len(items)], title=frappe._("Deleting {0}").format(doctype)),
                        user=frappe.session.user, after_commit=True,
                    )
            frappe.db.commit()
        except (state.AuthorityRootBusy, frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            frappe.db.rollback()
            raise
        except Exception:
            frappe.db.rollback()
            failed.append(name)
    if failed:
        frappe.msgprint(
            frappe._("Failed to delete {0} documents: {1}").format(doctype, ", ".join(failed)),
            realtime=True, title=frappe._("Bulk Operation Failed"),
        )
    else:
        frappe.msgprint(
            frappe._("Deleted all documents successfully"), realtime=True, title=frappe._("Bulk Operation Successful"),
        )


def lock_rest_authority_write():
    """Run after API-key/session authentication, before native REST locks."""
    from frappe.api import API_URL_MAP, v1, v2

    request = frappe.request
    if (
        not request or not request.path.startswith("/api/") or frappe.form_dict.get("cmd")
        or request.method not in {"PUT", "PATCH", "DELETE"} or frappe.session.user == "Guest"
    ):
        return
    try:
        endpoint, values = API_URL_MAP.bind_to_environ(request.environ).match()
    except HTTPException:
        return
    if (
        endpoint in (v1.update_doc, v2.update_doc, v1.delete_doc, v2.delete_doc)
        and values.get("doctype") in _DOCTYPES
    ):
        with state._authority_root():
            frappe.local.ucc_rest_authority_root = state._require_root()
