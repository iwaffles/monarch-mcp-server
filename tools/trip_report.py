#!/usr/bin/env python3
"""Total up what a trip actually cost, and tag it in Monarch so it stays that way.

A trip's cost is spread across every card in your wallet, lands in a dozen
different categories, and starts before you leave -- the Airbnb and the pet
sitter are usually paid weeks ahead. So the "Travel & Vacation" category
routinely captures under a third of what a trip really cost, and no single
statement shows the total.

This walks a date range, throws out everything that would have been charged
whether you went away or not (rent, subscriptions, loan payments, anything
that bills on a monthly cadence), and asks you about the rest. What you keep
gets a `Trip: <name>` tag in Monarch, so the number is queryable forever
instead of being reconstructed by hand every time.

    # Review a window and tag it. Nothing is written without --apply.
    python tools/trip_report.py "Niagara Falls" --start 2026-07-31 --end 2026-08-05

    # Pull in the charges that landed before departure -- bookings, pet care:
    python tools/trip_report.py "Niagara Falls" --start 2026-07-31 --end 2026-08-05 \
        --lookback 21 --apply

    # Re-print a trip you already tagged, no prompts:
    python tools/trip_report.py "Niagara Falls" --report-only

    # Every trip you've ever tagged, smallest to largest:
    python tools/trip_report.py --list

Markdown lands in ~/Documents/Trips by default -- drop that in an Obsidian
vault and each trip becomes a note.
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

TRIP_PREFIX = "Trip: "
REPORT_DIR = os.path.expanduser("~/Documents/Trips")
TAG_COLOR = "#7CE2FE"

# Categories that are never trip spending, whatever the dates say.
SKIP_CATEGORIES = {
    "Credit Card Payment",
    "Transfer",
    "Paychecks",
    "Interest",
    "Buy",
    "Sell",
    "Dividends & Capital Gains",
    "Balance Adjustments",
    "Other Income",
    "Business Income",
    "Loan Repayment",
    "Student Loans",
    "Mortgage",
    "Rent",
    "Auto Payment",
    "Insurance",
    "Financial Fees",
    "Credit Card Annual Fee",
    "Investment",
    "Charity",
    "Child Care",
}

# Substrings that mark a charge as an advance booking, so it can be pulled in
# from before the departure date. Matched against merchant and raw bank text.
PREPAID_MERCHANTS = (
    "airbnb", "vrbo", "hotel", "expedia", "booking.com", "priceline", "agoda",
    "marriott", "hilton", "hyatt", "westin", "sheraton", "ihg", "wyndham",
    "airline", "air lines", "airways", "delta", "united air", "jetblue",
    "southwest", "alaska air", "spirit air", "frontier air", "ryanair",
    "amtrak", "rail", "hertz", "avis", "enterprise rent", "budget rent",
    "cruise", "royal caribbean", "carnival", "norwegian", "viking",
    "viator", "getyourguide", "tiqets", "tripadvisor", "resort", "lodge",
    "capital one travel", "chase travel", "amex travel",
)


# --------------------------------------------------------------------------
# Monarch I/O
# --------------------------------------------------------------------------


async def fetch_transactions(client, start: str, end: str) -> list[dict[str, Any]]:
    """Every transaction in the window, across every account."""
    out: list[dict[str, Any]] = []
    offset = 0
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


async def ensure_tag(client, name: str) -> str:
    """Return the id of a tag, creating it if this is a new trip."""
    existing = (await client.get_transaction_tags()).get("householdTransactionTags", [])
    for tag in existing:
        if tag["name"] == name:
            return tag["id"]
    created = await client.create_transaction_tag(name=name, color=TAG_COLOR)
    tag_id = created["createTransactionTag"]["tag"]["id"]
    print(f"  created tag {name!r}")
    return tag_id


async def list_trip_tags(client) -> list[dict[str, Any]]:
    tags = (await client.get_transaction_tags()).get("householdTransactionTags", [])
    return [t for t in tags if t["name"].startswith(TRIP_PREFIX)]


# --------------------------------------------------------------------------
# Field access -- Monarch nests almost everything
# --------------------------------------------------------------------------


def txn_date(t: dict) -> date:
    return date.fromisoformat(t["date"])


def txn_category(t: dict) -> str:
    return (t.get("category") or {}).get("name") or "Uncategorized"


def txn_merchant(t: dict) -> str:
    return (t.get("merchant") or {}).get("name") or t.get("plaidName") or "?"


def txn_account(t: dict) -> str:
    return (t.get("account") or {}).get("displayName") or "?"


def txn_tags(t: dict) -> list[str]:
    return [tag["id"] for tag in (t.get("tags") or [])]


# --------------------------------------------------------------------------
# Working out what's a trip charge and what's just life
# --------------------------------------------------------------------------


def detect_recurring(history: list[dict[str, Any]]) -> set[str]:
    """Merchants that bill on a monthly cadence at a stable amount.

    These would have hit the card whether or not you left the house, so they
    are never trip spending. Detected rather than hard-coded, because every
    household's list is different.

    A merchant qualifies on three counts: at least three charges, a median gap
    between 25 and 35 days, and a coefficient of variation under 0.30 -- a
    subscription bills the same amount every time, a restaurant doesn't.
    """
    by_merchant: dict[str, list[dict]] = defaultdict(list)
    for t in history:
        if t["amount"] < 0:
            by_merchant[txn_merchant(t)].append(t)

    recurring = set()
    for merchant, txns in by_merchant.items():
        if len(txns) < 3:
            continue
        amounts = [-t["amount"] for t in txns]
        mean = statistics.fmean(amounts)
        if mean <= 0:
            continue
        cv = statistics.pstdev(amounts) / mean
        if cv > 0.30:
            continue
        days = sorted(txn_date(t) for t in txns)
        gaps = [(days[i + 1] - days[i]).days for i in range(len(days) - 1)]
        if not gaps:
            continue
        if 25 <= statistics.median(gaps) <= 35:
            recurring.add(merchant)
    return recurring


def home_regulars(
    history: list[dict[str, Any]], window_start: str, window_end: str, min_visits: int = 3
) -> set[str]:
    """Merchants you visit routinely when you are *not* away.

    Departure day is ambiguous -- you are home in the morning. A grocery run
    on the way out of town is provisioning the house, not the trip, and the
    giveaway is that you shop there every week regardless. Counting visits
    outside the window separates a regular haunt from somewhere you only ever
    went while travelling.

    These are surfaced for review rather than dropped: a chain can be both a
    local habit and a genuine trip stop.
    """
    counts: dict[str, int] = defaultdict(int)
    for t in history:
        if t["amount"] >= 0:
            continue
        if window_start <= t["date"] <= window_end:
            continue
        counts[txn_merchant(t)] += 1
    return {m for m, n in counts.items() if n >= min_visits}


def looks_prepaid(t: dict[str, Any]) -> bool:
    """Is this the kind of charge that gets paid weeks before departure?

    Only these are pulled in from the lookback window. Without the filter a
    three-week lookback drags in three weeks of ordinary life -- the doctor,
    the hardware store, a tax bill -- and the trip total becomes meaningless.
    """
    if txn_category(t) == "Travel & Vacation":
        return True
    haystack = f"{txn_merchant(t)} {t.get('plaidName') or ''}".lower()
    return any(pat in haystack for pat in PREPAID_MERCHANTS)


def candidates(
    window: list[dict[str, Any]],
    recurring: set[str],
    trip_start: str,
    regulars: set[str] | None = None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Sort the window into (default-in, needs-a-decision, auto-excluded).

    Two things land in the middle list rather than being counted outright:
    charges from before departure that don't look like bookings, and charges
    at merchants you frequent when you're at home. The second catches the
    departure-day grocery run -- you're home in the morning, and stocking the
    house is not a trip cost.
    """
    regulars = regulars or set()
    keep, maybe, dropped = [], [], []
    for t in window:
        if t["amount"] >= 0:
            continue  # refunds are netted later, in net_refunds()
        if txn_category(t) in SKIP_CATEGORIES or txn_merchant(t) in recurring:
            dropped.append(t)
        elif t["date"] < trip_start and not looks_prepaid(t):
            maybe.append(t)
        elif txn_merchant(t) in regulars and not looks_prepaid(t):
            maybe.append(t)
        else:
            keep.append(t)
    for group in (keep, maybe):
        group.sort(key=lambda t: (t["date"], -abs(t["amount"])))
    return keep, maybe, dropped


def _parse_numbers(raw: str, limit: int) -> set[int]:
    """Parse '3 7 12-15' into {3,7,12,13,14,15}, ignoring anything out of range."""
    picked: set[int] = set()
    for piece in re.split(r"[,\s]+", raw):
        if not piece:
            continue
        try:
            if "-" in piece.strip("-"):
                lo, hi = (int(x) for x in piece.split("-", 1))
                picked.update(range(lo, hi + 1))
            else:
                picked.add(int(piece))
        except ValueError:
            print(f"  ignoring {piece!r}")
    out = {n for n in picked if 1 <= n <= limit}
    if len(out) != len(picked):
        print("  (some numbers were out of range and ignored)")
    return out


def _print_rows(rows: list[dict[str, Any]], offset: int, marker: str = "") -> None:
    day = None
    for i, t in enumerate(rows, offset + 1):
        if t["date"] != day:
            day = t["date"]
            print(f"  ── {day}")
        print(
            f"  {marker}{i:3}  {-t['amount']:9,.2f}  {txn_merchant(t)[:30]:30}  "
            f"{txn_category(t)[:20]:20}  {txn_account(t)[:18]}"
        )


def net_refunds(
    chosen: list[dict[str, Any]], window: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Pair refunds against the charges they reverse.

    A cancelled tour or a duplicated fare shows up as a credit days later. Left
    out, the trip looks more expensive than it was; counted blindly, unrelated
    credits deflate it. So a credit only counts when the same merchant has a
    matching charge in the selection, and each charge absorbs at most one.
    """
    charged_by_merchant: dict[str, list[float]] = defaultdict(list)
    for t in chosen:
        charged_by_merchant[txn_merchant(t)].append(-t["amount"])

    matched = []
    for t in window:
        if t["amount"] <= 0:
            continue
        amounts = charged_by_merchant.get(txn_merchant(t))
        if amounts and any(abs(a - t["amount"]) < 0.01 for a in amounts):
            amounts.remove(next(a for a in amounts if abs(a - t["amount"]) < 0.01))
            matched.append(t)
    return matched


def review(
    included: list[dict[str, Any]],
    maybe: list[dict[str, Any]],
    preset: str | None = None,
) -> list[dict[str, Any]]:
    """Let the user toggle anything on either list.

    Everything in `included` starts on, everything in `maybe` starts off.
    One numbering runs across both, and typing a number flips it -- so the
    same keystroke removes a charge that isn't trip spend and adds one that is.

    `preset` skips the prompt, so a selection can be replayed exactly.
    """
    if not included and not maybe:
        return []

    combined = included + maybe
    n_in = len(included)

    print(f"\n{'─' * 62}")
    print(f"  IN — {n_in} charges during the trip and advance bookings")
    print(f"{'─' * 62}")
    _print_rows(included, 0)
    print(f"\n  Subtotal  ${sum(-t['amount'] for t in included):,.2f}")

    if maybe:
        print(f"\n{'─' * 62}")
        print(f"  OUT — {len(maybe)} charges before departure, not obviously trip-related")
        print(f"  (add anything that was: pet care, parking, kit bought for the trip)")
        print(f"{'─' * 62}")
        _print_rows(maybe, n_in, marker="+")

    if preset is not None:
        raw = preset.strip()
        print(f"\n  Toggling (from --toggle): {raw or '(none)'}")
    elif not sys.stdin.isatty():
        print("\n  (not a terminal -- taking the defaults)")
        return included
    else:
        print("\n  Type numbers to flip them. Ranges like 4-7 work. Blank accepts.")
        print("  Re-run non-interactively with --toggle \"<the same numbers>\".")
        try:
            raw = input("  Toggle: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  (interrupted -- taking the defaults)")
            return included

    if not raw:
        return included

    flip = _parse_numbers(raw, len(combined))
    chosen = [
        t
        for i, t in enumerate(combined, 1)
        if (i <= n_in) != (i in flip)  # in-by-default XOR flipped
    ]
    added = len([i for i in flip if i > n_in])
    removed = len([i for i in flip if i <= n_in])
    print(f"  Removed {removed}, added {added}. {len(chosen)} charges kept.")
    return chosen


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------


def summarise(rows: list[dict[str, Any]]) -> tuple[float, dict, dict, dict]:
    total = sum(-t["amount"] for t in rows)
    by_cat: dict[str, float] = defaultdict(float)
    by_acct: dict[str, float] = defaultdict(float)
    by_day: dict[str, float] = defaultdict(float)
    for t in rows:
        by_cat[txn_category(t)] += -t["amount"]
        by_acct[txn_account(t)] += -t["amount"]
        by_day[t["date"]] += -t["amount"]
    return total, by_cat, by_acct, by_day


def print_report(name: str, rows: list[dict[str, Any]]) -> None:
    if not rows:
        print("\nNothing to report.")
        return
    total, by_cat, by_acct, by_day = summarise(rows)
    days = len({t["date"] for t in rows})

    print(f"\n{'=' * 62}")
    print(f"  {name}")
    print(f"{'=' * 62}")
    print(f"  {min(t['date'] for t in rows)} .. {max(t['date'] for t in rows)}")
    print(f"  {len(rows)} charges over {days} days")
    print(f"\n  TOTAL  ${total:,.2f}      ${total / days:,.2f}/day")

    print("\n  By category")
    for cat, amount in sorted(by_cat.items(), key=lambda kv: -kv[1]):
        bar = "█" * max(1, round(amount / total * 28))
        print(f"    {amount:9,.2f}  {amount / total * 100:4.1f}%  {cat[:22]:22} {bar}")

    print("\n  By card")
    for acct, amount in sorted(by_acct.items(), key=lambda kv: -kv[1]):
        print(f"    {amount:9,.2f}  {acct}")

    print("\n  Biggest charges")
    for t in sorted(rows, key=lambda t: t["amount"])[:10]:
        print(f"    {-t['amount']:9,.2f}  {t['date']}  {txn_merchant(t)[:34]}")
    print()


def write_markdown(
    name: str,
    rows: list[dict[str, Any]],
    directory: str,
    stamp: str | None = None,
    trip_end: str | None = None,
) -> str:
    total, by_cat, by_acct, by_day = summarise(rows)
    first, last = min(t["date"] for t in rows), max(t["date"] for t in rows)

    # `start`/`end` describe the trip, not the charges. An Airbnb booked three
    # weeks out would otherwise report a 26-day trip and a nonsense per-day
    # figure -- the charge range is kept separately for reference.
    start = stamp or first
    end = trip_end or last
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1

    # Name the file after the trip's own start date, not the earliest charge --
    # an advance booking would otherwise rename the note on every re-run and
    # leave a trail of near-duplicates.
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{stamp or start}-{slug}.md")

    L: list[str] = []
    L.append("---")
    L.append(f"trip: {name}")
    L.append(f"start: {start}")
    L.append(f"end: {end}")
    L.append(f"total: {total:.2f}")
    L.append(f"days: {days}")
    L.append(f"per_day: {total / days:.2f}")
    L.append(f"first_charge: {first}")
    L.append(f"last_charge: {last}")
    L.append("tags: [trip]")
    L.append("---")
    L.append("")
    L.append(f"# {name}")
    L.append("")
    L.append(f"**${total:,.2f}** over {days} days — ${total / days:,.2f}/day")
    L.append("")
    L.append(f"{start} to {end} · {len(rows)} charges across {len(by_acct)} cards")
    if first != start:
        L.append("")
        L.append(f"*First charge {first} — bookings paid ahead of departure.*")
    L.append("")

    L.append("## By category")
    L.append("")
    L.append("| Category | Amount | Share |")
    L.append("|---|---:|---:|")
    for cat, amount in sorted(by_cat.items(), key=lambda kv: -kv[1]):
        L.append(f"| {cat} | ${amount:,.2f} | {amount / total * 100:.1f}% |")
    L.append(f"| **Total** | **${total:,.2f}** | |")
    L.append("")

    L.append("## By card")
    L.append("")
    L.append("| Card | Amount |")
    L.append("|---|---:|")
    for acct, amount in sorted(by_acct.items(), key=lambda kv: -kv[1]):
        L.append(f"| {acct} | ${amount:,.2f} |")
    L.append("")

    L.append("## By day")
    L.append("")
    L.append("| Date | Spent |")
    L.append("|---|---:|")
    for d in sorted(by_day):
        L.append(f"| {d} | ${by_day[d]:,.2f} |")
    L.append("")

    L.append("## Every charge")
    L.append("")
    L.append("| Date | Merchant | Category | Card | Amount |")
    L.append("|---|---|---|---|---:|")
    for t in sorted(rows, key=lambda t: (t["date"], t["amount"])):
        L.append(
            f"| {t['date']} | {txn_merchant(t)} | {txn_category(t)} "
            f"| {txn_account(t)} | ${-t['amount']:,.2f} |"
        )
    L.append("")

    with open(path, "w") as fh:
        fh.write("\n".join(L))
    return path


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


async def cmd_list(client) -> None:
    tags = await list_trip_tags(client)
    if not tags:
        print("No trips tagged yet.")
        return
    print(f"\n{len(tags)} trips tagged:\n")
    for tag in sorted(tags, key=lambda t: t["name"]):
        print(f"  {tag['name'][len(TRIP_PREFIX):]}")
    print("\nRe-print any of them with --report-only.\n")


async def cmd_report_only(client, name: str, out_dir: str) -> None:
    """Rebuild a report from a tag that already exists."""
    tag_name = TRIP_PREFIX + name
    tags = await list_trip_tags(client)
    if not any(t["name"] == tag_name for t in tags):
        print(f"No tag named {tag_name!r}. Try --list.")
        return

    # No server-side tag filter, so scan a wide window and filter locally.
    today = date.today()
    rows = await fetch_transactions(
        client, str(today - timedelta(days=730)), str(today)
    )
    tagged = [
        t
        for t in rows
        if any(tag["name"] == tag_name for tag in (t.get("tags") or []))
    ]
    if not tagged:
        print(f"Tag {tag_name!r} exists but no transactions carry it.")
        return
    print_report(name, tagged)
    path = write_markdown(name, tagged, out_dir)
    print(f"  Written to {path}\n")


async def cmd_build(client, args) -> None:
    end = args.end or str(date.today())
    if not args.start:
        print("--start is required (or use --report-only).")
        return
    window_start = str(date.fromisoformat(args.start) - timedelta(days=args.lookback))

    # A wider history than the trip itself, so recurring detection has enough
    # to work with.
    history_start = str(date.fromisoformat(window_start) - timedelta(days=180))
    print(f"Reading {history_start} .. {end} ...")
    history = await fetch_transactions(client, history_start, end)

    recurring = detect_recurring(history)
    regulars = home_regulars(history, args.start, end)
    print(f"  {len(recurring)} recurring merchants excluded")
    print(f"  {len(regulars)} merchants you also visit at home -> flagged for review")

    window = [t for t in history if window_start <= t["date"] <= end]
    if args.lookback:
        print(f"  window {window_start} .. {end} (includes {args.lookback}d lookback)")

    keep, maybe, dropped = candidates(window, recurring, args.start, regulars)
    print(
        f"  {len(window)} transactions -> {len(keep)} in, "
        f"{len(maybe)} to review, {len(dropped)} auto-excluded"
    )

    chosen = review(keep, maybe, args.toggle)
    if not chosen:
        print("Nothing selected.")
        return

    refunds = net_refunds(chosen, window)
    if refunds:
        print(f"\n  Netting {len(refunds)} refund(s):")
        for r in refunds:
            print(f"    -{r['amount']:8,.2f}  {r['date']}  {txn_merchant(r)}")
        chosen = chosen + refunds

    print_report(args.name, chosen)

    path = write_markdown(args.name, chosen, args.out, stamp=args.start, trip_end=end)
    print(f"  Written to {path}")

    if not args.apply:
        print("\nDRY RUN — no tags written. Re-run with --apply to tag these.\n")
        return

    tag_name = TRIP_PREFIX + args.name
    tag_id = await ensure_tag(client, tag_name)

    tagged = skipped = 0
    for t in chosen:
        current = txn_tags(t)
        if tag_id in current:
            skipped += 1
            continue
        # set_transaction_tags replaces the whole list, so carry the others.
        await client.set_transaction_tags(
            transaction_id=t["id"], tag_ids=current + [tag_id]
        )
        tagged += 1

    # Re-running with a narrower selection must take the tag *off* whatever is
    # no longer part of the trip. Adding only would leave last run's mistakes
    # tagged forever, and the total would never go down.
    chosen_ids = {t["id"] for t in chosen}
    removed = 0
    for t in history:
        if t["id"] in chosen_ids:
            continue
        current = txn_tags(t)
        if tag_id not in current:
            continue
        await client.set_transaction_tags(
            transaction_id=t["id"], tag_ids=[i for i in current if i != tag_id]
        )
        removed += 1

    print(f"\n  Tagged {tagged}, already correct {skipped}, untagged {removed}.")
    print(f"  Tag: {tag_name!r}\n")


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("name", nargs="?", help='Trip name, e.g. "Niagara Falls"')
    p.add_argument("--start", help="First day of the trip (YYYY-MM-DD)")
    p.add_argument("--end", help="Last day (default: today)")
    p.add_argument(
        "--lookback",
        type=int,
        default=21,
        help="Days before --start to also consider, for bookings paid in "
        "advance: flights, lodging, pet care (default 21)",
    )
    p.add_argument(
        "--toggle",
        help='Skip the prompt and apply these toggles, e.g. --toggle "1 2 12-14". '
        "The interactive run prints the string to reuse here.",
    )
    p.add_argument("--apply", action="store_true", help="Write the tags (default: dry run)")
    p.add_argument("--report-only", action="store_true", help="Re-print an already-tagged trip")
    p.add_argument("--list", action="store_true", help="List every tagged trip")
    p.add_argument("--out", default=REPORT_DIR, help=f"Markdown directory (default {REPORT_DIR})")
    args = p.parse_args()

    async def run() -> None:
        client = secure_session.get_authenticated_client()
        if client is None:
            print("Not authenticated. Run: python login_setup.py")
            return
        if args.list:
            await cmd_list(client)
        elif args.report_only:
            if not args.name:
                print("Need a trip name with --report-only.")
                return
            await cmd_report_only(client, args.name, args.out)
        else:
            if not args.name:
                p.print_help()
                return
            await cmd_build(client, args)

    asyncio.run(run())


if __name__ == "__main__":
    main()
