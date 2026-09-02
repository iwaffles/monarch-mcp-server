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

Two things it cannot infer, and does not try to:

A real due date. What is visible is the day the money moved, which for anything
paid late is after the day that mattered -- scheduling on it teaches you to keep
paying late. Record the real one and it wins:

    python tools/bill_calendar.py --set-due "First Residential=1"

And anything that has never been charged to these accounts. A first car payment,
a property-tax bill the county sends by post, the wages that cover both -- no
amount of history contains them, because they are not in it. Declare those in
~/.config/monarch-mcp/declared.json (see `load_declared`), which also carries the
cadences inference cannot produce: annual, weekly, fortnightly.

Import the .ics into Fastmail, Apple Calendar, or Google Calendar. Re-running
regenerates it; import into a dedicated calendar so a re-import can replace the
lot without touching anything else.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import json
import statistics
import sys
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from monarch_mcp_server.secure_session import secure_session  # noqa: E402

OUT_DEFAULT = os.path.expanduser("~/Documents/bills.ics")
DUE_CONFIG = os.path.expanduser("~/.config/monarch-mcp/due_dates.json")
DECLARED_CONFIG = os.path.expanduser("~/.config/monarch-mcp/declared.json")

# Days before a card's due date to raise the reminder. Card payments are
# detected from when they were *paid*, which for a bill paid late is after the
# date that mattered -- scheduling on that observed day would quietly teach you
# to keep paying late.
CARD_LEAD_DAYS = 3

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


def load_due_dates() -> dict[str, int]:
    """Real due dates, keyed by merchant. Statements beat inference."""
    try:
        with open(DUE_CONFIG) as fh:
            return {k.lower(): int(v) for k, v in json.load(fh).items()}
    except (OSError, ValueError):
        return {}


def save_due_date(merchant: str, day: int) -> None:
    existing = {}
    try:
        with open(DUE_CONFIG) as fh:
            existing = json.load(fh)
    except (OSError, ValueError):
        pass
    existing[merchant] = day
    os.makedirs(os.path.dirname(DUE_CONFIG), exist_ok=True)
    with open(DUE_CONFIG, "w") as fh:
        json.dump(existing, fh, indent=2, sort_keys=True)
    print(f"  {merchant} due on day {day} — saved to {DUE_CONFIG}")


def load_declared() -> list[dict[str, Any]]:
    """Bills and paydays you have told this tool about, rather than it guessing.

    Inference needs history: three charges, a steady gap, a steady amount. That
    is the right default, and it is useless for exactly the things that hurt
    most -- a first car payment that has never posted, a tax bill the county
    sends by post, and the wages that have to cover both. None of those can be
    found in past charges on these accounts, because they are not there.

    Lives at ~/.config/monarch-mcp/declared.json, beside due_dates.json and
    equally outside git:

        {"bills": [{"label": "Volvo", "amount": 1287.55, "cadence": "monthly",
                    "day": 24, "start": "2026-09-24",
                    "account": "Bills and Payments (...9038)"}],
         "income": [{"label": "Carissa paid", "cadence": "biweekly",
                     "weekday": "MO", "anchor": "2026-08-31"}]}

    Cadence is one of monthly (day), annual (month + day), weekly or biweekly
    (weekday + anchor). `start` holds an event back until a first payment is
    actually due.
    """
    try:
        with open(DECLARED_CONFIG) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return []

    out: list[dict[str, Any]] = []
    for section, kind in (("bills", "declared"), ("income", "income")):
        for item in raw.get(section, []):
            cadence = item.get("cadence", "monthly")
            entry: dict[str, Any] = {
                "kind": kind,
                "cadence": cadence,
                "merchant": item["label"],
                "account": item.get("account", "—"),
                "amount": float(item.get("amount", 0.0)),
                "varies": False,
                "basis": "declared",
                "is_cash": bool(item.get("cash", True)),
                "note": item.get("note", ""),
                "n": 0,
                "last": None,
            }
            if cadence == "annual":
                entry["month"] = int(item["month"])
                entry["day"] = int(item["day"])
                entry["dom"] = int(item["day"])
            elif cadence in ("weekly", "biweekly"):
                entry["weekday"] = str(item["weekday"]).upper()[:2]
                entry["anchor"] = date.fromisoformat(item["anchor"])
                entry["dom"] = 0
            else:
                entry["dom"] = min(int(item["day"]), 28)
            if item.get("start"):
                entry["start"] = date.fromisoformat(item["start"])
            out.append(entry)
    return out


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


async def fetch_projections(client) -> dict[tuple[str, str], dict[str, Any]]:
    """Monarch's own forecast of what is due, keyed by (merchant, account).

    Monarch projects an exact amount and date for each upcoming charge, which
    beats an average of past ones. It only reaches the end of the current
    month and omits card payments entirely, so it corrects the recurring rules
    built here rather than replacing them.
    """
    try:
        resp = await client.get_recurring_transactions()
    except Exception:
        return {}
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for item in resp.get("recurringTransactionItems", []):
        if item.get("isPast") or (item.get("amount") or 0) >= 0:
            continue
        stream = item.get("stream") or {}
        merchant = ((stream.get("merchant") or {}).get("name") or "").strip()
        account = ((item.get("account") or {}).get("displayName") or "").strip()
        if not merchant:
            continue
        key = (merchant.lower(), account.lower())
        # Keep the soonest occurrence if a stream appears more than once.
        if key not in out or item["date"] < out[key]["date"]:
            out[key] = {
                "amount": abs(item["amount"]),
                "date": item["date"],
                "approximate": bool(stream.get("isApproximate")),
            }
    return out


async def card_balances(client) -> dict[str, list[tuple[str, float]]]:
    """Credit balances grouped by issuer: {institution: [(card, balance)]}.

    Keyed on the institution rather than the account name, because a payment
    reads as "Capital One" while the card it pays reads as "Savor" -- the two
    strings never match, so grouping by display name finds nothing.
    """
    accounts = (await client.get_accounts()).get("accounts", [])
    out: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for a in accounts:
        if (a.get("type") or {}).get("name") != "credit":
            continue
        if a.get("deactivatedAt") or a.get("isHidden"):
            continue
        # A connection that needs relinking reports a balance frozen at
        # whenever it broke. Duplicate accounts left behind by a re-link sit
        # in exactly this state, and counting them inflates what you owe.
        if ((a.get("credential") or {}).get("updateRequired")):
            continue
        inst = (((a.get("credential") or {}).get("institution") or {}).get("name") or "").strip()
        bal = abs(a.get("currentBalance") or 0)
        if inst and bal > 0:
            out[inst.lower()].append((a["displayName"], bal))
    return dict(out)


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
    due_dates: dict[str, int] | None = None,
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

            # A due date read off a statement beats one inferred from when the
            # payment happened to clear. Card payments have always worked this
            # way; bills did not, so --set-due was collected, saved, and then
            # read by nothing on this path -- the mortgage sat on the day it
            # cleared while due_dates.json said otherwise.
            real_due = (due_dates or {}).get(merchant.lower())
            dom, basis = (real_due, "due") if real_due else (min(dom, 28), "inferred")

            bills.append({
                "merchant": merchant,
                "account": acct,
                "amount": mean,
                "varies": cv > 0.10,
                "basis": basis,
                "dom": dom,  # capped at 28 when inferred, so it exists in February
                "last": days[-1],
                "n": len(ts),
                "is_cash": acct in cash,
            })
    bills.sort(key=lambda b: (b["dom"], -b["amount"]))
    return bills


def find_card_payments(
    txns: list[dict[str, Any]], cash: set[str], today: date, stale_days: int = 50,
    due_dates: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Card payments, as due-date reminders rather than fixed amounts.

    These are the largest things leaving your account and the likeliest to
    overdraw you, so leaving them off the calendar is worse than the double
    counting that putting them on causes. But the amount swings by thousands
    month to month, so a single figure would be a lie. Each becomes a reminder
    carrying the observed range, with an instruction to go read the statement.

    Grouped by the account paid *from*, since that is what actually runs dry.
    """
    # Grouped by issuer alone, NOT by funding account. Bills keep to one
    # account; card payments get made from wherever the money happens to be
    # that week. Keying on the pair would shatter one real obligation into
    # three fragments, none with enough history to register -- which is how a
    # $6,600 payment ends up missing from a calendar of $20 subscriptions.
    due_dates = due_dates or {}
    groups: dict[str, list[dict]] = defaultdict(list)
    for t in txns:
        if t["amount"] >= 0 or txn_cat(t) != "Credit Card Payment":
            continue
        if txn_account(t) not in cash:
            continue  # the card side of the same movement
        if -t["amount"] < 200:
            continue  # minimums and stray fees, not the real payment
        groups[txn_merchant(t)].append(t)

    out = []
    for merchant, ts in groups.items():
        if len(ts) < 3:
            continue
        # One issuer can mean several cards -- two Capital One cards pay on the
        # 7th and the 28th, and merged they look like a fortnightly payment
        # that fails every monthly test. Clustering on day-of-month recovers
        # each card's own due date.
        by_dom: dict[int, list[dict]] = defaultdict(list)
        for t in ts:
            by_dom[txn_date(t).day].append(t)

        clusters, cur, prev_day = [], [], None
        for day in sorted(by_dom):
            if prev_day is not None and day - prev_day > 7:
                clusters.append(cur)
                cur = []
            cur.extend(by_dom[day])
            prev_day = day
        if cur:
            clusters.append(cur)

        for group in clusters:
            if len(group) < 2:
                continue
            days = sorted(txn_date(t) for t in group)
            if (today - days[-1]).days > stale_days:
                continue
            amounts = sorted(-t["amount"] for t in group)
            used = sorted({txn_account(t) for t in group})
            seq = 1 + sum(1 for o in out if o["merchant"] == merchant)
            observed = int(statistics.median([d.day for d in days]))
            real_due = due_dates.get(merchant.lower())
            if real_due:
                dom, basis = real_due, "due"
            else:
                # Nudge earlier: the observed day is when it was paid, which for
                # anything paid late is already past the date that mattered.
                dom, basis = max(1, observed - CARD_LEAD_DAYS), "inferred"
            out.append({
                "seq": seq,
                "observed_day": observed,
                "basis": basis,
                "kind": "card",
                "merchant": merchant,
                "account": used[0] if len(used) == 1
                           else f"{len(used)} accounts: " + ", ".join(a[:22] for a in used),
                "amount": statistics.fmean(amounts),
                "range": f"${amounts[0]:,.0f}–${amounts[-1]:,.0f}",
                "varies": True,
                "dom": min(dom, 28),
                "last": days[-1],
                "n": len(group),
                "is_cash": True,
            })
    return out


def stable_uid(b: dict[str, Any]) -> str:
    """A UID that survives re-runs and fits in a filename.

    Two constraints. It must depend only on what identifies the bill, never on
    anything that drifts -- card payments get made from whichever account has
    money, so folding the account list in would mint a fresh UID every month
    and duplicate the event instead of updating it. And it must stay short:
    the account list produced 100-character UIDs, whose filenames the server
    refused outright, which is why exactly the card payments failed to sync.

    Bills key on merchant + account, since a bill keeps to one account and the
    same biller can legitimately be paid from two. Card payments key on issuer
    + which of that issuer's cards it is, because the account is the part that
    moves around.
    """
    if b.get("kind") == "card":
        ident = f"card-{b['merchant']}-{b.get('seq', 1)}"
    elif b.get("kind") in ("declared", "income"):
        # Declared entries are identified by their label alone. The account is
        # deliberately left out: retarget a bill at a different account and it
        # should move, not appear twice.
        ident = f"{b['kind']}-{b['merchant']}"
    else:
        ident = f"bill-{b['merchant']}-{b['account']}"
    slug = re.sub(r"[^a-z0-9]+", "-", ident.lower()).strip("-")
    if len(slug) > 48:
        slug = slug[:48].rstrip("-") + "-" + hashlib.sha1(ident.encode()).hexdigest()[:8]
    return slug + "@monarch-bill-calendar"


def esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace(";", r"\;").replace(",", r"\,").replace("\n", r"\n")


def build_events(bills: list[dict[str, Any]], months: int, today: date) -> dict[str, list[str]]:
    """Return {uid: VEVENT lines}, so the same events can go to a file or a server."""
    out: dict[str, list[str]] = {}
    for uid, lines in _each_event(bills, months, today):
        out[uid] = lines
    return out


def build_ics(bills: list[dict[str, Any]], months: int, today: date) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//monarch-mcp-server//bill_calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Bills",
    ]
    for _uid, ev in _each_event(bills, months, today):
        lines += ev
    lines.append("END:VCALENDAR")
    # RFC 5545 wants CRLF
    return "\r\n".join(lines) + "\r\n"


def _schedule(b, months, today):
    """(first occurrence, RRULE) for one entry, whatever its cadence.

    Inference can only ever produce a monthly bill -- the detector requires a
    25-35 day gap, so nothing else survives it. Declared entries bring the
    cadences a statement or a payroll calendar knows about: twice a year for
    property tax, every second Monday for a wage.
    """
    cadence = b.get("cadence", "monthly")
    start = b.get("start")
    # `start` holds an event back until the first payment is genuinely due, so
    # a loan signed in August does not appear to have been owed since January.
    floor = max(today, start) if start else today

    if cadence == "annual":
        month, day = b["month"], b["day"]
        first = date(floor.year, month, day)
        if first < floor:
            first = date(floor.year + 1, month, day)
        # `months` is a monthly horizon; dividing it down gives an annual bill
        # a COUNT of 1, so the calendar would show a single tax instalment and
        # nothing beyond it. Five years ahead costs nothing and means a bill
        # this size is never a surprise.
        return first, f"FREQ=YEARLY;BYMONTH={month};BYMONTHDAY={day};COUNT={max(5, months // 12)}"

    if cadence in ("weekly", "biweekly"):
        code = b["weekday"]
        idx = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"].index(code)
        step = 14 if cadence == "biweekly" else 7
        # Step forward from the anchor in whole cycles, so a fortnightly wage
        # stays on the right Monday of the pair rather than the next one.
        first = b["anchor"]
        if first.weekday() != idx:
            first += timedelta(days=(idx - first.weekday()) % 7)
        while first < floor:
            first += timedelta(days=step)
        every = "FREQ=WEEKLY;INTERVAL=2" if cadence == "biweekly" else "FREQ=WEEKLY"
        # COUNT is in occurrences, but `months` is in months -- convert, or a
        # weekly event stops after 12 weeks instead of 12 months.
        return first, f"{every};BYDAY={code};COUNT={max(1, round(months * 30.44 / step))}"

    dom = b["dom"]
    if floor.day <= dom:
        first = floor.replace(day=dom)
    else:
        nxt = (floor.replace(day=1) + timedelta(days=32)).replace(day=1)
        first = nxt.replace(day=dom)
    return first, f"FREQ=MONTHLY;BYMONTHDAY={dom};COUNT={months}"


def _each_event(bills, months, today):
    stamp = today.strftime("%Y%m%dT000000Z")

    # Calendar clients treat UID as identity. Re-importing the same UID with a
    # higher SEQUENCE updates the event in place; a changed UID makes a second
    # copy. So the UID must depend only on which bill this is -- never on its
    # position in the list, which shifts the moment a new bill is detected.
    seq = (today - date(2020, 1, 1)).days

    for b in bills:
        first, rrule = _schedule(b, months, today)

        if b.get("kind") == "income":
            title = f"💰 {b['merchant']}"
            body = b.get("note") or "Payday."
        elif b.get("kind") == "declared":
            title = f"${b['amount']:,.2f} — {b['merchant']}"
            body = (
                "Declared, not inferred — the amount and the date come from you, "
                "not from past charges, so this appears even before the first one "
                f"posts. Paid from: {b['account']}. "
                + (f"{b['note']} " if b.get("note") else "")
                + ("⚠ Cash account — this can overdraw you." if b["is_cash"] else "")
            )
        elif b.get("kind") == "card":
            held = b.get("cards_held") or []
            if len(held) == 1:
                title = f"💳 Pay {b['merchant']} — ${held[0][1]:,.2f} on the card"
            elif len(held) > 1:
                title = (f"💳 Pay {b['merchant']} — ${b['balance_now']:,.2f} "
                         f"across {len(held)} cards")
            else:
                title = f"💳 Pay {b['merchant']} — {b['range']}"
            if b.get("basis") == "due":
                when = "This is the real due date, from your statement."
            else:
                when = (
                    f"⚠ Date inferred from when you have paid (around the "
                    f"{b.get('observed_day', b['dom'])}th), set {CARD_LEAD_DAYS} days "
                    f"earlier for safety — it is NOT the statement due date. If you "
                    f"know the real one, record it: bill_calendar.py "
                    f"--set-due \"{b['merchant']}=<day>\""
                )
            body = (
                f"Card payment. Last {b['n']} payments ranged {b['range']}, "
                f"averaging ${b['amount']:,.2f}. Most recent {b['last']}. "
                f"Paid from: {b['account']}. "
                f"⚠ Check the statement balance — this varies every month. {when}"
                + (" Balances when last synced: "
                   + "; ".join(f"{n} ${v:,.2f}" for n, v in (b.get("cards_held") or []))
                   + ". These are CURRENT balances — the statement balance you owe is "
                     "usually lower, since it excludes anything charged after the "
                     "statement closed."
                   if b.get("cards_held") else "")
            )
        else:
            tilde = "~" if b["varies"] else ""
            title = f"{tilde}${b['amount']:,.2f} — {b['merchant']}"
            body = (
                f"{'Varies; this is the average.' if b['varies'] else 'Fixed amount.'} "
                f"Seen {b['n']} times, last on {b['last']}. "
                f"Paid from: {b['account']}. "
                f"{'⚠ Cash account — this can overdraw you.' if b['is_cash'] else 'Charged to a card.'}"
            )

        uid = stable_uid(b)
        yield uid, [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"SEQUENCE:{seq}",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{first.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{(first + timedelta(days=1)).strftime('%Y%m%d')}",
            f"RRULE:{rrule}",
            f"SUMMARY:{esc(title)}",
            f"DESCRIPTION:{esc(body)}",
            f"LOCATION:{esc(b['account'])}",
            # A UID is not a reliable marker of ownership: importing an .ics by
            # hand lets the server mint its own UIDs, orphaning the events from
            # anything that matches on UID alone. CATEGORIES survives import, so
            # this tool can still recognise -- and clean up -- its own work.
            "CATEGORIES:MonarchBills",
            "TRANSP:TRANSPARENT",
        ] + ([] if b.get("kind") == "income" else [
            # No alarm on a payday. It is the one entry here that asks nothing
            # of you, and a standing weekly reminder teaches you to dismiss the
            # ones that do.
            "BEGIN:VALARM",
            "TRIGGER:-P2D",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{esc(title)} in 2 days",
            "END:VALARM",
        ]) + [
            "END:VEVENT",
        ]


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--out", default=OUT_DEFAULT, help=f"Where to write (default {OUT_DEFAULT})")
    p.add_argument("--months", type=int, default=12, help="How many occurrences (default 12)")
    p.add_argument("--min-amount", type=float, default=20.0, help="Ignore bills under this (default 20)")
    p.add_argument("--sync", action="store_true",
                   help="Write straight into your calendar over CalDAV instead of a file. "
                        "Creates what is new, updates what changed, removes what stopped. "
                        "Asks for credentials once and keeps them in the system keyring.")
    p.add_argument("--dry-run-sync", action="store_true",
                   help="Show what --sync would change, without touching anything")
    p.add_argument("--no-prune", action="store_true",
                   help="With --sync, leave events for bills that have stopped")
    p.add_argument("--setup-caldav", action="store_true", help="Re-enter CalDAV credentials")
    p.add_argument("--forget-caldav", action="store_true", help="Remove stored CalDAV credentials")
    p.add_argument("--set-due", metavar="MERCHANT=DAY", action="append",
                   help='Record a real due date for a card or a bill, e.g. '
                        '--set-due "American Express=9". Without one, the date is '
                        'guessed from when the money moved, which is later than the '
                        'due date whenever a payment was late.')
    p.add_argument("--dedupe", action="store_true",
                   help="Find and remove calendar events that duplicate ours but were "
                        "renamed by the server during a manual .ics import")
    p.add_argument("--test-caldav", action="store_true",
                   help="Write and delete one test event, reporting exactly what fails")
    p.add_argument("--no-cards", action="store_true",
                   help="Leave out credit-card payment reminders")
    p.add_argument("--cash-only", action="store_true",
                   help="Only charges that hit a bank account -- the ones that can overdraw you")
    p.add_argument("--history", type=int, default=270, help="Days of history to read (default 270)")
    p.add_argument("--stale-days", type=int, default=45,
                   help="Drop bills whose last charge is older than this -- paid-off loans and "
                        "cancelled subscriptions keep a perfect history right up until they stop "
                        "(default 45)")
    args = p.parse_args()

    if args.set_due:
        for pair in args.set_due:
            if "=" not in pair:
                print(f"  Expected MERCHANT=DAY, got {pair!r}")
                continue
            merchant, day = pair.rsplit("=", 1)
            if not day.strip().isdigit() or not 1 <= int(day) <= 28:
                print(f"  Day must be 1-28, got {day!r}")
                continue
            save_due_date(merchant.strip(), int(day))
        return

    if args.setup_caldav or args.forget_caldav or args.test_caldav:
        import caldav_sync
        if args.forget_caldav:
            caldav_sync.forget_credentials()
        elif args.test_caldav:
            print("\nTesting CalDAV access\n")
            caldav_sync.test_access()
        else:
            caldav_sync.setup_credentials()
        return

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

        due_dates = load_due_dates()
        bills = find_bills(txns, args.min_amount, args.cash_only, cash, today,
                           args.stale_days, due_dates=due_dates)

        # Monarch forecasts this month's charges exactly; prefer that over an
        # average of past ones wherever the two describe the same bill.
        projections = await fetch_projections(client)
        corrected = 0
        for b in bills:
            p = projections.get((b["merchant"].lower(), b["account"].lower()))
            if not p:
                continue
            if abs(p["amount"] - b["amount"]) > 0.01:
                corrected += 1
            b["amount"] = p["amount"]
            b["varies"] = p["approximate"]
            b["exact"] = not p["approximate"]
            # Monarch forecasts the amount well; its date is just another
            # inference from past charges. A due date you have recorded
            # outranks it -- otherwise --set-due is honoured above and then
            # silently undone here, three lines later.
            if b.get("basis") != "due":
                b["dom"] = min(int(p["date"][-2:]), 28)
        if projections:
            print(f"  {len(projections)} forecast by Monarch"
                  + (f"; {corrected} amount(s) corrected" if corrected else ""))
        if not args.no_cards:
            balances = await card_balances(client)
            cards = find_card_payments(txns, cash, today, due_dates=due_dates)
            for cp in cards:
                # No forecast exists for card payments, so carry the live
                # balances instead -- real figures that move with reality,
                # unlike an average of wildly different past payments.
                held = balances.get(cp["merchant"].lower())
                if held:
                    cp["cards_held"] = held
                    cp["balance_now"] = sum(b for _, b in held)
            bills += cards

        declared = load_declared()
        if declared:
            # Declared wins. If both exist for the same merchant and account,
            # the inferred one is a weaker description of the same obligation
            # -- and two events for one bill is worse than either alone.
            keys = {(d["merchant"].lower(), d["account"].lower()) for d in declared}
            bills = [b for b in bills
                     if (b["merchant"].lower(), b["account"].lower()) not in keys]
            bills += declared
            print(f"  {len(declared)} declared in {DECLARED_CONFIG}")

        bills.sort(key=lambda b: (b["dom"], -b["amount"]))
        if not bills:
            print("No recurring bills detected. Try --min-amount 5.")
            return

        # Only monthly obligations belong in a monthly total. A tax bill due
        # twice a year and a wage arriving every second Monday would each
        # inflate it by their full amount.
        def _monthly(b):
            return b.get("cadence", "monthly") == "monthly" and b.get("kind") != "income"

        pay_total  = sum(b["amount"] for b in bills if b.get("kind") == "card")
        cash_total = sum(b["amount"] for b in bills
                         if _monthly(b) and b["is_cash"] and b.get("kind") != "card")
        card_total = sum(b["amount"] for b in bills if _monthly(b) and not b["is_cash"])

        print(f"\n{len(bills)} recurring bills:\n")
        for b in bills:
            mark = "$" if b["is_cash"] else " "
            if b.get("kind") == "income":
                print(f"    {b['cadence']:>9}      income     "
                      f"{b['merchant'][:26]:26} <- {b['account'][:28]}")
            elif b.get("kind") == "declared":
                when = (f"day {b['dom']:2}" if b["cadence"] == "monthly"
                        else f"{b['cadence']:>6}")
                print(f"  {mark} {when:>9}  ${b['amount']:9,.2f}  "
                      f"{b['merchant'][:26]:26} <- {b['account'][:28]}")
            elif b.get("kind") == "card":
                print(f"  {mark} day {b['dom']:2}   card {b['range']:>17}  "
                      f"{b['merchant'][:26]:26} <- {b['account'][:28]}")
            else:
                tilde = "~" if b["varies"] else " "
                print(f"  {mark} day {b['dom']:2}  {tilde}${b['amount']:9,.2f}  "
                      f"{b['merchant'][:26]:26} <- {b['account'][:28]}")

        print(f"\n  Bills from cash     ${cash_total:9,.2f}/mo   <- these can overdraw you")
        print(f"  Card payments       ${pay_total:9,.2f}/mo   <- also from cash, and the biggest risk")
        print(f"  Charged to cards    ${card_total:9,.2f}/mo   <- shows up later in a card payment")
        print(f"\n  Leaving your bank   ${cash_total + pay_total:9,.2f}/mo")
        print("  (Card payments and card-charged bills overlap -- do not add all three.)")

        if args.dedupe:
            import caldav_sync
            events = build_events(bills, args.months, today)
            orphans = caldav_sync.find_orphans(events)
            if not orphans:
                print("\n  No duplicates found.\n")
                return
            print(f"\n  {len(orphans)} event(s) duplicate ones this tool manages:\n")
            for _href, summary, uid in orphans:
                print(f"    {summary[:56]:56}  uid={uid[:36]}")
            print("\n  These carry server-assigned UIDs, so the normal sync cannot")
            print("  see them and they will otherwise stay forever.")
            if input("\n  Delete them? [y/N] ").strip().lower() != "y":
                print("  Left alone.\n")
                return
            n = caldav_sync.delete_orphans(orphans)
            print(f"\n  Removed {n}.\n")
            return

        if args.sync or args.dry_run_sync:
            import caldav_sync
            events = build_events(bills, args.months, today)
            print(f"\n  Syncing {len(events)} events to your calendar ...")
            stats = caldav_sync.sync(events, prune=not args.no_prune,
                                     dry_run=args.dry_run_sync)
            if not args.dry_run_sync:
                print(f"\n  Written {stats['written']}, removed {stats['deleted']}"
                      + (f", failed {stats['failed']}" if stats["failed"] else ""))
                print("  Your calendar is now in step with your accounts.\n")
        else:
            with open(args.out, "w") as fh:
                fh.write(build_ics(bills, args.months, today))
            print(f"\n  Written to {args.out}")
            print("  Import into a calendar of its own -- or use --sync to write directly.\n")

    asyncio.run(run())


if __name__ == "__main__":
    main()
