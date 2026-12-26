#!/bin/zsh
# Run one scheduled, headless job: run-scheduled.sh NAME command [args...]
# Never twice at once, and never while pretending to be a person: `agentctl unattended` keeps task
# reports back until a conversation somebody reads.
source "${0:A:h}/env.sh"
[[ -n "$2" ]] || { echo "Usage: $0 NAME command [args...]" >&2; exit 2; }
name="$1"; shift
lock="$FLEET_HOME/run/$name.lock"
log "start $name"
/usr/bin/lockf -s -t 0 "$lock" agentctl unattended -- "$@"
rc=$?
(( rc == 75 )) && { log "$name is already running; skipped"; exit 0; }
log "end $name, exit $rc"
exit $rc
