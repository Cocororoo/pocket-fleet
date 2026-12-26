#!/bin/zsh
# Health check, run by launchd every 5 minutes; nothing stays resident. Restarts a phone entry only when
# the network works, the entry has been broken for two checks, and no conversation is busy.
# FLEET_DRY_RUN=1 prints the restarts instead of doing them.
source "${0:A:h}/env.sh"
LOG="$FLEET_HOME/logs/watchdog.log"
DOMAIN="gui/$(id -u)"
say() { if [[ -n "$FLEET_DRY_RUN" ]]; then log "$@"; else log "$@" >> "$LOG"; fi }
act() { if [[ -n "$FLEET_DRY_RUN" ]]; then log "would run: $*"; else "$@" >/dev/null 2>&1; fi }

# Count consecutive failures of $1; true from the second one on.
failing() { local f="$FLEET_HOME/run/$1.fail" n; n=$(( $(cat "$f" 2>/dev/null || echo 0) + 1 )); echo $n > "$f"; (( n >= 2 )); }
healthy() { rm -f "$FLEET_HOME/run/$1.fail"; }

trim_log "$LOG" 100000
trim_log "$FLEET_HOME/logs/claude-remote.log" 1000000

# Tasks whose supervisor vanished (reboot, crash) are marked, so the user hears about them.
agentctl reap >/dev/null 2>&1

# A restart cannot repair the network; it only cuts off sessions that would have reconnected.
if ! online; then
  [[ -f "$FLEET_HOME/run/offline" ]] || { say "network down; leaving the phone entries alone"; touch "$FLEET_HOME/run/offline"; }
  exit 0
fi
[[ -f "$FLEET_HOME/run/offline" ]] && { say "network back"; rm -f "$FLEET_HOME/run/offline"; }

# --- Claude app
claude_entry() {
  local label="$FLEET_LABEL.claude-remote" plist="$HOME/Library/LaunchAgents/$FLEET_LABEL.claude-remote.plist" info pid kids busy
  [[ -f "$plist" ]] || return 0                                  # not installed
  info="$(launchctl print "$DOMAIN/$label" 2>/dev/null)" || { say "Claude entry not loaded; loading it"; act launchctl bootstrap "$DOMAIN" "$plist"; return; }
  pid="$(awk '/^\tpid =/{print $3}' <<< "$info")"
  [[ -n "$pid" ]] || return 0                                    # launchd is restarting it
  [[ "$(ps -o command= -p "$pid")" == *"claude remote-control"* ]] || { healthy claude; return; }   # still waiting to take over
  lsof -nP -a -p "$pid" -iTCP -sTCP:ESTABLISHED 2>/dev/null | grep -q ':443' && { healthy claude; return; }
  failing claude || return 0
  kids="$(pgrep -P "$pid" | tr '\n' ' ')"
  busy="$(claude agents --json 2>/dev/null </dev/null | KIDS="$kids" /usr/bin/python3 -c 'import json,os,sys; k=os.environ["KIDS"].split(); print(sum(str(s.get("pid")) in k and s.get("status")=="busy" for s in json.load(sys.stdin)))' 2>/dev/null || echo 0)"
  (( busy == 0 )) || { say "Claude entry has no connection but $busy busy session(s); not restarting"; return; }
  say "Claude entry has no connection; restarting it"; healthy claude
  act launchctl kickstart -k "$DOMAIN/$label"
}

# --- Antigravity app
antigravity_entry() {
  local label="com.google.antigravity-cli-daemon" plist exe out turns
  plist="$HOME/Library/LaunchAgents/$label.plist"
  [[ -f "$plist" ]] && whence -p agy >/dev/null || return 0      # not installed
  out="$(agy server status 2>&1)"
  if grep -q '^Status: running' <<< "$out"; then
    grep -q '^Auth: ok' <<< "$out" && { healthy antigravity; return; }
    failing antigravity || return 0
    turns="$(awk '/^Active turns:/{print $3; exit}' <<< "$out")"
    (( ${turns:-0} == 0 )) || { say "Antigravity is not signed in but has $turns active turn(s); not restarting"; return; }
  fi
  say "Antigravity entry is down; restarting it"; healthy antigravity
  # The plist pins a versioned path; after an upgrade that file is gone and kickstart can never succeed.
  exe="$(plutil -extract ProgramArguments.2 raw "$plist" 2>/dev/null | sed -n "s/^exec '\([^']*\)'.*/\1/p")"
  if [[ -n "$exe" && ! -x "$exe" ]]; then act agy remote-control start; else act launchctl kickstart -k "$DOMAIN/$label"; fi
}

claude_entry
antigravity_entry
exit 0
