const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const readFixture = (name) => JSON.parse(readFileSync(path.join(__dirname, "../fixtures", name)));
const scripts = readFixture("client_script.json");
const setupScript = scripts.find((row) => row.name === "Ticket Type UX");

function form(values = {}, perm = { write: 1, create: 1 }) {
  let handlers;
  const pending = [];
  const required = {};
  const visible = {};
  let guidance = "";
  const wrapper = { children: () => ({ remove: () => { guidance = ""; } }) };
  const frm = {
    doc: { ticket_type: "Faults", status: "Open", docstatus: 0, custom_site_group: "Campus A", ...values },
    perm: [perm],
    fields_dict: { custom_site_group: { $wrapper: wrapper } },
    is_new: () => false,
    toggle_reqd: (field, required_value) => { required[field] = required_value; },
    toggle_display: (field, visible_value) => { visible[field] = visible_value; },
    toggle_enable: () => {},
    set_value: async (field, value) => { frm.doc[field] = value; },
  };
  vm.runInNewContext(setupScript.script, {
    frappe: {
      ui: { form: { on: (_doctype, events) => { handlers = events; } } },
      call: (options) => new Promise((resolve, reject) => pending.push({ options, resolve, reject })),
    },
    __: (text, args = []) => text.replace("{0}", args[0] ?? ""),
    $: () => ({
      text: (text) => ({ appendTo: () => { guidance = text; } }),
    }),
  });
  return { frm, handlers, pending, required, visible, guidance: () => guidance };
}

test("dynamic field state is not overridden by unconditional fixture metadata", () => {
  const rows = readFixture("custom_field.json");
  for (const field of ["custom_fault_category", "custom_severity", "custom_service_area"]) {
    const record = rows.find((row) => row.name === "HD Ticket-" + field);
    assert.equal(record.reqd, 0);
    assert.equal(record.mandatory_depends_on, null);
  }
});

test("a confirmed terminal Campus only requires Campus, Severity and Service Area", async () => {
  const { frm, handlers, pending, required, visible, guidance } = form();
  const refresh = handlers.refresh(frm);
  assert.equal(required.custom_site, true);
  pending[0].resolve({ message: { terminal: true, default_category: null } });
  await refresh;
  assert.equal(required.custom_fault_category, false);
  assert.equal(required.custom_site, false);
  assert.equal(required.custom_fault_asset, false);
  assert.equal(required.custom_site_group, true);
  assert.equal(required.custom_service_area, true);
  assert.equal(required.custom_severity, true);
  assert.equal(visible.custom_fault_category, false);
  assert.match(guidance(), /Severity, Service Area/);
  frm.doc.custom_severity = "Sev3";
  frm.doc.custom_service_area = "CCTV";
  handlers.custom_service_area(frm);
  assert.equal(guidance(), "");
});

test("out-of-order classification cannot relax current detailed requirements", async () => {
  const { frm, handlers, pending, required, guidance } = form();
  const earlier = handlers.refresh(frm);
  frm.doc.custom_site_group = "Campus B";
  const latest = handlers.custom_site_group(frm);
  assert.equal(required.custom_fault_category, true);
  assert.equal(required.custom_site, true);
  pending[1].resolve({ message: { terminal: false, default_category: "Buildings" } });
  await latest;
  assert.equal(frm.doc.custom_fault_category, "Buildings");
  pending[0].resolve({ message: { terminal: true } });
  await earlier;
  assert.equal(required.custom_site, true);
  assert.match(guidance(), /Fault Point/);
  frm.doc.custom_fault_category = "Links";
  handlers.custom_fault_category(frm);
  assert.equal(required.custom_fault_asset, true);
  assert.equal(required.custom_site, false);

  frm.doc.custom_site_group = "Campus A";
  const terminal = handlers.custom_site_group(frm);
  pending[2].resolve({ message: { terminal: true } });
  await terminal;
  assert.equal(required.custom_fault_asset, false);
});

test("missing, unavailable and stale classification leave fault requirements in place", async () => {
  const { frm, handlers, pending, required } = form();
  const details = handlers.refresh(frm);
  pending[0].resolve({ message: null });
  await details;
  assert.equal(required.custom_site, true);
  const failed = handlers.refresh(frm);
  pending[1].reject(new Error("Offline"));
  await failed;
  assert.equal(required.custom_fault_category, true);
  const stale = handlers.refresh(frm);
  frm.doc.ticket_type = "Service Request";
  await handlers.ticket_type(frm);
  pending[2].resolve({ message: { terminal: true } });
  await stale;
  assert.equal(required.custom_request_type, true);
  assert.equal(required.custom_site, false);

  frm.doc.ticket_type = "Faults";
  frm.doc.custom_site_group = "";
  await handlers.ticket_type(frm);
  assert.equal(required.custom_site_group, true);
  assert.equal(required.custom_site, true);
});

test("email triage and historical views have no fault prompts or refresh mutations", async () => {
  const email = form({ email_account: "DEV intake" });
  await email.handlers.refresh(email.frm);
  assert.equal(email.pending.length, 0);
  for (const active of Object.values(email.required)) assert.equal(active, false);
  assert.equal(email.guidance(), "");

  const history = form({ status: "Closed", custom_fault_category: "Areas",
    custom_site: "Original point", custom_fault_asset: "Original asset" }, { write: 0 });
  const snapshot = { ...history.frm.doc };
  await history.handlers.refresh(history.frm);
  assert.deepEqual(history.frm.doc, snapshot);
  assert.equal(history.guidance(), "");
  for (const active of Object.values(history.required)) assert.equal(active, false);
});
