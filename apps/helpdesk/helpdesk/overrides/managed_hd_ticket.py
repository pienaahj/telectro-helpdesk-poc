"""Keep the upstream HD Ticket lifecycle for managed email promotion."""

from contextlib import nullcontext
from contextvars import ContextVar
from functools import partial

import frappe
from helpdesk.helpdesk.doctype.hd_ticket.hd_ticket import HDTicket


_portal_intake_document = ContextVar("telectro_portal_ticket_after_insert", default=None)

class ManagedHDTicket(HDTicket):
    def _save(self, *args, **kwargs):
        from telephony.managed_ticket_classification import _native_classification_save

        with _native_classification_save(self):
            return super()._save(*args, **kwargs)

    def db_update(self):
        from telephony.task_notification_email_authority import retire_open_episode
        from telephony.ticket_correspondence import _protect_ticket_context
        from telephony.ticket_reopening_evidence import capture_resolution_write

        if self.is_new() or not self.name:
            return super().db_update()
        # Native save calls db_update after all validation and before its
        # post-save callbacks. Read the exact representation written by Frappe.
        values = self.get_valid_dict(convert_dates_to_str=True, ignore_virtual=True)
        with (
            _protect_ticket_context(self.name, values),
            capture_resolution_write(self.name, values),
            retire_open_episode(self.name, values),
        ):
            return super().db_update()

    def db_set(self, fieldname, value=None, update_modified=True, notify=False, commit=False):
        from telephony.initial_portal_arrival import ARRIVAL_ROUTE_FIELDS
        from telephony.task_notification_email_authority import leaves_open_status, retire_open_episode
        from telephony.ticket_correspondence import _CONTEXT_FIELDS, _protect_ticket_context

        values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
        if self.name and values.get("status") == "Resolved":
            from telephony.ticket_reopening_evidence import reject_direct_portal_resolution

            reject_direct_portal_resolution(self.name, values)
        material = any(field in values for field in _CONTEXT_FIELDS)
        route = any(field in values for field in ARRIVAL_ROUTE_FIELDS)
        if not self.name or not (material or route or leaves_open_status(values)):
            return super().db_set(fieldname, value, update_modified, notify, commit)
        if material and commit:
            raise frappe.ValidationError("Material Ticket updates require a caller-owned transaction.")
        context = _protect_ticket_context(self.name, values) if material else nullcontext()
        with context, retire_open_episode(self.name, values):
            result = super().db_set(fieldname, value, update_modified, notify, commit=False)
        if commit:
            frappe.db.commit()
        return result

    def check_if_latest(self):
        from telephony.managed_ticket_classification import (
            _prepare_native_classification,
            _recheck_native_classification,
        )

        _prepare_native_classification(self)
        result = super().check_if_latest()
        _recheck_native_classification(self)
        return result

    def _has_portal_provenance(self):
        from telephony.customer_communication_privacy import portal_ticket_reference

        return bool(portal_ticket_reference("HD Ticket", self.name))

    def after_insert(self):
        if not self._has_portal_provenance():
            return super().after_insert()
        token = _portal_intake_document.set(self)
        try:
            return super().after_insert()
        finally:
            _portal_intake_document.reset(token)

    @frappe.whitelist()
    def reply_via_agent(self, message, to=None, cc=None, bcc=None, attachments=None):
        if self._has_portal_provenance():
            frappe.throw("Use Customer Update or Customer Resolution for this Portal Ticket.", frappe.PermissionError)
        return super().reply_via_agent(message, to=to, cc=cc, bcc=bcc, attachments=attachments or [])

    @frappe.whitelist()
    def create_communication_via_contact(self, message, attachments=None, new_ticket=False):
        from telephony.customer_communication_privacy import portal_initial_communication_scope
        from telephony.managed_ticket_promotion import inserting_managed_ticket

        if new_ticket and inserting_managed_ticket(self):
            return
        if self._has_portal_provenance():
            if not new_ticket or _portal_intake_document.get() is not self:
                frappe.throw("Native replies are unavailable for this Portal Ticket.", frappe.PermissionError)
            with portal_initial_communication_scope(self.name):
                return super().create_communication_via_contact(message, attachments or [], new_ticket=True)
        return super().create_communication_via_contact(message, attachments or [], new_ticket=new_ticket)

    @property
    def ticket_reopen_status(self):
        from telephony.customer_ticket_followup import active_followup

        if active_followup(self):
            return "Open"
        return super().ticket_reopen_status

    def send_reply_email_to_agent(self):
        from telephony.customer_ticket_followup import active_followup

        if not active_followup(self):
            return super().send_reply_email_to_agent()

    def notify_agent(self, agent, notification_type="Assignment"):
        from telephony.customer_ticket_followup import active_followup

        if notification_type == "Reaction" and active_followup(self):
            # The captured follow-up raises one alert for current recipients.
            return
        return super().notify_agent(agent, notification_type)

    def run_notifications(self, method):
        if self._has_portal_provenance() and not self.flags.portal_notifications_filtered:
            # Native Notification.send_an_email creates a Communication and
            # sends mail for the Ticket. Preserve its non-email channels.
            self.flags.notifications = frappe.get_all(
                "Notification",
                filters={"enabled": 1, "document_type": self.doctype, "channel": ("!=", "Email")},
                fields=["name", "event", "method"],
            )
            self.flags.portal_notifications_filtered = True
        return super().run_notifications(method)

    def on_communication_update(self, communication):
        from telephony.customer_communication_privacy import is_controlled_customer_publication
        from telephony.customer_ticket_followup import is_followup_communication
        from telephony.telectro_assign_sync import TERMINAL_TICKET_STATUSES

        if is_followup_communication(communication):
            # Native follow-up already saved Open before creating this message.
            # Avoid a second save that can substitute the SLA's default status.
            return
        if is_controlled_customer_publication(communication, self.name):
            status, first_responded_on = frappe.db.get_value(
                "HD Ticket", self.name, ["status", "first_responded_on"], for_update=True,
            )
            if status in TERMINAL_TICKET_STATUSES:
                # The publication may record first response. A full native save
                # could also apply outgoing status or description automation.
                if not first_responded_on:
                    self.db_set("first_responded_on", frappe.utils.now_datetime())
                return
        if (
            self._has_portal_provenance()
            and communication.sent_or_received == "Sent"
            and communication.communication_medium == "Other"
            and communication.custom_telectro_audience == "Customer"
        ):
            # Native outgoing callbacks can overwrite the status and fill the
            # Ticket description from the message. Only record first response.
            if not self.first_responded_on:
                self.first_responded_on = frappe.utils.now_datetime()
                self.save()
            return
        return super().on_communication_update(communication)

    def handle_email_feedback(self):
        if not self._has_portal_provenance():
            return super().handle_email_feedback()

    def send_acknowledgement_email(self):
        from telephony.managed_ticket_promotion import inserting_managed_ticket

        if not self._has_portal_provenance() and not inserting_managed_ticket(self):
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
