#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SITE_NAME="${SITE_NAME:-frontend}"

for MODULE in \
  telephony.tests.test_portal_customer_communication \
  telephony.tests.test_ticket_portal_correspondence
do
  echo "=== ${MODULE}"
  "${ROOT_DIR}/bin/bench.sh" --site "${SITE_NAME}" run-tests --module "${MODULE}"
done
