#!/bin/zsh
# The KPI program's daily run (RC1-299, RC1-301, RC1-305, RC1-307): advance
# the simulated program one day, snapshot every registered program, track
# every shipping KPI from the snapshot just taken, then escalate — retry any
# source that came back broken, record what stands with its blast radius and
# proposed fix, and post it to Slack. Run by launchd at 07:00 local via
# scripts/launchd/com.reidcollins.kpi-daily.plist; safe to run by hand.
# `--no-tick` snapshots, tracks and escalates without advancing the clock.
#
# Order matters and is why this is one job rather than three: converge the
# world, record it, then read it. Tracking against a snapshot from yesterday
# would date every reading a day behind the program.
#
# EVAL_DATABASE_URL lives in ~/.zshrc and nowhere else (RC1-263). launchd
# does not read shell profiles, so the one `export` line is pulled from the
# profile here — the credential keeps its single home, and a rotation is
# "update ~/.zshrc", nothing more. If the line is absent the eval-run-store
# snapshot records the source as an error and the run carries on.
#
# Exit code: the worst of the steps (0 ok; 1 a tick refused, a source was
# not ok, or a KPI read stale/broken; 2 a Jira error or a store that could
# not be reached; 3 a converge failed part-way and the world is dirty).
# Every step runs regardless — a finished program (tick exits 1 on day 69)
# still gets snapshotted, and a broken source is exactly the day worth
# recording. A dirty world is recorded too: the collector marks the clock
# source `error` and every KPI reads `broken` rather than being filed under
# a day the world never reached (RC1-417).
#
# `verify` runs after the tick because a clock that agrees with Jira is the
# precondition for every number below it. It reads Jira and writes nothing.
# On 2026-09-08 a converge timed out part-way, the clock stayed a day behind
# the world, and the snapshot that followed was dated a day early — verify
# would have caught it that morning, and did not run.
#
# A `1` here is routine, not an alarm: the simulated program's spend line
# has no landed week until day 7, so its two cost KPIs read stale and the
# job exits 1 every morning until then. `launchctl list` shows that as the
# last exit status. Read data/kpi-sim/daily.log before assuming a break.

set -u

# Hold the machine awake for the length of the run (RC1-584). On 2026-11-01
# launchd started this script inside a 2-second DarkWake on battery; the system
# went back to sleep one second later, every Jira and Postgres call timed out,
# and the resulting read-timeout converge cost a full day of KPI readings. `-i`
# prevents idle sleep while the job runs. It does NOT wake a sleeping machine,
# so a run that never starts at all is still a missed run — the heartbeat
# monitor is what covers that. Re-exec before the `cd` so $0 still resolves.
if [[ -z "${KPI_DAILY_CAFFEINATED:-}" ]] && command -v caffeinate >/dev/null 2>&1; then
  export KPI_DAILY_CAFFEINATED=1
  exec caffeinate -i "$0" "$@"
fi

cd "$(dirname "$0")/.." || exit 2
PY="$PWD/.venv/bin/python"
TICK=1
[[ "${1:-}" == "--no-tick" ]] && TICK=0

if [[ -z "${EVAL_DATABASE_URL:-}" && -r "$HOME/.zshrc" ]]; then
  eval "$(grep -E '^export EVAL_DATABASE_URL=' "$HOME/.zshrc" || true)"
fi
export EVAL_DATABASE_URL="${EVAL_DATABASE_URL:-}"

# DD_API_KEY keeps the same single home (RC1-305 Datadog leg). Absent, the
# track stage skips the Datadog write and Postgres still gets the day.
if [[ -z "${DD_API_KEY:-}" && -r "$HOME/.zshrc" ]]; then
  eval "$(grep -E '^export DD_API_KEY=' "$HOME/.zshrc" || true)"
fi
export DD_API_KEY="${DD_API_KEY:-}"

# Wait for the network before the first step (RC1-844). caffeinate keeps the
# machine awake but does not bring Wi-Fi up: on 2026-12-20 launchd started
# this run at 07:01 inside a DarkWake, every Jira, Postgres and API call failed
# DNS, and no reading reached Datadog that day. Poll name resolution for the
# two hosts every run needs (Jira, Datadog intake) for up to
# KPI_NETWORK_WAIT_SECS (default 600). On timeout, log it and carry on: the
# steps below record the dead sources, which is the honest day's entry.
jira_host=$(grep -E '^JIRA_BASE_URL=' .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"'"'" | sed -E 's#^https?://##; s#/.*$##')
dd_host="api.${DD_SITE:-datadoghq.com}"
wait_limit=${KPI_NETWORK_WAIT_SECS:-600}
waited=0
resolves() {
  "$PY" -c 'import socket, sys
for h in sys.argv[1:]:
    socket.getaddrinfo(h, 443)' ${jira_host:+"$jira_host"} "$dd_host" 2>/dev/null
}
until resolves; do
  if (( waited >= wait_limit )); then
    echo "== network  $(date '+%Y-%m-%d %H:%M:%S')  no network after ${waited}s; running anyway"
    break
  fi
  sleep 10
  (( waited += 10 ))
done
(( waited > 0 && waited < wait_limit )) && echo "== network  $(date '+%Y-%m-%d %H:%M:%S')  up after ${waited}s"

worst=0
step() {  # step <name> <command...>
  local name=$1; shift
  echo "== $name  $(date '+%Y-%m-%d %H:%M:%S')"
  "$@"
  local rc=$?
  (( rc > worst )) && worst=$rc
  echo "== $name exit $rc"
}

(( TICK )) && step tick "$PY" -m simulate tick
step verify:simulated-program "$PY" -m simulate verify
step snapshot:simulated-program "$PY" -m collectors snapshot simulated-program
step snapshot:eval-run-store "$PY" -m collectors snapshot eval-run-store
step track:simulated-program "$PY" -m kpi.track --program simulated-program
step track:eval-run-store "$PY" -m kpi.track --program eval-run-store
step escalate:simulated-program "$PY" -m kpi.escalate --program simulated-program
step escalate:eval-run-store "$PY" -m kpi.escalate --program eval-run-store
echo "== done exit $worst"
exit $worst
