# Isolated Candidate Qualification Runbook

Established: 2026-12-11
Initial verified application: UCC P2.2B secure internal
notification delivery.

## 1. Purpose and authority

Provide a repeatable procedure for qualifying application
changes against a disposable Frappe runtime without
modifying canonical DEV or production.

The authoritative production deployment procedure remains
`docs/runbooks/production-runtime-release.md`.

Qualification is not production release approval.

Preserve existing human review gates, release phase order
and production activation controls.

Application development remains container-first. Repository
runbooks are maintained directly in the host Git repository.

## 2. Non-negotiable isolation requirements

- Use a unique qualification project or resource prefix.
- Use a synthetic site, fresh database and independent
  credentials.
- Pin runtime, database and Redis image identities.
- Use a dedicated internal network without external access.
- Do not publish qualification service ports to the host.
- Do not mount canonical DEV or production data volumes.
- Mount candidate source read-only wherever practical.
- Keep mail and scheduler disabled.
- Do not enable a real SMTP relay.
- Do not use production database dumps, secrets or keys.
- Verify actual container mounts and network membership;
  Compose configuration alone is insufficient.
- Record ownership of every named and anonymous volume.

## 3. Source preparation

Record the exact base commit, authorized source paths,
including new files, and complete SHA-256 manifest.

Keep original, corrected and accepted snapshots separate.
Never overwrite previously accepted evidence.

The repository is an application overlay, not a complete
upstream Frappe installation.

Where the overlay requires missing package scaffolding,
extract only the necessary files from the pinned runtime
image and verify their identity.

For P2.2B, these were:

- apps/telephony/telephony/__init__.py
- apps/telephony/telephony/ftelephony/__init__.py
- apps/telephony/telephony/ftelephony/doctype/__init__.py

Mount incomplete upstream application overlays carefully
so that required native files are not hidden.

When native framework behaviour is uncertain, inspect
the installed runtime implementation using
`inspect.getsource()`.

Do not substitute assumptions about upstream behaviour
for evidence from the installed version.

## 4. Provisioning and preflight

Before regression execution, verify:

- Database and Redis readiness.
- Synthetic site identity.
- Mounted source hashes.
- Effective email containment.
- Required physical database schema.
- Valid site encryption key.
- Expected test fixtures and clean test baseline.
- Absence of unintended background processing.

Container startup is not application readiness.

Use bounded HTTP readiness probes. Parse JSON only after
successful HTTP retrieval. If repeated attempts fail,
inspect logs and isolate the communication path.

### 4.1 Encryption key prerequisite

Symptom:

    AssertionError: DEV needs its existing site encryption key

A fresh disposable site may not yet have an encryption key.

Before initializing one, verify the synthetic site identity,
database isolation, muted email configuration and absence
of existing encrypted credentials:

    SELECT COUNT(*) FROM `__Auth` WHERE encrypted = 1

Only when that count is zero and the site has no existing
key, use the native Frappe helper:

    from frappe.utils.password import get_encryption_key
    from cryptography.fernet import Fernet

    key = get_encryption_key()
    Fernet(key.encode() if isinstance(key, str) else key)

Verify persistence and validity in a new Frappe process.

Never print the key.

For canonical DEV and production, preserve the existing
key. A missing key on an existing or restored site is a
recovery blocker, not permission to generate a replacement.

## 5. Migration and document-lock recovery

Observed failure:

    frappe.exceptions.DocumentLockedError

During fixture synchronization, Role Profile updates can
enqueue native `update_all_users` document actions and
retain their document locks until workers complete them.

A disposable environment without workers may therefore
fail migration even though its application source is valid.

Verified recovery:

1. Inspect the isolated default queue and document locks.
2. Verify every queued job belongs to the synthetic site.
3. Verify the exact queued method, document type, document
   name and action.
4. For the observed Role Profile case, allowlist:
   - Method: frappe.model.document.execute_action
   - DocType: Role Profile
   - Action: update_all_users
5. Execute the isolated default queue in burst mode:

       bench worker --queue default --burst

6. Verify each expected job finished successfully.
7. Verify the affected document locks were released.
8. Verify the default queue is empty.
9. Preserve unrelated queues and jobs.
10. Resume the interrupted migration.

Do not flush Redis, blindly delete document lock files or
execute an unrestricted mixed queue.

This recovery was proven with five Role Profile jobs.
Two pending long-queue jobs were preserved during recovery.

The isolated burst-worker procedure is not blanket
authorization to drain a production queue.

## 6. Physical schema and activation ordering

Verify actual database columns and indexes rather than
relying exclusively on successful migration exit codes.

Frappe MariaDB schema synchronization can assign different
physical names to the same indexed column:

- Fresh table creation: `ticket`
- Existing table alteration: `ticket_index`

Both layouts were independently verified.

DocType `search_index: 1` establishes indexing intent,
not a guaranteed physical index name.

Use the installed framework's column-based lookup:

    frappe.db.get_column_index(
        "tabTELECTRO Task Notification Intent",
        "ticket",
        unique=False,
    )

The P2.2B application accepts the two verified names and
requires a suitable nonunique, full-column BTREE index.

It uses fixed, allowlisted SQL fragments to retain
FORCE INDEX behaviour without accepting arbitrary
SQL identifiers.

Missing or unsuitable index metadata fails closed.

Do not create duplicate indexes or rename production
indexes merely to satisfy application code.

### 6.1 Scoped schema synchronization

When only an existing DocType schema requires preparation,
consider a supported scoped reload instead of a broad
migration, subject to dependency analysis.

Verified in canonical DEV for P2.2B:

    bench --site frontend reload-doc \
      ftelephony doctype telectro_task_notification_intent

    bench --site frontend clear-cache

With affected request and worker processing suspended,
promote the qualified DocType JSON first.

Verify physical schema compatibility before activating
the remaining application source.

If synchronization fails, retain maintenance isolation
until partial source and schema changes are reconciled.

This procedure is not a replacement for the production
release runbook or required production migrations.

## 7. Regression design and execution

Record exact method selection and execution counts.
Require an unqualified unittest OK result unless a
different acceptance contract is explicitly authorized.

Do not count expected setup failures as successful
business-logic execution.

Preserve failed attempts in separate evidence logs.
Investigate actual failures before rerunning tests.

### 7.1 Native realtime lifecycle events

Notification Log insertion can generate multiple
framework realtime publications, including:

- notification
- doc_update
- list_update

Assert exact event-specific cardinality and arguments,
rather than the total number of publish_realtime calls.

The expected native notification contract is:

    frappe.publish_realtime(
        "notification",
        after_commit=True,
        user=recipient,
    )

A mocked publication contract does not establish actual
browser Socket.IO reception.

### 7.2 Deterministic fixture identity

Frappe autoname can overwrite a name supplied before
document insertion.

Where deterministic immutable evidence names are needed
for regression purposes, control naming at the appropriate
test-only insertion boundary.

For reopening evidence, interception of the app-owned
PrivateTicketEvidence.db_insert method was sufficient.

Preserve real database insertion and lifecycle operations.
Do not mutate immutable evidence after capture.

Verify the resulting persisted fixture identity before
asserting the intended business behaviour.

### 7.3 Repeatable-read transaction snapshots

A request executed on another database connection may
commit successfully while the test's existing connection
continues reading its earlier snapshot.

For committed-state verification, use a fresh connection
or explicitly discard the stale read transaction.

Do not roll back uncommitted business writes merely to
refresh a verification snapshot.

Distinguish stale verification reads from actual
persistence failures.

### 7.4 Negative controls

When correcting a subtle authority or chronology defect,
prove that the regression detects the original defect.

For P2.2B, the original name-descending selector was
substituted for chronological ordering at the genuine
database query boundary.

The original selector selected the older reopening.
The corrected selector selected the newer reopening.

The expected chronology assertion failed under the
negative control.

For missing-index rollback, simulate unavailable index
metadata through the native lookup boundary.

Verify that the attempted status transition occurred,
the application savepoint restored persisted state,
and a subsequent caller commit did not leak the rejected
transition.

Do not perform destructive schema manipulation in
canonical DEV or production for negative-path testing.

### 7.5 UCC, Structured Email Intake and Reporting release validators

Use the Phase 5 procedure in the production runbook for the offline
candidate proofs. For the database regressions, use the established
four-service qualification topology with service names `bench`, `db`,
`redis-cache` and `redis-queue`. Give each attempt its own
`ucc-qual-<unique-suffix>` project and private staging directory. Use
the project-owned `<project>_isolated` bridge with `internal: true`,
IPv6 disabled and `com.docker.network.bridge.gateway_mode_ipv4: isolated`.
Use the Bench image with entrypoint `["/bin/sleep", "infinity"]`,
working directory `/home/frappe/frappe-bench` and user `frappe`.
Mount `bin/release-validators` read-only at
`/qualification/release-validators`.

Before creating resources, retain the reviewed, redacted Compose model,
full local image IDs and platform. Verify the project name, every declared
volume name and the network name are unused, and use private synthetic
secrets. After startup and before provisioning, run the launcher with
`--inspect-only`. It records actual container and network membership,
image IDs, absence of published ports, the idle Bench process and exclusive
ownership of all volume mounts. On Docker Desktop the idle-process
check accepts the pinned executable's exact Rosetta invocation and
verifies its PID. The launcher also resolves Docker Desktop's host-mount
prefix before comparing bind paths. Review the remaining project-specific
provisioning inputs and keep the Bench isolated while installing or
migrating. Follow the existing allowlisted Role Profile recovery procedure
if needed. Return to an idle Bench with no registered queue workers before
the validator runs.

Use a single synthetic site on each Bench. For Structured Email Intake use
the on-disk name `frontend`, which its existing concurrency fixtures
explicitly open. The UCC validator also supports a single `.invalid` site
when the selected tests use the active site. In either case set
`host_name` to `http://<project>.invalid`. Set `allow_tests=1`,
`mute_emails=1` and `pause_scheduler=1`. Configure the observed database and
Redis endpoints, generate a fresh site encryption key using Section 4.1,
and leave structured and dedicated email activation disabled. The validator
preflight cross-checks the site and configured service endpoints against
the host inspection and the network routes in the running Bench. It
requires an empty operational fixture baseline. The known native welcome
Ticket, linked Helpdesk sample records and standard file folders are verified
and preserved. The native welcome Communication is checked against its
Ticket and the packaged sample before it enters the protected baseline.
The launcher seeds disabled Helpdesk, Routing and PABX mailboxes on a
fictional host, synthetic customer bridges, campuses, Partner, staff, team and
Company, and rebuilds the disposable Location tree.

After provisioning, run from the host and retain stdout, stderr and the exit
status. Run once per fresh project and repeat with `intake` on its own
fresh disposable site.

```bash
python3 bin/release-validators/validate-isolated-site.py ucc \
  --project "$QUALIFICATION_PROJECT" --site frontend \
  --runtime-id "$QUALIFICATION_RUNTIME_IMAGE_ID" \
  --db-id "$QUALIFICATION_DB_IMAGE_ID" --redis-id "$QUALIFICATION_REDIS_IMAGE_ID" \
  --staging "$QUALIFICATION_STAGING"
```

Use `--source-overlay` only for an explicitly identified source-overlay
qualification. Record the pinned base image and all overlay hashes.
For release acceptance use the immutable candidate with no app-source
bindings. Use the production runbook for the required log markers.

For Reporting, provision a separate fresh migrated `frontend` site using the
same infrastructure and immutable image ID. Keep Time Booking dormant and
commercial activation settings unset or off. Before any seed mutation, the
launcher checks ownership and isolation and the validator checks the site
configuration, installed Reporting contract and dormant access. Run from
the host and retain the transcript and exit status:

```bash
python3 bin/release-validators/validate-isolated-site.py reporting \
  --project "$QUALIFICATION_PROJECT" --site frontend \
  --runtime-id "$QUALIFICATION_RUNTIME_IMAGE_ID" \
  --db-id "$QUALIFICATION_DB_IMAGE_ID" --redis-id "$QUALIFICATION_REDIS_IMAGE_ID" \
  --staging "$QUALIFICATION_STAGING"
```

The shared seed creates `ucc-technician@example.invalid` and `UCC Synthetic
Company`. The Reporting seed adds the linked active Employee, `UCC Reporting
Technician`, and the fictional `Boschendal` HD Customer. It adds
`ucc-reporting-supervisor@example.invalid` with the packaged Agent, Support
Team and Supervisor Governance roles. It verifies the Technician identity,
unused grant scope, Supervisor HD Customer read and Timesheet read denial
before committing the seed for the two test processes.

Require zero exit status,
`PHASE2_REPORTING_CONTAINMENT_PACKAGED_CONTRACT=PASS`,
`PHASE2_REPORTING_CONTAINMENT_ACCESS_PATHS=PASS`,
`PHASE2_REPORTING_CONTAINMENT_OFFLINE_TESTS=57`, and
`PHASE2_REPORTING_CONTAINMENT_SEMANTIC_VALIDATION=PASS`. Also require
`RELEASE_ISOLATED_INFRASTRUCTURE=PASS`,
`RELEASE_ISOLATED_SITE_PREFLIGHT=PASS`,
`PHASE2_REPORTING_CONTAINMENT_INSTALLED_CONTRACT=PASS`,
`RELEASE_ISOLATED_SYNTHETIC_FIXTURES=PASS`,
`REPORTING_SYNTHETIC_READER_WITHOUT_TIMESHEET_ACCESS=PASS`,
`PHASE2_REPORTING_CONTAINMENT_SITE_TESTS=2` and
`PHASE2_REPORTING_CONTAINMENT_SITE_VALIDATION=PASS`. Keep the separate
Phase 5 offline invocation and its evidence. Follow Section 9 for
owned-resource cleanup after evidence capture.

Qualify a clean installation and two upgrade migration passes from the
reviewed predecessor. In the synthetic upgrade migration proof, record
existing Intent names, business fields and their delivery states before
upgrade and after each migration using independent committed reads.
Include representative legacy Intents without delivery context and existing
Data Request state. Verify history is preserved, no authority context or
new delivery eligibility is fabricated, and effective transport remains
disabled. Verify the required UCC physical schema and the index selected by
the application resolver. Preserve the two migration outputs and any
interrupted attempt. Use a separate upgrade-path site with an empty
business baseline for the full UCC regressions when the historical
migration proof uses retained rows.

For the historical upgrade, retain the Managed Email storage and
reservation dispositions and the approved activation and job state
comparisons required by the
[production runbook](production-runtime-release.md#configuration-and-evidence-to-preserve).
Use the same artifact-prepared Migration Packaging validator for
`--site-clean` after clean install and `--site-upgrade` after each upgrade
pass, as specified in Phase 5. Qualify each supported physical Ticket
index layout on an isolated site.

The dedicated UCC validator captures exact record identities and row hashes
from independent read-only MariaDB connections before and after regression
execution. It also checks public and private attachment content hashes.
A changed row, an added row, or a missing row fails the gate, including when
total counts agree. After a regression failure, retain the fresh
containment output and leave the residual state available for investigation.
A passing subset or successful containment check cannot substitute for
the complete site result.

#### PR #436 Assignment Rule authorization evidence (D1)

The accepted B1.7 correction is identified by patch SHA-256
`b107f9c1c57a01b0864cc6e97671df7ee197510999ede609cad8798845c63948`
on base `073392b037ed497da9fbdac65d3da03b8dca9539`. Record the final source
commit at source freeze and verify the three reviewed files against the
candidate. The UCC site validator already selects the same 21 focused
identities, with 13 in `test_hd_ticket_assignment_authority` and eight in
`test_hd_ticket_assignment_lifecycle`. Keep the existing UCC count and
identity contract. [Authorization regressions](../../apps/telephony/telephony/tests/test_hd_ticket_assignment_authority.py#L139) ·
[Native lifecycle regressions](../../apps/telephony/telephony/tests/test_hd_ticket_assignment_lifecycle.py)

The reviewed source-overlay run executed the 21 focused tests. A separate
physical MariaDB and Redis proof on the overlay observed an inline
assignment, six native RQ jobs with the original requester, a successful
native worker invocation and denial after disabling the requester.
Protected records and unrelated synthetic Tickets matched. Preserve the
original B1.7 harness and its evidence. These results precede
qualification of the final immutable image.

For the final immutable candidate retain the 21 focused results in the
existing UCC site log. Use the separately identified private B2.1
package containing `run-worker-proof-b2-1`, `site-proof-b2-1.py`,
`d1-source.sha256` and `WORKER-SHA256SUMS`. Reconcile its manifest against
the independently reviewed package before running it. Use its own fresh,
migrated `frontend` project with the same immutable image. Keep scheduled
work, registered workers and transport disabled. Use the read-only
validator bind from the approved candidate checkout. The helper calls
`validate-isolated-site.py ucc --inspect-only` without
`--source-overlay`, checks the inspected image and executes the harness in
that Bench. The harness checks site and database isolation and provisions
its synthetic fixtures.

```bash
(cd "$B2_1_EVIDENCE" && shasum -a 256 -c WORKER-SHA256SUMS)
bash "$B2_1_EVIDENCE/run-worker-proof-b2-1" "$CANDIDATE_CHECKOUT" \
  "$QUALIFICATION_STAGING" "$QUALIFICATION_PROJECT" \
  "$QUALIFICATION_RUNTIME_IMAGE_ID" "$QUALIFICATION_DB_IMAGE_ID" \
  "$QUALIFICATION_REDIS_IMAGE_ID"
```

Retain the inspection, full image ID, source commit and manifests, inputs,
executing source hashes, invocation and worker exit statuses, transcripts,
and exact resource cleanup evidence. Require both exit statuses to be
zero, exactly six `D1_QUEUED_TICKET_BINDING=` rows, and the exact markers
`D1_SIX_CREATION_BINDINGS=PASS` and `D1_WORKER_PROOF_B2_1=PASS`. Each
row must record the RQ job ID, site, exact queued and persisted Ticket
names and creation values, bound requester and Frappe job user. Match the
queued creation to `str(ticket.creation)` from the committed Ticket using
the application's identity convention. Require the authorized inline and
worker assignments, disabled-requester denial and unchanged protected
records and unrelated Tickets. Review the expected revoked-requester
`PermissionError` against the final state checks. Automatic retry context
loss remains outside the executed physical proof.

#### Protected runtime readiness rehearsal

Use the production runbook's [protected readiness contract](production-runtime-release.md#protected-runtime-readiness)
on a disposable predecessor site before migration. Use the candidate
image and the pinned frontend image on the internal isolated network.
Complete launcher inspection with the idle four-service topology first.
For the HTTP rehearsal, start only the candidate Gunicorn process in the
inspected Bench and a temporary nginx frontend on that network, with no
published ports or production mounts. Set the nginx site header to the
synthetic site and set its backend to the Bench service. Pause the
scheduler and keep workers and dispatchers absent. Capture direct and
internal routed HTTP status and bodies, nginx reload and process evidence,
the site-aware database result, and the Compose health command's exit
while ordinary maintenance is enabled. Verify the expected
`503 SessionStopped` on both paths. On this synthetic site only, verify
HTTP 200 and `pong` after the simulated approved maintenance removal
and reconcile the Docker health result. If the qualification Bench has
no Docker healthcheck, exercise the exact production health command and
record its exit; Docker health itself is then verified during production
R3. Remove the temporary frontend and stop Gunicorn before rerunning the
launcher inspection or starting another qualification gate. Retain the
transcript and exact cleanup evidence.

## 8. Evidence preservation

Before destroying the isolated runtime, preserve:

- Exact base commit and authorized source manifest.
- Final accepted source files.
- Independently applicable binary-capable Git patch.
- Regression commands, runner and qualification helpers.
- Successful and failed regression logs.
- Schema and migration evidence.
- Negative-path evidence.
- Post-test database containment results.
- Complete evidence SHA-256 manifest.

Use temporary Git indexes where appropriate to generate
and independently verify the patch without changing
the normal Git staging area.

Keep operational evidence private.

Do not publish site configuration, database credentials,
encryption keys, raw customer data or unreviewed logs.

A source patch and evidence package are not substitutes
for committing accepted source into the repository.

## 9. Isolated runtime cleanup

After evidence integrity has been verified:

1. Inventory exact qualification containers.
2. Inventory their networks and mounted volumes.
3. Verify exclusive ownership of all affected resources.
4. Account for anonymous image-declared volumes.
5. Remove only authorized qualification resources.
6. Verify containers, volumes and networks are absent.
7. Preserve cleanup evidence with its own checksum.

For a verified Compose-managed qualification project,
use its exact project-specific wrapper for:

    docker compose down --volumes

Do not run this against canonical DEV or production.

Standalone containers created through `docker run`
require their own exact resource cleanup procedure.
They are not removed by unrelated Compose operations.

Never use a global Docker prune as qualification cleanup.

Where previous evidence preservation is uncertain,
stop residual containers without deleting their data.

Include residual qualification resource inventory in daily
startup and end-of-slice closure.

Preserve established BuildKit builder containers.

## 10. Canonical DEV promotion

After isolated acceptance:

1. Verify host branch, base commit and clean working tree.
2. Verify destination source compatibility.
3. Verify email and scheduler containment.
4. Suspend affected request and background processing.
5. Confirm workers are idle and relevant queues are clear.
6. Create a database backup and verify gzip integrity
   and checksum.
7. Prepare the required physical schema.
8. Promote only accepted source paths into canonical DEV.
9. Verify all promoted file hashes.
10. Activate the backend and verify effective controllers.
11. Verify worker source and site configuration identity.
12. Resume authorized services.
13. Verify worker registration and HTTP availability.
14. Synchronize accepted source back to the host repository.
15. Commit, push and record the remote PR checkpoint.

A compressed-file integrity check is not a tested restore.

Do not regenerate the existing site encryption key.

Do not fabricate authority context for historical
notification records.

A disabled dedicated email dispatcher must remain
disabled until its separate activation gate is approved.

## 11. Exact-path source synchronization

Prefer the established repository pull helpers for normal
container-first development.

Inspect their selection scope before using write mode.

The current Telephony helper supports tracked-source
synchronization and explicitly included new files, but
does not restrict tracked files to an exact allowlist.

If unrelated container work exists, use a reviewed
manifest-driven synchronization:

- Retrieve only approved paths from canonical DEV into
  private temporary staging.
- Verify every retrieved hash against accepted evidence.
- Verify all host destinations before writing any files.
- Copy only approved paths.
- Verify exact tracked and untracked change scope.
- Verify unrelated files remain unchanged.
- Run git diff --check.

This method was proven for the eleven P2.2B source files.

Future tooling improvement: support an explicit
--manifest or --only selection mode in the established
pull helpers, retaining dependency and fixture safeguards.

## 12. DEV infrastructure troubleshooting

### 12.1 HTTP communication path

If a healthy Docker stack returns empty HTTP replies:

1. Probe the backend listener from inside its container.
2. Probe the internal frontend HTTP endpoint.
3. Validate Nginx configuration and inspect relevant logs.
4. Inspect published host port ownership.
5. Compare IPv4 and IPv6 independently.

Useful Mac diagnostics:

    lsof -nP -iTCP:8080 -sTCP:LISTEN

    curl --noproxy '*' -4 -fsS \
      http://localhost:8080/api/method/ping

    curl --noproxy '*' -6 -fsS \
      http://localhost:8080/api/method/ping

A VSCode Dev Containers port-forwarding listener can
compete with Docker Desktop's published host port.

Inspect the VSCode Ports panel before changing Docker
networking or restarting Docker Desktop.

### 12.2 Full Compose recreation

The established DEV workflow may require a complete
Compose down/up cycle to restore consistent runtime state.

Before recreation:

- Synchronize and preserve accepted application source.
- Identify unrelated container-only development changes.
- Verify persistent database and application storage.
- Review startup hooks and service dependencies.
- Preserve mail and scheduler isolation.
- Do not use down --volumes.

Do not assume an unrestricted up -d preserves stopped
services or existing email containment.

After recreation, verify source identity, service state,
schema compatibility, worker registration and HTTP access.

### 12.3 Shell diagnostic searches

With set -e enabled, grep returning no matches terminates
a script unless the return status is handled.

Distinguish optional diagnostic searches from mandatory
acceptance assertions.

Do not suppress actual mandatory validation failures.

## 13. Production safeguards

Applicable lessons must be incorporated into the existing
production release procedure through reviewed changes.

In particular:

- Verify preservation of the existing encryption key.
- Verify physical schema and application activation order.
- Assess migration-related document locks and queued jobs.
- Verify actual runtime source and image identity.
- Keep production data and historical authority intact.
- Do not create synthetic production Tickets.
- Preserve all existing release validators and review gates.
- Keep real relay activation separate from source rollout.

No isolated recovery procedure authorizes production
mutation by itself.

## 14. Initial acceptance record: UCC P2.2B

Date: 2026-12-11

Base commit:
e111e55b7544e96a864272e9f428a183a66d2bfa

Qualification runtime image:
telectro/erpnext-runtime:prod-20261207-a1206c1

Framework versions:

- Frappe 15.96.0
- ERPNext 15.94.1
- Helpdesk 1.18.1
- Telephony 0.0.1
- MariaDB 10.6.24

Accepted results:

- Original candidate regressions: 33/33 PASS.
- Final consolidated regressions: 42/42 PASS.
- Upgrade-style index regressions: 5/5 PASS.
- Missing-index transaction rollback: 2/2 PASS.
- Chronology negative control: PASS.
- Final isolated database containment: PASS.
- Accepted source identity: 11/11 PASS.
- Independently applied patch identity: PASS.
- Private acceptance package: 51 artifacts verified.
- Isolated containers removed: 4/4.
- Isolated volumes removed: 6/6.
- Isolated network removed: PASS.
- Canonical DEV scoped schema preparation: PASS.
- Canonical DEV source identity: 11/11 PASS.
- Effective controller resolution: 3/3 PASS.
- Worker source identity: 11/11 each.
- Worker registration: 2/2 PASS.
- Historical Intent count preserved: 9/9.
- Host repository source synchronization: 11/11 PASS.

Outstanding at this documentation checkpoint:

- Actual browser lifecycle and Socket.IO acceptance.
- Actual SMTP relay, TLS and mailbox delivery acceptance.
- Mac IPv4 HTTP access: blocked by a competing listener.
- Full Compose recreation: not yet executed.
- Production release and relay activation: not started.

Two older standalone qualification environments were
identified and stopped, eight containers in total.
Their final deletion remains subject to evidence review.

Stopping those containers did not resolve the IPv4
HTTP failure.

Internal backend, internal frontend and host IPv6 HTTP
probes returned HTTP 200 and pong.

VSCode Code Helper was observed listening on IPv4
127.0.0.1:8080, while Docker Desktop served IPv6.
Removal of that forwarding conflict remains unverified.

The private acceptance package and separate cleanup
checksum are retained locally. They are not committed
wholesale to the repository.

Do not repeat accepted qualification proofs without
a concrete defect, source change or release requirement.
