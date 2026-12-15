#!/usr/bin/env bash
set -euo pipefail

trap 'echo "❌ pull-helpdesk-changes failed on line $LINENO" >&2' ERR

# Pull edited Helpdesk app files out of the running backend container
# into the host repo, so they can be committed + pushed.

docker compose ps backend >/dev/null

HELPDESK_PY_SRC_BASE="backend:/home/frappe/frappe-bench/apps/helpdesk/helpdesk"
HELPDESK_PY_DST_BASE="apps/helpdesk/helpdesk"

HELPDESK_DESK_SRC_BASE="backend:/home/frappe/frappe-bench/apps/helpdesk/desk"
HELPDESK_DESK_DST_BASE="apps/helpdesk/desk"

cp_helpdesk_py_from_container() {
  local src="$1"
  local dst="$2"

  if ! docker compose exec -T backend bash -lc "test -e '/home/frappe/frappe-bench/apps/helpdesk/helpdesk/${src}'"; then
    echo "❌ Missing in container: helpdesk/${src}" >&2
    exit 1
  fi

  mkdir -p "$(dirname "${HELPDESK_PY_DST_BASE}/${dst}")"

  echo "→ ${HELPDESK_PY_DST_BASE}/${dst}"
  docker compose cp "${HELPDESK_PY_SRC_BASE}/${src}" "${HELPDESK_PY_DST_BASE}/${dst}"
}

cp_helpdesk_desk_from_container() {
  local src="$1"
  local dst="$2"

  if ! docker compose exec -T backend bash -lc "test -e '/home/frappe/frappe-bench/apps/helpdesk/desk/${src}'"; then
    echo "❌ Missing in container: desk/${src}" >&2
    exit 1
  fi

  mkdir -p "$(dirname "${HELPDESK_DESK_DST_BASE}/${dst}")"

  echo "→ ${HELPDESK_DESK_DST_BASE}/${dst}"
  docker compose cp "${HELPDESK_DESK_SRC_BASE}/${src}" "${HELPDESK_DESK_DST_BASE}/${dst}"
}

if [ "${1:-}" = "--ticket-activity-only" ]; then
  if [ "$#" -ne 1 ]; then
    echo "ERROR: Unexpected additional arguments" >&2
    exit 2
  fi

  cp_helpdesk_desk_from_container \
    "src/components/ticket-agent/TicketActivityPanel.vue" \
    "src/components/ticket-agent/TicketActivityPanel.vue"
  cp_helpdesk_py_from_container "www/helpdesk/index.html" "www/helpdesk/index.html"
  git diff --check
  exit 0
fi

# --- Narrowly scoped Customer attachment frontend pull ---
# Avoid copying unrelated Helpdesk files for this correction.
if [ "${1:-}" = "--ticket-communication-only" ]; then
  if [ "$#" -ne 1 ]; then
    echo "ERROR: Unexpected additional arguments" >&2
    exit 2
  fi

  cp_helpdesk_desk_from_container \
    "src/pages/ticket/TicketCommunication.vue" \
    "src/pages/ticket/TicketCommunication.vue"

  cp_helpdesk_desk_from_container \
    "src/pages/ticket/TicketConversation.vue" \
    "src/pages/ticket/TicketConversation.vue"

  echo
  echo "Customer attachment frontend pull complete."
  git status --short
  git diff --check
  exit 0
fi

if [ "$#" -gt 0 ]; then
  echo "ERROR: Unknown option: $1" >&2
  exit 2
fi

# --- Helpdesk Python/app files we changed previously ---
cp_helpdesk_py_from_container "overrides/email_account.py" "overrides/email_account.py"
cp_helpdesk_py_from_container "overrides/managed_hd_ticket.py" "overrides/managed_hd_ticket.py"

# --- Helpdesk generated route template for the compiled desk frontend ---
cp_helpdesk_py_from_container "www/helpdesk/index.html" "www/helpdesk/index.html"
cp_helpdesk_desk_from_container \
  "src/components/ticket-agent/TicketActivityPanel.vue" \
  "src/components/ticket-agent/TicketActivityPanel.vue"

# --- Helpdesk frontend workspace dependencies ---
cp_helpdesk_desk_from_container "package.json" "package.json"

echo "→ apps/helpdesk/yarn.lock"
docker compose cp \
  "backend:/home/frappe/frappe-bench/apps/helpdesk/yarn.lock" \
  "apps/helpdesk/yarn.lock"

# --- Helpdesk desk frontend files changed for Customer portal lifecycle hardening ---
cp_helpdesk_desk_from_container "src/pages/ticket/TicketCustomer.vue" "src/pages/ticket/TicketCustomer.vue"
cp_helpdesk_desk_from_container "src/pages/ticket/TicketTextEditor.vue" "src/pages/ticket/TicketTextEditor.vue"

# --- Helpdesk desk frontend files changed for Service Coverage Model ---
cp_helpdesk_desk_from_container "src/components/layouts/layoutSettings.ts" "src/components/layouts/layoutSettings.ts"
cp_helpdesk_desk_from_container "src/components/SearchArticles.vue" "src/components/SearchArticles.vue"

# --- Helpdesk desk frontend files changed for Customer location logic ---
cp_helpdesk_desk_from_container "src/pages/ticket/TicketNew.vue" "src/pages/ticket/TicketNew.vue"
cp_helpdesk_desk_from_container "src/components/ticket/TicketCustomerSidebar.vue" "src/components/ticket/TicketCustomerSidebar.vue"
cp_helpdesk_desk_from_container "src/pages/ticket/TicketCustomerTemplateFields.vue" "src/pages/ticket/TicketCustomerTemplateFields.vue"
cp_helpdesk_desk_from_container "src/router/index.ts" "src/router/index.ts"
cp_helpdesk_desk_from_container "src/pages/ticket/TicketCustomerMap.vue" "src/pages/ticket/TicketCustomerMap.vue"

# --- Helpdesk desk frontend files changed for customer ticket list views ---
cp_helpdesk_desk_from_container "src/composables/useView.ts" "src/composables/useView.ts"
cp_helpdesk_desk_from_container "src/components/EmptyState.vue" "src/components/EmptyState.vue"
cp_helpdesk_desk_from_container "src/components/ListViewBuilder.vue" "src/components/ListViewBuilder.vue"
cp_helpdesk_desk_from_container "src/pages/ticket/Tickets.vue" "src/pages/ticket/Tickets.vue"

echo
echo "✅ Pulled helpdesk changes from container."
echo

git status --porcelain
echo
git diff --stat
