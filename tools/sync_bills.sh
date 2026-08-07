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
