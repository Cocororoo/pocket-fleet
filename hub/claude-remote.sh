#!/bin/zsh
# Phone entry through the Claude app: keeps `claude remote-control` serving one folder. Run by launchd.
source "${0:A:h}/env.sh"
cd "$FLEET_PHONE_DIR" || exit 1

# Two servers in one folder break session recovery: let one opened by hand end first, then take over.
other() {
  local p
  for p in $(pgrep -f 'claude remote-control'); do
    [[ $p != $$ && "$(lsof -a -p $p -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')" == "$PWD" ]] && { echo $p; return 0; }
  done
  return 1
}
if p=$(other); then
  log "waiting: another server ($p) already serves $PWD"
  while other >/dev/null; do sleep 5; done
fi

# Without a working network the server exits at once and launchd restarts it every few seconds, for hours.
wait=5
until online; do
  (( wait == 5 )) && log "waiting for the network"
  sleep $wait; (( wait = wait < 160 ? wait * 2 : 300 ))
done
log "starting"
exec claude remote-control --name "$FLEET_NAME" --spawn same-dir --capacity 5
