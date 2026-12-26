#!/bin/zsh
# Install the launchd services: install.sh [--dry-run] [claude-remote] [watchdog]   (default: both)
# Remove one: launchctl bootout gui/$(id -u)/io.github.pocket-fleet.<name>; rm ~/Library/LaunchAgents/io.github.pocket-fleet.<name>.plist
set -e
source "${0:A:h}/env.sh"
dry=; [[ "$1" == --dry-run ]] && { dry=1; shift; }
names=("$@"); (( $#names )) || names=(claude-remote watchdog)
for name in $names; do
  src="${0:A:h}/launchd/$name.plist"
  [[ -f "$src" ]] || { echo "No such service: $name" >&2; exit 2; }
  out="$HOME/Library/LaunchAgents/$FLEET_LABEL.$name.plist"
  text="$(sed -e "s|@HUB@|${0:A:h}|g" -e "s|@HOME@|$FLEET_HOME|g" "$src")"
  plutil -lint -s - <<< "$text"
  [[ -n "$dry" ]] && { echo "--- $out"; echo "$text"; continue; }
  [[ "$name" != claude-remote || -d "$FLEET_PHONE_DIR" ]] || { echo "Create $FLEET_PHONE_DIR first and run claude there once to trust it." >&2; exit 1; }
  mkdir -p "${out:h}"
  launchctl bootout "gui/$(id -u)/$FLEET_LABEL.$name" 2>/dev/null || true
  echo "$text" > "$out"
  launchctl bootstrap "gui/$(id -u)" "$out"
  echo "installed $FLEET_LABEL.$name"
done
