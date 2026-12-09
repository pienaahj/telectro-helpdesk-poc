frappe.ui.form.on("HD Ticket", {
  refresh(frm) {
    schedule_customer_actions(frm);
  },
  onload_post_render(frm) {
    schedule_customer_actions(frm);
  },
});

function schedule_customer_actions(frm) {
  add_customer_actions(frm);

  setTimeout(() => {
    add_customer_actions(frm);
  }, 300);

  setTimeout(() => {
    add_customer_actions(frm);
  }, 1000);
}

function add_customer_actions(frm) {
  add_customer_update_action(frm);
  add_customer_resolution_action(frm);
  add_portal_reestablish_action(frm);
}

function add_customer_update_action(frm) {
  if (!should_show_customer_update_action(frm)) {
    return;
  }

  if (has_custom_button(frm, "Add Customer Update")) {
    return;
  }

  frm.add_custom_button(
    "Add Customer Update",
    async () => {
      const portal = is_portal_correspondence_ticket(frm.doc);
      const recipientFields = await customer_recipient_dialog_fields(frm);
      if (recipientFields === null) {
        return;
      }

      if (portal && portal_correspondence_invalidated(frm)) {
        show_reestablish_required(frm);
        return;
      }

      const dialog = new frappe.ui.Dialog({
        title: "Add Customer Update",
        fields: [
          ...recipientFields,
          {
            fieldname: "update_note",
            fieldtype: "Small Text",
            label: "Customer-visible update",
            reqd: 1,
            description: portal
              ? "This update will be published in the Customer Portal. No email will be sent. Do not use internal notes here."
              : "This update will be visible to the Customer. Do not use internal notes here.",
          },
          {
            fieldname: "update_file",
            fieldtype: "Link",
            label: "Customer-visible update attachment",
            options: "File",
            reqd: 0,
            description:
              "Optional. Select a file already attached to this ticket if this Customer update needs a visible photo, sheet, or supporting document.",
            get_query() {
              return {
                filters: {
                  attached_to_doctype: "HD Ticket",
                  attached_to_name: frm.doc.name,
                },
              };
            },
          },
        ],
        primary_action_label: portal ? "Publish update" : "Send update",
        primary_action(values) {
          const updateNote = (values.update_note || "").trim();

          if (!updateNote) {
            frappe.msgprint({
              title: __("Customer update required"),
              message: __("Please enter a Customer-visible update."),
              indicator: "orange",
            });
            return;
          }

          frappe.call({
            method: "telephony.customer_ticket_resolution.add_customer_update",
            args: {
              ticket_name: frm.doc.name,
              update_note: updateNote,
              update_file: values.update_file || "",
              customer_recipient: values.customer_recipient || "",
            },
            freeze: true,
            freeze_message: portal
              ? "Publishing Customer update to Portal…"
              : "Sending Customer update…",
            callback(r) {
              if (r.exc) {
                return;
              }

              dialog.hide();

              frappe.show_alert({
                message: portal
                  ? __("Customer update published to Portal.")
                  : __("Customer update sent"),
                indicator: "green",
              });

              frm.reload_doc();
            },
            error(error) {
              show_customer_action_error(
                error,
                portal
                  ? __("Could not publish Customer update to Portal.")
                  : __("Could not send Customer update")
              );
            },
          });
        },
      });

      dialog.show();
    },
    "Customer",
  );
}

function add_customer_resolution_action(frm) {
  if (!should_show_customer_resolution_action(frm)) {
    return;
  }

  if (has_custom_button(frm, "Resolve Customer Ticket")) {
    return;
  }

  frm.add_custom_button(
    "Resolve Customer Ticket",
    async () => {
      const portal = is_portal_correspondence_ticket(frm.doc);
      const recipientFields = await customer_recipient_dialog_fields(frm);
      if (recipientFields === null) {
        return;
      }

      if (portal && portal_correspondence_invalidated(frm)) {
        show_reestablish_required(frm);
        return;
      }

      const dialog = new frappe.ui.Dialog({
        title: "Resolve Customer Ticket",
        fields: [
          ...recipientFields,
          {
            fieldname: "resolution_note",
            fieldtype: "Small Text",
            label: "Customer-visible resolution update",
            reqd: 1,
            description: portal
              ? "This resolution update will be published in the Customer Portal. No email will be sent. Do not use internal notes here."
              : "This update will be visible to the Customer. Do not use internal notes here.",
          },
          {
            fieldname: "completion_file",
            fieldtype: "Link",
            label: "Completion evidence file",
            options: "File",
            reqd: 0,
            description:
              "Optional. Select a file already attached to this ticket if the Customer needs a completion sheet, report, signed job card, or proof for their own records.",
            get_query() {
              return {
                filters: {
                  attached_to_doctype: "HD Ticket",
                  attached_to_name: frm.doc.name,
                },
              };
            },
          },
        ],
        primary_action_label: portal
          ? "Publish resolution"
          : "Send update and resolve",
        primary_action(values) {
          const resolutionNote = (values.resolution_note || "").trim();

          if (!resolutionNote) {
            frappe.msgprint({
              title: __("Resolution update required"),
              message: __("Please enter a Customer-visible resolution update."),
              indicator: "orange",
            });
            return;
          }

          frappe.call({
            method:
              "telephony.customer_ticket_resolution.resolve_customer_ticket",
            args: {
              ticket_name: frm.doc.name,
              resolution_note: resolutionNote,
              completion_file: values.completion_file || "",
              customer_recipient: values.customer_recipient || "",
            },
            freeze: true,
            freeze_message: portal
              ? "Publishing resolution to Portal…"
              : "Resolving Customer ticket…",
            callback(r) {
              if (r.exc) {
                return;
              }

              dialog.hide();

              frappe.show_alert({
                message: portal
                  ? __("Customer resolution published to Portal.")
                  : __("Customer ticket resolved"),
                indicator: "green",
              });

              frm.reload_doc();
            },
            error(error) {
              show_customer_action_error(
                error,
                portal
                  ? __("Could not publish resolution to Portal.")
                  : __("Could not resolve Customer ticket")
              );
            },
          });
        },
      });

      dialog.show();
    },
    "Customer",
  );
}

async function customer_recipient_dialog_fields(frm) {
  if (
    is_portal_correspondence_ticket(frm.doc) ||
    is_portal_initiated_customer_ticket(frm.doc)
  ) {
    return [];
  }

  let response;

  try {
    response = await frappe.call({
      method:
        "telephony.customer_ticket_resolution.get_customer_recipient_options",
      args: {
        ticket_name: frm.doc.name,
      },
    });
  } catch (error) {
    frappe.msgprint({
      title: __("Customer recipients unavailable"),
      message: __("Could not retrieve eligible Customer recipients."),
      indicator: "red",
    });
    return null;
  }

  const recipients = response && response.message;

  if (!Array.isArray(recipients)) {
    frappe.msgprint({
      title: __("Customer recipients unavailable"),
      message: __("The recipient lookup returned an invalid response."),
      indicator: "red",
    });
    return null;
  }

  if (recipients.length === 0) {
    frappe.msgprint({
      title: __("No eligible Customer recipients"),
      message: __(
        "No enabled Customer portal users are available for this ticket's Customer."
      ),
      indicator: "orange",
    });
    return null;
  }

  return [{
    fieldname: "customer_recipient",
    fieldtype: "Select",
    label: "Customer recipient email",
    options: ["", ...recipients].join("\n"),
    reqd: 1,
    description:
      "Select an authorised Customer portal user for this ticket.",
  }];
}

function is_portal_correspondence_ticket(d) {
  return (d.custom_intake_method || "").trim() === "Portal";
}

function portal_correspondence_invalidated(frm) {
  const state = frm.__portal_correspondence;
  return Boolean(state && state.exists && state.is_invalidated);
}

function show_reestablish_required(frm) {
  frappe.msgprint({
    title: __("Portal correspondence invalidated"),
    message: __(
      "Portal correspondence is invalidated. Use the explicit Re-establish Portal Correspondence action before publishing another Customer update."
    ),
    indicator: "orange",
  });
}

function show_customer_action_error(error, title) {
  let message = __("Please check the ticket state and try again.");

  try {
    const response = error && error.responseJSON;
    const messages = response && response._server_messages;

    if (messages) {
      const parsed = JSON.parse(messages);
      if (Array.isArray(parsed) && parsed.length) {
        const first = JSON.parse(parsed[0]);
        if (first && first.message) {
          message = first.message;
        }
      }
    } else if (error && error.message) {
      message = error.message;
    }
  } catch (e) {
    // Preserve the safe generic message.
  }

  frappe.msgprint({
    title: title,
    message: message,
    indicator: "red",
  });
}

function add_portal_reestablish_action(frm) {
  const d = frm.doc || {};

  if (!d.name || d.__islocal || !is_internal_telectro_user()) {
    return;
  }

  if (!is_portal_correspondence_ticket(d)) {
    return;
  }

  if (has_custom_button(frm, "Re-establish Portal Correspondence")) {
    return;
  }

  frappe.call({
    method:
      "telephony.customer_ticket_resolution.get_customer_portal_correspondence",
    args: {
      ticket_name: d.name,
    },
    callback(r) {
      const state = r && r.message;
      frm.__portal_correspondence = state || null;

      if (!state || !state.exists || !state.is_invalidated) {
        return;
      }

      if (has_custom_button(frm, "Re-establish Portal Correspondence")) {
        return;
      }

      frm.add_custom_button(
        "Re-establish Portal Correspondence",
        () => {
          frappe.confirm(
            __(
              "Portal correspondence is invalidated at revision {0}. Re-establish it from the current Ticket identity and revision contract? No Customer message will be sent.",
              [state.revision]
            ),
            () => {
              frappe.call({
                method:
                  "telephony.customer_ticket_resolution.reestablish_customer_portal_correspondence",
                args: {
                  ticket_name: d.name,
                  expected_revision: state.revision,
                },
                freeze: true,
                freeze_message: "Re-establishing Portal correspondence…",
                callback(result) {
                  if (result.exc) {
                    return;
                  }

                  frappe.show_alert({
                    message: __("Portal correspondence re-established."),
                    indicator: "green",
                  });

                  frm.reload_doc();
                },
                error(error) {
                  show_customer_action_error(
                    error,
                    __("Could not re-establish Portal correspondence")
                  );
                },
              });
            }
          );
        },
        "Customer"
      );
    },
  });
}

function is_portal_initiated_customer_ticket(d) {
  return (
    Boolean(d.via_customer_portal) ||
    (d.custom_request_source || "").trim() === "Customer"
  );
}

function should_show_customer_update_action(frm) {
  const d = frm.doc || {};

  if (!d.name || d.__islocal) {
    return false;
  }

  const status = (d.status || "").trim();
  if (["Closed", "Archived"].includes(status)) {
    return false;
  }

  if (!is_internal_telectro_user()) {
    return false;
  }

  return is_customer_ticket(d);
}

function should_show_customer_resolution_action(frm) {
  const d = frm.doc || {};

  if (!d.name || d.__islocal) {
    return false;
  }

  const status = (d.status || "").trim();
  if (["Resolved", "Closed"].includes(status)) {
    return false;
  }

  if (!is_internal_telectro_user()) {
    return false;
  }

  return is_customer_ticket(d);
}

function is_customer_ticket(d) {
  if (Boolean(d.via_customer_portal)) {
    return true;
  }

  if ((d.custom_request_source || "").trim() === "Customer") {
    return true;
  }

  if ((d.customer || "").trim() && (d.raised_by || "").trim()) {
    return true;
  }

  return false;
}

function is_internal_telectro_user() {
  const roles = frappe.user_roles || [];

  return [
    "System Manager",
    "TELECTRO-POC Role - Tech",
    "TELECTRO-POC Role - Coordinator Ops",
    "TELECTRO-POC Role - Supervisor Governance",
    "Agent",
  ].some((role) => roles.includes(role));
}

function has_custom_button(frm, label) {
  return Boolean(
    frm.custom_buttons &&
    frm.custom_buttons[label] &&
    frm.custom_buttons[label].length,
  );
}
