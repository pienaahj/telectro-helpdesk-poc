"""Keep the upstream HD Ticket lifecycle for managed email promotion."""

from functools import partial

import frappe
from helpdesk.helpdesk.doctype.hd_ticket.hd_ticket import HDTicket


class ManagedHDTicket(HDTicket):
    def _save(self, *args, **kwargs):
        from telephony.managed_ticket_classification import _native_classification_save

        with _native_classification_save(self):
            return super()._save(*args, **kwargs)

    def db_update(self):
        from telephony.ticket_correspondence import _protect_ticket_context

        if self.is_new() or not self.name:
            return super().db_update()
        # Native save calls db_update after all validation and before its
        # post-save callbacks. Read the exact representation written by Frappe.
        values = self.get_valid_dict(convert_dates_to_str=True, ignore_virtual=True)
        with _protect_ticket_context(self.name, values):
            return super().db_update()

    def db_set(self, fieldname, value=None, update_modified=True, notify=False, commit=False):
        from telephony.ticket_correspondence import _CONTEXT_FIELDS, _protect_ticket_context

        values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
        if not self.name or not any(field in values for field in _CONTEXT_FIELDS):
            return super().db_set(fieldname, value, update_modified, notify, commit)
        if commit:
            raise frappe.ValidationError("Material Ticket updates require a caller-owned transaction.")
        with _protect_ticket_context(self.name, values):
            return super().db_set(fieldname, value, update_modified, notify, commit=False)

    def check_if_latest(self):
        from telephony.managed_ticket_classification import (
            _prepare_native_classification,
            _recheck_native_classification,
        )

        _prepare_native_classification(self)
        result = super().check_if_latest()
        _recheck_native_classification(self)
        return result

    def create_communication_via_contact(self, *args, **kwargs):
        from telephony.managed_ticket_promotion import inserting_managed_ticket

        if not (kwargs.get("new_ticket") and inserting_managed_ticket(self)):
            return super().create_communication_via_contact(*args, **kwargs)

    def send_acknowledgement_email(self):
        from telephony.managed_ticket_promotion import inserting_managed_ticket

        if not inserting_managed_ticket(self):
            return super().send_acknowledgement_email()

    @frappe.whitelist()
    def assign_agent(self, agent):
        from telephony.managed_ticket_promotion import is_managed_ticket

        if is_managed_ticket(self):
            frappe.throw("Use Claim or Controlled Handoff on this managed Ticket.", frappe.PermissionError)
        return super().assign_agent(agent)

    def update_search_index(self):
        from telephony.managed_ticket_promotion import is_managed_ticket

        if is_managed_ticket(self):
            frappe.db.after_commit.add(partial(_index_committed_ticket, self.name))
            return
        return super().update_search_index()


def _index_committed_ticket(name):
    try:
        ticket = frappe.get_doc("HD Ticket", name)
        HDTicket.update_search_index(ticket)
    except Exception:
        # Redis is a projection. Its failure cannot turn a committed receive
        # into a failed delivery. The existing Helpdesk index rebuild can recover it.
        frappe.logger("helpdesk").exception("Could not index promoted Ticket %s", name)
