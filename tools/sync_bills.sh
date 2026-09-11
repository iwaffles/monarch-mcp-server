#!/bin/bash
# Refresh the bill calendar. Meant to be run on a schedule; safe to run by hand.
#
# A wrapper rather than calling python from the scheduler directly, so the log
# carries timestamps and an exit status, and so the schedule can change without
# touching anything here.
#
# Schedule it:
#   kron add "every monday at 9:15am" --name bill-calendar -- \
#       /path/to/monarch-mcp-server/tools/sync_bills.sh
#
# Check on it:
#   kron list
#   kron logs bill-calendar
#   kron run bill-calendar          # run now
#   tail -40 ~/Library/Logs/bill-calendar.log
#
# Use launchd or cron directly if you prefer -- this script does not care what
# invokes it. On macOS avoid plain cron: it runs outside the GUI login session
# and cannot reliably reach the Keychain, where both the Monarch session and
# the CalDAV password live, so the job succeeds while syncing nothing.

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG="$HOME/Library/Logs/bill-calendar.log"
mkdir -p "$(dirname "$LOG")"

# Keep the log from growing without bound.
if [[ -f "$LOG" ]] && [[ $(wc -c <"$LOG") -gt 1048576 ]]; then
    tail -c 262144 "$LOG" >"$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi

{
    echo ""
    echo "=================================================================="
    echo "  $(date '+%Y-%m-%d %H:%M:%S %Z')"
    echo "=================================================================="

    # On a laptop, launchd fires a missed 9:15 run the instant the lid opens --
    # a few seconds before Wi-Fi has reassociated. Every failure in the log so
    # far was that: a DNS timeout in _resolve_host on a run that started late,
    # never an expired session. So wait for the network before blaming Monarch.
    api_host="api.monarch.com"
    net_ok=0
    for _ in $(seq 1 12); do
        if curl -sS --max-time 5 -o /dev/null "https://$api_host/" 2>/dev/null; then
            net_ok=1; break
        fi
        sleep 5
    done
    if [[ $net_ok -ne 1 ]]; then
        echo ""
        echo "  SKIPPED: could not reach $api_host after 60s."
        echo "  The machine probably just woke up and has no network yet."
        echo "  Nothing was synced; the next scheduled run will catch up."
        exit 75   # EX_TEMPFAIL: transient, not a config problem
    fi

    # One retry, for the case where DNS came up but the first request still
    # raced the connection. Capture output so the failure can be classified.
    attempt_log="$(mktemp -t bill-calendar)"
    status=1
    for attempt in 1 2; do
        "$REPO/venv/bin/python" "$REPO/tools/bill_calendar.py" --sync 2>&1 | tee "$attempt_log"
        status=${PIPESTATUS[0]}
        [[ $status -eq 0 ]] && break
        if [[ $attempt -eq 1 ]]; then
            echo ""
            echo "  attempt 1 failed (exit $status); retrying in 30s"
            sleep 30
        fi
    done

    if [[ $status -ne 0 ]]; then
        echo ""
        echo "  FAILED (exit $status)"
        # Say what actually went wrong. The old message blamed the session for
        # everything, which sent Matt to re-login after plain network timeouts.
        if grep -qE "_resolve_host|TimeoutError|ClientConnectorError|Cannot connect to host" "$attempt_log"; then
            echo "  Cause: network -- the request to Monarch timed out or could not connect."
            echo "  This is transient. Nothing to re-authenticate; check again after the next run."
            reason="network timeout"
        elif grep -qiE "401|403|unauthori[sz]ed|login|session|token" "$attempt_log"; then
            echo "  Cause: the Monarch session looks expired. Re-authenticate with:"
            echo "      cd $REPO && ./venv/bin/python login_setup.py"
            reason="session expired"
        else
            echo "  Cause: unknown -- read the traceback above."
            reason="unknown error"
        fi
        # A visible nudge -- a silent failure here means the calendar quietly
        # stops matching reality, which is worse than no calendar at all.
        /usr/bin/osascript -e "display notification \"Bill calendar sync failed ($reason) — see ~/Library/Logs/bill-calendar.log\" with title \"Monarch\"" 2>/dev/null || true
    fi
    rm -f "$attempt_log"

    exit $status
} >>"$LOG" 2>&1
