# Production Runtime Release Runbook

## Status

Canonical operational runbook for deploying durable application-runtime releases to the Telectro ERPNext / Helpdesk production environment.

This procedure was established from the production deployments performed on 15–16 July 2026.

## Purpose

This runbook defines the repeatable procedure for promoting a merged repository change into the Telectro production runtime.

It exists because the production VM is deliberately not a Git working copy.

The production environment is an artifact target consisting of:

- a deployed application directory;
- immutable Docker runtime images;
- durable site, database, Redis, asset, and log storage;
- a production environment file;
- deployment evidence retained on the VM.

The authoritative source remains:

- the GitHub repository;
- the clean local Git checkout;
- the exact merged commit used to build the release;
- the immutable image and transfer archive created from that commit.

The procedure is intended to ensure that every production release is:

- traceable;
- repeatable;
- narrowly scoped;
- reversible where technically possible;
- supported by explicit evidence;
- verified at runtime, database, HTTP, and user-interface levels where applicable.

## Scope

This runbook covers routine durable application-runtime releases for the existing production site:

```text
erp.telectro.co.za
```

It includes:

- release identification;
- local Git and source preflight;
- source-artifact creation;
- runtime-image build and validation;
- image archive creation and transfer;
- production image loading;
- fresh site backup;
- production environment update;
- selective runtime-service recreation;
- frontend nginx reload;
- site migration;
- cache clearing;
- site-aware database validation;
- changed-function execution;
- direct and routed health checks;
- browser-level verification;
- evidence capture;
- runtime rollback.

This runbook does not replace:

- initial production-host provisioning;
- firewall, DNS, certificate, or reverse-proxy administration;
- database-restore incident procedures;
- disaster recovery;
- general Docker-host maintenance;
- the broader production architecture and readiness guidance in `production-deployment.md`.

Urgent live-source corrections are treated as an exception and are described only to define their boundaries. They are not the normal deployment path.

## Related documents

- `docs/runbooks/production-deployment.md`
  - production architecture;
  - infrastructure responsibility boundary;
  - production Compose shape;
  - host and app-layer readiness;
  - initial deployment requirements.

- `docs/runbooks/bench-verification.md`
  - proof discipline;
  - source-of-truth hierarchy;
  - fresh Bench and browser verification principles.

- `docs/runbooks/pilot-docs-index.md`
  - canonical documentation map;
  - document ownership and navigation.

- `docs/runbooks/isolated-candidate-qualification.md`
  - isolated runtime qualification and evidence preservation;
  - schema compatibility and migration recovery lessons;
  - controlled source promotion and resource cleanup.

## Production deployment model

### Source of truth

The authoritative release source is:

```text
GitHub repository:
pienaahj/telectro-helpdesk-poc

Normal production release branch:
main
```

Every release must identify:

```text
release ID
source branch
full commit SHA
previous production image
candidate production image
image archive SHA-256
image config digest
site name
migration requirement
changed production artifacts
evidence paths
```

The production VM must not become an independently maintained source-code fork.

Do not perform routine production releases through:

```text
git pull
git checkout
git merge
live branch creation
manual conflict resolution
ad hoc source editing
```

### Production host

```text
Host:
erp.telectro.co.za

SSH/VPN address:
172.44.50.100

Application root:
/opt/telectro/erpnext/app

Production environment file:
/opt/telectro/erpnext/app/.env.production

Staging root:
/opt/telectro/erpnext/staging/<release-id>

Evidence root:
/opt/telectro/erpnext/deploy-evidence

Site:
erp.telectro.co.za
```

### Runtime image

The durable application release is selected by:

```text
ERPNEXT_IMAGE=telectro/erpnext-runtime:<immutable-release-tag>
```

A release tag must never be reused for different image contents.

Recommended format:

```text
prod-YYYYMMDD-<short-commit>
```

Example:

```text
prod-20260716-83f6147
```

### Long-running application services

The following five services use the custom runtime image and form the normal application-runtime replacement set:

```text
backend
websocket
queue-short
queue-long
scheduler
```

These five services must use the same immutable runtime image.

### One-shot setup services

The following services are not part of a routine release:

```text
configurator
create-site
```

They must not be started or recreated during a normal update to an existing production site.

### Post-migration infrastructure proof

The following infrastructure services remain unchanged unless a release explicitly requires an infrastructure change:

```text
db
redis-cache
redis-queue
frontend
```

At the time this runbook was established:

```text
MariaDB:
mariadb:10.6

Redis:
redis:6.2-alpine

Frontend:
frappe/erpnext:v15.94.1
```

The frontend container is intentionally separate from the custom application runtime image.

It normally remains the same container during an application release, but its nginx process must be reloaded after the backend container is recreated.

## Non-negotiable deployment principles

### Production is an artifact target

A durable production release must be traceable to all of the following:

```text
merged Git commit
source artifact
immutable runtime-image tag
image archive
archive checksum
embedded image content
production environment setting
running container image
migration state
database validation
functional smoke proof
HTTP proof
browser proof where applicable
deployment evidence
```

A source marker alone is not runtime proof.

A rendered Compose image alone is not running-container proof.

A successful migration alone is not functional proof.

### Verify the current state before changing it

Every deployment begins by proving the current production state.

At minimum, record:

- active `ERPNEXT_IMAGE`;
- runtime container IDs;
- configured container images;
- service states;
- restart counts;
- backend health;
- frontend, database, and Redis state;
- current routed `/api/method/ping` result;
- current environment-file hash;
- available disk space;
- latest backup state.

Never infer current production state from a prior handover or previous evidence file.

### One gate at a time

Do not combine the complete release into one large terminal paste.

The release must be divided into explicit gates such as:

1. local source proof;
2. image build;
3. candidate image validation;
4. image archive creation;
5. transfer and checksum proof;
6. production image load;
7. fresh backup;
8. environment update and Compose render;
9. runtime recreation;
10. nginx reload and HTTP proof;
11. migration;
12. cache clear and database verification;
13. functional and browser proof;
14. final evidence.

Each gate must:

- have one narrow purpose;
- print clear success markers;
- stop before the next state-changing gate;
- retain enough output to diagnose failure.

### Use site-aware production wrappers

Use the repository-controlled production wrappers wherever available.

Examples:

```bash
./bin/prod-compose.sh
./bin/prod-bench.sh
./bin/prod-migrate.sh
./bin/prod-render-compose.sh
```

Do not replace them with plain `docker compose` or raw Frappe initialization unless the runbook explicitly requires and proves that method.

### Recreate only the five runtime services

A normal application release recreates only:

```text
backend
websocket
queue-short
queue-long
scheduler
```

Do not recreate:

```text
frontend
db
redis-cache
redis-queue
configurator
create-site
```

unless a separately reviewed release explicitly requires it.

### Reload nginx after every backend recreation

Recreating `backend` normally gives it a new Docker-network IP address.

The existing frontend nginx workers may continue using the previously resolved backend IP even after Docker DNS resolves `backend` correctly.

The proven failure pattern is:

```text
backend container:
healthy

direct backend ping:
200 {"message":"pong"}

frontend Docker DNS lookup:
new backend IP

nginx upstream log:
old backend IP

routed frontend response:
502 Bad Gateway
```

Therefore, after every backend recreation:

1. prove backend process readiness and the direct response appropriate to
   the approved release state;
2. run `nginx -t` and `nginx -s reload` in the existing frontend container;
3. prove the routed response and the unchanged frontend container ID.

Use the [protected readiness contract](#protected-runtime-readiness) while
ordinary Frappe maintenance mode is active. Require Docker health and
direct and routed HTTP 200 with `pong` at the approved operational boundary.

The same nginx reload is mandatory after recreating the previous backend during runtime rollback.

### Prove both direct and routed application health

Record both paths against the approved site state. The operational
responses are shown below. During ordinary maintenance, use the
[protected runtime readiness](#protected-runtime-readiness) criteria.

Direct backend proof:

```text
backend container
→ localhost:8000
→ Frappe
→ pong
```

Routed application proof:

```text
VM frontend binding
→ nginx
→ backend container
→ Frappe
→ pong
```

A healthy backend with a failing routed path indicates a frontend, nginx, Docker-network, or reverse-proxy problem rather than proof that the candidate runtime is defective.

### Take a fresh verified backup before the runtime switch

The backup must be taken immediately before the runtime image is activated.

The backup is not proven merely because the Bench command exits successfully.

For each of the four matching backup artifacts, record:

```text
filename
common backup prefix
non-zero size
SHA-256
```

The expected artifacts are:

```text
site configuration backup
database backup
public files archive
private files archive
```

Do not assume one archive extension. Production backups may use `.tar`, `.tgz`, or another Bench-supported extension.

### Update only the intended environment line

For a routine runtime release, update exactly:

```text
ERPNEXT_IMAGE=<candidate-image>
```

Before changing it:

- record the environment-file hash;
- prove exactly one `ERPNEXT_IMAGE` line exists;
- create an exact timestamped backup.

After changing it:

- prove non-image lines are unchanged;
- render production Compose;
- prove required services resolve to the candidate image;
- prove no service still resolves to the previous runtime image;
- prove the frontend image setting is unchanged;
- prove the running containers remain on the previous image until recreation.

### Do not restart Docker to solve a release-build problem

A healthy production Docker daemon must not be restarted merely because image pull or build DNS is unreliable.

The established fallback is:

```text
build outside production
→ docker save
→ compress
→ checksum
→ transfer
→ docker load
```

Do not interrupt the complete production stack to make the VM act as an image builder.

### Use exact success markers and reject hidden failures

A command exit status of `0` is not sufficient when:

- an interactive console is involved;
- output is piped through `tee`;
- embedded Python performs assertions;
- a tool can print a traceback without correctly propagating failure.

Each validation must require:

- an exact success marker;
- successful command status;
- absence of known failure patterns;
- post-action health proof.

Known failure patterns include:

```text
Traceback
AssertionError
OperationalError
ProgrammingError
FileNotFoundError
SyntaxError
502 Bad Gateway
```

### Browser proof is mandatory for UI-sensitive releases

Browser-level proof must be completed before closing a release that changes:

```text
Workspace layout
Workspace links
report visibility
report navigation
roles or permissions
customer portal behavior
partner workspace behavior
user-facing labels
user-facing actions
```

An empty report result such as `Nothing to show` is valid when the report executes successfully and no production records match.

For non-UI releases, browser proof remains release-specific but must still be considered during release planning.

### Deployment evidence is part of the release

Evidence must be written under:

```text
/opt/telectro/erpnext/deploy-evidence
```

A release is not complete until:

- the final evidence file exists;
- its exact path is recorded;
- the final success marker is present;
- the daily handover records the commit, image, migration result, and proof state.

### Release hardening lessons from `20260722-514ce4c`

The durable runtime release completed on 2026-07-22 exposed several operational failure modes that must be treated as permanent release rules.

#### Release-state files must be shell-safe

Release-state files must:

- define their allowed keys centrally;
- reject missing, duplicated, renamed, unknown, or empty required keys;
- serialize values safely;
- remain valid when values contain spaces or shell-special characters;
- be written to a temporary file first;
- use mode `0600`;
- pass `bash -n` before replacing the previous state file;
- preserve the previous valid state when validation fails.

Do not write raw values directly as unquoted `KEY=value` lines.

Use a proven shell serializer such as Python `shlex.quote()`.

This failure must remain covered by regression testing:

```text
PRODUCTION_BROWSER_SCREENSHOT_FILENAME=TELECTRO Assignment Handoff Log.png
```

A valid release-state file must remain safely sourceable when this value is present.

#### Detach standard input in SSH-fed execution

A nested wrapper or command executed from a script supplied through:

```bash
ssh <production-host> bash -s
```

may consume the remainder of the SSH script through inherited standard input.

Unless a command intentionally receives a separately supplied input stream, invoke it with:

```bash
<command> < /dev/null
```

This applies especially to:

- `bin/prod-bench.sh`;
- `bin/prod-migrate.sh`;
- Bench commands;
- Docker Compose execution;
- interactive-capable tools;
- wrappers that ultimately call `exec`.

`bin/prod-bench.sh` enforces this isolation internally with:

```bash
exec </dev/null
```

Wrappers that delegate to `bin/prod-bench.sh`, including `bin/prod-migrate.sh`, inherit that protection. Their callers do not need to repeat `< /dev/null`.

Other commands and wrappers that do not pass through this protected boundary must still detach standard input explicitly.

Post-command validation must never be placed after a command that can consume the parent script’s remaining standard input unless:

- the command detaches stdin internally;
- the caller supplies `< /dev/null`; or
- the command intentionally receives a separate, controlled input stream.

The protected boundary is verified by:

```bash
./tests/bin/test-prod-bench-stdin-detachment.sh
```

The regression test requires all of these markers:

```text
MOCK_COMPOSE_STDIN_EOF=YES
WRAPPER_STATUS=0
POST_WRAPPER_MARKER
TEST_STATUS=0
PROD_BENCH_STDIN_DETACHMENT_REGRESSION=PASS
```

#### Migration evidence must be replay-safe

Immediately before migration begins, write a persistent started sentinel.

Preserve separate evidence files for:

```text
migration-started.env
migration-completed.env
migration-failed.env
migration-review-required.env
migration-output.log
```

The repository-controlled wrapper writes these records beneath:

```text
<evidence-dir>/releases/<release-id>/production-migration/
```

Normal terminal states use:

```text
migration-completed.env
migration-failed.env
```

Ambiguous states use:

```text
migration-review-required.env
```

A review-required record is written when:

- migration output cannot be captured reliably;
- migration has executed but its finished UTC timestamp cannot be obtained;
- migration completes but its completion record cannot be committed;
- migration fails but its failure record cannot be committed.

The review record preserves the migration command status, output-capture
status, evidence path, available UTC timestamps, and an explicit review
reason.

When the post-action UTC timestamp cannot be obtained, the review record uses:

```text
MIGRATION_REVIEW_UTC=UNAVAILABLE
MIGRATION_TIMESTAMP_STATUS=<timestamp-command-status>
MIGRATION_REVIEW_REASON=FINISHED_TIMESTAMP_FAILED
```

This records the unavailable timestamp honestly while preserving the known
migration and output-capture results.

Once `migration-started.env` exists:

- do not rerun migration automatically;
- first determine whether migration completed;
- distinguish migration failure from later evidence or validator failure;
- treat the database as potentially post-migration;
- do not automatically restore the previous runtime image without proving database compatibility.

Failure to capture completion evidence does not prove that migration failed.

A later cache, routing, parser, validation, or evidence failure must not trigger migration replay.

Before writing `migration-started.env`, `bin/prod-migrate.sh` atomically
claims the release-specific `production-migration` directory.

If that directory already exists, even when it is empty, the wrapper refuses
to run migration. The existing directory represents either another active
invocation or a previous attempt that requires operator review.

If the started record cannot be written, the wrapper removes the empty claim
directory only when it can prove that nothing was committed there. If that
cleanup fails, the directory remains as the replay guard and the wrapper
reports that review is required.

The contract is verified without Docker or production access by:

```bash
./tests/bin/test-prod-migrate-evidence.sh
```

Required final markers:

```text
SUCCESS_MIGRATION_EVIDENCE=PASS
FAILED_MIGRATION_EVIDENCE=PASS
AUTOMATIC_REPLAY_PROTECTION=PASS
ATOMIC_MIGRATION_START_CLAIM=PASS
STARTED_RECORD_GATE=PASS
OUTPUT_CAPTURE_FAILURE_CLASSIFICATION=PASS
EVIDENCE_COMMIT_FAILURE_CLASSIFICATION=PASS
FAILED_ACTION_EVIDENCE_COMMIT_FAILURE=PASS
POST_ACTION_TIMESTAMP_FAILURE_CLASSIFICATION=PASS
PROD_MIGRATE_EVIDENCE_REGRESSION=PASS
```

#### Preserve failed and recovery evidence

Do not delete or overwrite failed evidence after a corrected gate succeeds.

Preserve:

- the original failed output;
- recovery output;
- migration sentinels;
- previous environment state;
- original image-identity fields;
- backup manifests;
- parser failures;
- corrected final evidence.

Recovery evidence must add new facts rather than silently changing the meaning of previously recorded fields.

Record the reason for every recovery, including:

```text
SSH standard-input consumption
cross-store image identity
IPython globals/locals divergence
IPython prompt-prefixed evidence
macOS and GNU command incompatibility
unquoted shell-state values
```

#### Docker image identity is an evidence chain

Classic Docker and containerd may expose different top-level image IDs for an image loaded from the same archive.

Record separately:

```text
immutable image tag
archive SHA-256
archive manifest digest
embedded config digest
layer digests
local daemon image object
production daemon image object
```

Validate that the archive manifest references the expected config object and layers.

Do not overwrite the config-digest field with a daemon-reported manifest or image-object digest.

Do not rebuild or retransmit a valid candidate solely because the local and production daemons display different top-level image identities.

#### Bench console output is an interactive transcript

Bench console may return process status `0` while the transcript still contains a traceback or failed assertion.

Every evidence-producing console execution must require:

- an exact success marker;
- absence of known failure signatures;
- explicit console exit;
- captured input;
- captured output;
- an output SHA-256.

Reject at minimum:

```text
Traceback
AssertionError
OperationalError
ProgrammingError
FileNotFoundError
SyntaxError
NameError
```

IPython may prefix output with prompts such as:

```text
In [1]:
```

Evidence parsers must therefore locate markers and `KEY=value` tokens within transcript lines rather than assuming they begin at column one.

When executing compiled validation code through `exec`, use the same namespace for globals and locals:

```python
namespace = {}
exec(compiled_code, namespace, namespace)
```

Using separate global and local dictionaries can prevent comprehensions from resolving constants created by the validation code.

#### Interactive console and automated Bench execution are separate

Use:

```bash
./bin/prod-console.sh
```

only for an attended interactive production Bench console.

Do not use it for release automation, migration, evidence capture, piped execution, or SSH-fed scripts.

Use:

```bash
./bin/prod-bench.sh --site <site-name> <bench-command>
```

for non-interactive and automation-safe Bench execution.

#### Release tooling must remain portable

Local release tooling must support the macOS BSD userland as well as the Linux production environment.

Do not assume availability of:

```text
GNU find options such as -maxdepth
GNU-only rsync options
non-portable multiline awk syntax
Linux-only checksum commands
```

Prefer:

- Python `pathlib` for deterministic file discovery;
- POSIX shell constructs;
- explicit capability checks;
- `shasum -a 256` on macOS;
- `sha256sum` on Linux.

#### Migration-time assets should become immutable inputs

Helpdesk migration downloaded the following NLTK assets during release `20260722-514ce4c`:

```text
averaged_perceptron_tagger_eng
punkt_tab
brown
```

Investigate baking these assets into the immutable runtime image.

The runtime-image build should verify that the expected NLTK data paths exist before the candidate is accepted, reducing production migration’s dependency on outbound network availability.

## Release classification

Before touching production, classify the change.

### Type A — repository-only change

Examples:

- documentation;
- tests;
- unused development scripts;
- code not intended for the current production release.

Action:

```text
merge only
no production deployment
```

### Type B — urgent targeted source correction

Use only when:

- a narrowly defined production artifact is missing or incorrect;
- the exact required files are known;
- the source-only correction is reversible;
- waiting for the durable image release is operationally unacceptable;
- a durable image-backed release will follow.

Requirements:

- stage the exact source artifact;
- back up every target file;
- replace only explicitly approved files;
- preserve all production-local state;
- prove `.env.production` is unchanged;
- prove the running image is still the previous image;
- record the source-only state as temporary;
- reconcile the change into the next immutable image.

A Type B correction is not a completed durable release.

### Type C — durable runtime release

This is the standard production path.

It includes:

```text
merged clean source
immutable runtime image
candidate image proof
archive and checksum proof
production image load
fresh verified backup
exact environment update
selective runtime recreation
state-appropriate backend readiness proof
frontend nginx reload
state-appropriate direct and routed response proof
site migration when required
cache clear
site-aware database proof
functional execution
operational health proof at the approved boundary
browser proof where applicable
final evidence
```

## Standard durable runtime release procedure

The following phases are the canonical Type C release path.

Do not skip directly to a later phase because an artifact or image from an earlier attempt appears to exist. Re-prove every release-specific input.

## Phase 0 — define the release identity

**Execution context:** local Mac, clean repository checkout.

Create the release identity before building or transferring anything.

For the source-derived portion of a normal release identity, use the
repository-controlled preflight helper:

```bash
RELEASE_DATE=YYYYMMDD \
  ./bin/release-preflight.sh
```

`RELEASE_DATE` is an explicit operator input. Do not silently derive it from
the current wall-clock date. This keeps historical replay deterministic: the
same explicit release date and exact Git commit produce the same release ID.

The helper proves the Phase 1 Git source conditions before emitting:

```text
RELEASE_DATE
SOURCE_BRANCH
FULL_COMMIT_SHA
SHORT_COMMIT_SHA
ORIGIN_MAIN_SHA
AHEAD
BEHIND
RELEASE_ID
SOURCE_ARTIFACT

RELEASE_IDENTITY_DEFINED
LOCAL_GIT_RELEASE_PREFLIGHT_OK
```

The helper does not determine operator-supplied release metadata such as the
previous production image, candidate image, site name, migration decision, or
changed production artifacts.

Recommended release ID:

```text
YYYYMMDD-<short-commit>
```

Recommended immutable image tag:

```text
telectro/erpnext-runtime:prod-YYYYMMDD-<short-commit>
```

Example:

```text
RELEASE_ID=20260716-83f6147
IMAGE_TAG=telectro/erpnext-runtime:prod-20260716-83f6147
```

Record at minimum:

```text
RELEASE_ID
SOURCE_BRANCH
FULL_COMMIT_SHA
SHORT_COMMIT_SHA
PREVIOUS_PRODUCTION_IMAGE
CANDIDATE_IMAGE
SITE_NAME
SOURCE_ARTIFACT
SOURCE_TAR_SHA256
SOURCE_ARTIFACT_SHA256
IMAGE_ARCHIVE
IMAGE_ARCHIVE_SHA256
IMAGE_CONFIG_DIGEST
MIGRATION_REQUIRED
CHANGED_PRODUCTION_ARTIFACTS
```

The release ID, image tag, source commit, and evidence filenames must agree.

Do not reuse an existing image tag for rebuilt or changed contents.

Required marker:

```text
RELEASE_IDENTITY_DEFINED
```

## Phase 1 — local Git preflight

**Execution context:** local Mac, repository root.

Prove the current branch, commit, working-tree state, and remote relationship.

For a normal release, `bin/release-preflight.sh` is the executable form of
this gate. The commands below document the underlying proof and remain useful
for inspection and troubleshooting.

```bash
git branch --show-current
git rev-parse HEAD
git rev-parse --short HEAD
git status --short
git log -1 --oneline
git fetch origin
git rev-list --left-right --count HEAD...origin/main
```

For a normal production release, required conditions are:

- branch is `main`;
- working tree is clean;
- local `main` matches `origin/main`;
- the intended pull request is merged;
- the full commit SHA is recorded;
- no uncommitted fixture exports or generated files remain.

Local invalidity is rejected before remote access: a detached HEAD,
non-`main` branch, or dirty working tree must fail before `git fetch origin`
is attempted.

The helper then fetches `origin` and requires local `main` to match
`origin/main` exactly.

Do not build a production release from:

```text
an unmerged feature branch
a dirty working tree
a detached HEAD
a local commit not present on origin/main
```

Required marker:

```text
LOCAL_GIT_RELEASE_PREFLIGHT_OK
```

## Phase 2 — inspect and classify the change

**Human review gate:** this phase is deliberately not automated by the
Phase 0/1 or Phase 3 helpers.

Automation may collect evidence for this decision, but migration relevance,
production impact, and changed-artifact classification require explicit
operator review.

For releases containing Data Request scheduler or notification changes,
review [Data Request scheduler readiness and controlled activation](data-request-scheduler-activation.md)
and [Data Request SMTP and notification delivery readiness](data-request-smtp-readiness.md)
during this human review gate. Record the operational impact and whether
scheduler activation is authorized or deferred. The linked procedure does
not replace any release phase or approval requirement.

### Schema-dependent runtime activation

When candidate application code depends on new physical
database fields, indexes or DocType metadata, explicitly
classify the compatibility risk between Phase 12 runtime
recreation and Phase 16 migration.

Determine which request handlers, document lifecycle hooks,
background jobs, startup routines and migration hooks may
access the new schema before it exists.

Record whether maintenance, scheduler pause, RQ suspension and any
independent dispatcher holds provide sufficient protection. For a
protected release, approve the [readiness contract](#protected-runtime-readiness)
before the build and rehearse it against the immutable candidate and a
disposable predecessor database in Phase 5. Prove the direct and internal
nginx maintenance responses and site and database access. After the
simulated R3 boundary, prove recovery to `pong` and verify Docker health
or the exact health command if the isolated Bench has no Docker healthcheck.
Record which production checks must complete at R3, including any
maintenance-blocked application or browser proof. Confirm the runtime
recreation command can run with the existing frontend in place and with
backend Docker health held by maintenance.

Maintenance mode and RQ suspension alone must not be
assumed to prevent every possible database access path.

If compatibility cannot be established, stop at this human
review gate and approve a release-specific activation plan
before proceeding.

Do not silently reorder release phases or substitute a DEV
scoped DocType reload for the production migration.

Review the applicable lessons in
[Isolated Candidate Qualification](isolated-candidate-qualification.md).

For UCC internal notification delivery, distinguish source
deployment from authorization to activate the dedicated
email transport. Record the activation decision separately.

Compare the previous deployed commit with the candidate commit.

Typical commands:

```bash
git diff \
  <previous-production-commit>..<candidate-commit> \
  --stat

git diff \
  <previous-production-commit>..<candidate-commit> \
  --name-status
```

Review changed production artifacts individually.

Examples:

```bash
git diff \
  <previous-production-commit>..<candidate-commit> \
  -- apps/telephony/telephony/hooks.py

git diff \
  <previous-production-commit>..<candidate-commit> \
  -- apps/telephony/telephony/fixtures/workspace.json

git diff \
  <previous-production-commit>..<candidate-commit> \
  -- apps/telephony/telephony/fixtures/report.json
```

Determine whether the release changes:

```text
Python application code
hooks
fixtures
DocTypes
patches
reports
Workspace definitions
frontend assets
permissions
roles
database schema
data
scripts only
documentation only
```

Record whether migration is required.

Migration should normally be treated as required when the release changes:

```text
fixtures
DocTypes
custom fields
patches
hooks that affect fixture import
roles or permissions
Workspace definitions
Reports
database schema
```

For JSON fixtures, validate syntax locally:

```bash
python3 -m json.tool \
  apps/telephony/telephony/fixtures/workspace.json \
  >/dev/null
```

Use semantic validation for changed fixtures. Do not rely only on valid JSON syntax.

A semantic validator should prove, as applicable:

- exact record identity;
- expected metadata;
- expected child rows;
- exact role lists;
- expected labels and spelling;
- no duplicate records;
- no stale or unintended records;
- expected report type and reference DocType;
- expected Workspace card and link structure.

Prefer a saved temporary validation script over deeply nested inline shell quoting.

Required markers:

```text
RELEASE_CHANGE_REVIEW_OK
RELEASE_MIGRATION_DECISION_RECORDED
LOCAL_FIXTURE_VALIDATION_OK
```

The fixture marker is required only when fixture files changed.

## Phase 3 — create the source artifact

The source artifact exists for:

- release traceability;
- staged inspection;
- checksum evidence;
- emergency recovery reference;
- proving exactly which repository state produced the image.

For a normal Type C release, the source artifact is **not automatically copied into the live production application tree**.

The production runtime source comes from the immutable image.

Only an explicitly classified Type B correction may apply selected source files directly to the production application directory.

Recommended local artifact path:

```text
/tmp/telectro-app-<release-id>.tar.gz
```

Create and validate the source artifact with:

```bash
RELEASE_ID=<release-id> \
FULL_COMMIT_SHA=<full-commit-sha> \
SOURCE_ARTIFACT=/tmp/telectro-app-<release-id>.tar.gz \
  ./bin/release-source-artifact.sh
```

The helper creates the archive from the exact Git commit with an exact
release-specific root prefix and deterministic gzip metadata:

```text
git archive
    |
gzip -n -9
```

The archive is first written to a temporary path. The final
`SOURCE_ARTIFACT` filename is published only after validation succeeds.

The helper proves:

- `FULL_COMMIT_SHA` exists as a Git commit;
- `RELEASE_ID` ends in the first seven characters of that commit;
- the final destination does not already exist;
- the embedded Git archive commit equals `FULL_COMMIT_SHA`;
- every archive entry is under the expected release-specific prefix;
- the AppleDouble count is zero;
- the uncompressed Git tar SHA-256 is recorded;
- the exact compressed artifact SHA-256 is recorded.

A failed creation or validation must not leave an official-looking final
source artifact.

The artifact should contain the repository-controlled deployment source needed to:

- build the runtime image;
- inspect changed application overlays;
- reproduce the release;
- verify release markers.

It must not contain:

```text
.git
local secrets
.env.production
.env.local
site data
database data
Redis data
local import files
deployment evidence
editor caches
macOS AppleDouble files
```

### Source-artifact identity and integrity

Record two distinct SHA-256 values:

```text
SOURCE_TAR_SHA256
SOURCE_ARTIFACT_SHA256
```

`SOURCE_TAR_SHA256` hashes the uncompressed `git archive` tar stream. It is
the reproducible source-archive identity tied to the exact Git commit and
archive prefix.

`SOURCE_ARTIFACT_SHA256` hashes the final `.tar.gz` file. It is the integrity
checksum for the exact compressed artifact that is transferred, staged, or
retained as evidence.

Do not treat a historical compressed-artifact SHA-256 as the durable
source-reproducibility contract. Compression implementation details can affect
compressed bytes even when the underlying Git tar stream is identical.

The repository-controlled builder uses `gzip -n -9` so repeated builds in the
same controlled build environment do not embed variable gzip metadata.

### macOS artifact guard

macOS AppleDouble files are named:

```text
._*
```

The repository-controlled source artifact is built with `git archive`, not by
archiving a Finder or extracted working-tree directory. The helper validates
the completed archive and requires:

```text
APPLEDOUBLE_COUNT=0
SOURCE_ARTIFACT_APPLEDOUBLE_FREE
```

Any non-zero AppleDouble count is a failed Phase 3 gate.

Required markers:

```text
SOURCE_ARTIFACT_CREATED
SOURCE_ARTIFACT_APPLEDOUBLE_FREE
SOURCE_ARTIFACT_SHA256_RECORDED
```

## Phase 4 — build the immutable runtime image

### Build location

Preferred order:

1. controlled CI Linux AMD64 builder;
2. controlled external AMD64 builder;
3. Mac Docker Buildx targeting Linux AMD64.

Do not use the production VM as the normal image builder.

Do not restart the production Docker daemon to solve a build, pull, or registry-DNS problem.

### Architecture

The production host requires:

```text
linux/amd64
```

On Apple Silicon, specify the target platform explicitly:

```text
--platform linux/amd64
```

An ARM64 host warning during local AMD64 image testing can be expected. The candidate image itself must still inspect as `linux/amd64`.

### Build inputs

At the time this runbook was established, the runtime image used:

```text
Dockerfile:
docker/telectro-runtime.Dockerfile

ERPNext base:
frappe/erpnext:v15.94.1

Helpdesk:
v1.18.1

Required final apps:
frappe
erpnext
helpdesk
telephony
```

All production base images and upstream application refs must be pinned.

Do not build a production runtime from moving references such as:

```text
latest
main
develop
edge
```

### Build execution

Use the repository-controlled helper:

```text
bin/release-runtime-build.sh
```

Required inputs:

```text
RELEASE_ID
FULL_COMMIT_SHA
SOURCE_ARTIFACT
SOURCE_TAR_SHA256
BUILDX_BUILDER
```

`BUILD_LOG` may be supplied explicitly. Otherwise the helper uses:

```text
/tmp/telectro-runtime-build-${RELEASE_ID}.log
```

The helper derives rather than accepts the production candidate tag:

```text
IMAGE_TAG=telectro/erpnext-runtime:prod-${RELEASE_ID}
BUILD_PLATFORM=linux/amd64
```

Before Docker build execution, the helper must:

- validate the release and source identities;
- re-prove the Phase 3 source-tar SHA-256;
- prove the Git commit embedded in the archive matches `FULL_COMMIT_SHA`;
- prove the expected release archive prefix;
- reject macOS AppleDouble entries;
- extract into an isolated temporary build context;
- prove the runtime Dockerfile and required application source are present;
- prove the selected Buildx builder is available;
- prove the builder advertises the exact `linux/amd64` platform token;
- reject reuse of an existing candidate image tag;
- reject reuse of an existing build-log path.

The actual build is equivalent to:

```text
docker buildx build
  --builder <explicit-builder>
  --platform linux/amd64
  --progress plain
  --load
  --file <isolated-context>/docker/telectro-runtime.Dockerfile
  --tag telectro/erpnext-runtime:prod-<release-id>
  <isolated-context>
```

The helper retains complete Buildx stdout/stderr in the build log and separately
tracks the Docker-build and log-capture statuses. A successful log write must
not hide a failed build, and a successful build must not hide a failed log
capture.

The success marker is emitted only after both operations succeed:

```text
CANDIDATE_RUNTIME_IMAGE_BUILD_OK=YES
```

Keep-the-Mac-awake handling remains outside the helper so the helper stays
portable to a future Linux CI builder. For an attended Mac build, it may be
invoked through `caffeinate`.

Phase 4 proves construction and local loading of the immutable candidate image.
Operating-system and architecture inspection, application/import/version proof,
changed-artifact verification and semantic image validation remain Phase 5.

### 2026-08-17 historical Phase 4 replay proof

The repository-controlled helper was proved against the known-good manual
2026-08-14 runtime build.

Historical source commit:

```text
b946cbf7ae23b628a261ac0702577b5f7323c222
```

Manual candidate:

```text
telectro/erpnext-runtime:prod-20260814-b946cbf
```

Automated replay candidate:

```text
telectro/erpnext-runtime:prod-20260817-b946cbf
```

On the same Buildx environment, both tags resolved to the exact same Docker
image identity:

```text
sha256:c405f1267b71728891810722d627c7e6cf14126609b44f5285fb729161f1c3aa
```

Recorded proof:

```text
HISTORICAL_REPLAY_IMAGE_IDENTITY=PASS
```

This historical replay proves equivalence to the known-good manual Phase 4
procedure in the tested build environment. It does not claim byte-identical
runtime-image reproducibility across arbitrary builders, caches, dependency
registries or future network state.

## Phase 5 — validate the candidate image locally

Do not transfer the candidate merely because the image build returned status `0`.

Use the repository-controlled helper:

```text
bin/release-runtime-validate.sh
```

The helper validates the completed immutable candidate image locally. It does not access or mutate production.

### Required inputs

Provide:

```text
RELEASE_ID
EXPECTED_FRAPPE_VERSION
EXPECTED_ERPNEXT_VERSION
EXPECTED_HELPDESK_VERSION
EXPECTED_TELEPHONY_VERSION
EMBEDDED_CHANGE_PATH
EXPECTED_EMBEDDED_SHA256
SEMANTIC_VALIDATOR
```

The helper derives the release image tag:

```text
telectro/erpnext-runtime:prod-<release-id>
```

`EMBEDDED_CHANGE_PATH` must identify a release-relevant file beneath `apps/`.

`EXPECTED_EMBEDDED_SHA256` is the expected SHA-256 of that file as embedded in the completed candidate image.

`SEMANTIC_VALIDATOR` is a repository-controlled Bash validator supplied by the release. The helper mounts it read-only into the isolated candidate container and executes it there. Release-specific semantic assertions therefore remain outside the generic runtime-validation helper.

Example validator:

```text
bin/release-validators/validate-terminal-assignment.sh
```

### Multiple semantic validators for a single release

A release that changes more than one protected operational contract may require multiple semantic validators.

Each validator is executed through a separate invocation of `bin/release-runtime-validate.sh`, using the same immutable candidate image, release identity, expected application versions, embedded change path, and expected embedded SHA-256.

Each invocation must specify a unique `VALIDATION_LOG`. A successful validation of one contract does not substitute for validation of another.

For the CCTV restricted-assignment release, both of the following validators are mandatory:

- `bin/release-validators/validate-contextual-service-coverage-routing.sh`
- `bin/release-validators/validate-assignment-policy.sh`

The first validation must report `CONTEXTUAL_SERVICE_COVERAGE_ROUTING=PASS`. The second must report `ASSIGNMENT_POLICY_SEMANTIC_VALIDATION=PASS`.

Both invocations must independently report `CANDIDATE_RUNTIME_VALIDATION_OK=YES`.

Record both validation-log paths and the candidate image identity in the release evidence. Phase 6 must not begin until both validations have passed against the same immutable candidate image.

Successful DEV-container validation does not replace candidate-image validation.

#### Customer Communication Privacy release

A release containing the Customer Communication Privacy and
realtime ticket-room security changes requires three separate
semantic validations against the same immutable candidate image:

1. `bin/release-validators/validate-contextual-service-coverage-routing.sh`
2. `bin/release-validators/validate-assignment-policy.sh`
3. `bin/release-validators/validate-customer-communication-privacy.sh`

The first two validators are retained as regression safeguards
for this release. The third verifies the Customer Communication
Privacy security contract.

The privacy validator must report:

- `CUSTOMER_COMMUNICATION_PRIVACY_REGRESSION_TEST_COUNT=150`
- `CUSTOMER_COMMUNICATION_PRIVACY_PYTHON_REGRESSIONS=PASS`
- `CUSTOMER_RECIPIENT_PICKER_FRONTEND_REGRESSIONS=PASS`
- `CUSTOMER_COMMUNICATION_PRIVACY_HOOK_SOURCE_CONTRACT=PASS`
- `CUSTOMER_COMMUNICATION_PRIVACY_JS_INTEGRITY=PASS`
- `CUSTOMER_COMMUNICATION_PRIVACY_GLOBAL_ROOM_AUTHORITY=PASS`
- `CUSTOMER_COMMUNICATION_PRIVACY_AUDIENCE_FIXTURE=PASS`
- `CUSTOMER_COMMUNICATION_PRIVACY_SEMANTIC_VALIDATION=PASS`

Before immutable-candidate validation, execute and retain
separate successful host-level evidence for:

- `tests/bin/test-frappe-realtime-compat.sh`
- `tests/bin/test-hd-ticket-internal-doctype-authority.py`,
  using the reviewed repository authority source.

The host-level tests verify the pinned-source transformation,
behavioural realtime security contracts, negative source guards,
and the internal-only global HD Ticket room authority.

The candidate privacy validator verifies the actual packaged
Python security contracts, Frappe hook source registrations,
Communication audience fixture, hardened JavaScript integrity
and approved backend authority source.

Each Phase 5 invocation must:

- Use the same immutable candidate image and release identity.
- Use the same expected application versions.
- Use the same embedded change path and expected SHA-256.
- Specify its own unique `VALIDATION_LOG`.
- Complete with `CANDIDATE_RUNTIME_VALIDATION_OK=YES`.
- Retain its semantic validation output as release evidence.

The privacy semantic PASS marker does not replace the generic
candidate runtime acceptance marker.

Phase 6 must not begin until all three required candidate
validations and the host-level prerequisites have passed.

Do not treat successful execution against the running DEV
container as immutable-candidate release evidence.

#### Task Notification and Customer Privacy combined release

For a release containing the hardened Claim Task Notification changes,
Notification Intent DocType, and Customer Communication Privacy changes
(including PR #407 attachment-download security), Phase 5 requires four
separate semantic validations against the **same immutable candidate**:

1. `bin/release-validators/validate-contextual-service-coverage-routing.sh`
2. `bin/release-validators/validate-assignment-policy.sh`
3. `bin/release-validators/validate-customer-communication-privacy.sh`
4. `bin/release-validators/validate-task-notification.sh`

The first three preserve the existing assignment and customer-security
regression safeguards. The fourth adds the Task Notification contract.

The Task Notification validator must report:

- `TASK_NOTIFICATION_REGRESSION_MODULES=14`
- `TASK_NOTIFICATION_REGRESSION_TEST_COUNT=104`
- `TASK_NOTIFICATION_PYTHON_REGRESSIONS=PASS`
- `TASK_NOTIFICATION_CLAIM_SCHEMA_GUARD=PASS`
- `TASK_NOTIFICATION_CLAIM_CAPTURE_INTEGRATION=PASS`
- `TASK_NOTIFICATION_OUTBOX_TRANSACTION_BOUNDARY=PASS`
- `TASK_NOTIFICATION_INTENT_SCHEMA=PASS`
- `TASK_NOTIFICATION_MODULE_REGISTRATION=PASS`
- `TASK_NOTIFICATION_SEMANTIC_VALIDATION=PASS`

The Customer Communication Privacy validator must retain its
150-test contract and all previously required security markers.
The host-level realtime compatibility and HD Ticket authority
prerequisites remain mandatory.

Each validator invocation must use the same release identity,
candidate image, expected application versions, embedded change
path and expected embedded SHA-256, with its own unique
`VALIDATION_LOG`.

Each invocation must independently report
`CANDIDATE_RUNTIME_VALIDATION_OK=YES`.

Record all four validation logs in the release evidence.
Phase 6 must not begin until all four candidate validations
and the applicable host-level prerequisites have passed.

Successful DEV execution is not immutable-candidate evidence.

##### Task Notification production activation safety

The production deployment activates the new runtime before the
site migration creates newly introduced DocType tables.

The hardened `telectro_claim_ticket` path therefore checks
`TELECTRO Task Notification Intent` schema availability using
`frappe.db.table_exists(..., cached=False)` after authorization
and before the first Claim ownership mutation.

When the table is absent, the Claim returns
`notification_schema_unavailable` without acquiring ownership.
Unexpected schema-check errors must not permit the Claim
mutation to proceed.

This is a **Claim-specific safeguard**, not a general traffic
barrier or protection for every ticket assignment or handoff
entry point.

Before Phase 12 runtime recreation:

- Record the potential runtime-to-migration exposure interval.
- Identify whether non-Claim assignment or handoff writes can
  occur during that interval.
- Do not assume those paths are protected by the Claim guard.
- If an affected write path cannot be shown safe, establish and
  verify an operational restriction before proceeding.

After Phase 16 migration, establish read-only, site-aware
evidence that the Notification Intent DocType table exists and
its required event-key schema has been applied.

Do not treat a successful migration command alone as proof
that the notification schema is operationally ready.

The 104 Task Notification regressions establish source-level
capture, event identity, authorization, outbox isolation and
Claim schema-safety contracts. The separate DEV MariaDB
lifecycle proof establishes committed Claim and Intent
durability for the tested schema-present path.

This release slice does not establish live notification capture
for every initial-assignment or handoff path, nor does it
establish email or in-app notification delivery. Those require
separate implementation and acceptance evidence.

#### Structured Email Intake release

Use `bin/release-validators/validate-structured-email-intake.sh` as
`SEMANTIC_VALIDATOR` for a Phase 5 invocation with its own log. Require
`STRUCTURED_EMAIL_INTAKE_RELEASE_SEMANTIC_VALIDATION=PASS`,
`STRUCTURED_EMAIL_INTAKE_OFFLINE_TESTS=65` and
`CANDIDATE_RUNTIME_VALIDATION_OK=YES` for the immutable image and embedded
source SHA. This invocation verifies packaged model, storage, hook and
controller contracts and runs the standalone intake and Data Request regressions.

Run the installed-schema and runtime regressions in the **same candidate
image** after the separately approved isolated installation and migration.
Use a disposable MariaDB site named `frontend` because the accepted
concurrency tests open independent sessions by that name. Keep the scheduler
paused and queue workers stopped. Isolate the container with access to only
the test database and Redis, using synthetic accounts and no provider
credentials. The launcher provisions the fictional Helpdesk account, Campus
and Customer bridge, Partner mapping, role representatives, company and
team fixtures. The cases include commits and concurrency, so use a fresh
disposable site for each full run.

Run `validate-isolated-site.py intake` from the host using the inspected
disposable project described in the
[Isolated Candidate Qualification Runbook](isolated-candidate-qualification.md).
The launcher checks the running infrastructure before executing the
validator from its read-only mount. Its Frappe preflight seeds the
synthetic test fixtures after verifying the clean site. Record the candidate
image identity, embedded source SHA and separate log. Require
`RELEASE_ISOLATED_INFRASTRUCTURE=PASS`, `RELEASE_ISOLATED_SITE_PREFLIGHT=PASS`,
`RELEASE_ISOLATED_SYNTHETIC_FIXTURES=PASS`,
`STRUCTURED_EMAIL_INTAKE_INSTALLED_SCHEMA_AND_CONTROLLERS=PASS`,
`STRUCTURED_EMAIL_INTAKE_SITE_TESTS=156` and
`STRUCTURED_EMAIL_INTAKE_SITE_VALIDATION=PASS`. The site suite covers native
receive and queue delegation, pending evidence privacy, exact transport recovery,
persistent folder exclusion, current authority, delivery and reply correlation,
intake classification, app-order and legacy-reservation handling, native Ticket
permission grouping, capture-enabled Claim and controlled handoff, and
capture-disabled ordinary handoff.

Retain separate candidate results for the Task Notification, Contextual
Service Coverage Routing and Phase 2 Time Booking validators in the latest
packaging register. Reporting Containment and Migration Packaging also require
their own validators and evidence. Keep the Phase 2 approval and release order.
Candidate site test results and clean-install and two-pass upgrade evidence are
required before dormant deployment readiness is accepted.

#### Unified Customer Correspondence release

Run `bin/release-validators/validate-ucc-correspondence.sh` as its own Phase 5
`SEMANTIC_VALIDATOR`. Use the same immutable image, versions, embedded source
fingerprint and release identity for each required companion below. Give each
Phase 5 invocation its own `VALIDATION_LOG` and require
`CANDIDATE_RUNTIME_VALIDATION_OK=YES` in its result.

| Companion validator | Required regression and semantic evidence |
| --- | --- |
| `validate-contextual-service-coverage-routing.sh` | `CONTEXTUAL_ROUTING_PINNED_TEST_INVENTORY=62`, `CONTEXTUAL_ROUTING_OBSERVED_TEST_INVENTORY=63`, `CONTEXTUAL_SERVICE_COVERAGE_ROUTING=PASS`. These are source inventory checks. |
| `validate-assignment-policy.sh` | `ASSIGNMENT_POLICY_REGRESSION_TEST_COUNT=40`, `ASSIGNMENT_POLICY_SEMANTIC_VALIDATION=PASS`. |
| `validate-customer-communication-privacy.sh` | The 150 Python regressions and every privacy, frontend and realtime marker in the Customer Communication Privacy release section. Retain both host-level prerequisites from that section. |
| `validate-task-notification.sh` | The 104 core regressions and every Task Notification marker above, plus `TASK_NOTIFICATION_CLAIM_RECORDER_REGRESSION_TEST_COUNT=20` and `TASK_NOTIFICATION_CLAIM_RECORDER_REGRESSIONS=PASS`. |
| `validate-structured-email-intake.sh` | The 65 offline regressions and the separate 156-regression migrated-site proof from the Structured Email Intake section above. |
| `validate-data-request-release.sh` | `DATA_REQUEST_REGRESSION_TEST_COUNT=354`, `DATA_REQUEST_PYTHON_REGRESSIONS=PASS`, `DATA_REQUEST_RELEASE_SEMANTIC_VALIDATION=PASS`. |
| `validate-phase2-time-booking.sh` | `PHASE2_TIME_BOOKING_REGRESSION_TEST_COUNT=65`, `PHASE2_TIME_BOOKING_SEMANTIC_VALIDATION=PASS`. |
| `validate-phase2-reporting-containment.sh` | The packaged and migrated-site proofs in the Phase 2 Reporting Containment section below. |
| `validate-phase2-migration-packaging.sh` | The prepared validator and both clean and upgrade proofs in the Phase 2 Migration Packaging section below. |

The UCC Phase 5 log must contain these exact standalone markers.

```text
UCC_CORRESPONDENCE_PACKAGED_CONTRACT=PASS
UCC_P22B_DELIVERY_INVENTORY_COUNT=42
UCC_LIFECYCLE_INVENTORY_COUNT=189
UCC_INITIAL_ARRIVAL_INVENTORY_COUNT=15
UCC_P22B_OFFLINE_DISCOVERED=15
UCC_P22B_OFFLINE_EXECUTED=15
UCC_P22B_DELIVERY_OFFLINE_VALIDATION=PASS
UCC_PACKAGED_VALIDATION=PASS
```

The 42-site group retains the accepted 21 delivery, six lifecycle,
six Task Notification Intent schema, six Task Notification outbox,
two Data Request email and one Data Request dispatcher methods, in
acceptance order. Its last 15 methods also run offline. The 189 further
site methods cover these exact modules and counts.

| Lifecycle module | Methods |
| --- | ---: |
| `test_customer_ticket_followup` outside the accepted 42 | 24 |
| `test_ticket_intake_method` | 20 |
| `test_ticket_correspondence` | 13 |
| `test_ticket_portal_correspondence` | 14 |
| `test_portal_publication_boundary` | 9 |
| `test_portal_customer_communication` | 19 |
| `test_ticket_context_protection` | 10 |
| `test_authority_state` | 15 |
| `test_authority_mutations` | 23 |
| `test_authority_operation_integration` | 6 |
| `test_managed_classification_lock` | 10 |
| `test_claim_managed_current_read` | 5 |
| `test_hd_ticket_assignment_authority` | 13 |
| `test_hd_ticket_assignment_lifecycle` | 8 |

The 231 UCC site identities overlap Task Notification by 12, Data Request
by three and Structured Email Intake by 20. The last 15 of the accepted
42 appear again in the UCC offline log. Keep these repeated executions
visible in the evidence. The 15 initial Portal arrival regressions have a
separate count and run within the same containment boundary.

Use the same immutable image on separate disposable clean-install and
upgrade projects. Upgrade a fresh synthetic database from the reviewed
predecessor through two successful candidate migration passes. Preserve
pre-migration history and verify it again after each pass. Verify actual
columns, permissions, effective controllers, Authority State root, the
correspondence revision constraint, and the physical Task Notification
Intent ticket index. Exercise both accepted layouts using the clean
`ticket` and upgrade `ticket_index` proofs. If a migration yields the same
layout in both, retain that result and qualify the other supported layout
on a separately disposable site. Use the migration and historical-state
checks in the isolated qualification runbook. Record the UCC validator
result on each required layout and the Structured Email Intake result on
a separate fresh site.

Each UCC isolated-site log must contain these standalone markers and the
observed `UCC_P22B_TICKET_INDEX=ticket` or
`UCC_P22B_TICKET_INDEX=ticket_index`. Compare the final baseline and
post-test containment SHA-256 records for that run.

```text
RELEASE_ISOLATED_INFRASTRUCTURE=PASS
RELEASE_ISOLATED_SITE_PREFLIGHT=PASS
RELEASE_ISOLATED_SYNTHETIC_FIXTURES=PASS
UCC_INSTALLED_WIRING=PASS
UCC_INSTALLED_SCHEMA=PASS
UCC_CONTAINMENT_BASELINE=PASS
UCC_P22B_SITE_DISCOVERED=42
UCC_P22B_SITE_EXECUTED=42
UCC_P22B_SITE_REGRESSIONS=PASS
UCC_LIFECYCLE_SITE_DISCOVERED=189
UCC_LIFECYCLE_SITE_EXECUTED=189
UCC_LIFECYCLE_SITE_REGRESSIONS=PASS
UCC_INITIAL_ARRIVAL_SITE_DISCOVERED=15
UCC_INITIAL_ARRIVAL_SITE_EXECUTED=15
UCC_POST_TEST_CONTAINMENT=PASS
UCC_SITE_TEST_COUNT=231
UCC_INITIAL_ARRIVAL_SITE_TEST_COUNT=15
UCC_SITE_VALIDATION=PASS
```

Retain infrastructure inspections, app and image identities, manifest
hashes, provisioning and migration transcripts, individual test results,
negative controls, containment evidence and cleanup inventory. Require the
process exit status and the final mode-specific success marker. A failed
site run can still provide containment evidence. Phase 6 requires the
complete Phase 5 and isolated-site evidence and the existing Phase 2
human approval.

For PR #436, qualify the reviewed B1.7 Assignment Rule authorization
correction within Phase 5. Retain the 21 focused results from the existing
UCC site inventory and the separate physical worker proof against the same
immutable candidate. Follow the
[isolated qualification procedure](isolated-candidate-qualification.md#pr-436-assignment-rule-authorization-evidence-d1)
for the proof commands and evidence. At source freeze, bind the exact
reviewed working-tree bytes to the final source commit and verify the same
files in the candidate. The isolated source-overlay review predates
immutable-candidate qualification.

Keep affected request handling, scheduled work and workers protected
through the runtime-to-migration interval under the existing Phase 11,
16 and 18 controls. Reopening follows R0–R5. Dedicated email delivery and
relay activation require the separate approval in the Operational
Reopening section.

#### Phase 2 Reporting Containment

Run `bin/release-validators/validate-phase2-reporting-containment.sh` as its
own Phase 5 `SEMANTIC_VALIDATOR` against the same immutable candidate and
embedded source SHA as the other applicable validators. Retain a unique log
with `PHASE2_REPORTING_CONTAINMENT_PACKAGED_CONTRACT=PASS`,
`PHASE2_REPORTING_CONTAINMENT_ACCESS_PATHS=PASS`,
`PHASE2_REPORTING_CONTAINMENT_OFFLINE_TESTS=57`,
`PHASE2_REPORTING_CONTAINMENT_SEMANTIC_VALIDATION=PASS` and
`CANDIDATE_RUNTIME_VALIDATION_OK=YES`.

After the separately approved isolated installation and migration, run
`validate-isolated-site.py reporting` on a fresh disposable MariaDB site named
`frontend`, using the same immutable image ID as Phase 5. Follow the pinned
project setup and exact launcher invocation in the
[Isolated Candidate Qualification Runbook](isolated-candidate-qualification.md#75-ucc-structured-email-intake-and-reporting-release-validators).
Keep workers stopped, the scheduler paused, email muted, Time Booking dormant,
and commercial activation settings unset or off.

After the launcher verifies isolation and the validator checks installed
state, the shared fixture and Reporting seed create the fictional Technician,
Employee, Supervisor and `Boschendal` HD Customer. The Supervisor uses the
packaged Agent, Support Team and Supervisor Governance roles. The seed checks
the Technician identity, an unused grant scope, native HD Customer read
and Timesheet read denial before the native tests.

Require zero exit status, the Reporting offline markers above except for the
Phase 5 aggregate, and these standalone site markers:

```text
RELEASE_ISOLATED_INFRASTRUCTURE=PASS
RELEASE_ISOLATED_SITE_PREFLIGHT=PASS
PHASE2_REPORTING_CONTAINMENT_INSTALLED_CONTRACT=PASS
RELEASE_ISOLATED_SYNTHETIC_FIXTURES=PASS
REPORTING_SYNTHETIC_READER_WITHOUT_TIMESHEET_ACCESS=PASS
PHASE2_REPORTING_CONTAINMENT_SITE_TESTS=2
PHASE2_REPORTING_CONTAINMENT_SITE_VALIDATION=PASS
```

These cases exercise native Report and CSV/XLSX paths, saved variants,
prepared-report prevention and concurrent grant uniqueness. Any skipped case
blocks site validation.

Keep the Phase 5 site and image logs with the candidate evidence. The
production runbook's site-aware and browser gates and the separately governed
commercial activation checks still apply.

#### Phase 2 Migration Packaging

Prepare the Phase 5 validator from the exact reviewed Phase 3 source artifact.
Use the compressed archive SHA-256 recorded by the source-artifact helper.
Set `PACKAGING_VALIDATOR` to a new file in the release evidence directory.

```bash
bash bin/release-validators/validate-phase2-migration-packaging.sh \
  --prepare "$SOURCE_ARTIFACT" "$SOURCE_ARTIFACT_SHA256" > "$PACKAGING_VALIDATOR" &&
  bash -n "$PACKAGING_VALIDATOR"
```

Retain the prepared file and its checksum in release evidence, then use it as
`SEMANTIC_VALIDATOR` with a dedicated log. Verify the logged source commit and
archive hash against the approved release identity. Require
`PHASE2_MIGRATION_PACKAGING_STATIC_CONTRACT=PASS`,
`PHASE2_MIGRATION_PACKAGING_REGRESSION_TESTS=25`,
`PHASE2_MIGRATION_PACKAGING_SEMANTIC_VALIDATION=PASS` and
`CANDIDATE_RUNTIME_VALIDATION_OK=YES` on the same immutable image and embedded
source SHA as the other required validators. The prepared validator compares
every tracked Telephony and Helpdesk overlay from the archive. For the
generated Helpdesk template it allows the build's bundle names and whitespace
changes and verifies that the linked JavaScript and CSS exist.

Mount the same prepared validator read-only in the isolated candidate bench.
Run it with `--site-clean SITE` after the approved clean installation and
first migration, and `--site-upgrade SITE` after each approved upgrade pass.
Use the exact approved isolated site name and keep the scheduler and normal
workers held. Retain `PHASE2_MIGRATION_PACKAGING_SITE_SCHEMA=PASS` with the
corresponding mode. These read-only checks confirm installed metadata,
permissions, full indexes, effective controllers, reservation coverage,
Workspace and report wiring, scheduler ownership and the Activity Type catalogue.

Capture clean-install and both upgrade logs and before/after preservation
evidence under the accepted G2/G2-A procedure. Verify configuration key
presence and values, fixture and job disposition, held mail and reservations,
and protected data. On the migrated predecessor, capture a fresh committed
read of all Activity Type rows and the installed canonical catalogue before
switching images. For the row baseline and both readbacks, use the same
ordered read of all fields, such as ``SELECT * FROM `tabActivity Type` ORDER BY name;``
through the isolated site's MariaDB client. Record exact names, field values
and any explicitly expected missing canonical entries. After each candidate
migration, verify the complete canonical catalogue, preservation of every
pre-existing row and its values, and that only the approved missing entries
were inserted. Require the second pass to match the first without new
inserts or edits.

The deployed predecessor `a1206c156938b8aeefc1d60559079e6e7758618e`
already provisions all twelve canonical entries, including Waiting Time.
Expect zero additions on a fully migrated synthetic copy of that predecessor.
An unexpected missing entry requires review of the baseline and expected
delta. The historical eleven-to-twelve proof applies to its original
predecessor. Preserve it as historical acceptance evidence.
[Canonical catalogue](../../apps/telephony/telephony/time_booking_activity_types.py#L3) ·
[Idempotent migration hook](../../apps/telephony/telephony/setup/booking_activity_type_durability.py#L8)

Site schema results accompany those migration results. Keep the
other Phase 5 validators, Phase 2 human review and production gates in order.

### Validation-log contract

By default the helper writes:

```text
/tmp/telectro-runtime-validation-<release-id>.log
```

`VALIDATION_LOG` may be supplied explicitly when a unique retained log path is required.

The helper retains its full stdout and stderr in `${VALIDATION_LOG}.transcript` alongside the container log. Keep both files for each invocation. The helper rejects reuse of either file.

A failed candidate-container validation retains its log and reports the container exit status. Success markers must not be inferred merely from evidence text that was emitted before a later failure.

### Candidate identity and platform proof

The helper first proves that the expected immutable image exists and records:

```text
candidate image tag
candidate image ID
candidate image creation timestamp
candidate image local size
candidate image OS
candidate image architecture
validation log path
```

Required platform:

```text
Os=linux
Architecture=amd64
```

Platform rejection occurs before candidate runtime validation and must not create a validation log.

### Isolated candidate-container proof

Runtime validation executes the inspected local image ID in a disposable
container. The tag is retained in the transcript as release evidence. The
offline container uses:

```text
--rm
--platform linux/amd64
--network none
--pull never
```

The validation proves:

```text
frappe application directory exists
erpnext application directory exists
helpdesk application directory exists
telephony application directory exists

frappe Python import succeeds
erpnext Python import succeeds
helpdesk Python import succeeds
telephony Python import succeeds

bench command runs
expected application versions are present

changed release artifact exists inside the image
changed release artifact has the expected SHA-256

release-specific semantic validator passes inside the candidate image
```

Expected application versions at the time this runbook was established:

```text
frappe 15.96.0
erpnext 15.94.1
helpdesk 1.18.1
telephony 0.0.1
```

For fixture releases, validate the fixture **inside the image**, not only in the local checkout.

Examples of release-specific semantic image validation include:

- Workspace card count and names;
- Workspace card widths;
- Card Break count;
- ordered report links;
- exact label spelling;
- Report metadata;
- exact child-role list;
- required query clauses;
- no unintended report script;
- no duplicate fixture records;
- release-specific source behaviour.

The generic helper must not hard-code release-specific semantic success output. That evidence must come from the supplied semantic validator executing against the candidate image.

### Embedded-change proof

The candidate container calculates the SHA-256 of `EMBEDDED_CHANGE_PATH`.

The retained log records:

```text
EMBEDDED_CHANGE_FILE_PRESENT=YES
EMBEDDED_SOURCE_SHA256=<sha256>
```

The helper compares that observed SHA-256 with `EXPECTED_EMBEDDED_SHA256`.

A mismatch rejects the candidate even when platform, imports and application versions are otherwise valid.

### Semantic-validator proof

The supplied validator executes only inside the candidate container.

For release `20260814-b946cbf`, the terminal-assignment validator proved:

```text
TERMINAL_TICKET_STATUSES= ['Archived', 'Closed', 'Resolved']
TERMINAL_ASSIGNMENT_CHANGE=PASS
```

These semantic proof lines are emitted by the release-specific validator, not by `release-runtime-validate.sh`.

### Required success markers

A successful Phase 5 validation emits:

```text
CANDIDATE_RUNTIME_PLATFORM_OK=YES
CANDIDATE_RUNTIME_IMPORTS_OK=YES
CANDIDATE_RUNTIME_VERSIONS_OK=YES
CANDIDATE_EMBEDDED_CHANGE_OK=YES
CANDIDATE_SEMANTIC_VALIDATION_OK=YES
CANDIDATE_RUNTIME_VALIDATION_OK=YES
```

`CANDIDATE_RUNTIME_VALIDATION_OK=YES` is the aggregate success marker and must only be emitted after all applicable Phase 5 validation layers succeed.

### Regression coverage

Run:

```bash
./tests/bin/test-release-runtime-validate.sh
```

The regression proves at minimum:

```text
known-good candidate accepted
runtime-container failure rejected and log retained
wrong application version rejected
wrong embedded SHA-256 rejected
semantic-validator failure rejected and log retained
arm64 candidate rejected
non-linux candidate rejected
success markers suppressed after applicable failures
```

For regression-wrapper use, require both:

```text
raw test status = 0
RELEASE_RUNTIME_VALIDATE_REGRESSION=PASS
```

Do not treat a truncated test run as successful merely because an enclosing shell command reports status `0`.

### Historical real-image replay proof

The automated Phase 5 procedure was replayed against the original known-good candidate:

```text
RELEASE_ID=20260814-b946cbf
IMAGE_TAG=telectro/erpnext-runtime:prod-20260814-b946cbf
IMAGE_ID=sha256:c405f1267b71728891810722d627c7e6cf14126609b44f5285fb729161f1c3aa
IMAGE_CREATED=2026-08-14T13:35:10.937000085Z
IMAGE_OS=linux
IMAGE_ARCHITECTURE=amd64
```

The replay reproduced:

```text
frappe 15.96.0
erpnext 15.94.1
helpdesk 1.18.1
telephony 0.0.1

EMBEDDED_SOURCE_SHA256=146ebd7b061d5a2b6436c31deb9283048b28128857cf7288bbb23d7d9b5300d6

TERMINAL_TICKET_STATUSES= ['Archived', 'Closed', 'Resolved']
TERMINAL_ASSIGNMENT_CHANGE=PASS
```

Semantic evidence occurrence counts were also proved:

```text
SEMANTIC_HEADING_COUNT=1
TERMINAL_STATUS_COUNT=1
TERMINAL_PASS_COUNT=1
```

Final historical replay result:

```text
RAW_REPLAY_STATUS=0
IMAGE_ID_MATCH=YES
REPLAY_EVIDENCE_COMPLETE=YES
REPLAY_STATUS=0
```

This proves that the automated Phase 5 procedure reproduces the known-good manual candidate validation against the original immutable August 14 image.

It does not modify the candidate image and does not cross the production boundary.

Phase 6 begins only after `CANDIDATE_RUNTIME_VALIDATION_OK=YES` has been established.

## Phase 6 — create and prove the image archive

### Automated Phase 6 procedure

**Execution context:** local trusted source/build Mac only.

Phase 6 begins only after:

```text
CANDIDATE_RUNTIME_VALIDATION_OK=YES
```

has been established for the immutable candidate image.

Use:

```text
bin/release-image-archive.sh
```

Required input:

```text
RELEASE_ID
```

Optional inputs:

```text
IMAGE_ARCHIVE
DOCKER_BIN
```

The helper derives the immutable candidate tag as:

```text
telectro/erpnext-runtime:prod-<release-id>
```

When `IMAGE_ARCHIVE` is omitted, the default archive path is:

```text
/tmp/telectro-erpnext-runtime-prod-<release-id>.tar.gz
```

Example:

```bash
RELEASE_ID="<release-id>" \
  ./bin/release-image-archive.sh
```

Or, when an explicit destination is required:

```bash
RELEASE_ID="<release-id>" \
IMAGE_ARCHIVE="/tmp/telectro-erpnext-runtime-prod-<release-id>.tar.gz" \
  ./bin/release-image-archive.sh
```

The helper is local-only. It does not transfer artifacts, access production, load the candidate on production, or change running production containers.

#### Destination reuse protection

The archive and its checksum sidecar form one release-artifact pair:

```text
<image-archive>.tar.gz
<image-archive>.tar.gz.sha256
```

Before `docker save` begins, the helper refuses to overwrite either an existing archive or an existing checksum sidecar.

A failed archive-creation or validation path removes an incomplete or rejected archive so that it cannot be mistaken for a valid release artifact.

#### Automated archive proof

The helper:

1. validates the release ID and Docker command;
2. proves that the exact immutable candidate tag exists;
3. records the daemon-reported image ID;
4. runs `docker save` for that immutable tag;
5. compresses the stream with `gzip -1`;
6. validates the resulting gzip stream with `gzip -t`;
7. records the exact compressed archive byte size;
8. records the archive SHA-256;
9. reads `manifest.json`;
10. requires exactly one manifest row for the expected immutable tag;
11. resolves the config path from that row;
12. extracts and hashes the actual config blob;
13. proves that the actual config SHA-256 matches the digest declared by the config path;
14. records the config digest separately from the daemon-reported image ID;
15. emits aggregate Phase 6 validation success only after all required proof layers pass;
16. creates a portable SHA-256 sidecar for Phase 7 transfer.

Docker archives may use either supported config layout:

```text
<digest>.json
```

or:

```text
blobs/sha256/<digest>
```

The declared digest must be exactly 64 lowercase hexadecimal characters.

The archive SHA-256 and Docker config digest are independent evidence values and must not be inferred from each other.

Record:

```text
RELEASE_ID
IMAGE_TAG
IMAGE_ID
IMAGE_ARCHIVE
IMAGE_ARCHIVE_SIZE
IMAGE_ARCHIVE_SHA256
CONFIG_PATH
DECLARED_CONFIG_DIGEST
IMAGE_CONFIG_DIGEST
ACTUAL_CONFIG_SHA256
IMAGE_ARCHIVE_SHA256_FILE
```

Relevant status evidence includes:

```text
ARCHIVE_CREATE_STATUS=0
GZIP_STATUS=0
MANIFEST_STATUS=0
CONFIG_PATH_STATUS=0
CONFIG_EXTRACT_STATUS=0
SHA256_SIDECAR_STATUS=0
```

Required Phase 6 markers:

```text
IMAGE_ARCHIVE_GZIP_OK=YES
IMAGE_ARCHIVE_TAG_OK=YES
IMAGE_ARCHIVE_SHA256_RECORDED=YES
IMAGE_ARCHIVE_CONFIG_DIGEST_OK=YES
IMAGE_ARCHIVE_VALIDATION_OK=YES
```

#### Portable SHA-256 sidecar

After aggregate archive validation succeeds, the helper creates:

```text
${IMAGE_ARCHIVE}.sha256
```

with exactly:

```text
<archive-sha256>  <archive-basename>
```

followed by a newline.

The sidecar deliberately records the archive basename rather than the Mac temporary-directory path. This keeps the checksum file portable when Phase 7 transfers the archive and sidecar together into production staging.

#### Regression proof

Run:

```bash
./tests/bin/test-release-image-archive.sh
```

The regression covers:

```text
missing release ID rejection
unavailable Docker rejection
unavailable candidate-image rejection
empty candidate image-ID rejection before docker save
default archive-path derivation
existing archive rejection before docker save
existing sidecar rejection before docker save
docker-save failure status preservation and partial-archive cleanup
gzip-validation failure status preservation and cleanup
manifest-extraction failure status preservation and rejected-archive cleanup
unique expected-tag resolution
missing expected-tag rejection and cleanup
ambiguous expected-tag rejection and cleanup
archive size and SHA-256 recording
blobs/sha256/<digest> config validation
<digest>.json config validation
config-digest mismatch rejection and cleanup
aggregate Phase 6 validation
portable SHA-256 sidecar creation
synthetic default-path artifact-pair cleanup
```

### Manual reference procedure

The following manual procedure is retained as reference for understanding and independently reproducing the archive proof. The automated helper above is the canonical Phase 6 release procedure.

Save the candidate image to a compressed archive.

Recommended path:

```text
/tmp/telectro-erpnext-runtime-<image-tag>.tar.gz
```

Example:

```bash
docker save "$IMAGE_TAG" |
  gzip -1 \
  >"$IMAGE_ARCHIVE"
```

Validate gzip integrity:

```bash
gzip -t "$IMAGE_ARCHIVE"
```

Record the exact archive size:

```bash
stat -f '%z' "$IMAGE_ARCHIVE"
```

Record the archive SHA-256:

```bash
shasum -a 256 "$IMAGE_ARCHIVE"
```

### Record the embedded config digest

Inspect the uncompressed Docker archive manifest and identify its config object.

Docker archives may use either of these layouts:

```text
<digest>.json
```

or:

```text
blobs/sha256/<digest>
```

The validation must:

1. read `manifest.json`;
2. locate the config path for the expected tag;
3. hash the actual config blob;
4. prove that the config blob’s SHA-256 matches its declared digest;
5. record the config digest separately from the daemon-reported image ID.

Record:

```text
archive path
archive byte size
archive SHA-256
config path
declared config digest
actual config blob SHA-256
expected image tag
```

Required markers:

```text
IMAGE_ARCHIVE_GZIP_OK
IMAGE_ARCHIVE_TAG_OK
IMAGE_ARCHIVE_SHA256_RECORDED
IMAGE_ARCHIVE_CONFIG_DIGEST_OK
IMAGE_ARCHIVE_VALIDATION_OK
```

These five markers prove the archive-validation layer.

Phase 6 is complete only when the helper itself exits with status `0`, the checksum sidecar is published successfully with:

```text
SHA256_SIDECAR_STATUS=0
```

and `IMAGE_ARCHIVE_SHA256_FILE` records the resulting sidecar path.

### Automated Phase 6 historical replay proof

The automated Phase 6 procedure was replayed locally against the original immutable August 14 candidate:

```text
RELEASE_ID=20260814-b946cbf
IMAGE_TAG=telectro/erpnext-runtime:prod-20260814-b946cbf
IMAGE_ID=sha256:c405f1267b71728891810722d627c7e6cf14126609b44f5285fb729161f1c3aa
```

The replay produced and independently verified:

```text
IMAGE_ARCHIVE_SIZE=868464404
IMAGE_ARCHIVE_SHA256=20234659d3191c88377f2616e773feeafe40855a7269c3b66d0b2751c3e5be17

CONFIG_PATH=blobs/sha256/c405f1267b71728891810722d627c7e6cf14126609b44f5285fb729161f1c3aa
IMAGE_CONFIG_DIGEST=sha256:c405f1267b71728891810722d627c7e6cf14126609b44f5285fb729161f1c3aa
ACTUAL_CONFIG_SHA256=c405f1267b71728891810722d627c7e6cf14126609b44f5285fb729161f1c3aa

SHA256_SIDECAR_STATUS=0
INDEPENDENT_GZIP_STATUS=0
HISTORICAL_IMAGE_ID_MATCH=YES
HISTORICAL_CONFIG_DIGEST_MATCH=YES
PHASE6_REAL_REPLAY_COMPLETE=YES
```

The independently calculated archive SHA-256, helper-reported archive SHA-256, and sidecar SHA-256 were identical for the replay.

The final post-trap replay also reproduced the historical compressed byte size of `868464404`. The recorded archive SHA-256 above is evidence for that specific replay invocation; compressed archive SHA-256 values are not used as historical Docker-image identity.

The replay archive SHA-256 was not required to equal the SHA-256 of the earlier manually created gzip archive. The newly created archive is instead proved against its own independently calculated SHA-256 and portable sidecar, while immutable Docker identity is proved separately through the image ID and config digest.

The replay remained entirely local and did not cross the production boundary.

## Phase 7 — transfer the release artifacts

**Execution context:** local Mac to production staging.

Production staging location:

```text
/opt/telectro/erpnext/staging/<release-id>
```

Recommended structure:

```text
/opt/telectro/erpnext/staging/<release-id>/app
/opt/telectro/erpnext/staging/<release-id>/image
```

Before transfer, check production free space for:

- the compressed archive;
- temporary verification files;
- the loaded Docker image;
- the fresh Bench backup;
- retained deployment evidence.

**Dated capacity reference — 15 December 2026 (P0.5).** On
`erp.telectro.co.za`, the application, data and Docker root
(`/var/lib/docker`) shared `/dev/mapper/almalinux-root`. It had
29,297,729,536 bytes and 48,220,825 inodes available at 72% utilization.
The previous runtime image was 7,535,050,274 bytes, its staged compressed
archive was approximately 1.2 GiB, and the previous four-part backup
artifacts were present. Capacity was acceptable for preliminary planning.
At Phase 7, recheck available bytes and inodes against the actual
candidate artifacts and the storage needs listed above. This inventory
provides no authorization for cleanup or pruning.

Transfer with resumable `rsync`:

```bash
rsync -avP \
  "$IMAGE_ARCHIVE" \
  "${IMAGE_ARCHIVE}.sha256" \
  erp@172.44.50.100:/opt/telectro/erpnext/staging/<release-id>/image/
```

Transfer the source artifact and its checksum separately when required for release traceability.

Do not unpack or copy the source artifact into the live application root during a normal Type C release.

An SSH disconnect after file transfer does not prove transfer failure or success. Reconnect and verify the staged files directly.

Required marker:

```text
RELEASE_ARTIFACT_TRANSFER_COMPLETE
```

## Phase 8 — verify and load the image on production

**Execution context:** production VM.

Before loading, prove:

```text
expected staged archive exists
archive size matches local evidence
archive SHA-256 matches local evidence
gzip integrity passes
candidate tag is not already ambiguously reused
running production containers remain unchanged
```

Run:

```bash
sha256sum "$IMAGE_ARCHIVE"
gzip -t "$IMAGE_ARCHIVE"
```

Load the image without changing running containers:

```bash
gzip -dc "$IMAGE_ARCHIVE" |
  docker load
```

After loading, prove:

```text
expected image tag exists
image OS is linux
image architecture is amd64
image creation timestamp matches the candidate
application imports pass
application versions match
embedded artifact hash matches
embedded semantic validation passes
running containers still use the previous image
```

### Cross-daemon image identity

Do not require the Mac and production Docker daemons to report an identical value for:

```text
docker image inspect .Id
```

Docker Desktop and the production daemon may report different daemon-local image IDs for an archive whose bytes and config object are identical.

Release identity must rely primarily on:

1. exact image archive SHA-256;
2. exact embedded config blob digest;
3. exact immutable image tag;
4. image operating system and architecture;
5. image creation timestamp;
6. exact embedded application and fixture proof.

A different daemon-reported image ID must be investigated and recorded, but it does not by itself prove archive corruption.

The production image-load gate must not update `.env.production`, recreate containers, or migrate the site.

Required markers:

```text
PRODUCTION_ARCHIVE_SHA256_OK
PRODUCTION_ARCHIVE_GZIP_OK
PRODUCTION_IMAGE_LOAD_OK
PRODUCTION_CANDIDATE_PLATFORM_OK
PRODUCTION_CANDIDATE_IMPORTS_OK
PRODUCTION_CANDIDATE_VERSIONS_OK
PRODUCTION_CANDIDATE_EMBEDDED_CHANGE_OK
RUNNING_PRODUCTION_RUNTIME_UNCHANGED
PRODUCTION_IMAGE_LOAD_AND_VALIDATION_OK
```

## Phase 9 — take and verify a fresh production backup

**Execution context:** production VM.

Take the backup immediately before changing `.env.production` or recreating runtime services.

Change to the production application root:

```bash
cd /opt/telectro/erpnext/app
```

Run the site-aware backup:

```bash
./bin/prod-bench.sh \
  --site erp.telectro.co.za \
  backup \
  --with-files
```

The backup must produce four artifacts sharing one new timestamped prefix:

```text
site configuration backup
database backup
public files archive
private files archive
```

The exact file extensions may vary between Bench versions or backup runs.

Do not assume:

```text
.tar
.tgz
.sql.gz
```

without inspecting the generated filenames.

### Backup verification

For each of the four artifacts, record:

```text
full path
filename
common backup prefix
byte size
SHA-256
```

Each artifact must:

- exist;
- have the expected common prefix;
- have a non-zero size;
- be readable;
- have its SHA-256 recorded in deployment evidence.

Example verification:

```bash
ls -lh \
  /home/frappe/frappe-bench/sites/erp.telectro.co.za/private/backups/

sha256sum \
  /home/frappe/frappe-bench/sites/erp.telectro.co.za/private/backups/<backup-file>
```

The database backup must not be treated as proven merely because the Bench backup command returned status `0`.

Record the backup prefix as the release’s database rollback point.

Do not proceed when:

```text
fewer than four matching artifacts exist
one artifact has zero size
artifact prefixes do not match
a checksum cannot be calculated
the backup path is ambiguous
```

Required markers:

```text
PRODUCTION_BACKUP_COMMAND_OK
PRODUCTION_BACKUP_FOUR_ARTIFACTS_OK
PRODUCTION_BACKUP_ARTIFACT_HASHES_OK
PRODUCTION_PRE_RELEASE_BACKUP_OK
```

### Existing site encryption-key preservation

Verify that the existing site's encryption key is present
and valid, and that the corresponding protected site
configuration is retained with the rollback artifacts.

Verify preservation of the existing key without printing
its value or exposing site configuration secrets in logs.

Where the database backup is compressed, verify its archive
integrity in addition to its recorded SHA-256.

Archive integrity does not constitute a tested restoration.

A missing encryption key on an existing or restored site
is a recovery blocker. Do not generate a replacement key
merely to make application validation pass.

The fresh synthetic-site initialization procedure in the
isolated qualification runbook does not apply to an
existing production site.

## Phase 10 — update `.env.production` and prove Compose intent

**Execution context:** production VM.

Production environment file:

```text
/opt/telectro/erpnext/app/.env.production
```

This phase changes configuration intent only.

It must not recreate containers, migrate the site, or run one-shot setup services.

### Pre-change guards

Before modifying the file, prove:

```text
the file exists
exactly one ERPNEXT_IMAGE line exists
the line contains the expected previous image
the candidate image exists in the local Docker daemon
the previous image exists in the local Docker daemon
the current routed response matches the approved site state
```

Require HTTP 200 with `pong` on an operational site. If the hold is
already active, require the routed Frappe maintenance response in the
[protected readiness contract](#protected-runtime-readiness).

Record:

```bash
grep -n '^ERPNEXT_IMAGE=' .env.production
sha256sum .env.production
```

Create an exact timestamped backup:

```text
.env.production.pre-<release-id>-<timestamp>
```

Example:

```text
.env.production.pre-20260716-83f6147-20260716_122035
```

Prove the backup is byte-for-byte identical to the original:

```bash
cmp -s \
  .env.production \
  .env.production.pre-<release-id>-<timestamp>
```

Record the backup SHA-256.

### Change exactly one line

Update only:

```text
ERPNEXT_IMAGE=<candidate-image>
```

Use an atomic replacement method that:

- requires exactly one matching line;
- verifies the expected previous value;
- preserves file line endings;
- preserves file permissions and metadata;
- writes to a temporary file;
- uses an atomic rename;
- removes the temporary file on failure.

Do not use a broad text replacement that could alter other values.

### Prove only the intended setting changed

After the update, prove:

```text
exactly one ERPNEXT_IMAGE line exists
the line contains the candidate image
the complete file hash changed
all non-ERPNEXT_IMAGE lines have the same hash as before
ERPNEXT_NGINX_IMAGE is unchanged
```

Required markers:

```text
PRODUCTION_ENVIRONMENT_PRE_CHANGE_GUARDS_OK
PRODUCTION_ENVIRONMENT_BACKUP_EXACT_OK
PRODUCTION_ERPNEXT_IMAGE_UPDATE_OK
PRODUCTION_ERPNEXT_IMAGE_UPDATE_ONLY_OK
```

### Render the production Compose model

Use the repository-controlled rendering path:

```bash
OUTPUT_FILE=/tmp/telectro-production-compose-<release-id>.yaml \
  ./bin/prod-render-compose.sh
```

Also inspect the machine-readable model:

```bash
./bin/prod-compose.sh \
  config \
  --format json
```

Prove the candidate image is rendered for:

```text
backend
configurator
create-site
queue-long
queue-short
scheduler
websocket
```

The presence of the candidate image in `configurator` and `create-site` is expected in the rendered model.

It does not authorize those one-shot services to run.

Prove:

```text
no rendered service retains the previous runtime image
frontend retains ERPNEXT_NGINX_IMAGE
no unexpected public edge configuration appears
```

Before runtime recreation, prove the five running runtime containers still use the previous image.

This distinguishes:

```text
configured future state
```

from:

```text
actual running state
```

Required markers:

```text
PRODUCTION_COMPOSE_RENDER_OK
PRODUCTION_RENDERED_RUNTIME_IMAGE_REFERENCES_OK
PRODUCTION_RUNNING_CONTAINERS_STILL_ON_PREVIOUS_IMAGE
PRODUCTION_ENVIRONMENT_AND_RENDER_VALIDATION_OK
```

## Phase 11 — capture the pre-recreation container boundary

Before recreating anything, record the container IDs for:

```text
backend
websocket
queue-short
queue-long
scheduler
frontend
db
redis-cache
redis-queue
```

Also record the existing container IDs, if any, for:

```text
configurator
create-site
```

For the five runtime services, prove:

```text
configured image is the previous image
state is running
restart count is 0
```

Capture this inventory before the planned worker shutdown. Require backend
Docker health to be `healthy` while the existing site is operational. If
maintenance is already active, record the reported health and use the
protected baseline in the RQ execution boundary below.

For infrastructure, prove:

```text
frontend is running
database is running and healthy where a health check exists
Redis services are running
```

Record:

```text
service name
container ID
configured image
state
health state
restart count
```

The recorded IDs form the proof boundary for the selective recreation.

Required markers:

```text
PRE_RECREATION_RUNTIME_IDENTITIES_CAPTURED
PRE_RECREATION_INFRASTRUCTURE_IDENTITIES_CAPTURED
PRE_RECREATION_ONE_SHOT_STATE_CAPTURED
PRODUCTION_RUNTIME_RECREATION_PRECHECK_OK
```

### Mandatory RQ execution boundary before runtime recreation

Before Phase 12 recreates the runtime services, establish an explicit
RQ execution-protection boundary.

This is required for releases where migration may enqueue background
jobs, including the unsupported Helpdesk RediSearch indexer.

The approved sequence is:

1. Confirm the production maintenance boundary is active.
2. Confirm the site scheduler is paused.
3. Inspect all three RQ queues: short, default and long.
4. Record queued and started job identities.
5. Inspect registered workers and confirm no jobs are executing.
6. Establish and independently verify RQ suspension.
7. Gracefully stop both existing RQ worker containers.
8. Verify both worker containers have stopped.
9. Verify RQ suspension persists after worker shutdown.
10. Confirm the existing backend and frontend meet the
    [protected runtime readiness](#protected-runtime-readiness) response and
    identity criteria. Use the pre-stop inventory for the two worker IDs
    and record their expected stopped state. Capture the protected baseline
    for comparison after recreation.

Do not discard queued jobs or reset notification state.

For releases with active notification delivery, record the expected
business impact and preserve all legitimate notification obligations.

The historical 6 November procedure established this boundary before
runtime recreation. Its evidence is retained in the corresponding
release staging directory.

Required evidence:

```text
RQ_SUSPENSION_PERSISTED=PASS
RQ_WORKERS_IDLE_BEFORE_STOP=PASS
RQ_QUEUES_DRAINED_BEFORE_STOP=PASS
BOTH_RQ_WORKER_CONTAINERS_STOPPED=PASS
RQ_SUSPENSION_AFTER_WORKER_STOP=PASS
RQ_WORKER_EXECUTION_BOUNDARY=ESTABLISHED
```

These markers describe the historical protection contract. They must
be established afresh for the current release.

Runtime recreation may restart worker containers. Therefore, worker
shutdown at this boundary does not by itself prove that RQ remains
protected during subsequent migration.

Verify continued RQ suspension and absence of executing jobs again
at the Phase 16 migration boundary.

The complete pre-reopening RediSearch safeguard is documented under
"Controlled operational reopening — R0–R5".

**STOP** if RQ suspension, worker execution state, queue inventory or
maintenance protection cannot be independently verified.

Do not continue to Phase 12 without an approved and proven execution
boundary.

### Release-specific gate — contextual CCTV assignment before runtime recreation

**Applies when:** The release introduces or changes `TELECTRO Assignment Policy`, contextual Service Coverage assignment, or CCTV automatic assignment behavior.

**Execution point:** After Phase 11 evidence capture and before Phase 12 runtime recreation.

**Safety objective:** Prevent production CCTV tickets from receiving unintended automatic ownership while the candidate runtime is active but the Assignment Policy database schema and required Customer-specific policies have not yet been established.

The new runtime is deployed before the production migration. During this interval, the Assignment Policy DocType table may not yet exist.

The application resolver tolerates a missing Assignment Policy table, but this compatibility safeguard does not establish an Emerald Life True Pool policy.

Before Phase 12, establish and record the existing production CCTV assignment configuration.

Required pre-runtime checks:

1. Identify the production `CCTV` HD Team and its current `HD Team.assignment_rule` link.
2. Record whether the linked native Assignment Rule exists and whether it is enabled.
3. Identify any other enabled Assignment Rule that could automatically assign CCTV HD Tickets.
4. Record the native rule's `assign_condition`, assignment method, technician membership, and current round-robin cursor where applicable.
5. Inspect existing CCTV `TELECTRO Service Coverage` records and determine whether the candidate contextual assignment code could select a technician before the new Assignment Policies are configured.
6. Establish whether CCTV ticket intake can occur during the runtime-to-migration interval.
7. Verify that no effective automatic assignment path can assign Emerald Life CCTV tickets before the intended True Pool policy is active.

**Required safety state:** CCTV automatic assignment must remain inactive until the post-migration contextual policy and eligibility checks are complete.

A disabled native Assignment Rule alone is not sufficient evidence if another applicable rule or contextual code path could still establish automatic ownership.

If this safety state cannot be demonstrated, stop before Phase 12. Establish a controlled CCTV intake restriction or another separately verified safeguard before continuing.

Do not enable a CCTV Assignment Rule, populate its technician membership for activation, or otherwise activate CCTV automatic assignment during this pre-runtime gate.

The post-migration activation procedure must separately establish and verify:

- Emerald Life CCTV Customer-scoped True Pool policy.
- Boschendal CCTV Customer/Campus-scoped Round Robin policy.
- Correct production Customer and Campus identities.
- Production CCTV technician membership and applicable Service Coverage.
- Native Assignment Rule contextual hold condition.
- Customer-specific assignment lifecycle outcomes.

Customer-specific Assignment Policies and Service Coverage are operational database configuration, not automatically supplied by the application fixtures.

Record the pre-runtime findings in the release evidence.

Required release-specific markers:

```text
CONTEXTUAL_CCTV_PRE_RUNTIME_CONFIGURATION_CAPTURED
CONTEXTUAL_CCTV_PRE_RUNTIME_AUTOMATIC_ASSIGNMENT_INACTIVE
CONTEXTUAL_CCTV_PRE_RUNTIME_SAFETY_GATE_OK
```

Do not proceed to Phase 12 without the final safety marker for a release to which this gate applies.

### Schema-dependent processing protection

For releases classified in Phase 2 as schema-dependent,
verify the approved execution boundary before recreating
the candidate runtime.

Identify and contain affected request, lifecycle, queue,
scheduler and independent dispatcher execution paths until
their required database schema has been established.

Verify that runtime startup, health checks and migration
hooks are compatible with the pre-migration database.

Keep affected request paths under maintenance protection, the site
scheduler paused, and RQ suspended from before runtime recreation through
migration and Phase 18 verification and through the authorized reopening
steps that release each hold. Hold any independent dispatcher that can touch
affected state until separately authorized. Recheck protection after
recreation and cache clearing. Worker containers can restart during
recreation while RQ must remain suspended. Resume only in the existing
R0–R5 order. Ordinary maintenance means effective `maintenance_mode` is on
and `allow_reads_during_maintenance` is absent or off. Do not enable
read-only maintenance or lift maintenance temporarily to obtain `pong`.

For PR #436, include native Assignment Rule execution, public Bulk Apply
and its queued HD Ticket jobs in this boundary. The reviewed Bulk Apply
correction requires an enabled, authorized operational actor with Ticket
write permission over each open, genuinely unowned, ordinary internal
Ticket. The complete selection is authorized before any inline rule
execution or deferred submission. Jobs bind the original requesting actor
and Ticket creation identity and recheck current authority under the
Ticket lock before mutation. The native document lifecycle and Bulk Apply
for other DocTypes retain their existing behavior.

Capture a fresh protected inventory of queued assignment jobs before
migration and compare it after migration, before RQ resumption. Retain the
site, queue, job identity, callable, state and actor and Ticket identity
binding where present. Preserve legitimate jobs. The worker rejects
legacy stock HD Ticket jobs and older replacement payloads without their
required binding. A Frappe retry that loses the original actor context
fails closed. Review incompatible or failed jobs with the operator, account
for any assignments already completed, and resubmit only remaining
eligible Tickets through Bulk Apply under current authority. Keep the
existing request, scheduler and worker holds throughout the protected
interval.

If these protections are insufficient, stop before runtime
recreation and obtain approval for the release-specific
compatibility procedure.

## Phase 12 — recreate only the five runtime services

Recreate exactly:

```text
backend
websocket
queue-short
queue-long
scheduler
```

Use:

```bash
./bin/prod-compose.sh \
  up \
  -d \
  --no-deps \
  --force-recreate \
  backend \
  websocket \
  queue-short \
  queue-long \
  scheduler
```

Do not include:

```text
frontend
db
redis-cache
redis-queue
configurator
create-site
```

Expected impact:

- brief interruption to application requests;
- database remains running;
- Redis remains running;
- frontend container remains running;
- one-shot setup services remain untouched.

Required marker:

```text
PRODUCTION_RUNTIME_RECREATION_COMMAND_OK
```

### Wait for candidate runtime state

Wait until all five runtime services:

```text
exist
are running
use the candidate image
```

For an unprotected switch, wait for backend Docker health to become
`healthy`. For a protected switch, record Docker health and the recent
probe output, then prove the backend process and response using the
[protected readiness contract](#protected-runtime-readiness). The Compose
probe uses `curl -fsS` against the site, so the expected maintenance 503 can
leave Docker health at `starting` or `unhealthy` even while backend and
nginx are ready. Attribute failed health probes to maintenance using the
captured probe output and the separate direct response.

Use a bounded retry loop.

Do not continue indefinitely.

Record each attempt with:

```text
attempt number
runtime running state
backend health state
```

After readiness, prove:

```text
all five runtime container IDs changed
all five configured images equal the candidate image
all five states are running
restart counts are 0
```

Require `PRODUCTION_CANDIDATE_RUNTIME_SERVICES_RUNNING` and
`PRODUCTION_FIVE_RUNTIME_SERVICES_ON_CANDIDATE` after proving those facts.
Require `PRODUCTION_CANDIDATE_BACKEND_HEALTHY` when Docker actually reports
`healthy`. For a protected switch, record that marker at R3.

### Prove infrastructure was not recreated

For each infrastructure service:

```text
frontend
db
redis-cache
redis-queue
```

Compare its current container ID with the ID captured before recreation.

Required result:

```text
before ID equals after ID
service remains running
```

For `configurator` and `create-site`, prove the before and after container-ID sets are identical.

Required markers:

```text
PRODUCTION_INFRASTRUCTURE_CONTAINERS_UNCHANGED
PRODUCTION_ONE_SHOT_SETUP_SERVICES_NOT_RUN
```

## Phase 13 — prove the candidate backend directly

Before involving nginx, prove the candidate backend itself is responding.
Use the following protected contract if maintenance is active. Otherwise
use the normal HTTP 200 and `pong` contract below.

### Protected runtime readiness

Use this contract for the protected Phase 11 baseline, Phases 12–14,
Phases 16–17, Phase 20, and a restore under maintenance. The existing
frontend stays running. Phase 12 uses the specified five-service
`up --no-deps` command, avoiding the frontend startup dependency on
backend `service_healthy`.

In a private shell with `set -euo pipefail`, set `READINESS_DIR` to a new
private directory in the release evidence area for the current gate and
`FRONTEND_ORIGIN` to the approved internal VM binding, for example
`http://192.168.0.11:8080`. Set `umask 077`. Use fresh files for retries.
Observe the actual running image object, configured tag, state and restart
count for each service. For example:

```bash
for service in backend websocket queue-short queue-long scheduler; do
  id=$(./bin/prod-compose.sh ps -a -q "$service" < /dev/null)
  test -n "$id"
  printf '%s ' "$service"
  docker inspect --format '{{.Id}} {{.Image}} {{.Config.Image}} {{.State.Status}} {{.RestartCount}}' "$id"
done > "$READINESS_DIR/runtime.txt"
backend_id=$(./bin/prod-compose.sh ps -q backend < /dev/null)
docker top "$backend_id" -eo pid,args > "$READINESS_DIR/backend-processes.txt"
docker inspect --format '{{json .State.Health}}' "$backend_id" > "$READINESS_DIR/backend-health.json"
./bin/prod-bench.sh --site erp.telectro.co.za list-apps > "$READINESS_DIR/site-apps.txt"
./bin/prod-bench.sh --site erp.telectro.co.za mariadb --skip-column-names \
  --execute 'SELECT DATABASE(), 1;' > "$READINESS_DIR/site-db.txt"
./bin/prod-bench.sh --site erp.telectro.co.za show-config --format json |
  python3 -c '
import json, sys
conf = json.load(sys.stdin)["erp.telectro.co.za"]
keys = ("maintenance_mode", "allow_reads_during_maintenance", "pause_scheduler")
print(json.dumps({key: conf.get(key) for key in keys}, sort_keys=True))
if conf.get("maintenance_mode") not in (True, 1, "1") or conf.get("allow_reads_during_maintenance"):
    raise SystemExit("Expected ordinary maintenance")
if conf.get("pause_scheduler") not in (True, 1, "1"):
    raise SystemExit("Expected scheduler pause during maintenance")
' > "$READINESS_DIR/protected-config.json"
```

Compare the image objects with the locally loaded approved image object
and the database name with the protected pre-release site baseline.
Require the expected Gunicorn backend process and installed application
inventory. Verify the worker states recorded for each gate, including the
planned Phase 11 shutdown and any approved worker stop for migration. Use
the recorded container IDs for stopped workers. Keep the config filter in
place and record only the three selected values. Separately verify the RQ
and dispatcher holds and record the queue inventory. These checks run
before the HTTP response is accepted.

Use the following commands for the Phase 13 direct probe and the Phase 14
internal routed probe. Run the second command after `nginx -t` and
`nginx -s reload`, through the unchanged frontend. In the Phase 11
baseline use both probes against the existing runtime. Repeat both probes
after migration in Phase 16, after cache clearing in Phase 17, and after
database and functional verification in Phase 20. Retain separate evidence
for each gate.

```bash
./bin/prod-compose.sh exec -T backend curl --noproxy '*' -sS --max-time 20 \
  -H 'Accept: application/json' -H 'X-Frappe-Site-Name: erp.telectro.co.za' \
  -w '\n%{http_code}\n' http://localhost:8000/api/method/ping < /dev/null \
  > "$READINESS_DIR/direct.response" 2> "$READINESS_DIR/direct.stderr"

curl --noproxy '*' -sS --max-time 20 -H 'Accept: application/json' \
  -H 'Host: erp.telectro.co.za' -w '\n%{http_code}\n' \
  "$FRONTEND_ORIGIN/api/method/ping" \
  > "$READINESS_DIR/routed.response" 2> "$READINESS_DIR/routed.stderr"
```

Require curl exit zero and HTTP 503 with a JSON object carrying the exact
top-level `exc_type` value `SessionStopped` on each applicable path.
Use the following check with each captured file:

```bash
python3 - "$READINESS_DIR/direct.response" "$READINESS_DIR/routed.response" <<'PYTHON'
import json
import sys
from pathlib import Path

for filename in sys.argv[1:]:
    body, status = Path(filename).read_text().rstrip().rsplit("\n", 1)
    if status != "503" or json.loads(body).get("exc_type") != "SessionStopped":
        raise SystemExit(f"Unverified Frappe maintenance response in {filename}")
    print(f"{filename}: HTTP 503 SessionStopped")
PYTHON
```

For Phase 13 pass only the direct file to the Python check. Require
`PRODUCTION_DIRECT_BACKEND_MAINTENANCE_VERIFIED`. After the Phase 14
routed check and identity verification require
`PRODUCTION_FRONTEND_MAINTENANCE_ROUTE_VERIFIED`. A proxy-generated 503,
HTML error, 502, timeout, or another exception fails the gate. HTTP 200
with `pong` during the planned hold also fails. Investigate the effective
protection and routing before proceeding. Record operational health
markers only at the appropriate operational gate.

Frappe v15.96.0 checks maintenance before API dispatch and reports its
API v1 exception type even when traceback output is disabled.
[Frappe request initialization](https://github.com/frappe/frappe/blob/v15.96.0/frappe/app.py#L158-L187) ·
[Frappe API error response](https://github.com/frappe/frappe/blob/v15.96.0/frappe/utils/response.py#L29-L51) ·
[Production backend healthcheck](../../compose.production.yaml#L107)

B2.1 exercised this response contract on a fresh synthetic Frappe site
using the local `20261207-a1206c1` predecessor image and the pinned
`frappe/erpnext:v15.94.1` nginx image. Both paths returned the expected
503 and exception type, and the curl command in the healthcheck exited 22.
The production Compose healthcheck maps that curl failure to exit 1.
After approved maintenance removal on the synthetic site, both paths
returned HTTP 200 with `pong` and the health command exited zero.
Retain that observation with the private B2.1 evidence. The final
candidate and its predecessor database still require the Phase 5 rehearsal.

### Normal direct backend health

Run the request inside the backend container against:

```text
http://localhost:8000/api/method/ping
```

Provide the site through the expected Frappe request header.

Example:

```bash
./bin/prod-compose.sh exec \
  -T \
  backend \
  bash -lc '
    curl \
      -fsS \
      -H "X-Frappe-Site-Name: erp.telectro.co.za" \
      http://localhost:8000/api/method/ping
  '
```

Required response:

```json
{"message":"pong"}
```

This proves:

```text
candidate backend process
→ Gunicorn/Frappe
→ site resolution
→ application response
```

It does not yet prove nginx routing.

Required marker:

```text
PRODUCTION_DIRECT_CANDIDATE_BACKEND_PING_OK
```

## Phase 14 — reload nginx in the unchanged frontend container

The frontend container must normally remain unchanged during a runtime release.

However, the running nginx workers may retain the IP address of the removed backend container.

Docker DNS can already resolve `backend` to the new IP while nginx workers continue routing to the old IP.

Therefore, an nginx reload is mandatory after every backend recreation.

### Capture the current frontend and backend identities

Record:

```text
frontend container ID
backend container ID
current backend Docker-network IP
frontend DNS result for backend
```

The frontend container ID must still match the ID captured before runtime recreation.

### Validate nginx configuration

Run:

```bash
docker exec <frontend-container-id> \
  nginx -t
```

Do not reload when nginx configuration validation fails.

Required marker:

```text
PRODUCTION_FRONTEND_NGINX_CONFIGURATION_OK
```

### Reload nginx

Run:

```bash
docker exec <frontend-container-id> \
  nginx -s reload
```

This sends a reload signal to nginx in the existing frontend container.

It must not recreate the frontend container.

Required marker:

```text
PRODUCTION_FRONTEND_NGINX_RELOAD_OK
```

### Wait for routed application recovery

Under maintenance, use the routed probe and exact Frappe response criteria
in the [protected contract](#protected-runtime-readiness). Require
`PRODUCTION_FRONTEND_NGINX_RELOAD_OK`,
`PRODUCTION_FRONTEND_CONTAINER_ID_UNCHANGED` and
`PRODUCTION_FRONTEND_MAINTENANCE_ROUTE_VERIFIED`. Record the Docker
health and operational ping markers at R3 when their conditions pass.

For an unprotected switch, test the internal production frontend binding
with the correct Host header:

```bash
curl \
  -fsS \
  -H "Host: erp.telectro.co.za" \
  http://192.168.0.11:8080/api/method/ping
```

Use a bounded retry loop because the first request immediately after reload may still be handled by an old worker.

Required response:

```json
{"message":"pong"}
```

After success, prove:

```text
frontend container ID is unchanged
backend container is still healthy
runtime restart counts remain 0
```

Required markers:

```text
PRODUCTION_CANDIDATE_FRONTEND_ROUTE_OK
PRODUCTION_FRONTEND_CONTAINER_ID_UNCHANGED
PRODUCTION_RUNTIME_HEALTHY_AFTER_NGINX_RELOAD
PRODUCTION_RUNTIME_SWITCH_OK
```

## Diagnosing a 502 after backend recreation

Do not immediately classify a routed `502 Bad Gateway` as a defective runtime image.

First compare:

```text
direct backend ping
current backend Docker-network IP
frontend DNS resolution for backend
nginx error-log upstream IP
```

During maintenance, use the direct `503 SessionStopped` response and
process evidence to establish backend readiness. The stale-upstream
pattern observed on an operational site was:

```text
direct backend ping:
200 {"message":"pong"}

current backend IP:
new IP

frontend DNS result:
new IP

nginx error log:
old removed backend IP

frontend route:
502 Bad Gateway
```

In that state:

- the candidate backend is healthy;
- Docker DNS is current;
- nginx workers have retained the previous backend IP.

Recovery:

```bash
docker exec <frontend-container-id> nginx -t
docker exec <frontend-container-id> nginx -s reload
```

Then repeat the routed probe. Require the verified Frappe maintenance
response when protected, and HTTP 200 with `pong` at operational health.

Do not recreate the frontend merely to refresh backend resolution unless nginx reload fails and diagnostics justify recreation.

## Pre-migration rollback

The runtime switch must have an automatic or immediately executable rollback path before migration begins.

This rollback applies only while no candidate migration has run.

### Rollback triggers

Rollback should be initiated when any of these remain unresolved:

```text
candidate fails the applicable protected readiness or operational health contract
one or more runtime services do not remain running
candidate runtime restart counts increase
direct response fails its approved criteria
nginx configuration validation fails
routed response fails its approved criteria
unexpected infrastructure containers were recreated
one-shot setup services ran
candidate image assignment is inconsistent
```

### Restore the previous environment

Restore the exact `.env.production` backup created for this release.

Prove:

```text
ERPNEXT_IMAGE contains the previous image
the restored file matches the backup
Compose renders the previous runtime image
```

Required marker:

```text
ROLLBACK_ENVIRONMENT_RESTORED
```

### Recreate the previous runtime

Recreate only:

```text
backend
websocket
queue-short
queue-long
scheduler
```

Wait for:

```text
all five services running
all five services on the previous image
backend passes the applicable protected readiness or operational health checks
restart counts stable
```

Require `ROLLBACK_PREVIOUS_RUNTIME_RECREATED` after proving the runtime
identities and processes. Require `ROLLBACK_PREVIOUS_BACKEND_HEALTHY`
only when Docker reports healthy at the approved operational boundary.
Use the Phase 12 selective recreation command with the restored image.

### Reload nginx after rollback recreation

Rollback recreates backend again and can assign yet another Docker-network IP.

Therefore, rollback must also:

```bash
docker exec <frontend-container-id> nginx -t
docker exec <frontend-container-id> nginx -s reload
```

While maintaining the holds, require site and database proof and a direct
Frappe maintenance response before the nginx reload. Verify the routed
maintenance response after the reload under the same protected contract.
Prove the frontend container ID remained unchanged and
record `ROLLBACK_PROTECTED_RUNTIME_READY` and the nginx reload evidence.
Retain the holds until an explicit rollback reopening decision. After that
decision, reconcile approved RQ recovery before removing maintenance.
Use the R3 configuration and health checks before restoring scheduler
operation and preserve separately authorized dispatcher states.

Record the nginx and identity markers at the protected readiness boundary
after proving those facts:

```text
ROLLBACK_FRONTEND_NGINX_RELOADED
ROLLBACK_FRONTEND_CONTAINER_UNCHANGED
```

For operational rollback completion, require a healthy backend and direct
and routed HTTP 200 with `pong`, with the frontend ID still unchanged.
Record `ROLLBACK_FRONTEND_ROUTE_RECOVERED` and
`AUTOMATIC_RUNTIME_ROLLBACK_OK` at that boundary.

A rollback that restores a healthy direct backend but leaves nginx returning `502` is incomplete.

### Stop after rollback

After successful pre-migration rollback:

- preserve all candidate evidence;
- do not retry immediately without diagnosing the failure;
- record the previous image as active;
- record that migration was not run;
- keep the candidate image loaded for diagnosis;
- do not delete the fresh backup.

## Runtime switch gate

Migration may begin only after all of these agree:

```text
.env.production selects candidate image
rendered Compose selects candidate image
five running runtime services use candidate image
backend passes the applicable readiness contract
nginx configuration is valid
nginx has been reloaded
direct and routed responses match the approved release state
frontend container ID is unchanged
database and Redis container IDs are unchanged
one-shot setup services were not run
restart counts are stable
```

For a protected switch, the direct and routed maintenance markers, site
and database proof, runtime identities, and verified holds establish
`PRODUCTION_RUNTIME_READY_FOR_MIGRATION`. Use normal Docker health and
direct and routed HTTP 200 with `pong` for an approved unprotected switch.
Phase 16 also independently revalidates its required holds and stop
conditions before running the migration wrapper.

## Phase 15 — capture the pre-migration application state

Before running migration, capture the relevant current database state when the release changes existing fixtures, configuration records, roles, Reports, or Workspaces.

This proof establishes:

```text
what production contained before migration
what the candidate fixture is expected to change
whether the migration later imported the intended state
```

Use site-aware Bench commands.

Supported methods:

```text
prod-bench.sh ... mariadb
prod-bench.sh ... execute <reviewed read-only verifier>
```

Use the [interactive console boundary](#interactive-console-and-automated-bench-execution-are-separate)
for attended diagnosis. The non-interactive wrapper detaches standard input.

Do not use a raw Python process with manually constructed `frappe.init()` and `frappe.connect()` as the default production-validation method.

That method can bypass Bench’s normal execution context and fail before database connection because logging, site paths, or environment state were not initialized correctly.

The proven failure was:

```text
FileNotFoundError:
/home/frappe/logs/database.log
```

That failure indicated an invalid validation context, not a database or migration failure.

### SQL capture

Use MariaDB for simple checks such as:

```text
record existence
row counts
flag values
field values
child-row counts
ordered child rows
```

Example:

```bash
./bin/prod-bench.sh \
  --site erp.telectro.co.za \
  mariadb \
  --skip-column-names \
  --execute 'SELECT 1;'
```

### Frappe document capture

Use an existing reviewed site-aware verifier for evidence when validation
requires:

```text
Frappe DocType loading
Workspace JSON content
child-table semantics
ordered links
document properties
report execution
permission-aware framework behavior
```

Retain the command, selected site, output and exit status. Verify the expected
result or completion marker in the transcript. For verifiers returning
structured output, validate the returned fields before recording the phase
marker.

Reject evidence containing:

```text
Traceback
AssertionError
OperationalError
ProgrammingError
FileNotFoundError
SyntaxError
```

unless the occurrence is an intentionally quoted diagnostic string rather than an actual failure.

### Configuration and evidence to preserve

- Record key presence and effective values for the approved activation and
  cutoff settings listed under [operational reopening](#reopening-prerequisites).
  Record the existing Email Account incoming state and folder configuration,
  the reservation inventory, and each relevant Scheduled Job Type's method
  and stopped state. Include pilot inbox polling, Data Request escalation and
  delivery, and RediSearch. Keep credential values out of the release record.
  Compare the post-migration records with this baseline and the reviewed
  migration delta. Keep site scheduler pause and RQ suspension evidence
  alongside the individual job states.
- Run the [read-only Location Customer ownership verifier](customer-location-and-organisation-model.md#location-customer-ownership-verification).
  Record verified relationships, any unambiguous proposed backfills, and all
  issues. Stop before migration on conflicting, ambiguous, missing or invalid
  ownership data. Review any proposed backfill as part of the expected
  migration delta and leave the write to the registered migration hook.
- For Managed Email, inventory the existing capture and fetch-exception
  scopes and their durable account/folder reservations. Preserve private
  captures, exceptions, receipts, Pending Intake, evidence attachments and
  delivery state. Review the storage available on the predecessor before
  querying it. Historical capture or fetch-exception evidence without an
  exact valid reservation blocks migration. Resolve missing coverage through
  the reviewed mailbox procedure before proceeding, with receiving held.
  [Managed Email reservation and recovery](email-ticket-intake.md#default-off-controls-and-disabled-receiving)
- Record the effective assignment-history capture setting and any existing
  active assignment episodes in the installed history schema. Preserve
  historical rows and receipts. Inventory active episodes using read-only
  evidence, including rows with an active key. Keep assignment processing
  held if expected schema or episode state is unresolved.

**Dated reference — 15 December 2026.** The reviewed production baseline was
`20261207-a1206c1`, with five runtime services on the same verified image.
Of 86 HD Ticket Assignment Rules, five were enabled and 81 disabled. All
79 unlinked rules were disabled. All seven linked rules had the contextual
hold predicate and matched their HD Team membership. Eight distinct members
were enabled System Users with Tech and Agent roles. CCTV and Data
Provisioning automatic rotation were disabled. No enabled rule had an
unassign or close condition. There were 32 active Service Coverage records
across eight contexts, with valid unique relationships. Native Team visibility
and Team-only assignment restrictions were disabled. The inventory found no
relevant native Notification documents, database-stored Server Scripts or
obvious registered legacy enrichment or Location maintenance callers.
The single Email Account had incoming mail disabled, the pilot inbox polling
job was stopped, and both Data Request jobs were registered and unstopped.
The Location verifier reported one verified Boschendal relationship, zero
issues and zero proposed backfills. The Location durability module matched
the predecessor, installed runtime and then-frozen candidate. These
observations are comparison evidence for the release, with no fixed count
requirements for later sites or releases. Reuse the independently accepted
inventory and investigate specific drift. Capture the state at the
pre-migration boundary for checks that require a before/after comparison.

#### Dated configuration and storage reference — 15 December 2026 (P0.4D)

On release `20261207-a1206c1`, `maintenance_mode` was `0` and
`pause_scheduler` was `false`. These were ordinary operating values before
the protected migration boundary. `mute_emails` was absent.
`telephony_guard_notification_email` was absent and its application default
was enabled. `telectro_assignment_history_capture`,
`telectro_time_booking_enabled` and `task_notification_email` were absent.
Initial Portal arrival dedicated email and native incoming email were
disabled, pilot inbox polling was stopped, and Data Provisioning and CCTV
automatic rotation were disabled.

The approved Data Request values matched the prior production acceptance.
Preserve the values and recipient list through migration and operational
reopening without resetting either cutoff.

| Setting | Observed value |
| --- | --- |
| `telectro_data_request_notification_delivery_start_at` | `2026-11-10 13:25:07` |
| `telectro_data_request_escalation_start_at` | `2026-11-12 10:27:29` |
| `telectro_data_request_escalation_recipients` | Sean, Pierre and Christo, as recorded in the [approved recipient configuration](data-request-escalation-activation.md#1-escalation-recipients) |

All 11 inspected physical tables existed.

| Physical storage | Observed rows |
| --- | ---: |
| Task Notification Intent | 2 |
| Data Request Notification Intent | 183 |
| Ticket Assignment History | 0 |
| Assignment Capture Receipt | 0 |
| Pending Email Intake | 0 |
| Inbound Email Receipt | 0 |
| Email Clarification Intent | 0 |
| Email Acknowledgement Intent | 0 |
| Inbound MIME Capture | 0 |
| IMAP Fetch Exception | 0 |
| Managed Folder Reservation | 0 |

There were zero active assignment episodes. The inventory identified no
historical Managed Email evidence requiring reservation reconciliation.
These preliminary observations are dated comparison evidence. Capture
fresh preservation evidence under the protected pre-migration boundary
and complete the Phase 18 physical schema and integrity checks.

Required markers:

```text
PRE_MIGRATION_DATABASE_STATE_CAPTURED
PRE_MIGRATION_SITE_AWARE_VALIDATION_OK
```

This phase is required when later proof depends on comparing old and new database state.

## Phase 16 — run the production migration

### Mandatory pre-migration RQ execution safety gate

Before executing the production migration, independently verify that
the RQ execution boundary established in Phase 11 remains effective
and require `PRODUCTION_RUNTIME_READY_FOR_MIGRATION` with its protected
Phase 12–14 evidence.

Phase 12 recreates the runtime services, potentially restarting RQ
worker containers. The Phase 11 worker-stop evidence alone is therefore
insufficient to establish migration-time protection.

Required preconditions:

1. Verify ordinary production maintenance mode remains enabled and compare
   the evidence with the Phase 11–14 protected readiness contract. Verify
   the independent dispatcher holds remain in force.
2. Verify the site scheduler remains paused.
3. Confirm RQ suspension remains effective in Redis.
4. Inspect the short, default and long queues.
5. Inspect registered workers and currently executing jobs.
6. Confirm no worker can execute queued jobs during migration.
7. Confirm legitimate queued notifications and other business jobs
   have been inventoried and preserved.
8. Confirm the approved Data Request automation configuration.
9. Confirm the current RediSearch Scheduled Job Type state.
10. Record the verified execution boundary in release evidence.

If worker containers were recreated, do not assume that their
previous stopped state persists.

If workers are running, establish and verify an approved execution
boundary before proceeding.

**STOP** if queue suspension, worker execution state or application
protection cannot be established.

Do not execute migration while unsupported queued RediSearch indexing
could be processed by an active worker.

The migration must continue to use the existing replay-protected
`bin/prod-migrate.sh` wrapper.

Use the repository-controlled migration wrapper:

```bash
SITE=erp.telectro.co.za \
RELEASE_ID=<release-id> \
  ./bin/prod-migrate.sh
```

The wrapper must execute migration through the production Bench and Compose context.

Do not replace it with:

```text
plain docker compose exec
raw Python
a local development Bench command
an unqualified bench migrate
```

unless a separately reviewed incident procedure requires it.

### Migration evidence

Capture the complete output in the release evidence file.

Expected migration activity may include:

```text
updating DocTypes
updating dashboards
updating customizations
running patches
importing fixtures
executing after_migrate hooks
queuing Helpdesk search-index rebuilding
```

A queued asynchronous Helpdesk search-index rebuild is not itself a migration failure.

### Network-dependent migration activity

Helpdesk migration can trigger NLTK asset downloads such as:

```text
averaged_perceptron_tagger_eng
punkt_tab
brown
```

This introduces a possible outbound-network dependency during migration.

The release plan must therefore consider:

- whether production outbound internet is available;
- whether the required assets are already present;
- whether future runtime images should bake these assets into the image;
- whether an interrupted download could leave migration incomplete.

Do not interrupt migration merely because these downloads take longer than schema updates.

### Migration success conditions

Require the migration wrapper to exit successfully, the `after_migrate`
hooks to complete, and any traceback to be resolved. Retain the wrapper's
completion record and migration output.

Before Phase 17, repeat the [protected readiness checks](#protected-runtime-readiness)
under ordinary maintenance. Prove the candidate runtime container IDs and
image objects still match the runtime switch, restart counts remain stable,
and Gunicorn, the installed apps and the site database respond as expected.
Verify the unchanged frontend and infrastructure IDs, both HTTP 503
`SessionStopped` responses, the approved worker state, and continued
scheduler pause, RQ suspension and applicable dispatcher holds.

Required markers:

```text
PRODUCTION_MIGRATION_COMMAND_OK
PRODUCTION_MIGRATION_HOOKS_OK
PRODUCTION_MIGRATION_OK
```

Record `PRODUCTION_MIGRATION_OK` after the command, hooks and protected
checks pass. Record `PRODUCTION_RUNTIME_HEALTHY_AFTER_MIGRATION` at R3 with
operational evidence.

### Migration failure rule

Once migration has started, do not automatically rerun it merely because a later validation step fails.

First determine:

```text
whether migration completed
which patch or fixture stage failed
whether the database transaction committed
whether the failure occurred only in the validator
whether the release remains backward compatible
```

A failure after:

```text
PRODUCTION_MIGRATION_COMMAND_OK
```

must be treated as a post-migration state until proven otherwise.

Do not automatically switch back to the previous image without evaluating database compatibility.

### Document-lock failures during fixture synchronization

Isolated qualification on 11 December 2026 demonstrated
that Role Profile fixture synchronization can enqueue native
update_all_users document actions and retain document locks
until those actions complete.

A subsequent migration attempt may encounter:

    frappe.exceptions.DocumentLockedError

If this occurs in production:

1. Preserve the complete migration failure evidence.
2. Identify the exact failed document and fixture stage.
3. Inspect the corresponding document locks and queued jobs.
4. Establish migration and transaction completion state.
5. Preserve maintenance, scheduler and RQ protection.
6. Obtain explicit approval for a narrowly scoped recovery.

Do not flush Redis, delete locks blindly, resume unrestricted
RQ processing or bypass the replay-protected migration
wrapper.

The isolated default-queue burst-worker recovery described
in the qualification runbook is not authorization to drain
a production queue.

Any production recovery must account for unsupported
RediSearch jobs, legitimate notification obligations and
other queued business operations.

### Mandatory post-migration RQ hold

After migration completes, preserve RQ execution protection.

Helpdesk's `after_migrate` hook may enqueue
`helpdesk.search.build_index`, which requires unsupported RediSearch
functionality on the current production Redis server.

Before RQ resumes:

1. Verify migration completion and retain its evidence.
2. Confirm RQ remains suspended and no jobs are executing.
3. Inventory the queued jobs across all three queues.
4. Identify any Redis-backed Helpdesk indexing jobs.
5. Apply the controlled pre-reopening RediSearch safeguard documented
   under "Controlled operational reopening — R0–R5".
6. Preserve legitimate SQLite indexing, notification and business jobs.
7. Verify unsupported scheduled indexing remains disabled.
8. Record the resulting queue inventory and any approved exclusions.

The actual queued-job identification and cancellation procedure requires
independent verification and explicit operator authorization.

**Do not resume RQ automatically after migration.**

Proceed toward the controlled R0–R5 reopening only after the
post-migration safeguard has been accepted.

Migration success does not itself authorize RQ resumption.

## Phase 17 — clear the production site cache

After successful migration, clear the production site cache:

```bash
./bin/prod-bench.sh \
  --site erp.telectro.co.za \
  clear-cache
```

This is the standard order:

```text
migrate and verify protected readiness
→ clear-cache and recheck protected readiness
→ database semantic verification
→ functional execution
→ Phase 20 protected readiness and Phase 20A asset publication
→ approved reopening and R3 operational health
→ any pending asset HTTP and applicable production browser proof at R3
```

Require a successful cache-clear exit and fresh
[protected readiness evidence](#protected-runtime-readiness) before
Phase 18. Compare runtime container IDs, image objects and restart counts
with Phase 16. Verify Gunicorn, installed apps and site database access,
unchanged frontend and infrastructure IDs, and direct and routed HTTP 503
with `SessionStopped`. Recheck ordinary maintenance, scheduler pause, RQ
suspension, the approved worker state and applicable dispatcher holds.

Record `PRODUCTION_CLEAR_CACHE_OK` after the command and protected checks
pass. Record `PRODUCTION_RUNTIME_HEALTHY_AFTER_CACHE_CLEAR` at R3 with
operational evidence.

A cache-clear failure occurs after migration.

Do not rerun migration automatically to resolve it.

## Phase 18 — verify the migrated database state

Validate the exact production database state expected from the release.

The validation must be specific to the changed artifact.

Generic proof such as:

```text
the table exists
the document can be loaded
the fixture file was present in the image
```

is not enough.

### Supported site-aware validation methods

Use:

```bash
./bin/prod-bench.sh \
  --site erp.telectro.co.za \
  mariadb
```

for direct SQL assertions.

For Frappe document and framework semantics, use the reviewed site-aware
evidence methods from [Phase 15](#phase-15--capture-the-pre-migration-application-state).

### Report validation

For changed Reports, validate as applicable:

```text
exact Report name
Report type
reference DocType
module
standard/custom state
disabled flag
prepared-report flag
query content or query length
report script content or absence
exact role count
exact role order where order is meaningful
```

Required markers should be release-specific, for example:

```text
PRODUCTION_REPORT_ROW_OK
PRODUCTION_REPORT_ROLES_OK
PRODUCTION_REPORT_DATABASE_STATE_OK
```

### Workspace validation

For changed Workspaces, validate as applicable:

```text
exact Workspace name
expected role rows
Workspace content parses as JSON
expected card names
expected card widths
expected card order where intentional
exact Card Break count
expected link count
exact link labels
exact link targets
exact link types
hidden flags
absence of stale labels or spelling
```

For card layout, validate only the cards intentionally controlled by the release.

Do not fail merely because unrelated legitimate Workspace cards exist.

For roles, distinguish:

```text
exact expected role set
```

from:

```text
one required role among other legitimate roles
```

The validator must reflect the actual fixture contract rather than being stricter than the intended behavior.

Required markers should be release-specific, for example:

```text
PRODUCTION_WORKSPACE_DATABASE_STATE_OK
PRODUCTION_WORKSPACE_LINKS_OK
PRODUCTION_WORKSPACE_ROLES_OK
```

### DocType and fixture validation

For other fixture or DocType changes, validate:

```text
document exists
exact expected field values
expected child rows
no duplicate child rows
disabled/enabled state
permissions or roles where applicable
schema fields exist
stale records are absent when removal was intended
```

### Physical database schema compatibility

For schema-dependent releases, inspect actual physical
database columns and indexes, rather than relying solely
on DocType metadata or successful migration exit status.

Frappe MariaDB fresh-table creation and existing-table
alteration can produce different physical index names.

For the UCC internal notification delivery implementation,
the verified ticket index names are:

- ticket
- ticket_index

Use the installed framework's column-based index lookup
and verify suitability of the returned physical index.

Do not rename an otherwise suitable production index or
create duplicate indexes to satisfy an assumed name.

#### UCC internal notification delivery prerequisites

When the release includes P2.2B, verify the physical schema
of TELECTRO Task Notification Intent, including:

- email_context
- email_attempt_token
- email_message_id
- email_wire_sha256
- email_reconciliation

Verify the supported delivery states against the accepted
candidate DocType definition.

Verify that the application resolves a suitable nonunique,
full-column BTREE ticket index using its accepted allowlist.

Verify historical Intent preservation and containment.
Do not fabricate missing email authority context or reset
existing delivery and reconciliation states.

These are read-only acceptance checks. Do not create
synthetic production Tickets or notification obligations.

Missing or incompatible schema requires investigation
before the affected processing paths can be reopened.

#### Ownership, Managed Email storage and assignment history

- Rerun the read-only Location verifier from Phase 15. Require zero issues
  and zero remaining proposed backfills. Match exact Campus/Customer pairs
  to the baseline plus the approved backfills and review unexpected changes
  before reopening.
- Verify the physical Managed Email capture, fetch-exception and reservation
  tables and indexes against the candidate Migration Packaging proof. Check
  reservation coverage for every preserved historical scope. A clean
  installation starts with empty reservation storage. On upgrade, preserve
  existing evidence and reservations without creating new delivery
  eligibility. [Migration Packaging](#phase-2-migration-packaging)
- Verify the physical `TELECTRO Ticket Assignment History` and
  `TELECTRO Assignment Capture Receipt` tables, including the event identity
  and active-key constraints from the candidate Migration Packaging proof.
  Reconcile active episodes and history with the Phase 15 evidence. The
  capture gate is `telectro_assignment_history_capture`, independent of
  `telectro_time_booking_enabled`. Capture requires the physical schema.
  An existing active episode blocks Customer reopening, including pool
  fallback, even with capture disabled. With capture enabled, Customer
  reopening cannot restore a still-eligible prior owner under Customer
  authority. Keep that limitation in the reopening decision.
  [Capture schema guard](../../apps/telephony/telephony/time_booking_assignment_capture.py#L153) ·
  [Reopening checks](../../apps/telephony/telephony/customer_reopening_assignment.py#L56)
- Compare approved configuration and per-job state with Phase 15. Explain
  any expected change and resolve drift under the existing approval
  boundary. Preserve pending obligations, cutoff values and stopped jobs.

### Release-specific database prerequisite — contextual CCTV assignment

**Applies when:** The release introduces or changes `TELECTRO Assignment Policy`, contextual Service Coverage assignment, or native CCTV assignment safeguards.

**Execution point:** Phase 18, after successful production migration and cache clearing.

**Validation type:** Read-only production database and Frappe semantic verification. Do not create, modify, enable, or disable operational configuration during this validation.

The purpose of this prerequisite is to establish that the migrated application and database can safely support the intended contextual assignment configuration before operational activation begins.

Required verification:

1. Confirm that the `TELECTRO Assignment Policy` DocType and its database table exist.
2. Verify the required policy schema, including Customer, Campus, Service Area, scope, assignment mode, and enabled-state fields.
3. Confirm that the Assignment Policy supports the intended `True Pool` and `Round Robin` modes and the required contextual specificity.
4. Verify that the ticket-level `custom_contextual_assignment_hold` field exists and is available to assignment evaluation.
5. Inspect the production CCTV HD Team and any linked native Assignment Rule.
6. Where a linked native CCTV Assignment Rule exists, confirm that its `assign_condition` includes `not custom_contextual_assignment_hold`.
7. Confirm that the migration completed the registered contextual assignment durability hook without an unresolved error.
8. Confirm that the pre-runtime CCTV automatic-assignment safety restriction remains effective.
9. Record the existing production Assignment Policies and Service Coverage configuration without assuming that DEV records were transported into production.

**Important:** A successful schema migration does not establish the required Customer-specific operational policies.

The production activation procedure must separately create or reconcile the Emerald Life CCTV True Pool policy, Boschendal CCTV Round Robin policy, native technician membership, and applicable Service Coverage.

Do not enable CCTV automatic assignment merely because the new DocType exists or migration completed successfully.

If the expected schema or native assignment safeguard is missing, stop contextual CCTV activation and investigate the migration result. Do not attempt to compensate by manually bypassing the assignment hold.

Record the inspected values and read-only assertions in the release evidence.

Required release-specific markers:

```text
CONTEXTUAL_CCTV_POLICY_SCHEMA_OK
CONTEXTUAL_CCTV_HOLD_FIELD_OK
CONTEXTUAL_CCTV_NATIVE_SAFEGUARD_OK
CONTEXTUAL_CCTV_PRE_ACTIVATION_SAFETY_OK
CONTEXTUAL_CCTV_POST_MIGRATION_PREREQUISITES_OK
```

These markers establish prerequisites only. They do not authorize CCTV automatic assignment or replace the subsequent Customer-specific operational configuration and functional verification.

### Validation output rules

The validator must:

- print the inspected values;
- print exact success markers;
- fail when an assertion fails;
- capture output to evidence;
- reject tracebacks and known database errors;
- leave production data unchanged.

Required generic markers:

```text
PRODUCTION_DATABASE_SEMANTIC_VALIDATION_OK
PRODUCTION_CHANGED_ARTIFACT_DATABASE_STATE_OK
```

## Phase 18A — controlled contextual CCTV assignment activation

**Applies when:** The release introduces or changes Customer-specific CCTV Assignment Policies, contextual Service Coverage, or CCTV automatic assignment behavior.

**Execution point:** After successful Phase 18 database semantic verification and before Phase 19 functional execution.

**Change type:** Controlled operational database configuration. Unlike Phase 18 validation, this phase may modify production configuration under an approved release procedure.

**Safety rule:** CCTV automatic assignment must remain inactive until all configuration and pre-activation checks have passed.

**Deployment and activation are separate decisions.**

A release may deploy CCTV assignment safeguards and prepare operational
configuration while leaving native CCTV automatic assignment disabled.

If activation is not explicitly authorized:

- Record the activation decision as `DEFERRED`.
- Keep the native CCTV Assignment Rule disabled.
- Preserve the configured Assignment Policies and Service Coverage.
- Do not emit controlled-activation success markers.
- Do not claim production assignment lifecycle acceptance.
- Carry the unresolved activation prerequisites into a later approved
  activation procedure.

Passing code regressions or completing a production deployment does
not, by itself, authorize automatic CCTV assignment.

### 18A.1 — Establish the protected starting state

Before changing production configuration:

1. Confirm that Phase 18 completed successfully.
2. Confirm that the pre-runtime CCTV safety restriction remains effective.
3. Capture the current production CCTV HD Team, Assignment Rule, rule condition, enabled state, technician membership, and round-robin cursor.
4. Capture existing `TELECTRO Assignment Policy` and `TELECTRO Service Coverage` records relevant to CCTV.
5. Identify existing CCTV tickets and accountable ownership that must not be changed inadvertently.
6. Confirm that the configuration procedure can be stopped without enabling automatic assignment.

Do not assume that production contains the same Customer identities, Campus records, policies, technician Users, or Service Coverage as DEV.

Do not enable the native CCTV Assignment Rule during this step.

### 18A.2 — Establish Emerald Life True Pool protection

Create or reconcile the production `TELECTRO Assignment Policy` for:

```text
Customer = Emerald Life
Campus = not restricted
Service Area = CCTV
Scope = Customer
Assignment Mode = True Pool
Enabled = Yes
```

Use the actual production Customer identity and the field values supported by the migrated DocType.

Verify:

- The policy resolves for the Emerald Life Head Office context.
- The same Customer-scoped policy resolves for representative Emerald Life branch contexts.
- The policy covers all applicable Emerald Life CCTV tickets without requiring individual policies for each of the 24 active operational sites.
- No more-specific enabled policy unexpectedly overrides the intended True Pool behavior.
- The effective mode is `True Pool`.
- Automatic assignment would be suppressed by `custom_contextual_assignment_hold`.

This configuration must be established and verified before CCTV automatic assignment is activated.

An Emerald Life ticket must not acquire an automatic technician merely because its Service Area and HD Team are `CCTV`.

### 18A.3 — Establish Boschendal Round Robin configuration

Create or reconcile the production `TELECTRO Assignment Policy` for:

```text
Customer = verified production Boschendal Customer
Campus = Boschendal
Service Area = CCTV
Scope = Customer/Campus
Assignment Mode = Round Robin
Enabled = Yes
```

The DEV Customer identity `Customer B` must not be copied into production without verification.

Configure or reconcile:

1. The production `CCTV` HD Team.
2. Its linked native Round Robin Assignment Rule.
3. The intended production technician membership.
4. Applicable Boschendal CCTV Service Coverage.
5. The native Assignment Rule condition containing `not custom_contextual_assignment_hold`.

The intended technician population must be confirmed against production Users and actual service responsibilities.

Verify that matching Service Coverage does not grant assignment eligibility to a User outside the native CCTV Assignment Rule membership.

Verify that the coverage intersection contains the intended eligible Boschendal technicians.

Do not activate automatic assignment when the eligible population is empty or the production technician configuration remains unresolved.

### 18A.4 — Pre-activation safety verification

With CCTV automatic assignment still inactive, perform read-only, site-aware checks of the configured production state and effective assignment decisions.

Required outcomes:

| Context | Effective Assignment Policy | Expected automatic assignment |
|---|---|---|
| Emerald Life CCTV, Head Office | True Pool | Suppressed |
| Emerald Life CCTV, representative branch | True Pool | Suppressed |
| Boschendal CCTV, complete Customer/Campus | Round Robin | Eligible technicians only, after activation |
| CCTV, complete Customer/Campus, no matching policy | Existing fallback | Governed by existing routing and assignment rules, after activation |
| CCTV, Customer or Campus missing | Any applicable policy or no matching policy | Suppressed pending context triage |

Also verify:

- The Assignment Policy resolver returns the expected policy for each context.
- The configured policies are enabled and do not conflict at the same specificity.
- The native CCTV Assignment Rule uses the required contextual hold safeguard.
- There is no competing enabled Assignment Rule that bypasses the intended restriction.
- Existing operational ticket ownership has not been modified by configuration preparation.
- The pre-runtime protection remains in force until activation is authorized.

A read-only resolver check does not by itself prove the complete ticket insert/save lifecycle. Phase 19 must address functional execution separately.

If any policy, eligibility, or safeguard assertion fails, stop activation. Leave CCTV automatic assignment inactive.

### 18A.5 — Controlled activation decision

CCTV automatic assignment may be activated only when all preceding checks pass and the approved release procedure authorizes the change.

Before activation, record:

```text
Emerald Life True Pool policy = verified
Boschendal Round Robin policy = verified
production Customer/Campus identities = verified
CCTV technician membership = verified
Boschendal Service Coverage eligibility = verified
native contextual hold safeguard = verified
no competing automatic assignment path = verified
pre-activation safety checks = PASS
```

Enable only the intended CCTV automatic assignment mechanism.

Do not modify unrelated HD Team Assignment Rules or technician populations.

After activation, immediately repeat the policy-resolution and assignment-safeguard checks.

Do not interpret a successfully enabled Assignment Rule as proof that Customer-specific assignment behavior is correct.

If the activation checks fail, stop further CCTV assignment activity, restore the approved protected configuration, and investigate before proceeding.

### 18A.6 — Evidence and handoff to Phase 19

Record the configuration before and after controlled activation, including policy identities, effective scopes, technician eligibility, native rule configuration, and the activation decision.

Required release-specific markers:

```text
CONTEXTUAL_CCTV_EMERALD_TRUE_POOL_POLICY_OK
CONTEXTUAL_CCTV_BOSCHENDAL_ROUND_ROBIN_POLICY_OK
CONTEXTUAL_CCTV_NATIVE_MEMBERSHIP_AND_COVERAGE_OK
CONTEXTUAL_CCTV_PRE_ACTIVATION_VERIFICATION_OK
CONTEXTUAL_CCTV_CONTROLLED_ACTIVATION_OK
CONTEXTUAL_CCTV_PHASE_18A_OK
```

These markers must be emitted only after their corresponding checks have passed.

Phase 19 must provide functional execution evidence for the changed behavior.

Do not create synthetic operational production tickets merely to demonstrate assignment. Any write-based production lifecycle test requires an explicitly approved, narrowly scoped procedure consistent with the production data rules in Phase 19.

DEV lifecycle proofs remain supporting evidence but do not replace production configuration verification.

## Phase 19 — execute the changed behavior through Frappe

Database presence alone does not prove that the changed behavior works.

Execute the relevant operation through the Frappe framework.

Examples:

```text
run a Query Report
run a Script Report
load a Workspace document
call a whitelisted method
execute a fixture-backed function
perform a read-only permission check
```

The smoke must be narrowly scoped and should avoid creating operational production records.

### Report execution

For a changed Report, prove:

```text
the Report resolves
the report code executes
the query or script does not error
the returned column structure is valid
the returned row structure is valid
```

An empty result is acceptable when no production records match.

Examples:

```text
columns=12
rows=0
```

or a browser state such as:

```text
Nothing to show
```

can represent successful execution.

The important proof is absence of:

```text
missing Report
SQL error
Python exception
permission error
invalid column structure
invalid filter handling
```

### Production data rule

Do not create fake operational tickets merely to force a report to show rows.

For UI and report proof:

- use existing legitimate production records where available;
- accept valid empty-state execution;
- create only a minimal clearly labelled smoke-test record when absolutely necessary;
- remove or archive that record according to the agreed production data rule;
- never reuse a smoke-test record as normal operational history.

For Partner production proof:

- do not add a Telectro-controlled test User to a real Partner organisation merely to obtain browser or workflow evidence;
- when a Partner test identity is required, use a dedicated clearly labelled synthetic Partner organisation;
- use the synthetic Partner organisation for any Partner smoke ticket required by end-to-end proof;
- do not create Partner smoke tickets merely to make Partner reports or queues non-empty;
- accept a valid empty state where that proves the intended behavior;
- disable or otherwise retire the synthetic Partner organisation after proof when it is no longer required.

See `docs/runbooks/partner-operating-model.md` for the canonical Partner organisation, membership, dispatch, and synthetic-test policy.

### Console execution caution

When Bench console is used:

- include an exact marker;
- capture all output;
- exit explicitly;
- check output for actual tracebacks;
- do not rely only on status `0`;
- do not depend on an interactive exit prompt in unattended automation.

Preferred long-term direction:

```text
repository-controlled non-interactive validation helper
```

or:

```text
proven bench execute target
```

When `bench execute` is used, do not treat non-empty stdout as the execution contract.

Frappe may produce no returned-value output for falsey Python results such as `[]`, `False`, or `None`.

A release-proof `bench execute` target must therefore emit or return an explicit positive proof marker, and the caller must verify that marker together with the command exit status.

Required markers:

```text
PRODUCTION_CHANGED_FUNCTION_EXECUTION_OK
PRODUCTION_FUNCTIONAL_SMOKE_OK
```

### Release-specific functional proof — contextual CCTV assignment

**Applies when:** The release introduces or changes Customer-specific CCTV Assignment Policies, contextual Service Coverage, or CCTV automatic assignment behavior.

**Execution point:** Phase 19, following Phase 18A configuration
verification. Full automatic-assignment lifecycle acceptance applies
only after controlled activation has been authorized and completed.

**Deferred activation handling**

When CCTV automatic assignment remains disabled:

- Record `CCTV_ACTIVATION_DECISION=DEFERRED`.
- Continue applicable read-only policy, eligibility, and safeguard
  verification without enabling the native CCTV Assignment Rule.
- Verify the incomplete-context guard for CCTV tickets with a missing
  Customer or Campus using the approved regression evidence.
- Retain DEV regression results as supporting evidence only.
- Record automatic-assignment production lifecycle acceptance as
  `NOT_PROVEN`.
- Do not emit `CONTEXTUAL_CCTV_CONTROLLED_ACTIVATION_OK` or
  `CONTEXTUAL_CCTV_PRODUCTION_LIFECYCLE_OK`.
- Carry forward controlled activation, post-activation verification,
  and outstanding lifecycle proof to a separately approved procedure.

A deferred activation decision is not a failed deployment. It is an
explicitly protected operational state and must not be represented as
completed CCTV automatic-assignment acceptance.

**Safety objective:** Demonstrate that production resolves the intended assignment policies and applies them without assigning Emerald Life CCTV tickets automatically or bypassing Boschendal technician eligibility.

Functional proof must distinguish read-only policy resolution, observation of legitimate operational tickets, and any explicitly approved write-based lifecycle test.

#### 19.1 — Read-only contextual policy execution

Using the production Frappe site context, execute the Assignment Policy resolver against representative ticket contexts without inserting or modifying HD Tickets.

Required contexts:

1. Emerald Life Head Office, Service Area CCTV.
2. Emerald Life representative branch, Service Area CCTV.
3. Boschendal, verified production Customer and Campus, Service Area CCTV.
4. A representative context with no matching Assignment Policy, where such a context is available.

Expected resolution:

| Context | Expected result |
|---|---|
| Emerald Life Head Office CCTV | Customer-scoped True Pool |
| Emerald Life branch CCTV | Same Customer-scoped True Pool |
| Boschendal CCTV | Customer/Campus-scoped Round Robin |
| No matching policy | Existing assignment fallback |

Verify that the policy resolver uses actual production Customer and Campus identities.

Check for unexpected more-specific policies or duplicate enabled policies that could alter the effective result.

Record the resolved policy identity, scope, assignment mode, and relevant context for each check.

These checks must not create assignments, advance native round-robin cursors, or modify existing tickets.

Do not invoke an assignment-selection function as a read-only check unless its absence of database writes and external side effects has been established.

#### 19.2 — Read-only technician eligibility and native safeguard proof

For the production CCTV HD Team:

1. Verify the linked native Assignment Rule and its enabled state following Phase 18A.
2. Inspect the configured native technician membership.
3. Inspect applicable Boschendal CCTV Service Coverage.
4. Calculate or inspect the effective eligible technician intersection without advancing the assignment cursor.
5. Confirm that no uncovered or non-member technician becomes eligible through contextual coverage.
6. Verify that the native `assign_condition` retains `not custom_contextual_assignment_hold`.
7. Confirm that no competing enabled Assignment Rule bypasses the intended contextual safeguards.
8. Record the native cursor without modifying it.

The expected Boschendal eligible population must match the approved operational technician configuration.

Read-only eligibility verification does not prove that the complete assignment lifecycle works.

#### 19.3 — Observe legitimate production ticket outcomes

Where suitable legitimate production CCTV tickets exist, inspect their actual assignment outcomes without modifying them.

For Emerald Life CCTV, verify where observable:

- The intended Customer-scoped True Pool policy applies to the ticket context.
- An automatically created technician assignment has not bypassed the contextual hold.
- An unclaimed ticket has no Open assignment ToDo and `_assign = []`.
- A manually claimed ticket is not incorrectly classified as an automatic assignment failure.
- Existing intentional ownership is preserved where the unchanged True Pool context requires it.

For Boschendal CCTV, verify where observable:

- The Customer/Campus-scoped Round Robin policy applies.
- The ticket is routed to the CCTV HD Team.
- Any automatically assigned technician belongs to the effective eligible population.
- An owned ticket has exactly one Open assignment ToDo.
- `_assign` mirrors the canonical accountable owner.
- Historical assignment records do not indicate unintended reassignment.

For both Customers, distinguish tickets created before the release from tickets created after activation.

An existing ticket's current assignment state alone does not establish which assignment mechanism originally selected its owner.

Do not modify legitimate tickets merely to force a desired observation.

If no suitable production tickets exist, record the observation as unavailable rather than manufacturing evidence or claiming that the lifecycle has been proven.

#### 19.4 — Controlled write-based lifecycle proof, only when authorized

A full production ticket lifecycle test may be performed only through an explicitly approved, narrowly scoped procedure that complies with the Phase 19 production data rule.

The procedure must specify:

- The authorized production test context and responsible operator.
- Whether a synthetic ticket is genuinely necessary.
- How operational notifications, assignments, realtime events, background jobs, and other external side effects will be controlled.
- How the native round-robin cursor and assignment history will be protected.
- How temporary test records will be identified and retired.
- How unexpected ownership or routing outcomes will be handled.
- The exact evidence required before the test can be considered successful.

A database rollback alone is not sufficient proof that all external effects were reversed.

Where a controlled lifecycle test is authorized, the intended functional scenarios are:

1. Emerald Life CCTV initial intake produces an intentional unclaimed True Pool state without automatic technician assignment.
2. Boschendal CCTV initial intake permits assignment to an eligible native CCTV technician.
3. A controlled Round Robin to True Pool transition retires stale automatic ownership.
4. A controlled True Pool to Round Robin transition clears the hold and permits eligible automatic assignment.
5. CCTV initial intake with a missing Customer or Campus retains the
   contextual hold and does not create an automatic technician assignment.
6. An existing CCTV ticket transitioning from complete to incomplete
   Customer/Campus context retains the hold and retires stale ownership
   and assignment ToDos.
7. An already-held CCTV ticket with unchanged incomplete context
   preserves an intentional manually claimed owner when an unrelated
   routing-relevant field changes.

Routing transitions must not be tested by changing the Customer or Campus of legitimate operational tickets merely for demonstration purposes.

Where production write-based testing is not approved, preserve the DEV lifecycle results as supporting regression evidence and explicitly identify the remaining production lifecycle proof limitation.

#### 19.5 — Functional acceptance and evidence

Collect and retain:

- Production policy-resolution results.
- Effective technician eligibility and native Assignment Rule safeguard results.
- Relevant existing production ticket observations, where available.
- Any approved lifecycle-test evidence.
- Explicit PASS, FAIL, or NOT PROVEN outcomes for the required functional behaviors.
- Confirmation that no unintended production ownership changes occurred during verification.

Required release-specific markers:

```text
CONTEXTUAL_CCTV_PRODUCTION_POLICY_RESOLUTION_OK
CONTEXTUAL_CCTV_PRODUCTION_ELIGIBILITY_OK
CONTEXTUAL_CCTV_PRODUCTION_NATIVE_SAFEGUARD_OK
```

Emit the following marker only when a real production ticket lifecycle has been observed sufficiently to establish the expected behavior or an approved production lifecycle test has passed:

```text
CONTEXTUAL_CCTV_PRODUCTION_LIFECYCLE_OK
```

Do not emit a lifecycle success marker based solely on DocType existence, Assignment Policy resolution, or DEV regression results.

If full production lifecycle proof is unavailable, record `NOT_PROVEN`, identify the missing evidence, and do not claim complete Phase 19 functional acceptance.

A functional failure involving unintended Emerald Life automatic assignment, unauthorized technician eligibility, duplicate accountable ownership, or an unexpected contextual hold must stop release acceptance and trigger the protected-state procedure defined in Phase 18A.

Do not close the contextual CCTV release as fully functionally verified until the required production evidence and acceptance decisions have been recorded.

## Phase 20 — prove runtime and HTTP health after migration

After database and functional validation, re-prove the complete runtime
boundary. While maintenance is active, repeat the
[protected readiness contract](#protected-runtime-readiness), the
infrastructure checks below and the hold checks. Compare runtime IDs,
images and restart counts with Phase 17, or the runtime switch evidence
when no migration was required. Require
`POST_MIGRATION_PROTECTED_RUNTIME_READY` and
`POST_MIGRATION_INFRASTRUCTURE_UNCHANGED`. Preserve backend and frontend
identity evidence. Record the approved state of any worker stopped for
migration. For a protected release, complete the normal runtime and HTTP
health checks and their operational markers at R3 after the approved
maintenance removal.

For Data Request scheduler releases, a running `scheduler` container
does not prove that site-level scheduling is enabled or that jobs are
executing automatically. Consult the [Data Request scheduler readiness note](data-request-scheduler-activation.md)
for separate configuration, dispatch and execution evidence. Keep
activation subject to the existing authorization gates.

### Runtime services

For:

```text
backend
websocket
queue-short
queue-long
scheduler
```

record and validate:

```text
container ID
configured image
running state
health state where defined
restart count
```

Required conditions for operational health (at R3 for a protected release):

```text
all five use candidate image
all five are running
backend is healthy
restart counts remain 0
container IDs match the post-switch IDs
```

### Infrastructure services

For:

```text
frontend
db
redis-cache
redis-queue
```

prove:

```text
container IDs match the pre-release IDs
services remain running
database remains healthy where a health check exists
```

### Direct backend proof

Repeat the direct request:

```text
backend container
→ localhost:8000
→ Frappe
→ pong
```

Required marker:

```text
POST_MIGRATION_DIRECT_BACKEND_PING_OK
```

### Internal routed frontend proof

Repeat:

```bash
curl \
  -fsS \
  -H "Host: erp.telectro.co.za" \
  http://192.168.0.11:8080/api/method/ping
```

Required marker:

```text
POST_MIGRATION_FRONTEND_ROUTE_OK
```

### External HTTPS proof

Test the public route:

```bash
curl \
  --fail \
  --silent \
  --show-error \
  --max-time 20 \
  https://erp.telectro.co.za/api/method/ping
```

Required response:

```json
{"message":"pong"}
```

This proves the path through:

```text
public DNS
→ HTTPS termination
→ Telectro reverse proxy
→ VM frontend
→ nginx
→ candidate backend
→ Frappe
```

It does not replace role, permission, or browser verification.

Required markers:

```text
POST_MIGRATION_RUNTIME_SERVICES_OK
POST_MIGRATION_INFRASTRUCTURE_UNCHANGED
POST_MIGRATION_DIRECT_BACKEND_PING_OK
POST_MIGRATION_FRONTEND_ROUTE_OK
POST_MIGRATION_EXTERNAL_HTTPS_OK
POST_MIGRATION_RUNTIME_HEALTH_OK
```

## Phase 20A — publish and verify production assets

After Phase 20 readiness passes, publish the built assets from the selected
immutable runtime image into the persistent production assets bind mount.
On a protected release, complete the local publication and manifest checks
under maintenance. Require public HTTP 200 for the selected asset before
the dependent browser proof. If the approved maintenance boundary also
blocks the asset URL, record the response and pending asset HTTP check at
Phase 20A and complete it at R3 before entering the browser.

This phase is required because production bind-mounts:

```text
${PRODUCTION_DATA_ROOT}/assets
```

over the runtime image's built `sites/assets` directory.

Changing `ERPNEXT_IMAGE` and recreating the runtime services does not by itself update the persistent production asset tree.

Production browser verification must wait for the asset HTTP check and
`PRODUCTION_ASSET_PUBLICATION_OK`. Isolated candidate browser evidence
can be reviewed while the production check is pending.

### Confirm the selected runtime image

Before seeding, prove that `.env.production` still selects the candidate runtime image:

```bash
grep -n '^ERPNEXT_IMAGE=' \
  .env.production
```

The selected image must match the immutable candidate image already proven by the release.

Do not seed assets from an arbitrary image tag or from a locally rebuilt image.

### Seed the persistent production assets

Use the repository-controlled production helper:

```bash
PROD_ENV_FILE=.env.production \
  ./bin/prod-seed-assets.sh
```

The helper:

```text
reads ERPNEXT_IMAGE from the production environment
reads PRODUCTION_DATA_ROOT from the production environment
copies the built sites/assets tree from the selected runtime image
dereferences app asset symlinks
writes real files into the persistent production assets bind mount
verifies assets.json exists
verifies assets-rtl.json exists
verifies every /assets/... target referenced by assets.json exists
```

Do not replace this with an ad-hoc copy from a running container.

Required helper marker:

```text
ASSET_MANIFEST_TARGETS_OK
```

A successful command exit without this marker is not sufficient production asset-publication evidence.

### Prove a published asset is served

Manifest existence proves the persistent asset tree was populated, but it does not by itself prove the production HTTP path is serving that tree.

Select an asset URL from the active `assets.json` manifest and verify it through the public production route.

The selected path must:

```text
begin with /assets/
exist in the active assets.json manifest
refer to a concrete published asset
```

Request it through:

```text
https://erp.telectro.co.za
```

Required result:

```text
HTTP 200
```

Record:

```text
selected manifest asset URL
HTTP status
```

The HTTP proof must explicitly record the selected manifest URL and require the request command to exit successfully with status `200`.

Only after that proof succeeds may evidence record:

```text
PRODUCTION_ASSET_PUBLIC_HTTP_OK
```

The aggregate asset-publication marker may be recorded only when all of these agree:

```text
.env.production selects the immutable candidate ERPNEXT_IMAGE
prod-seed-assets.sh exits successfully
ASSET_MANIFEST_TARGETS_OK is present in the helper output
the selected manifest asset URL returns HTTP 200 through the public production route
```

Required aggregate marker:

```text
PRODUCTION_ASSET_PUBLICATION_OK
```

Do not rely only on `/api/method/ping` for this proof.

The application ping proves the backend route. It does not prove that the persistent frontend asset tree matches the candidate release.

### Asset-publication failure rule

Do not proceed to browser verification when:

```text
prod-seed-assets.sh fails
assets.json is missing
assets-rtl.json is missing
a manifest target is missing
the selected published asset does not return HTTP 200
the selected ERPNEXT_IMAGE does not match the candidate image
```

An asset-publication failure occurs after migration.

Do not rerun migration automatically to resolve it.

Diagnose the asset publication or serving path separately.

Required markers:

```text
ASSET_MANIFEST_TARGETS_OK
PRODUCTION_ASSET_PUBLIC_HTTP_OK
PRODUCTION_ASSET_PUBLICATION_OK
```

Only after:

```text
PRODUCTION_ASSET_PUBLICATION_OK
```

may Phase 21 browser-level verification begin. If maintenance blocks the
asset HTTP check, leave the marker pending until the R3 check succeeds.

## Phase 21 — perform browser-level verification

Browser proof is mandatory for a release that changes:

```text
Workspace layout
Workspace links
Reports
report navigation
roles
permissions
customer portal behavior
partner workspace behavior
labels
actions
frontend behavior
```

For a protected release, retain isolated-candidate browser and role
evidence here and record the exact production checks pending maintenance
removal. R0 must explicitly approve that disposition. Complete the pending
production checks at R3 after operational health and asset serving are
verified. Record any independently permitted role deferral under the
existing approval rules. Keep the final browser gate pending until the
required proof passes.

Use a fresh browser state.

Depending on the change, use:

```text
hard refresh
private/incognito window
sign out and back in
a role-appropriate production user
```

Do not rely on a browser tab opened before migration or cache clearing.

### Workspace proof

For a Workspace change, verify:

```text
the correct route opens
the expected role can access it
the intended card layout is visible
card headings are correct
links are present
spelling is correct
unrelated cards remain intact
```

### Report proof

Open every changed or newly linked Report and verify:

```text
route opens
title is correct
no permission error
no missing-report error
no server exception
report executes
empty state is acceptable when valid
filters render when expected
```

### Permission proof

Where roles or visibility changed, test:

```text
one intended positive-access user
one intended negative-access user
```

Do not claim negative permission proof when no suitable restricted user exists.

Record such proof as:

```text
deferred
blocked by test-user availability
not verified
```

rather than assuming it passed.

### Customer and Partner proof

For customer-portal or Partner changes, use the correct account type and route.

Do not substitute an Administrator or System Manager browser session for:

```text
Customer Website User
Partner user
restricted technician
restricted coordinator
```

when the purpose is to prove role containment.

For Partner proof, a Partner role alone is not sufficient evidence.

The production test identity must also have the intended Partner organisation context.

Before Partner browser proof, verify as applicable:

- Partner organisation exists;
- Partner organisation enablement is deliberate;
- Partner User exists and is enabled;
- Partner capability / Role Profile is correct;
- Partner User has enabled membership in the intended Partner organisation;
- Default Dispatch User is valid when Partner fulfilment dispatch is being tested.

For a Telectro-controlled Partner test identity:

- use a dedicated synthetic Partner organisation;
- do not attach the test User to a real Partner organisation for convenience;
- use a clearly labelled synthetic organisation such as `[PILOT TEST] Partner`.

Use a fresh private/incognito session for the Partner account.

Positive Partner proof should verify the applicable intended behavior, for example:

- Partner Workspace opens;
- Partner-originated requests use the correct Partner organisation;
- intended Partner tickets are visible;
- Partner acceptance actions work where applicable;
- Partner fulfilment work actions work where applicable.

Containment proof should verify, where a suitable negative case exists:

- tickets belonging only to an unrelated Partner organisation are not accessible;
- internal Telectro workspaces are not accessible;
- internal reports are not accessible;
- raw/internal HD Ticket surfaces remain unavailable outside the approved Partner interface.

Do not claim negative Partner containment proof when no suitable restricted or unrelated test identity exists.

Record such proof as `deferred`, `blocked by test-user availability`, or `not verified` rather than assuming it passed.

See `docs/runbooks/partner-operating-model.md` for the canonical Partner identity and production-test model.

### Screenshot evidence

For UI-sensitive changes, retain screenshots showing:

```text
the Workspace or portal state
the changed labels or controls
each changed Report successfully loaded
the relevant empty or populated execution state
```

Screenshot filenames should use the exact verified UI spelling.

Avoid stale or incorrect names such as:

```text
Oversite
Worksapce
```

when the verified UI says:

```text
Oversight
Workspace
```

Required markers:

```text
PRODUCTION_BROWSER_ROUTE_OK
PRODUCTION_BROWSER_CHANGED_UI_OK
PRODUCTION_BROWSER_REPORT_EXECUTION_OK
PRODUCTION_BROWSER_ROLE_PROOF_OK
```

Use only the markers applicable to the release.

Final browser gate:

```text
PRODUCTION_BROWSER_VERIFICATION_OK
```

## Phase 22 — reconcile release metadata and source markers

The production VM can contain:

```text
a host-side deployed application artifact
an immutable runtime image
source markers
a deployment manifest
```

These are related but not automatically identical states.

Do not update a source marker to claim that the host application tree contains a commit when its corresponding files were not actually deployed there.

For a normal image-only Type C release:

- the running application source comes from the immutable image;
- the image manifest records the source commit;
- the staged source artifact records the build source;
- the host `apps/` directory may still reflect an earlier separately deployed artifact;
- source markers must describe the state they actually identify.

Record separately:

```text
runtime image source commit
staged source-artifact commit
host application-artifact commit
running image tag
migration status
database validation status
```

Where `.source-branch` or `.deploy-manifest.txt` already exist, inspect their defined purpose before updating them.

Do not use one marker to represent both:

```text
host source tree
```

and:

```text
runtime image source
```

unless the deployment model explicitly makes those states identical.

Long-term preferred approach:

```text
machine-readable release manifest
```

containing:

```text
release_id
created_at
source_branch
commit_sha
previous_image_tag
candidate_image_tag
image_config_digest
archive_sha256
source_artifact_sha256
host_source_artifact_commit
site_name
migration_required
migration_completed
changed_artifacts
expected_runtime_services
evidence_paths
browser_proof_state
```

Required marker:

```text
PRODUCTION_RELEASE_METADATA_RECONCILED
```

## Controlled operational reopening — R0–R5

This procedure governs the controlled restoration of normal ERPNext
production operation after the candidate runtime, migration, database,
functional, browser and release metadata gates have been reviewed.

It is based on the verified reopening of production release
`20261106-b02a46e` on 6 November 2026.

The historical reopening evidence is retained under:

```text
/opt/telectro/erpnext/staging/20261106-b02a46e/app/
```

**This procedure is not automatic authorization to reopen production.**

Do not execute reopening merely because migration or HTTP health checks
have passed.

The operator must explicitly approve the reopening boundary, including
accepted limitations, automation side effects and rollback implications.

### Reopening prerequisites

Before R0:

1. Confirm the approved release ID, source SHA and running image identity.
2. Confirm all required preceding gates have passed for the protected
   state, including the Phase 16 and 17 readiness checks where migration
   was required. Record the operational health and production acceptance
   checks that remain due at R3.
3. Confirm production migration has completed successfully, if required.
4. Confirm database and application validation results are acceptable.
5. Record completed browser and role evidence, the exact production checks
   due at R3, and any separately approved role deferral. Require
   `POST_MIGRATION_PROTECTED_RUNTIME_READY` for a protected release.
6. Confirm the fresh production backup and rollback artifacts are retained.
7. Confirm maintenance mode and scheduler protection states.
8. Inspect the actual RQ queues and pending job identities.
9. Inspect all enabled scheduled jobs and their potential side effects.
10. Establish the current approved Data Request activation configuration.
11. Verify the unsupported RediSearch indexing safeguard.
12. Obtain explicit operator reopening approval.

Any failed prerequisite requires investigation or an explicitly recorded
human acceptance decision where the existing release runbook permits it.

Record the disposition of each independent activation decision before R0.

| Operational capability | Evidence and approval boundary |
| --- | --- |
| Managed Email receiving and delivery | Require separate approved receiving and delivery scopes. Preserve exact-folder reservations and native exclusion even when Managed receiving is off. The committed scopes are private and synthetic. Account rows, scheduler resumption and deployed schema confer no authorization to enrol or process production mail. [Managed Email operating boundary](email-ticket-intake.md#default-off-controls-and-disabled-receiving) |
| Dedicated Task Notification email | Preserve the approved `task_notification_email` dispatcher and relay state. Follow the dedicated transport procedure below for any proposed activation. |
| Initial Portal arrival email | Requires its own reviewed action configuration and cutoff under the general dedicated transport gate. Follow the action-specific procedure below. |
| Data Request notification delivery and escalation | Preserve the separately approved `telectro_data_request_notification_delivery_start_at`, `telectro_data_request_escalation_start_at` and `telectro_data_request_escalation_recipients` settings and the relevant job states. Registration and unstopped status establish scheduler configuration. Actual execution, intent reconciliation and receipt have their own evidence. [Escalation](data-request-escalation-activation.md) · [Delivery acceptance](data-request-smtp-readiness.md#production-delivery-acceptance--12-november-2026) |
| Time Booking and assignment-history capture | Preserve each approved setting independently. Activation requires the separate Time Booking approval, physical schema and applicable controller, hook and configuration checks. Keep dormant settings off pending that approval. [Time Booking release gates](pilot-phase-2-enhancements.md#approved-checkpoint-roadmap-and-release-gates) |

### Independent notification transport activation

For releases containing UCC internal notification delivery,
record the approved dedicated dispatcher and relay state
before operational reopening.

Verify that historical notification obligations remain
preserved and that records without sufficient authority
context cannot become newly eligible for dedicated delivery.

Source deployment, schema synchronization, RQ resumption
and scheduler resumption do not independently authorize
activation of the dedicated email transport.

Where transport activation is deferred, verify that its
disabled configuration remains effective.

Where activation is proposed, require a separate reviewed
procedure covering relay connectivity, TLS, recipient
authority, delivery acceptance, ambiguous outcomes and
operator reconciliation.

Transport-double qualification does not establish actual
SMTP relay or mailbox delivery acceptance.

Do not automatically retry an ambiguous transport outcome
or assume SMTP acceptance proves mailbox delivery.

#### Initial Portal arrival email

Initial Portal-arrival intents and in-app alerts are captured with the
Ticket transaction. The dedicated dispatcher skips pending initial-arrival
email by default, including on sites where general task email is enabled.
Pending intents stay available for review. A Claim, route change, or
departure from Open can retire unsent email while the gate is disabled.
The in-app alert records the original arrival.

A separately approved activation requires an `initial_arrival_pool`
object under `task_notification_email` with the Boolean `enabled` set to
`true` and a timezone-naive ISO `eligible_since` in the same site timestamp
convention as the general dispatcher cutoff. The later of the two cutoffs
applies. Choose and record the activation cutoff explicitly. A cutoff
set to the activation time excludes older pending intents. Every selected
intent is rechecked against current Ticket and recipient authority before
transmission. An absent or invalid action configuration leaves this
action disabled. The general email gate and mute setting still apply.

Quiesce dispatchers before changing activation configuration. A committed
`InFlight` attempt can complete after a concurrent Claim. An expired
`InFlight` attempt remains eligible for ambiguous-outcome handling while
the general dispatcher is enabled. Reconciliation never rearms an attempt.

### Mandatory execution order

```text
R0 — Operator approval and protected-state verification
 |
 v
R1 — Resume RQ processing
 |
 v
R2 — Reconcile queued jobs and recover supported operation
 |
 v
R3 — Disable maintenance mode and verify HTTP/HTTPS
 |
 v
R4 — Resume scheduler and observe execution
 |
 v
R5 — Verify final operational health and record evidence
 |
 v
Phase 23 — Final evidence record
 |
 v
Phase 24 — Operational closure
```

Do not change this order without a separately reviewed runbook amendment.

### Mandatory pre-reopening RediSearch migration safeguard

Production Redis does not support the `FT.CREATE` command used by
Helpdesk's Redis-backed search indexing.

Helpdesk registers two indexing entry points:

- `helpdesk.search.build_index_in_background` through `after_migrate`.
- `helpdesk.search.build_index_if_not_exists` through scheduler hooks.

The migration hook can enqueue an unsupported indexing job even when
the scheduled indexing job has `stopped=1`.

**This safeguard must complete before R1 resumes RQ processing.**

#### Before migration

1. Establish the approved maintenance and scheduler protection.
2. Suspend RQ processing through the established production mechanism.
3. Verify registered workers are idle.
4. Verify all three queue states and in-progress jobs.
5. Stop the RQ worker containers gracefully.
6. Confirm no workers can execute queued jobs during migration.
7. Preserve existing legitimate jobs and their identities.

Do not rely on maintenance mode alone to prevent asynchronous execution.

The migration wrapper remains `bin/prod-migrate.sh`. Its replay
protection and evidence contract must not be bypassed.

#### After migration, before R0/R1

While RQ remains protected:

1. Confirm migration completed successfully.
2. Enumerate the short, default and long RQ queues.
3. Record each queued job's ID, site, queue, status, name and callable.
4. Identify any unsupported Redis-backed Helpdesk indexing job.
5. Independently verify its exact callable identity.
6. Confirm the job belongs to the intended production site.
7. Confirm it remains queued and has not started executing.
8. Obtain explicit operator approval before cancellation.
9. Cancel only the independently verified unsupported job.
10. Verify its final state is `canceled` and it is no longer queued.
11. Verify no unrelated job was cancelled.
12. Verify `search.build_index_if_not_exists` remains stopped.
13. Preserve SQLite indexing and all legitimate queued work.
14. Record the post-migration queue inventory and exclusion evidence.

The historical failed RediSearch job ID and Python memory address
must never be reused as identification criteria.

The expected callable identity is:

`helpdesk.search.build_index`

Validate the actual callable module and qualified name, site, queue,
job name and status. Do not rely on a partial string match.

Use the verified RQ `Job.cancel(enqueue_dependents=False)` API only
after all identity and execution-state checks pass.

`Queue.remove()` alone is not an approved substitute.

**STOP** if:

- The job's identity is ambiguous.
- The job is already executing.
- A worker is still capable of executing the job.
- The queue or site differs from the approved target.
- Other jobs would be affected.
- Cancellation or independent verification fails.
- The unsupported scheduled indexing job is unexpectedly enabled.

Do not cancel or discard legitimate notification, email, SQLite
indexing or other business jobs.

#### Operational activation consideration

Data Request notification delivery was separately activated in
production on 10 November 2026.

Before any future RQ suspension, explicitly assess legitimate queued
notifications, delivery delays and business impact.

Preserve the approved notification-delivery configuration.

Ten-minute escalation was separately activated and accepted on
12 November 2026. Preserve the approved escalation cutoff and recipient
configuration. Any future change to escalation or delivery requires its own
approval. [Production execution and receipt evidence](data-request-smtp-readiness.md#production-delivery-acceptance--12-november-2026)

#### Evidence required before R0

Record:

- Pre-migration RQ protection and worker state.
- Migration completion evidence.
- Exact post-migration queued-job inventory.
- Unsupported job identity and approved disposition.
- Cancellation verification, where applicable.
- Preserved legitimate jobs.
- Disabled RediSearch Scheduled Job Type.
- Approved Data Request automation configuration.

No queued RediSearch indexing job may remain eligible for execution
when RQ processing is resumed.

If the safeguard cannot be established, stop the release reopening
and follow the approved incident/recovery procedure.

### R0 — Authorization and protected-state verification

Establish and record:

- Release ID and operator identity.
- Current maintenance mode.
- Current scheduler pause state.
- RQ suspension state.
- Pending queue names, counts and job identities.
- Data Request escalation activation state.
- Data Request notification-delivery activation state.
- Unsupported RediSearch scheduled-job state.
- Accepted functional and browser limitations.
- Explicit operator approval.
- Stop conditions and rollback boundary.
- Post-migration RediSearch queue inspection completed and independently verified.
- Any unsupported queued indexing job safely excluded with explicit operator approval.
- Legitimate queued jobs preserved and the unsupported Scheduled Job Type confirmed disabled.

The 6 November reopening began with maintenance enabled, scheduler
paused and RQ suspended.

Those historical states are not substitutes for checking the actual
state of a future candidate.

The 6 November procedure deferred both Data Request automation gates.
Subsequent production activation decisions may differ.

Preserve the currently authorized configuration; do not blindly restore
historical activation timestamps or disable an already approved service.

Required evidence:

```text
OPERATOR_REOPENING_DECISION_RECORDED=PASS
PRE_REOPENING_SAFETY_BOUNDARY=PASS
CONTROLLED_REOPENING_STEP_R0=PASS
```

Do not approve reopening unless the mandatory post-migration RediSearch
safeguard has been completed and its evidence reviewed.

An outstanding unsupported indexing job is a release STOP condition,
not an accepted operational limitation.

**STOP** if approval, protection state or automation scope is ambiguous.

### R1 — Resume RQ processing

Before resuming:

1. Verify maintenance remains enabled.
2. Verify the scheduler remains paused.
3. Verify the approved Data Request activation boundary.
4. Inspect queued job identities and expected side effects.
5. Confirm no unexpected job is awaiting execution.
6. Verify the post-migration RediSearch exclusion safeguard is complete.
7. Confirm no unsupported Redis-backed Helpdesk indexing job remains
   eligible for execution.
8. Confirm cancellation evidence, where applicable, was independently
   verified and approved.

**Mandatory R1 gate:** Do not remove RQ suspension while the
post-migration RediSearch safeguard is incomplete.

Preserve all legitimate queued notification, SQLite indexing and
business jobs.

Resume RQ using the verified production queue-control mechanism.

Do not substitute a worker restart for the approved RQ resume operation.

After resuming, verify that suspension has been removed.

Historical evidence:

```text
R1_PRE_RESUME_BOUNDARY=PASS
RQ_RESUME_RESULT=1
RQ_SUSPENSION_REMOVED=PASS
CONTROLLED_REOPENING_STEP_R1=PASS
```

The historical queue counts of four default and three long jobs are
not fixed requirements for future releases.

**STOP** if queue identity or execution behavior differs unexpectedly.

### R2 — Reconcile RQ job outcomes

Keep maintenance enabled and the scheduler paused while reconciling the
queue. Account for every queued job observed at R1.

Classify each result:

- Finished successfully.
- Failed.
- Still queued or processing.
- Missing or unexpectedly replaced.
- Unexpected side effect.

Do not interpret removal from a queue as proof of successful execution.

The historical 6 November reopening accounted for seven jobs:

```text
JOBS_FINISHED=6
JOBS_FAILED=1
JOBS_OTHER_STATUS=0
JOBS_MISSING=0
R2_SEVEN_JOB_IDENTITIES_ACCOUNTED_FOR=PASS
```

The failed job attempted unsupported RediSearch indexing using
`FT.CREATE`.

The historical recovery:

1. Identified the failed indexing job.
2. Verified the exact scheduled job:
   `search.build_index_if_not_exists`.
3. Verified its method:
   `helpdesk.search.build_index_if_not_exists`.
4. Disabled that specific scheduled job.
5. Verified its committed `stopped=1` state.
6. Confirmed the stale Helpdesk indexing cache flag.
7. Cleared the stale flag.
8. Preserved the functioning SQLite search path.
9. Verified existing Role Profile integrity.

Historical recovery markers:

```text
REDIS_SEARCH_SCHEDULED_JOB_DISABLED=PASS
HELPDESK_STALE_INDEXING_FLAG_CLEARED=PASS
POST_RQ_ROLE_PROFILE_INTEGRITY=PASS
```

**Important:** These actions recovered the 6 November release.
They do not establish that a future migration cannot recreate or
re-enable the unsupported indexing job.

Before R4, verify the safeguard against the actual migrated candidate.

Do not enable RediSearch indexing on production Redis unless the required
capability has been independently established and approved.

Do not clear cache flags or disable scheduled jobs indiscriminately.
Any corrective change must be narrowly scoped, reviewed and verified.

Proceed only after the operator has reviewed all failures and accepted
the resulting operational state.

### R3 — Disable maintenance mode

Prerequisites:

- RQ processing resumed and reconciled.
- No unresolved unsafe job execution.
- Required database and application state verified.
- Approved automation boundaries preserved.
- Scheduler still paused.

After the R0 authorization and R1–R2 reconciliation, disable site
maintenance using the non-interactive Bench wrapper:

```bash
./bin/prod-bench.sh --site erp.telectro.co.za set-maintenance-mode off
```

In a private shell with `set -euo pipefail` and `umask 077`, set
`READINESS_DIR` to a fresh private R3 evidence directory. Independently
verify the post-change state. This assertion requires an explicitly
disabled maintenance setting and a paused scheduler.

```bash
./bin/prod-bench.sh --site erp.telectro.co.za show-config --format json |
  python3 -c '
import json, sys
conf = json.load(sys.stdin)["erp.telectro.co.za"]
keys = ("maintenance_mode", "pause_scheduler")
print(json.dumps({key: conf.get(key) for key in keys}, sort_keys=True))
if conf.get("maintenance_mode") not in (False, 0):
    raise SystemExit("Expected maintenance to be disabled at R3")
if conf.get("pause_scheduler") not in (True, 1, "1"):
    raise SystemExit("Expected scheduler pause to remain active at R3")
' > "$READINESS_DIR/r3-config.json"
```

The scheduler must remain paused during this stage. Verify that R1–R2
queue reconciliation still holds and that independent dispatcher and
feature activation settings match their separately approved states.

Verify:

- Docker backend health reaches `healthy` within a bounded retry period.
- Direct backend, internal nginx and public HTTPS each return HTTP 200
  with JSON `message` equal to `pong`. Use the Phase 13, 14 and 20
  operational probes. Add `-w '\n%{http_code}\n'` to retain the HTTP
  status with each response, verify curl exit zero, and keep normal
  certificate verification for HTTPS.
- Runtime and infrastructure identities, restarts and nginx state still
  agree with the protected readiness evidence.
- Complete pending Phase 20A asset HTTP and Phase 21 browser and role proof
  before R4, subject to separately approved role deferral. Reconcile
  the Phase 22 metadata with the actual proof state.

Record the previously pending backend, direct, routed, runtime-switch and
Phase 20 operational health markers with their R3 evidence. Include
`PRODUCTION_RUNTIME_HEALTHY_AFTER_MIGRATION` and
`PRODUCTION_RUNTIME_HEALTHY_AFTER_CACHE_CLEAR` where applicable. Retain
the separate protected results at the earlier gates. If the operational
boundary fails, stop before R4 and follow the approved recovery decision.

Historical markers:

```text
R3_MAINTENANCE_DISABLED=PASS
R3_SCHEDULER_STILL_PAUSED=PASS
R3_INTERNAL_HTTP=PASS
R3A_PUBLIC_HTTPS_PING=PASS
R3A_TLS_VERIFICATION=PASS
```

**STOP** if application access or routing fails.

Do not advance to scheduler activation while application health
is uncertain.

### R4 — Resume the site scheduler

Prerequisites:

1. R3 operational health and required asset and browser proof are complete,
   with maintenance mode disabled.
2. RQ workers available.
3. Unsupported RediSearch scheduled indexing remains disabled.
4. Approved Data Request activation settings verified.
5. Existing enabled scheduled jobs and side effects reviewed.
6. Production SMTP, mailbox polling and notification side effects
   considered where applicable.
7. No unresolved reopening safety condition.

Resume the site scheduler through the established production Bench
procedure.

Verify effective configuration:

```text
MAINTENANCE_MODE=0
PAUSE_SCHEDULER=False
```

Also verify:

- Scheduler is enabled through applicable Frappe settings.
- Unsupported RediSearch indexing has not been re-enabled.
- Data Request activation settings match the current approval.
- RQ workers are registered and functioning.
- Scheduled-job dispatch occurs.
- Scheduled Job Logs show actual execution results.
- No unexpected outgoing notifications or mailbox polling effects occur.

The presence of a scheduled-job registration alone does not prove
execution.

Historical markers:

```text
R4_SCHEDULER_EFFECTIVELY_ACTIVE=PASS
R4_UNSUPPORTED_SEARCH_JOB_REMAINS_DISABLED=PASS
R4A_RQ_REGISTRATION_INSPECTED=PASS
R4A_SCHEDULER_DISPATCH_OBSERVED=YES
R4A_SCHEDULER_ACTIVITY_INSPECTION=PASS
```

Do not assume historical Data Request activation settings remain
appropriate for the next release.

**STOP** on unexpected jobs, failures or unauthorized automation.

### R5 — Final operational health

Independently verify:

- All five application runtime services are running.
- Docker reports the backend as `healthy` and the operational HTTP evidence
  agrees with R3.
- No unexpected runtime container restarts.
- Running image identities match the approved release.
- Infrastructure services remain intact.
- RQ workers are registered and operational.
- Scheduler execution is observable.
- Scheduled-job failures are reviewed and reconciled.
- Unsupported RediSearch indexing remains disabled.
- Data Request automation respects the approved activation boundary.
- Public HTTPS and API health pass.
- No unexpected permission or Role Profile changes occurred.

Historical 6 November evidence:

```text
R5_RUNTIME_HEALTH=PASS
R5_RQ_WORKERS=PASS
SCHEDULED_LOGS_AFTER_BOUNDARY=40
SCHEDULED_LOGS_COMPLETED=40
SCHEDULED_LOGS_FAILED=0
R5_SCHEDULER_EXECUTION=PASS
R5_SCHEDULER_FAILURE_CHECK=PASS
R5_PUBLIC_HTTPS=PASS
CONTROLLED_REOPENING_STEP_R5=PASS
```

The historical count of 40 scheduled executions is evidence of that
release, not a mandatory fixed count for all future releases.

Verify sufficient real execution evidence for the current release.

### Evidence and operational closure

Preserve separate evidence for:

```text
R0 — Operator approval and starting protection
R1 — RQ resume and queue identity
R2 — Job outcomes and corrective actions
R3 — Maintenance removal and HTTP recovery
R4 — Scheduler restoration and execution
R5 — Final health and operational validation
```

Store evidence under the current release's existing staging and
deployment-evidence structure.

Do not overwrite the 6 November reopening logs.

Record:

- Actual execution times and operator.
- Release and image identities.
- Configuration values before and after each approved change.
- Job identities and outcomes.
- Corrective actions and their independent verification.
- Accepted limitations and deferred acceptance.
- Active and inactive automation features.
- Remaining operational risks.
- Final health results.
- Rollback boundary and retained artifacts.

If reopening fails, stop, retain the evidence and apply the existing
runbook's applicable rollback decision process.

Do not automatically repeat migration or assume that an image-only
rollback is safe after database migration.

Proceed to Phase 23 only when the reopened operational state has been
verified and any remaining limitations have been explicitly accepted.

Phase 23 records final deployment evidence.

Phase 24 records operational closure.

The existing final release markers remain mandatory:

```text
FINAL_PRODUCTION_DEPLOYMENT_STATE_OK
PRODUCTION_RELEASE_OPERATIONALLY_CLOSED
```

A healthy application alone is not sufficient for release closure.

## Phase 23 — write the final evidence record

Create a final evidence file under:

```text
/opt/telectro/erpnext/deploy-evidence
```

Recommended path:

```text
/opt/telectro/erpnext/deploy-evidence/<release-id>-final-state.txt
```

The final record must contain:

```text
UTC timestamp
release ID
source branch
full commit SHA
previous image
candidate image
archive SHA-256
config digest
source-artifact SHA-256
backup prefix
backup artifact paths
backup artifact sizes
backup artifact SHA-256 values
environment backup path
active ERPNEXT_IMAGE
rendered runtime image
five runtime service names
five runtime container IDs
five runtime configured images
five runtime states
five runtime restart counts
backend health
frontend container ID
database container ID
Redis container IDs
direct backend ping
internal frontend ping
external HTTPS ping
migration status
cache-clear status
database validation markers
functional smoke markers
browser proof state
release metadata state
rollback point
operator
```

For protected releases, retain the Phase 11–17 and Phase 20 hold and
readiness evidence separately from R3 operational health, asset and
browser evidence. Record any approval, deferred role proof and the
actual completion boundary.

The evidence must explicitly state whether:

```text
browser proof completed
negative role proof completed
negative role proof deferred
source-only correction remains unreconciled
post-migration rollback was required
```

Required final marker:

```text
FINAL_PRODUCTION_DEPLOYMENT_STATE_OK
```

A release is not complete merely because the application appears to work.

The final evidence path and marker must be recorded.

## Phase 24 — close the release operationally

After final evidence passes:

- record the deployed commit;
- record the immutable image tag;
- record the backup prefix;
- record the migration result;
- record the final evidence path;
- record browser proof;
- record any deferred role proof;
- record any follow-up operational issue;
- update the daily handover;
- retain the previous image and backup until the agreed retention point.

Do not immediately delete:

```text
previous runtime image
candidate archive
source artifact
environment backup
database backup
deployment evidence
```

Retention and cleanup should occur through a separate reviewed maintenance procedure.

Required marker:

```text
PRODUCTION_RELEASE_OPERATIONALLY_CLOSED
```

## Deferred release engineering priorities

Evolve the release process toward controlled CI/CD in reviewed increments:

1. Read-only production preflight validator.
2. Candidate validator orchestration.
3. Machine-readable release checkpoint and evidence manifest.
4. Automated pre/post-migration configuration comparison.
5. Protected deployment and reopening orchestration.

These priorities are deferred from this release. Retain explicit human
approval for release progression, deployment, activation and reopening.

## Post-migration rollback boundary

Once migration has run, restoring only the previous image may be unsafe.

The rollback decision must evaluate:

```text
schema changes
patch execution
fixture imports
field removals
data transforms
permission changes
backward compatibility
file changes
search-index state
```

### Image-only rollback after migration

An image-only rollback may be acceptable only when it is proven that:

- the migration introduced no incompatible schema or data changes;
- the previous image can operate against the migrated database;
- fixtures are backward compatible;
- no removed code is required by the migrated state;
- the rollback has been reviewed and documented.

Do not assume fixture-only means automatically backward compatible.

### Full state restore

A general post-migration restore may require:

1. declare a controlled production incident;
2. prevent new application writes;
3. stop the five application runtime services;
4. preserve failed-release evidence;
5. verify the exact pre-release backup prefix;
6. restore the database backup;
7. restore public files when changed;
8. restore private files when changed;
9. restore site configuration when required;
10. restore the previous `.env.production`;
11. render and prove the previous image;
12. re-establish ordinary maintenance, scheduler pause, RQ suspension and
    applicable dispatcher holds after any configuration or Redis state
    changes. Recreate only the five runtime services using Phase 12's
    selective `up --no-deps` command and the restored image;
13. verify the restored runtime processes, images, site and database under
    the protected readiness contract;
14. prove the direct Frappe maintenance response;
15. validate and reload nginx;
16. prove the routed Frappe maintenance response;
17. verify database/application compatibility;
18. under the separately approved incident reopening decision, reconcile
    RQ before removing maintenance. Apply the R3 configuration assertion
    and require healthy Docker, direct and routed HTTP 200 with `pong`,
    external TLS/API health and applicable asset and browser smoke proof
    before scheduler resumption. Keep independent activation subject to
    its own approval;
19. write incident and restore evidence.

A database restore must not be run casually over a live writable site.

It requires:

```text
explicit incident decision
known backup identity
controlled write boundary
restore commands appropriate to the backup format
post-restore proof
```

This runbook defines the decision boundary but does not replace a dedicated database-restore runbook.

### Post-migration rollback evidence

Record:

```text
why rollback was required
whether migration completed
whether database restore was required
which backup was restored
which image became active
whether files were restored
nginx reload result
direct and routed ping result
browser smoke result
```

Required marker after a successful full restore:

```text
POST_MIGRATION_PRODUCTION_RESTORE_OK
```

## Deployment completion gate

A durable production release is complete only when all applicable layers agree:

```text
merged Git commit
source artifact
immutable runtime image
archive checksum
config digest
production environment
rendered Compose state
five running runtime containers
unchanged infrastructure containers
frontend nginx state
migrated database
cache state
database semantic proof
functional smoke proof
direct backend endpoint
internal routed endpoint
external HTTPS endpoint
browser and role proof
release metadata
deployment evidence
daily handover
```

Any unresolved disagreement between those layers means the release is incomplete or ambiguous.

Final release markers:

```text
FINAL_PRODUCTION_DEPLOYMENT_STATE_OK
PRODUCTION_RELEASE_OPERATIONALLY_CLOSED
```
