"use strict";

const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const filename = process.argv[2] || path.resolve(
  __dirname,
  "../../apps/helpdesk/desk/src/components/ticket-agent/TicketActivityPanel.vue",
);
const source = readFileSync(filename, "utf8");
const script = source.split('<script setup lang="ts">')[1]?.split("</script>")[0];
assert.ok(script, "TicketActivityPanel must have a typed setup script");

test("managed submission reads data through the injected activities ref", () => {
  assert.match(script, /const activities = inject\(ActivitiesSymbol\)/);
  assert.match(
    script,
    /const submission = computed\(\(\) =>\s*\(activities\.value\?\.data[^;]*\?\.managed_submission/,
  );
});

test("attachment link reads the Ticket name through the injected ticket ref", () => {
  assert.match(script, /const ticket = inject\(TicketSymbol\)/);
  assert.match(
    script,
    /function submissionAttachmentUrl\(fileId: string\)\s*\{\s*const query = new URLSearchParams\(\{\s*ticket_name: String\(ticket\.value\?\.doc\?\.name\),\s*file_id: fileId,/,
  );
});
