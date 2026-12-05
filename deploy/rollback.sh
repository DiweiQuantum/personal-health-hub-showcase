#!/bin/sh
set -eu

if [ "${CONFIRM_HEALTH_HUB_ROLLBACK:-}" != "yes" ]; then
  echo 'refusing rollback without CONFIRM_HEALTH_HUB_ROLLBACK=yes' >&2
  exit 2
fi
: "${PERSONAL_HEALTH_HUB_RELEASE_ROOT:?missing release root}"
: "${PERSONAL_HEALTH_HUB_PREVIOUS_RELEASE:?missing previous release}"

# This script is intentionally not self-authorizing: the operator must stop only
# the Health Hub launchd label and switch the release symlink in a maintenance
# window. Database restore is a separate approved recovery action.
launchctl stop com.example.personal-health-hub
ln -sfn "$PERSONAL_HEALTH_HUB_PREVIOUS_RELEASE" "$PERSONAL_HEALTH_HUB_RELEASE_ROOT"
launchctl start com.example.personal-health-hub
printf '%s\n' 'Health Hub release rollback requested; verify 18432, database integrity, and Hermes separately'
