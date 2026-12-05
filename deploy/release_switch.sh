#!/bin/sh
set -eu

if [ "${CONFIRM_HEALTH_HUB_RELEASE_SWITCH:-}" != "yes" ]; then
  echo 'refusing release switch without CONFIRM_HEALTH_HUB_RELEASE_SWITCH=yes' >&2
  exit 2
fi
: "${PERSONAL_HEALTH_HUB_RELEASE_LINK:?missing release symlink}"
: "${PERSONAL_HEALTH_HUB_NEW_RELEASE:?missing new release directory}"
: "${PERSONAL_HEALTH_HUB_RELEASE_MANIFEST:?missing release manifest}"

[ -f "$PERSONAL_HEALTH_HUB_RELEASE_MANIFEST" ] || { echo 'release manifest missing' >&2; exit 2; }
case "$PERSONAL_HEALTH_HUB_NEW_RELEASE" in
  */worktrees/*|*/.git/*) echo 'refusing worktree as release directory' >&2; exit 2;;
esac
ln -sfn "$PERSONAL_HEALTH_HUB_NEW_RELEASE" "$PERSONAL_HEALTH_HUB_RELEASE_LINK"
launchctl kickstart -k "gui/$(id -u)/com.example.personal-health-hub"
printf '%s\n' 'release switch requested; verify PID, 127.0.0.1:18432, health, and rollback readiness'
