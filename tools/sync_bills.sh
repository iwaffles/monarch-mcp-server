#!/bin/bash
# Refresh the bill calendar. Intended for launchd; safe to run by hand.
#
# Kept as a wrapper rather than calling python straight from the plist so that
# the log gets timestamps and an exit status, and so the schedule can be
# changed without touching the launchd job.
#
# Install:
#   cp tools/com.monarch.billcalendar.plist ~/Library/LaunchAgents/
#   launchctl load ~/Library/LaunchAgents/com.monarch.billcalendar.plist
#
# Check on it:
#   tail -40 ~/Library/Logs/bill-calendar.log
#   launchctl list | grep billcalendar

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

    "$REPO/venv/bin/python" "$REPO/tools/bill_calendar.py" --sync
    status=$?

    if [[ $status -ne 0 ]]; then
        echo ""
        echo "  FAILED (exit $status)"
        echo "  Most likely the Monarch session expired. Re-authenticate with:"
        echo "      cd $REPO && ./venv/bin/python login_setup.py"
        # A visible nudge -- a silent failure here means the calendar quietly
        # stops matching reality, which is worse than no calendar at all.
        /usr/bin/osascript -e 'display notification "Bill calendar sync failed — see ~/Library/Logs/bill-calendar.log" with title "Monarch"' 2>/dev/null || true
    fi

    exit $status
} >>"$LOG" 2>&1
