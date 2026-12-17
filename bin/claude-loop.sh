#!/bin/bash
# Keeps `claude remote-control` alive: restarts it if it crashes after having
# run for a while. Quick failures (bad folder, not logged in…) are not retried,
# except exit code 69: Claude can't be reached, e.g. Wi-Fi isn't up yet after boot.
# usage: claude-loop.sh <max_restarts> -- command...
max="${1:-5}"; shift
[ "$1" = "--" ] && shift
stopping=0
trap 'stopping=1' INT TERM HUP
n=0
offline=0
while :; do
  start=$(date +%s)
  "$@"
  rc=$?
  ran=$(( $(date +%s) - start ))
  [ "$stopping" = 1 ] && exit "$rc"
  [ "$rc" = 0 ] && exit 0
  if [ "$rc" = 69 ] && [ "$ran" -lt 30 ] && [ "$offline" -lt 20 ]; then
    offline=$((offline + 1))
    echo "[claude-remote] can't reach Claude — trying again in 15s ($offline/20)…"
    sleep 15
    [ "$stopping" = 1 ] && exit "$rc"
    continue
  fi
  [ "$ran" -ge 30 ] && offline=0
  if [ "$ran" -lt 30 ]; then
    echo "[claude-remote] exited with code $rc after ${ran}s — not restarting (looks like a setup problem)."
    exit "$rc"
  fi
  n=$((n + 1))
  if [ "$n" -gt "$max" ]; then
    echo "[claude-remote] exited with code $rc — gave up after $max restarts."
    exit "$rc"
  fi
  echo "[claude-remote] exited with code $rc — restarting in 15s ($n/$max)…"
  sleep 15
  [ "$stopping" = 1 ] && exit "$rc"
done
