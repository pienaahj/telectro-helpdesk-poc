#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SITE_NAME="${SITE_NAME:-frontend}"
MODULE="telephony.tests.test_ticket_portal_correspondence"

"${ROOT_DIR}/bin/bench.sh" --site "${SITE_NAME}" run-tests --module "${MODULE}"
