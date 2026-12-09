"""Generation writers at the native document and authenticated REST boundaries."""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

import frappe
from erpnext.assets.doctype.location.location import Location
from erpnext.selling.doctype.customer.customer import Customer
from frappe.contacts.doctype.contact.contact import Contact
from frappe.utils import cint, sbool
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
_RENAME_DOCTYPES = frozenset(("Contact", "Customer", "HD Customer", "Location"))
_lifecycle_operation = ContextVar("ucc_lifecycle_operation", default=None)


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


def _participant_scopes_for_contacts(contacts):
    contacts = {contact for contact in contacts if contact}
    if not contacts:
        return set()
    addresses = _represented_addresses(contacts)
    for doctype, filters in (
        ("Contact", {"name": ("in", tuple(contacts))}),
        ("Contact Email", {
            "parent": ("in", tuple(contacts)),
            "parenttype": "Contact",
            "parentfield": "email_ids",
        }),
    ):
        addresses.update(frappe.db.get_values(
            doctype, filters, "email_id", pluck=True, for_update=True, wait=False, order_by=None,
        ))
    return _participant_scopes(addresses)


def _contacts_for_bridge(customers=(), bridges=()):
    customers = tuple(key for key in customers if key)
    bridges = tuple(key for key in bridges if key)
    clauses, params = [], {}
    if customers:
        clauses.append("(link.link_doctype = 'Customer' AND link.link_name IN %(customers)s)")
        params["customers"] = customers
    if bridges:
        clauses.append("(link.link_doctype = 'HD Customer' AND link.link_name IN %(bridges)s)")
        params["bridges"] = bridges
    if not clauses:
        return set()
    return set(frappe.db.sql(f"""
        SELECT link.parent
        FROM `tabDynamic Link` link
        WHERE link.parenttype = 'Contact' AND link.parentfield = 'links'
          AND ({' OR '.join(clauses)})
        FOR UPDATE NOWAIT
    """, params, pluck=True))


def _customer_participant_scopes(customer):
    if not customer:
        return set()
    bridges = frappe.db.get_values(
        "HD Customer", {"custom_erp_customer": customer}, "name",
        pluck=True, for_update=True, wait=False, order_by=None,
    )
    return _participant_scopes_for_contacts(
        _contacts_for_bridge(customers=(customer,), bridges=bridges)
    )


def _hd_customer_participant_scopes(hd_customer):
    if not hd_customer:
        return set()
    erp_customer = frappe.db.get_value(
        "HD Customer", hd_customer, "custom_erp_customer", for_update=True, wait=False,
    )
    return _participant_scopes_for_contacts(_contacts_for_bridge(
        customers=(erp_customer,) if erp_customer else (),
        bridges=(hd_customer,),
    ))


def _lifecycle_scopes(doctype, before, after):
    if doctype == "Contact":
        addresses = _addresses(before) | _addresses(after)
        represented = _represented_addresses({
            doc.name for doc in (before, after) if doc is not None
        })
        return _participant_scopes(addresses) | _participant_scopes(represented)
    scopes = set()
    if doctype == "Customer":
        for doc in (before, after):
            if doc:
                scopes.add((CUSTOMER, doc.name))
                scopes.update(_customer_participant_scopes(doc.name))
    elif doctype == "HD Customer":
        for doc in (before, after):
            if doc:
                scopes.update(_hd_customer_participant_scopes(doc.name))
    elif doctype == "Location":
        scopes.update(_campus_scopes(before, None))
        scopes.update(_campus_scopes(None, after))
    return scopes


@dataclass
class _Lifecycle:
    action: str
    doctype: str
    source: str
    target: str | None
    root: state._RootScope
    rename_started: bool = False
    rename_finished: bool = False
    ended: bool = False
    cascading_contacts: bool = False
    parent: "_Lifecycle | None" = None
    affected_scopes: set = field(default_factory=set)

    @property
    def identity(self):
        return self.action, self.doctype, self.source, self.target


def _reject_lifecycle():
    raise frappe.PermissionError("Use a controlled entry point for this authority-sensitive lifecycle operation.")


def _request_lifecycle():
    entry = getattr(frappe.local, "ucc_rest_authority", None)
    if entry and entry[0] is getattr(frappe.local, "request", None):
        return entry[1]
    return None


def _require_lifecycle(operation, action, doctype, source, target=None):
    if operation is None or operation.identity != (action, doctype, source, target):
        _reject_lifecycle()
    if operation.ended:
        raise state.AuthorityScopeExpired("The lifecycle operation has ended.")
    if operation.root is not state._require_root():
        _reject_lifecycle()
    return operation


def _lifecycle_root(action, doctype, source, target=None):
    entry = _request_lifecycle()
    if entry:
        if entry.ended:
            raise state.AuthorityScopeExpired("The REST lifecycle operation has ended.")
        if entry.identity != (action, doctype, source, target):
            _reject_lifecycle()
        return state._resume_request_root(entry.root)
    return state._authority_root()


@contextmanager
def _bind_lifecycle(operation, *, finish=True):
    token = _lifecycle_operation.set(operation)
    try:
        yield operation
    finally:
        if finish:
            operation.ended = True
        _lifecycle_operation.reset(token)


def _end_rest_operation(entry):
    entry.ended = True
    entry.root.retained = False


@contextmanager
def _rest_operation_root(action, doctype, source, target=None):
    entry = _request_lifecycle()
    try:
        with _lifecycle_root(action, doctype, source, target):
            yield
    finally:
        if entry:
            _end_rest_operation(entry)


def _reject_merge(merge):
    if sbool(merge):
        raise frappe.ValidationError("Merging authority-sensitive records is not supported.")


def _check_lifecycle_references(doc, target=None):
    names = (doc.name, target) if target else (doc.name,)
    if doc.doctype == "Contact":
        if frappe.db.get_value(
            RULE, {"contact": ("in", names), "purpose": ("in", (*REPRESENTATION, DISCLOSURE))},
            "name", for_update=True, wait=False, order_by=None,
        ):
            raise frappe.LinkExistsError(
                "Resolve the Contact's Shared Sender, Delegate and Disclosure rules through authority-rule administration first."
            )
        return

    references = []
    if doc.doctype == "Customer":
        references.append({"custom_customer": ("in", names)})
        bridges = frappe.db.get_values(
            "HD Customer", {"custom_erp_customer": ("in", names)}, "name",
            pluck=True, for_update=True, wait=False, order_by=None,
        )
        if bridges:
            references.append({"customer": ("in", bridges)})
    elif doc.doctype == "HD Customer":
        references.append({"customer": ("in", names)})
    elif doc.doctype == "Location":
        references.append({"custom_site_group": ("in", names)})
    for filters in references:
        if frappe.db.get_value("HD Ticket", filters, "name", for_update=True, wait=False, order_by=None):
            raise frappe.LinkExistsError("This record is still referenced by Helpdesk Ticket context.")


def before_authority_rename(doc, method, old, new, merge=False):
    _reject_merge(merge)
    operation = _require_lifecycle(_lifecycle_operation.get(), "rename", doc.doctype, old, new)
    if operation.rename_started or doc.name != old:
        _reject_lifecycle()
    operation.rename_started = True


def after_authority_rename(doc, method, old, new, merge=False):
    _reject_merge(merge)
    operation = _require_lifecycle(_lifecycle_operation.get(), "rename", doc.doctype, old, new)
    if not operation.rename_started or operation.rename_finished or doc.name != new:
        _reject_lifecycle()
    operation.rename_finished = True


def _controlled_rename(doctype, old_name, new_name, merge, call):
    _reject_merge(merge)
    if doctype not in _RENAME_DOCTYPES or not isinstance(new_name, str):
        _reject_lifecycle()
    new_name = new_name.strip()
    active = _lifecycle_operation.get()
    if active is not None:
        _require_lifecycle(active, "rename", doctype, old_name, new_name)
        return call(new_name)

    with _rest_operation_root("rename", doctype, old_name, new_name), state._authority_savepoint():
        operation = _Lifecycle("rename", doctype, old_name, new_name, state._require_root())
        with _bind_lifecycle(operation):
            before = frappe.get_doc(doctype, old_name, for_update=True)
            if before.name != old_name:
                _reject_lifecycle()
            before.check_permission("write")
            if old_name != new_name:
                _check_lifecycle_references(before, new_name)
                scopes = _lifecycle_scopes(doctype, before, None)
            result = call(new_name)
            if operation.rename_finished and old_name != new_name:
                after = frappe.get_doc(doctype, new_name, for_update=True)
                scopes.update(_lifecycle_scopes(doctype, None, after))
                state._record_material_mutation(scopes)
            return result


@contextmanager
def _controlled_delete(doctype, name, *, customer_child=False):
    parent = _lifecycle_operation.get()
    if parent is not None:
        if not customer_child or not parent.cascading_contacts:
            _reject_lifecycle()
        _require_lifecycle(parent, "delete", "Customer", parent.source)
        child = frappe.get_doc("Contact", name, for_update=True)
        if child.name != name or len(child.links) != 1 or (
            child.links[0].link_doctype, child.links[0].link_name
        ) != ("Customer", parent.source):
            _reject_lifecycle()

    root_context = state._authority_root() if parent else _lifecycle_root("delete", doctype, name)
    with root_context, state._authority_savepoint():
        operation = _Lifecycle("delete", doctype, name, None, state._require_root(), parent=parent)
        with _bind_lifecycle(operation):
            yield
    if parent:
        parent.affected_scopes.update(operation.affected_scopes)


@contextmanager
def _deletion_hook(doc):
    active = _lifecycle_operation.get()
    if active is not None:
        yield _require_lifecycle(active, "delete", doc.doctype, doc.name)
        return
    entry = _request_lifecycle()
    if entry is None:
        _reject_lifecycle()
    with _lifecycle_root("delete", doc.doctype, doc.name):
        with _bind_lifecycle(entry, finish=False):
            yield _require_lifecycle(entry, "delete", doc.doctype, doc.name)


def after_authority_delete(doc, method=None):
    # A native call that skips on_trash must fail back to its transaction owner.
    with _deletion_hook(doc) as operation:
        try:
            captured = doc.flags.get("ucc_deleted_scopes")
            if not captured or captured[0] is not operation:
                _reject_lifecycle()
            operation.affected_scopes.update(captured[1])
            if operation.parent is None:
                state._record_material_mutation(operation.affected_scopes)
        finally:
            if _request_lifecycle() is operation:
                _end_rest_operation(operation)


_SCOPE_CHANGES = {
    RULE: _rule_scopes, "Contact": _contact_scopes, "HD Customer": _bridge_scopes,
    "Location": _campus_scopes, "Customer": _customer_scopes, "Email Account": _route_scopes,
}


class AuthorityMutationDocument:
    """Run native saves and their generation writes in the same transaction."""

    def _authority_write_root(self):
        # Frappe's server-side User job can create or update a Contact while
        # carrying the Guest actor. Native document permissions still apply.
        if _request_lifecycle() and state._active_root.get() is None:
            return _rest_operation_root("save", self.doctype, self.name)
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
        deferred = None
        with self._authority_write_root(), state._authority_savepoint():
            previous = frappe.get_doc(self.doctype, self.name, for_update=True)
            result = super()._save(*args, **kwargs)
            if result is not None:
                current = frappe.get_doc(self.doctype, self.name, for_update=True)
                scopes = _SCOPE_CHANGES[self.doctype](previous, current)
                parent = _lifecycle_operation.get()
                if self.doctype == "Contact" and parent and parent.cascading_contacts and (
                    ("Customer", parent.source) in _links(previous) - _links(current)
                ):
                    _require_lifecycle(parent, "delete", "Customer", parent.source)
                    deferred = parent
                else:
                    state._record_material_mutation(scopes)
        if deferred:
            deferred.affected_scopes.update(scopes)
        return result

    def _rename(self, name, merge=False, force=False, validate_rename=True):
        if not sbool(validate_rename):
            _reject_lifecycle()

        def native_rename(new_name):
            super(AuthorityMutationDocument, self)._rename(
                new_name, merge=False, force=force, validate_rename=True,
            )
            return self.name

        return _controlled_rename(self.doctype, self.name, name, merge, native_rename)

    def delete(self, *args, **kwargs):
        with _controlled_delete(self.doctype, self.name, customer_child=self.doctype == "Contact"):
            return super().delete(*args, **kwargs)

    def on_trash(self):
        with _deletion_hook(self) as operation:
            try:
                current = frappe.get_doc(self.doctype, self.name, for_update=True)
                _check_lifecycle_references(current)
                self.flags.ucc_deleted_scopes = (operation, _SCOPE_CHANGES[self.doctype](current, None))
                native_on_trash = getattr(super(), "on_trash", None)
                if native_on_trash is not None:
                    operation.cascading_contacts = self.doctype == "Customer"
                    try:
                        return native_on_trash()
                    finally:
                        operation.cascading_contacts = False
            except BaseException:
                if _request_lifecycle() is operation:
                    _end_rest_operation(operation)
                raise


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


@frappe.whitelist(methods=["DELETE", "POST"])
def delete(doctype, name):
    from frappe.client import delete as native_delete

    if doctype in _DOCTYPES:
        with _controlled_delete(doctype, name):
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
            with _controlled_delete(doctype, name):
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
    """Acquire the root before native REST parent/current-document locks."""
    from frappe.api import API_URL_MAP, v1, v2

    request = getattr(frappe.local, "request", None)
    if (
        not request or not request.path.startswith("/api/") or frappe.form_dict.get("cmd")
        or frappe.session.user == "Guest"
    ):
        return
    try:
        endpoint, values = API_URL_MAP.bind_to_environ(request.environ).match()
    except HTTPException:
        return

    doctype, source, target = values.get("doctype"), values.get("name"), None
    if endpoint in (v1.update_doc, v2.update_doc):
        action = "save"
    elif endpoint in (v1.delete_doc, v2.delete_doc):
        action = "delete"
    elif endpoint in (v1.execute_doc_method, v2.execute_doc_method):
        if (values.get("method") or frappe.form_dict.get("run_method")) != "rename":
            return
        action, target = "rename", frappe.form_dict.get("name")
    elif request.path.rstrip("/") == "/api/v2/method/run_doc_method":
        if frappe.form_dict.get("method") != "rename":
            return
        document = frappe.parse_json(frappe.form_dict.get("document"))
        arguments = frappe.parse_json(frappe.form_dict.get("kwargs")) or {}
        if not isinstance(document, dict) or not isinstance(arguments, dict):
            return
        action, doctype, source = "rename", document.get("doctype"), document.get("name")
        target = arguments.get("name")
    else:
        return

    if doctype not in _DOCTYPES:
        return
    if action == "rename" and (
        request.method not in {"POST", "PUT"} or doctype not in _RENAME_DOCTYPES or not isinstance(target, str)
    ):
        _reject_lifecycle()
    with state._authority_root(retain_for_request=True):
        frappe.local.ucc_rest_authority = (
            request, _Lifecycle(action, doctype, source, target.strip() if target else target, state._require_root()),
        )


@frappe.whitelist(methods=["POST", "PUT"])
def rename_doc(doctype, old_name, new_name, merge=False):
    from frappe.client import rename_doc as native_rename

    if doctype not in _DOCTYPES:
        return native_rename(doctype, old_name, new_name, merge=merge)
    return _controlled_rename(
        doctype, old_name, new_name, merge,
        lambda target: native_rename(doctype, old_name, target, merge=False),
    )


@frappe.whitelist()
def update_document_title(*, doctype, docname, title=None, name=None, merge=False, enqueue=False, **kwargs):
    from frappe.model.rename_doc import update_document_title as native_update

    if doctype not in _DOCTYPES:
        return native_update(
            doctype=doctype, docname=docname, title=title, name=name,
            merge=merge, enqueue=enqueue, **kwargs,
        )
    _reject_merge(merge)
    updated_name = kwargs.pop("new_name", None) or name
    if updated_name and updated_name != docname:
        return _controlled_rename(
            doctype, docname, updated_name, False,
            lambda target: native_update(
                doctype=doctype, docname=docname, title=title, name=target,
                merge=False, enqueue=enqueue, **kwargs,
            ),
        )
    return native_update(
        doctype=doctype, docname=docname, title=title, name=updated_name,
        merge=False, enqueue=False, **kwargs,
    )


@frappe.whitelist()
def rename_tool_upload(select_doctype=None, rows=None):
    from erpnext.utilities.doctype.rename_tool.rename_tool import upload as native_upload

    doctype = select_doctype or frappe.form_dict.get("select_doctype")
    if doctype in _DOCTYPES:
        frappe.throw(
            "Bulk rename is restricted for Customer, HD Customer, Location and Contact records.",
            frappe.PermissionError,
        )
    return native_upload(select_doctype=select_doctype, rows=rows)


def rename_authority_doc(doctype, old_name, new_name, merge=False):
    from frappe.model.rename_doc import rename_doc as native_rename

    if doctype not in _DOCTYPES:
        return native_rename(doctype, old_name, new_name, merge=merge)
    return _controlled_rename(
        doctype, old_name, new_name, merge,
        lambda target: native_rename(doctype, old_name, target, merge=False),
    )


def delete_authority_doc(doctype, name, **kwargs):
    if doctype not in _DOCTYPES:
        return frappe.delete_doc(doctype, name, **kwargs)
    if kwargs.get("ignore_on_trash") or kwargs.get("for_reload"):
        _reject_lifecycle()
    with _controlled_delete(doctype, name):
        return frappe.delete_doc(doctype, name, **kwargs)
