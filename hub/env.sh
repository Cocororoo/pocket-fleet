# Shared settings for the hub scripts. Override any of these in ~/.config/pocket-fleet/hub.env
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
FLEET_HOME="$HOME/.local/share/pocket-fleet"      # same as [hub] home
FLEET_PHONE_DIR="$HOME/fleet"                     # same as [hub] phone_dir
FLEET_NAME="Fleet hub"                            # shown in the Claude app
FLEET_PROBE_URL="https://api.anthropic.com/"      # any HTTP answer means the network works
FLEET_LABEL="io.github.pocket-fleet"
[[ -f "$HOME/.config/pocket-fleet/hub.env" ]] && source "$HOME/.config/pocket-fleet/hub.env"
mkdir -p "$FLEET_HOME/logs" "$FLEET_HOME/run"

log() { echo "[$(date +%Y-%m-%dT%H:%M:%S%z)] $*"; }

# A default route is not enough: behind a broken proxy or VPN every TLS connection fails.
online() { curl -s -o /dev/null -m 10 "$FLEET_PROBE_URL"; }

trim_log() {  # trim_log FILE MAX_BYTES, in place because launchd keeps the file open
  [[ -f "$1" ]] && (( $(wc -c < "$1") > $2 )) || return 0
  tail -n 300 "$1" > "$1.tmp" && cat "$1.tmp" > "$1"; rm -f "$1.tmp"
}
