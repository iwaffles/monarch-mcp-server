#!/usr/bin/env python3
"""Turn recurring charges into calendar events, so nothing arrives unannounced.

Bills do not announce themselves. They are spread across four cash accounts and
seven cards, they fall on days nobody remembers, and the ones that overdraw you
are rarely the ones you are thinking about. This reads what has actually been
charged, works out what recurs, and writes an .ics file: one repeating event per
bill, the amount in the title, the funding account in the body.

Events are titled so the amount is legible from a month view:

    $3,915.90 — First Residential  (Bills and Payments …9038)

Only monthly-cadence charges are included. A merchant qualifies on three counts:
at least three charges, a median gap of 25-35 days, and a coefficient of
variation under 0.35 -- a bill charges about the same amount every time, dinner
does not.

    # everything, cash accounts and cards
    python tools/bill_calendar.py

    # only what can actually overdraw you
    python tools/bill_calendar.py --cash-only

    # wider or narrower net
    python tools/bill_calendar.py --min-amount 50 --months 9

Import the .ics into Fastmail, Apple Calendar, or Google Calendar. Re-running
regenerates it; import into a dedicated calendar so a re-import can replace the
lot without touching anything else.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import statistics
import sys
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
)

from monarch_mcp_server.secure_session import secure_session  # noqa: E402

OUT_DEFAULT = os.path.expanduser("~/Documents/bills.ics")

# Money moving between your own accounts, or onto a card, is not a bill.
SKIP_CATEGORIES = {
    "Transfer", "Paychecks", "Interest", "Buy", "Sell", "Other Income",
    "Balance Adjustments", "Dividends & Capital Gains", "Business Income",
    # A card payment is the consequence of bills already counted here. Listing
    # it too would double the total and put a number on the calendar that
    # changes every month anyway.
    "Credit Card Payment",
    # Spending, not billing. A weekly coffee habit passes every statistical
    # test for a subscription -- steady amount, steady cadence -- so it has to
    # be excluded by what it is rather than by how it behaves.
    "Restaurants & Bars", "Coffee Shops", "Fast Food", "Alcohol & Bars",
    "Groceries", "Gas", "Entertainment & Recreation", "Shopping", "Clothing",
    "Taxi & Ride Shares", "Parking & Tolls", "Travel & Vacation",
    "Cash & ATM", "Uncategorized",
}

CASH_HINTS = ("checking", "savings", "money", "default", "bills", "payments",
              "joint", "travel and vacation", "incoming")


def txn_date(t): return date.fromisoformat(t["date"])
def txn_cat(t): return (t.get("category") or {}).get("name") or "?"
def txn_merchant(t): return (t.get("merchant") or {}).get("name") or t.get("plaidName") or "?"
def txn_account(t): return (t.get("account") or {}).get("displayName") or "?"


async def fetch(client, start: str, end: str) -> list[dict[str, Any]]:
    out, offset = [], 0
    while True:
        resp = await client.get_transactions(
            limit=100, offset=offset, start_date=start, end_date=end
        )
        batch = resp.get("allTransactions", {}).get("results", [])
        out.extend(batch)
        if len(batch) < 100:
            break
        offset += 100
    return out


async def cash_accounts(client) -> set[str]:
    accounts = (await client.get_accounts()).get("accounts", [])
    return {
        a["displayName"]
        for a in accounts
        if (a.get("type") or {}).get("name") == "depository"
    }


def split_by_amount(ts: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Separate one merchant's charges into distinct recurring bills.

    An insurer billing a car policy and a property policy on the same day looks
    like one wildly-varying merchant, and gets thrown out as too erratic. It is
    really two steady bills wearing one name. Sorting the amounts and cutting
    where consecutive values jump more than 25% recovers them.
    """
    if len(ts) < 3:
        return [ts]
    ordered = sorted(ts, key=lambda t: -t["amount"])  # amounts are negative
    clusters, cur = [], [ordered[0]]
    for prev, t in zip(ordered, ordered[1:]):
        a, b = -prev["amount"], -t["amount"]
        if a > 0 and abs(b - a) / a > 0.25:
            clusters.append(cur)
            cur = [t]
        else:
            cur.append(t)
    clusters.append(cur)
    return clusters


def find_bills(
    txns: list[dict[str, Any]],
    min_amount: float,
    cash_only: bool,
    cash: set[str],
    today: date,
    stale_days: int = 45,
) -> list[dict[str, Any]]:
    """Group by (merchant, account) and keep the monthly, stable, still-live ones.

    Keyed on the pair, not the merchant alone: the same biller can be paid from
    two accounts, and which account it hits is what decides whether you overdraw.
    """
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for t in txns:
        if t["amount"] >= 0 or txn_cat(t) in SKIP_CATEGORIES:
            continue
        acct = txn_account(t)
        if cash_only and acct not in cash:
            continue
        groups[(txn_merchant(t), acct)].append(t)

    bills = []
    for (merchant, acct), all_ts in groups.items():
        for ts in split_by_amount(all_ts):
            if len(ts) < 3:
                continue
            days = sorted(txn_date(t) for t in ts)

            # A loan that has been paid off, or a subscription cancelled, keeps
            # a perfect monthly history right up until it stops. Only the date
            # of the last charge tells you it is over.
            if (today - days[-1]).days > stale_days:
                continue

            amounts = [-t["amount"] for t in ts]
            mean = statistics.fmean(amounts)
            if mean < min_amount:
                continue
            cv = statistics.pstdev(amounts) / mean if mean else 9
            if cv > 0.35:
                continue
            gaps = [(days[i + 1] - days[i]).days for i in range(len(days) - 1)]
            if not gaps or not (25 <= statistics.median(gaps) <= 35):
                continue

            # Day-of-month drifts (weekends, month lengths). The median is
            # steadier than the last occurrence, which may itself have moved.
            dom = int(statistics.median([d.day for d in days]))
            bills.append({
                "merchant": merchant,
                "account": acct,
                "amount": mean,
                "varies": cv > 0.10,
                "dom": min(dom, 28),  # 28 so it exists in February
                "last": days[-1],
                "n": len(ts),
                "is_cash": acct in cash,
            })
    bills.sort(key=lambda b: (b["dom"], -b["amount"]))
    return bills


def esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace(";", r"\;").replace(",", r"\,").replace("\n", r"\n")


def build_ics(bills: list[dict[str, Any]], months: int, today: date) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//monarch-mcp-server//bill_calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Bills",
    ]
    stamp = today.strftime("%Y%m%dT000000Z")

    for i, b in enumerate(bills):
        # First occurrence: the next time this day-of-month comes around.
        if today.day <= b["dom"]:
            first = today.replace(day=b["dom"])
        else:
            nxt = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
            first = nxt.replace(day=b["dom"])

        tilde = "~" if b["varies"] else ""
        title = f"{tilde}${b['amount']:,.2f} — {b['merchant']}"
        where = b["account"]
        body = (
            f"{'Varies; this is the average.' if b['varies'] else 'Fixed amount.'} "
            f"Seen {b['n']} times, last on {b['last']}. "
            f"Paid from: {where}. "
            f"{'⚠ Cash account — this can overdraw you.' if b['is_cash'] else 'Charged to a card.'}"
        )
        uid = re.sub(r"[^a-z0-9]+", "-", f"{b['merchant']}-{b['account']}".lower()).strip("-")

        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}-{i}@monarch-bill-calendar",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{first.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{(first + timedelta(days=1)).strftime('%Y%m%d')}",
            f"RRULE:FREQ=MONTHLY;BYMONTHDAY={b['dom']};COUNT={months}",
            f"SUMMARY:{esc(title)}",
            f"DESCRIPTION:{esc(body)}",
            f"LOCATION:{esc(where)}",
            "TRANSP:TRANSPARENT",
            "BEGIN:VALARM",
            "TRIGGER:-P2D",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{esc(title)} in 2 days",
            "END:VALARM",
            "END:VEVENT",
        ]

    lines.append("END:VCALENDAR")
    # RFC 5545 wants CRLF
    return "\r\n".join(lines) + "\r\n"


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--out", default=OUT_DEFAULT, help=f"Where to write (default {OUT_DEFAULT})")
    p.add_argument("--months", type=int, default=12, help="How many occurrences (default 12)")
    p.add_argument("--min-amount", type=float, default=20.0, help="Ignore bills under this (default 20)")
    p.add_argument("--cash-only", action="store_true",
                   help="Only charges that hit a bank account -- the ones that can overdraw you")
    p.add_argument("--history", type=int, default=270, help="Days of history to read (default 270)")
    p.add_argument("--stale-days", type=int, default=45,
                   help="Drop bills whose last charge is older than this -- paid-off loans and "
                        "cancelled subscriptions keep a perfect history right up until they stop "
                        "(default 45)")
    args = p.parse_args()

    async def run() -> None:
        client = secure_session.get_authenticated_client()
        if client is None:
            print("Not authenticated. Run: python login_setup.py")
            return

        today = date.today()
        start = str(today - timedelta(days=args.history))
        print(f"Reading {start} .. {today} ...")
        txns = await fetch(client, start, str(today))
        cash = await cash_accounts(client)
        print(f"  {len(txns)} transactions, {len(cash)} cash accounts")

        bills = find_bills(txns, args.min_amount, args.cash_only, cash, today, args.stale_days)
        if not bills:
            print("No recurring bills detected. Try --min-amount 5.")
            return

        cash_total = sum(b["amount"] for b in bills if b["is_cash"])
        card_total = sum(b["amount"] for b in bills if not b["is_cash"])

        print(f"\n{len(bills)} recurring bills:\n")
        for b in bills:
            mark = "$" if b["is_cash"] else " "
            tilde = "~" if b["varies"] else " "
            print(f"  {mark} day {b['dom']:2}  {tilde}${b['amount']:9,.2f}  "
                  f"{b['merchant'][:26]:26} <- {b['account'][:28]}")

        print(f"\n  From cash accounts  ${cash_total:9,.2f}/mo   <- these can overdraw you")
        print(f"  Charged to cards    ${card_total:9,.2f}/mo")
        print(f"  Total               ${cash_total + card_total:9,.2f}/mo")

        with open(args.out, "w") as fh:
            fh.write(build_ics(bills, args.months, today))
        print(f"\n  Written to {args.out}")
        print("  Import it into a calendar of its own, so re-running can replace it cleanly.\n")

    asyncio.run(run())


if __name__ == "__main__":
    main()
