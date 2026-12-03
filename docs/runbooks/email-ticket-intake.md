# Email Ticket Intake Runbook (Pilot)

Goal: document the current intended behavior for email-created `HD Ticket` records in the pilot so inbound intake remains understandable, provable, and reproducible.

This runbook describes the system as it works **now**, not a future idealized intake design.

Use this runbook when:

- validating email-created tickets
- checking whether inbound routing / assignment behaved correctly
- explaining the current pilot intake contract
- deciding whether an observed issue belongs to poller health, intake enrichment, routing seed, or assignment

For proof technique and source-of-truth order, use this alongside the **Bench Verification Playbook**.

---

## Purpose

This runbook records the current pilot contract for inbound email ticket creation.

It reflects recently proven behavior across:

- scheduler / poller execution
- `Communication` creation
- ticket enrichment
- routing seed behavior
- post-insert assignment outcome

It is intentionally practical and conservative.

---

## High-level flow

The current inbound email path is:

1. pilot poller runs
2. mail is fetched from configured inboxes
3. eligible mail becomes a `Communication`
4. linked `HD Ticket` is created or updated
5. intake enrichment runs
6. routing seed logic runs
7. post-insert assignment logic runs
8. `_assign` and `ToDo` state are normalized

---

## Proof anchors

When proving inbound email behavior, use this order:

1. poller health
2. `Communication`
3. linked `HD Ticket`
4. `_assign`
5. open `ToDo`
6. Stage A breadcrumbs where relevant

### Why this order matters

`Communication` is currently the safest authoritative proof anchor for inbound mail.

It is more reliable than:

- stale browser state
- guessed ticket IDs
- inferred assignment outcomes without linkage proof

---

## Poller health contract

The pilot poller is repo-backed and exposed through:

- `telephony.jobs.pull_pilot_inboxes.run`

Current health checks and proof helpers include:

- `telephony.scripts.job_status_pull_pilot_inboxes`
- `telephony.scripts.proof_pull_pilot_inboxes`

### Health semantics

- `last_ok`
  - last successful completed run

- `last_err`
  - fatal run failure only

- `last_nonfatal_err`
  - degraded-but-completed inner-loop failure

- `per_account`
  - latest run snapshot

- `last_per_account_nonzero`
  - last meaningful non-idle run snapshot

---

## Mailbox / inbox contract

The pilot currently uses mailbox-driven email intake.

Examples already proven include:

- `Routing`
- `PABX`

### Mailbox meaning

For inbound email:

- mailbox is carried on `email_account`
- mailbox value is used for routing seed
- mailbox-driven routing happens before post-insert assignment

---

## Intake enrichment contract

Email-specific enrichment is handled separately from routing.

The enrichment path is responsible for things such as:

- setting request source
- mapping sender to customer
- defaulting campus/site where available
- parsing selected email/body-derived context where currently supported
- handling bounce / system / noise paths separately

### Current field truth

The effective inbound customer field is:

- `custom_customer`

The standard `customer` field is currently **not** the active pilot customer field on this intake path.

### Current campus/site truth

The current campus/site field in active pilot use is:

- `custom_site_group`

---

## Routing seed contract for email

Routing seed logic is app-owned and repo-backed.

For email-created tickets:

- mailbox wins for service area seed
- service area then seeds team/group

### Current mailbox-to-area mapping

Current mapping includes:

- `PABX` -> `PABX`
- `Routing` -> `Routing`
- `SIM` -> `SIM`
- `Fiber` -> `Fiber`
- `Faults` -> `Faults`

Fallback:

- `custom_service_area = Other`

### Current area-to-team mapping

Current mapping includes:

- `Routing` -> `Routing`
- `PABX` -> `PABX`

Fallback:

- `agent_group = Helpdesk Team`

### Important design note

For email-created tickets, mailbox input is authoritative for routing seed.

That differs from the manual path, where:

- user-selected service area is preserved
- defaults are only applied when missing

---

## Post-insert assignment contract

After insert, assignment is handled by app code.

Current behavior includes:

- round-robin assignment for known configured groups
- pool-user fallback for non-round-robin groups
- Partner fulfilment organisation-aware dispatch handling
- `_assign` and open `ToDo` normalization

### Assignment owner

The current assignment engine is app-owned.

It is not currently driven by enabled Assignment Rules.

### Important pilot truth

Assignment Rules may still exist in the environment as historical or dormant config, but they are **not** the live assignment mechanism for the current pilot path.

---

## Verified examples

### Example A — inbound `PABX`

A proven inbound `PABX` ticket currently lands with:

- `email_account = PABX`
- `custom_service_area = PABX`
- `agent_group = PABX`
- `_assign = ["tech.charlie@local.test"]`
- exactly one open `ToDo` for Charlie

### Example B — inbound `Routing`

A proven inbound `Routing` ticket currently lands with:

- `email_account = Routing`
- `custom_service_area = Routing`
- `agent_group = Routing`
- `_assign = ["tech.alfa@local.test"]`
- exactly one open `ToDo` for Alfa

These examples show the current pattern:

- mailbox drives routing seed
- routing seed drives assignment path
- canonical `_assign` / `ToDo` state is preserved

---

## Noise blocking and dedupe boundary

The poller currently includes low-risk intake protection for:

- blocked / noise messages by metadata
- identity-based dedupe

### Important boundary

Current dedupe is:

- message identity / re-ingest protection

It is **not**:

- business-level duplicate suppression
- semantic duplicate detection

That broader behavior is intentionally out of scope for the pilot.

---

## IMAP `UNSEEN` behavior

This was recently re-proven and matters operationally.

For IMAP with sync option `UNSEEN`:

- messages are marked `\SEEN` at fetch time in the Frappe receive pipeline

### Operational implication

This behaves more like:

- consume-on-fetch

and less like:

- only-consume-on-successful-business-processing

### Why this matters

Blocked, skipped, or errored messages may not naturally reappear simply because business processing was incomplete.

That is why:

- breadcrumbs
- `Communication`
- explicit proof flow

matter more than assuming the inbox itself will retry by remaining unseen.

---

## Held acknowledgement for managed intake

Structured Email Intake remains disabled by default. A newly promoted managed
Ticket with an authorized acknowledgement recipient captures one private
`TELECTRO Email Acknowledgement Intent` in `Held` status. The Ticket, promotion
link, receipt and intent share the receive transaction. The intent freezes the
EMAIL-03 template version, recipient, subject and plain-text body. Registration
can proceed when acknowledgement disclosure authority is unavailable.

Delivery requires separate approval. Before sending, recheck the current
recipient and Customer disclosure authority and use an explicitly approved
route. Apply the existing Customer Communication audience policy, identify the
outbound mail as automated, and bind the actual sent Message-ID to the intent
and promoted Ticket before accepting it as a reply anchor. A held event key,
subject or Ticket number does not authorize a reply. Define how transport
failures and ambiguous delivery are handled before activation. The database
uniqueness guarantee applies to the intent record. SMTP delivery has its own
failure and retry semantics.

## Customer onboarding and distribution

The onboarding pack is version 1. Its plain-text submission files use the
accepted EMAIL-01 labels and markers from
[`parse_email01`](../../apps/telephony/telephony/email01_parser.py).
Version the distributed material separately from the parser. Keep the guide
and instructions outside the submission block.

- [Blank EMAIL-01 template](../user-guides/structured-email-intake/email-01-blank.txt)
- [Fault Report example](../user-guides/structured-email-intake/email-01-fault-report.txt)
- [Service Request example](../user-guides/structured-email-intake/email-01-service-request.txt)
- [Actionable Not sure example](../user-guides/structured-email-intake/email-01-not-sure.txt)
- [Service Area selection guide](../user-guides/structured-email-intake/service-area-selection-guide.md)
- [EMAIL-07 onboarding email](../user-guides/structured-email-intake/email-07-onboarding.md)

Keep the published numbers stable. A Customer-specific guide may omit
services outside the approved enrolment and entitlement scope. Keep the
original numbers on all remaining choices. For example, a guide listing
Internet Connection and SIM retains **2** and **4**. Include **6 — Not sure**
where general support is approved. **5 — Data Request** directs Customers
to the existing authenticated workflow.

A partially prefilled template may use a verified Customer name, an approved
site or a Request Type chosen for the intended use. Preserve every field
label and both markers. Leave fields that depend on the incident or request
for the Customer to complete. Use the same parser for every variant. An
authorized and actionable **Not sure** submission under approved
general-support enrolment can enter the Helpdesk Team True Pool with a blank
Service Area. The Technician who claims the Ticket investigates and
classifies it. The Coordinator monitors progress, service commitments and
exceptions.

### Checks before distribution

Keep the pack as a draft until A.12.9 integrated operational acceptance and
explicit activation approval. Confirm the receiving address, actual mailbox
and folder provenance, sender authentication and delegation, durable
Customer/Campus service entitlement and recoverable inbound message capture.
Use approved Customer scope when tailoring the material. Replace the EMAIL-07
address placeholder only with the approved receiving address.

Review the two sentences about additional information and Ticket registration
in EMAIL-07 at the distribution gate. Confirm how Customers will receive
clarification requests and learn their Ticket reference. Add wording about
automatic clarification, acknowledgement or replying to a Telectro message
only after the respective controlled EMAIL-02 and EMAIL-03 delivery routes
are accepted. Acceptance includes current disclosure checks, actual sent
Message-ID correlation and handling of ambiguous transport delivery.

The first A.12.7 synthetic run created four unsent assignment-notification
queue entries through a background worker. The four fixture entries were
removed. Intercepting assignment notification enqueue prevented recurrence
in the passing run. For A.12.9, record attempted notifications at the
notification or queue boundary while preventing actual delivery, including
work handled by background workers.

## Exact-folder IMAP capture and recovery

A.12.9A/C is default-off. The synthetic enrolment binds one receiving
Email Account to one exact configured IMAP folder and uses that folder's
Ticket target. Other folders retain their native receive path. The managed
reader uses read-only selection, obtains UIDVALIDITY from that selection,
and searches UIDs irrespective of Seen flags. It fetches one
`BODY.PEEK[]` literal at a time and verifies the UID, declared size and
literal length. The pilot cap of 25 includes recovery attempts before
new MIME fetches. The UID search returns metadata for the selected folder.

MariaDB stores original MIME as a binary value, with its length, SHA-256
and durable transport identity (account, exact folder, UIDVALIDITY, UID).
An identical replay keeps the first capture. Conflicting bytes for the
same identity raise an error and preserve the first capture. The private
table has no DocType, download route or File record. Normalised native
Communication and attachment data still follow their existing access
rules. The original MIME adds a separate copy to the database and its
backups, including attachments already stored through the native path.
Full database dumps include the capture table. Access to database dumps,
restores and replication logs must preserve the same evidence privacy.
There is no automatic evidence deletion or retention schedule.

Capture commits before the receive transaction. A subsequent rollback
leaves the capture available for the next bounded recovery pass, including
captures whose original UID disappeared or whose UIDVALIDITY epoch ended.
The existing inbound receipt and capture completion commit together. A
replay after that commit reuses the receipt and its business effects. The
reader makes no mailbox flag, move or delete changes. Completed captures
provide durable progress while the original mail remains unacknowledged.

The per-message capture limit is 4 MiB. An oversized message or a short
MIME literal verified against the requested UID records a private
transport exception and consumes one slot in the processing cap. The
pass can fetch later UIDs with the remaining slots. Fresh passes skip
recorded exceptions, including after restart. A privileged, explicitly
scoped recovery attempt can refetch one outstanding UID in the same
UIDVALIDITY epoch. Successful capture resolves the transport exception
and leaves business completion to the authoritative inbound receipt.
The private exception view reports sanitized categories, failed attempt
counts, capture status and business completion.

Unverified responses, UIDVALIDITY changes, connection failures and
exception persistence failures stop the pass. A parse or receive
failure after capture leaves the committed MIME available through
capture recovery. No automatic transport retry interval, exhaustion
policy, evidence deletion or operational message-size policy is
approved. Review mailbox volume, database packet limits, backup capacity
and capture retention before activation.

Recovery is proven for successfully captured MIME. A message removed
before capture commits can still be lost. Provider-specific retention
and replay, actual account and folder enrolment, native handling policy
for unstructured messages, and external delivery remain activation
dependencies. The synthetic managed path keeps unstructured messages
private and creates no ordinary Ticket from them.

## Sender, Customer and service authority

A.12.9B accepts sender authentication from a trusted receiving component
only when its attestation identifies the selected account, folder,
UIDVALIDITY and UID, matches the captured MIME fingerprint, and binds one
address to the message's single From mailbox. The DEV test receiver
supplies fictional attestations outside MIME. IMAP login establishes
access to the inbox. From, Reply-To, forwarded content, copied addresses
and message-supplied authentication results confer no sender authority.

Current Contact identity, Dynamic Links and the unique HD Customer to
ERP Customer bridge establish direct representation. An explicit Shared
Sender or Delegate record can select one Contact and Customer relationship,
optionally limited to one owned Campus. A shared address must also resolve
to its named Contact in the native directory. An ambiguous or revoked
current grant holds the message privately. Change the rule's decision to
Deny to revoke it. Direct Contact representation follows the current
address and Customer links.

The private `TELECTRO Email Authority` records keep representation,
disclosure, technical service decisions and general support separate.
A Campus-specific service decision takes precedence over a Customer-wide
decision for that Campus. Conflicting decisions at the applicable
scope hold the request privately. An absent rule grants no service or
general-support entitlement. An authorized and otherwise actionable
`Not sure` submission with explicit general-support enrolment enters
the Helpdesk Team True Pool with blank Service Area. Protected Data
Requests continue through their authenticated workflow. Technician
Service Coverage still applies to technician eligibility. Classifying
one of these Tickets also requires current service entitlement and
Customer ownership of any selected Campus.

Promotion and managed replies read current rules within the existing
receipt and pending processing boundaries. A committed receipt preserves
its original outcome after a grant changes. A new reply must establish
current authority again. EMAIL-02 and EMAIL-03 intents require a separate,
current disclosure grant for the authenticated address, Contact, Customer
and applicable Campus. Dispatch remains disabled and must recheck these
decisions before any future send.

Live activation requires approval of the receiving provider's authenticated
evidence source and its trust boundary. The provider integration must
establish how the attestation is authenticated, protected from
sender-controlled headers and made available when the captured message is
reprocessed without another mailbox fetch. Actual grants, entitlements,
account/folder enrolment and outbound delivery require separate approval.

## Controlled delivery and confirmed reply anchors

A.12.9D/E uses one native Email Queue record per eligible held intent.
The queue holds one frozen MIME payload with one recipient. Native
workers and administrative send, retry and cleanup paths preserve the
managed binding. Pending managed queues are parked in native `Error`
status so native workers skip them. The private Managed Email Delivery
record carries the actual lifecycle state. Older clarification drafts
without a triggering receipt and revision remain held.

Before binding and again before initiating a send, the controlled path
checks current representation, delegation, Campus, entitlement,
disclosure and intent eligibility. A clarification must still match the
pending revision and remain necessary. The final authorization point is
the commit that records `In Flight` under the pending, authority and
intent locks. A revocation or supersession committed first can stop
the send. A later change cannot recall an authorized attempt. No
business transaction holds these locks during transmission.

The durable attempt state distinguishes queued, definite pre-acceptance
failure, accepted and ambiguous outcomes. An unresolved `In Flight`
attempt is also held for reconciliation, including after worker loss.
Definite failure requires an explicit controlled retry with fresh
authorization. Ambiguous and interrupted attempts cannot be retried by
either the controlled worker or native resend. Provider acceptance is
transport evidence and the recipient's final delivery remains unknown.

Only confirmed acceptance of the matching wire Message-ID and MIME hash
creates a native sent Communication and a trusted reply anchor.
EMAIL-02 anchors refer to the private pending intake and frozen revision.
EMAIL-03 anchors refer to the actual Ticket and its Customer
Communication audience. A reply must still pass exact receiving scope,
message-bound sender authentication and current authority checks.
Unknown, unconfirmed and conflicting thread references stay private.

The DEV path uses a fictional sender, reply route and scripted transport.
Live dispatch remains off. A.12.9F requires separate approval for an
isolated mailbox and SMTP sink. Activation also requires approved
sending identity, reply route, provider trust, retry policy,
reconciliation procedure and owner, and evidence retention policy.

## Default-off controls and disabled receiving

Managed receiving and delivery use separate private, process-local synthetic
scopes. Fresh scheduler and worker contexts start with both absent. Email
Account and folder rows, private DocTypes, captures, intents and queue bindings
provide configuration or evidence. Managed processing still requires its
respective active scope and the current authorization checks.

| Receiving | Delivery | DEV behavior |
| --- | --- | --- |
| Off | Off | Managed captures, exceptions, pending intakes and outbound work stay held. |
| On | Off | The exact synthetic receiving scope can process authorized messages. Outbound intents and bindings remain held. |
| Off | On | Managed receiving remains held. An existing eligible intent can use the separate synthetic delivery scope, subject to current authority and the delivery state. |
| On | On | Both managed paths are available within their respective synthetic scopes and current authority. |

The native receive path keeps ordinary behavior, including the trusted
Email intake stamp. Native receiving cannot use a resolved managed Ticket,
managed queue or private pending-intake reference to continue a managed
thread. An active exact-folder scope with a missing reader fails before
native folder retrieval.

A private folder reservation survives worker restart, receiving deactivation
and removal of the active enrolment. Establish the reservation before managed
receiving is authorized. The native Email Account receiver and Telephony pilot
poller exclude reserved folders before connecting or retrieving mail. They
continue to poll explicitly configured unreserved IMAP folders. A broader
native fetch that cannot isolate those folders stops with a sanitized
configuration exception.

The reservation uses the exact IMAP wire folder name and the receiving account
identity. IMAP `INBOX` is matched case-insensitively. Account name, configured
email address, and incoming host and login identify reservations across
configuration replacement. Provider aliases that change all known identities
require explicit review before enabling polling. A reserved folder protects
processed, captured, exceptional and new messages regardless of its backlog.
Re-enabling managed receiving requires an active scoped enrolment, a matching
reservation and the existing authority checks.

Releasing a folder to native polling requires explicit approval and mailbox
reconciliation. There is no automatic release or application removal action.
For an existing-site upgrade, inventory verified prior managed scopes and
establish their reservations before allowing native polling against them.
The migration check holds an upgrade if historical capture or exceptional UID
evidence has no exact account and folder reservation. Establish any missing
reservation from verified mailbox identity and configuration before retrying.
New installations start with an empty reservation table. Verify the table and
its account, mailbox and address indexes through the G2 packaging review and
the authoritative production release procedure.

Native scheduled send and administrative retry continue to exclude managed
bindings. A controlled retry of a definite failure requires active delivery
scope and fresh eligibility. Ambiguous and unresolved In Flight attempts
stay held for reconciliation. Confirmed historical send evidence remains
valid. The committed In Flight authorization can precede a later disable
and the already authorized external transmission cannot be recalled.

## Customer Portal and authorized email

Portal access and authorized email intake are independent. The portal is the
preferred channel for portal-enabled Customers. Authorized email remains
available during onboarding, cutover and established operation. Managed email
checks the authenticated sender, current Contact and Customer relationship and
applicable authority. Folder reservation governs internal mailbox processing.
Verify cross-channel Ticket visibility and permitted correspondence during
Customer onboarding and cutover acceptance.

## Scope and current boundary

A valid inbound ticket currently aims to preserve enough information to:

- identify the source mailbox
- preserve sender context
- link the inbound mail to a `Communication`
- create/update the linked `HD Ticket`
- seed routing
- assign predictably

The pilot does **not** currently require every inbound email to fully determine:

- final equipment-level pinpointing
- exact downstream fault anchor
- semantic duplicate collapse
- full customer self-service completion flow

Some of these may become future workflow steps, but they are intentionally not forced into the current intake contract.

---

## Current direction on customer/site enrichment

There is an important strategic distinction in the pilot:

- current backend email enrichment can populate customer/site context where available
- the longer-term direction is not to overfit body parsing for everything
- customer/site confirmation and refinement may increasingly be driven through controlled follow-up flows, such as autoreply or customer-link workflows

Current body-derived behavior should therefore be treated as useful pilot enrichment, not final architecture.

---

## Repo-backed components supporting this contract

This contract is currently supported by repo-backed code and docs including:

- poller job registration
- poller health proof helpers
- routing seed app code
- assignment-after-insert app code
- mail-health runbook
- bench verification runbook
- manual ticket intake runbook

---

## Known operational truths

- `custom_customer` is the effective inbound customer field for pilot intake
- `custom_site_group` is the current campus/site field in use
- `Communication` is the safest authoritative proof point for inbound mail
- mailbox drives routing seed for email-created tickets
- assignment is currently app-owned, not Assignment Rule-owned
- IMAP `UNSEEN` behaves as consume-on-fetch in the framework receive pipeline
- current dedupe is identity-based only

---

## When to revisit this runbook

Revisit this runbook if any of the following change:

- mailbox-to-service-area mapping
- area-to-team mapping
- poller health semantics
- intake enrichment logic
- customer/site confirmation flow
- assignment-after-insert behavior
- dedupe policy
- IMAP receive behavior assumptions
- pilot decision to enforce deeper detail at inbound creation time

---

## Known operational truths

- `custom_customer` is the effective inbound customer field for pilot intake
- `custom_site_group` is the current campus/site field in use
- `Communication` is the safest authoritative proof point for inbound mail
- mailbox drives routing seed for email-created tickets
- assignment is currently app-owned, not Assignment Rule-owned
- IMAP `UNSEEN` behaves as consume-on-fetch in the framework receive pipeline
- current dedupe is identity-based only

---

## When to revisit this runbook

Revisit this runbook if any of the following change:

- mailbox-to-service-area mapping
- area-to-team mapping
- poller health semantics
- intake enrichment logic
- customer/site confirmation flow
- assignment-after-insert behavior
- dedupe policy
- IMAP receive behavior assumptions
- pilot decision to enforce deeper detail at inbound creation time
