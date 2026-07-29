#!/usr/bin/env python3
"""
Attribute shared-credit-card spending to individual cardholders in Monarch.

Plaid reports a Capital One card and all its authorized-user cards as a single
account, so Monarch cannot tell whose card was swiped. Capital One's own CSV
export *does* carry a "Card No." column with the last four digits of the
physical card. This script joins the two: it reads the CapOne export, decides
who owns each charge from the card number, finds the matching Monarch
transaction, and applies an owner tag.

Matching is on exact amount plus a date window, because CapOne's transaction
date and the date Plaid hands Monarch routinely differ by a few days.

Usage:
    # First run -- name the card owners and the shared account. Both are saved,
    # so later runs need no flags at all. Writes nothing without --apply.
    python tools/tag_by_cardholder.py capone.csv \
        --card 1234=Alice --card 5678=Bob --account-id <monarch-account-id>

    # Every run after that -- finds the newest export in ~/Downloads:
    python tools/tag_by_cardholder.py             # dry run
    python tools/tag_by_cardholder.py --apply     # write the tags

    # Narrow to one statement period:
    python tools/tag_by_cardholder.py july.csv --start 2026-07-01 --end 2026-07-31 --apply

Run with no configured account and it will list your credit accounts and their
ids so you can pick one.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import glob
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from monarch_mcp_server.secure_session import secure_session  # noqa: E402

# Colors used when a tag has to be created. Cycles if there are more owners.
TAG_COLORS = ["#19D2A5", "#F5A623", "#7CE2FE", "#AD7F58", "#FFCB12"]


# --------------------------------------------------------------------------
# Capital One CSV
# --------------------------------------------------------------------------


def _find_column(fieldnames: list[str], *candidates: str) -> str | None:
    """CapOne has renamed these headers over the years; match loosely."""
    normalized = {f.strip().lower().replace(".", "").replace("_", " "): f for f in fieldnames}
    for cand in candidates:
        key = cand.lower().replace(".", "").replace("_", " ")
        if key in normalized:
            return normalized[key]
    # Fall back to substring matching.
    for cand in candidates:
        key = cand.lower().replace(".", "").replace("_", " ")
        for norm, original in normalized.items():
            if key in norm:
                return original
    return None


def _parse_money(raw: str | None) -> float:
    if not raw:
        return 0.0
    cleaned = raw.strip().replace("$", "").replace(",", "").replace("(", "-").replace(")", "")
    if not cleaned or cleaned == "-":
        return 0.0
    return float(cleaned)


def _parse_date(raw: str) -> date:
    raw = raw.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date format: {raw!r}")


def load_capone_csv(path: str) -> list[dict[str, Any]]:
    """Return [{date, amount, card, description}] with Monarch's sign convention.

    Monarch stores a purchase as negative and a refund/payment as positive,
    while CapOne splits them into separate Debit and Credit columns.
    """
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise SystemExit(f"{path} appears to be empty.")

        col_date = _find_column(reader.fieldnames, "Transaction Date", "Trans Date", "Date")
        col_card = _find_column(reader.fieldnames, "Card No.", "Card No", "Card Number", "Card")
        col_desc = _find_column(reader.fieldnames, "Description", "Payee", "Merchant")
        col_debit = _find_column(reader.fieldnames, "Debit", "Amount")
        col_credit = _find_column(reader.fieldnames, "Credit")

        if not col_date or not col_card:
            raise SystemExit(
                f"Could not find the date and card-number columns in {path}.\n"
                f"Headers present: {reader.fieldnames}\n"
                "Make sure you exported the CSV that includes the 'Card No.' column."
            )

        raw_rows = list(reader)

    # With separate Debit/Credit columns the sign is unambiguous. With a single
    # Amount column it is not: some exports sign it (negative = purchase), others
    # list every purchase as a positive number. If we only ever see one sign,
    # assume the latter and flip; if we see both, it is already signed.
    flip_unsigned = False
    if not col_credit and col_debit:
        values = [_parse_money(r.get(col_debit)) for r in raw_rows]
        flip_unsigned = all(v >= 0 for v in values)

    rows = []
    for raw in raw_rows:
        debit = _parse_money(raw.get(col_debit) if col_debit else None)
        credit = _parse_money(raw.get(col_credit) if col_credit else None)
        if col_credit:
            amount = credit - debit
        else:
            amount = -debit if flip_unsigned else debit

        if amount == 0:
            continue

        card = (raw.get(col_card) or "").strip()[-4:]
        rows.append(
            {
                "date": _parse_date(raw[col_date]),
                "amount": round(amount, 2),
                "card": card,
                "description": (raw.get(col_desc) or "").strip() if col_desc else "",
            }
        )
    return rows


# --------------------------------------------------------------------------
# Monarch
# --------------------------------------------------------------------------


async def fetch_monarch_transactions(
    client, account_id: str, start: str, end: str
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    offset = 0
    while True:
        resp = await client.get_transactions(
            limit=100,
            offset=offset,
            account_ids=[account_id],
            start_date=start,
            end_date=end,
        )
        batch = resp.get("allTransactions", {}).get("results", [])
        out.extend(batch)
        if len(batch) < 100:
            break
        offset += 100
    return out


async def print_account_choices() -> None:
    """Help a first-time user find the id of the card they want to split."""
    client = secure_session.get_authenticated_client()
    if client is None:
        return
    accounts = (await client.get_accounts()).get("accounts", [])
    print("\nCredit accounts on this Monarch profile:")
    for a in accounts:
        if (a.get("type") or {}).get("name") != "credit":
            continue
        print(f"  {a['id']}  {a.get('displayName')}")
    print()


async def ensure_tags(client, owners: list[str]) -> dict[str, str]:
    """Return {owner_name: tag_id}, creating any tag that doesn't exist yet."""
    existing = (await client.get_transaction_tags()).get("householdTransactionTags", [])
    by_name = {t["name"]: t["id"] for t in existing}

    tag_ids = {}
    for i, owner in enumerate(owners):
        if owner in by_name:
            tag_ids[owner] = by_name[owner]
        else:
            color = TAG_COLORS[i % len(TAG_COLORS)]
            created = await client.create_transaction_tag(name=owner, color=color)
            tag_id = created["createTransactionTag"]["tag"]["id"]
            tag_ids[owner] = tag_id
            print(f"  created tag {owner!r} ({color})")
            by_name[owner] = tag_id
    return tag_ids


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------


def match(
    csv_rows: list[dict[str, Any]],
    monarch_txns: list[dict[str, Any]],
    window_days: int,
) -> tuple[list[tuple[dict, dict]], list[dict], list[dict]]:
    """Greedy one-to-one join on exact amount, nearest date wins.

    Amount has to be exact -- it is the only high-entropy field shared by both
    sides. Dates differ because CapOne reports the transaction date and Plaid
    often reports the posted date, hence the window.
    """
    by_amount: dict[float, list[dict]] = defaultdict(list)
    for txn in monarch_txns:
        by_amount[round(txn["amount"], 2)].append(txn)

    # Pair up every plausible (csv_row, monarch_txn) then resolve by date distance,
    # so a tight match is never stolen by a looser one competing for the same txn.
    candidates = []
    for row in csv_rows:
        for txn in by_amount.get(row["amount"], []):
            delta = abs((_parse_date(txn["date"]) - row["date"]).days)
            if delta <= window_days:
                candidates.append((delta, row, txn))
    candidates.sort(key=lambda c: c[0])

    pairs: list[tuple[dict, dict]] = []
    used_rows: set[int] = set()
    used_txns: set[str] = set()
    for _, row, txn in candidates:
        if id(row) in used_rows or txn["id"] in used_txns:
            continue
        used_rows.add(id(row))
        used_txns.add(txn["id"])
        pairs.append((row, txn))

    unmatched_csv = [r for r in csv_rows if id(r) not in used_rows]
    unmatched_monarch = [t for t in monarch_txns if t["id"] not in used_txns]
    return pairs, unmatched_csv, unmatched_monarch


# --------------------------------------------------------------------------
# Config and discovery
# --------------------------------------------------------------------------

# Lives outside the repo: it holds card digits and family names, which are
# nobody's business but yours and have no place in git history.
CONFIG_PATH = os.path.expanduser("~/.config/monarch-mcp/cardholders.json")

# Capital One names its export like "2026-07-29_transaction_download.csv".
DOWNLOAD_GLOB = "*transaction_download*.csv"


def load_config(path: str) -> dict[str, Any]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"⚠️  Ignoring unreadable config {path}: {exc}")
        return {}


def save_config(path: str, config: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(config, fh, indent=2)
        fh.write("\n")
    print(f"  saved defaults to {path}")


def newest_export(directory: str) -> str | None:
    matches = glob.glob(os.path.join(os.path.expanduser(directory), DOWNLOAD_GLOB))
    if not matches:
        return None
    return max(matches, key=os.path.getmtime)


def prompt_for_owners(cards: list[str], card_map: dict[str, str]) -> dict[str, str]:
    """Ask who owns any card the config doesn't already know about."""
    missing = [c for c in cards if c not in card_map]
    if not missing:
        return card_map
    if not sys.stdin.isatty():
        print(f"⚠️  No owner configured for card(s) {missing} and not running interactively.")
        return card_map

    print(f"\nFound {len(missing)} card number(s) with no owner on file.")
    for card in missing:
        try:
            name = input(f"  Who uses the card ending {card}? (blank to skip) ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  (interrupted — leaving remaining cards unmapped)")
            break
        if name:
            card_map[card] = name
    print()
    return card_map


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


async def run(args) -> None:
    config = load_config(args.config)

    # Precedence: --card flags override the config file, which overrides nothing.
    card_map: dict[str, str] = dict(config.get("cards", {}))
    for spec in args.card or []:
        if "=" not in spec:
            raise SystemExit(f"--card expects LAST4=Name, got {spec!r}")
        last4, name = spec.split("=", 1)
        card_map[last4.strip()[-4:]] = name.strip()

    csv_path = args.csv or newest_export(args.downloads)
    if not csv_path:
        raise SystemExit(
            f"No CSV given and nothing matching {DOWNLOAD_GLOB} found in {args.downloads}.\n"
            "Download the export from Capital One first (see tools/README.md)."
        )
    if not args.csv:
        age = (datetime.now() - datetime.fromtimestamp(os.path.getmtime(csv_path))).days
        print(f"Using newest export: {csv_path} ({age}d old)\n")

    csv_rows = load_capone_csv(csv_path)
    if args.start:
        csv_rows = [r for r in csv_rows if str(r["date"]) >= args.start]
    if args.end:
        csv_rows = [r for r in csv_rows if str(r["date"]) <= args.end]

    cards_seen = sorted({r["card"] for r in csv_rows})
    print(f"CSV: {len(csv_rows)} rows, cards seen: {cards_seen}")

    card_map = prompt_for_owners(cards_seen, card_map)
    unmapped = [c for c in cards_seen if c not in card_map]
    if unmapped:
        print(f"  ⚠️  no owner mapped for card(s) {unmapped} — those rows will be skipped")
    if not card_map:
        raise SystemExit("No cards mapped to owners; nothing to do.")

    account_id = args.account_id or config.get("account_id")
    if not account_id:
        await print_account_choices()
        raise SystemExit(
            "No shared account configured. Re-run with --account-id <id> from the list above; "
            "it will be remembered."
        )

    # Remember what we learned so the next run needs no flags at all.
    if card_map != config.get("cards") or account_id != config.get("account_id"):
        save_config(args.config, {**config, "cards": card_map, "account_id": account_id})

    dates = [r["date"] for r in csv_rows]
    start = args.start or str(min(dates))
    end = args.end or str(max(dates))

    client = secure_session.get_authenticated_client()
    if client is None:
        raise SystemExit("Not authenticated. Run: python login_setup.py")

    monarch_txns = await fetch_monarch_transactions(client, account_id, start, end)
    print(f"Monarch: {len(monarch_txns)} transactions in {start}..{end}\n")

    pairs, missed_csv, missed_monarch = match(csv_rows, monarch_txns, args.window)

    # Report attribution before touching anything.
    totals: dict[str, list[float]] = defaultdict(list)
    for row, txn in pairs:
        owner = card_map.get(row["card"])
        if owner and txn["amount"] < 0:
            totals[owner].append(abs(txn["amount"]))

    print(f"Matched {len(pairs)}/{len(csv_rows)} CSV rows\n")
    print("=== SPEND BY CARDHOLDER (matched purchases only) ===")
    for owner, amounts in sorted(totals.items(), key=lambda kv: -sum(kv[1])):
        print(f"  {sum(amounts):>10,.2f}  n={len(amounts):<4} {owner}")
    print()

    if missed_csv:
        print(f"⚠️  {len(missed_csv)} CSV rows had no Monarch match "
              f"(pending, outside range, or split in Monarch):")
        for r in missed_csv[:10]:
            print(f"     {r['date']}  {r['amount']:>10,.2f}  [{r['card']}]  {r['description'][:45]}")
        if len(missed_csv) > 10:
            print(f"     ... and {len(missed_csv) - 10} more")
        print()
    if missed_monarch:
        print(f"ℹ️  {len(missed_monarch)} Monarch transactions had no CSV row "
              f"(payments, or outside the statement period)\n")

    if not args.apply:
        print("DRY RUN — nothing written. Re-run with --apply to tag these transactions.")
        return

    tag_ids = await ensure_tags(client, sorted(set(card_map.values())))
    owner_tag_ids = set(tag_ids.values())

    applied = skipped = 0
    for row, txn in pairs:
        owner = card_map.get(row["card"])
        if not owner:
            continue
        want = tag_ids[owner]

        # set_transaction_tags OVERWRITES, so carry forward any non-owner tags
        # (Anthropic, Travel, Subscription...) or they get silently deleted.
        current = [t["id"] for t in (txn.get("tags") or [])]
        preserved = [t for t in current if t not in owner_tag_ids]
        desired = preserved + [want]

        if set(desired) == set(current):
            skipped += 1
            continue

        await client.set_transaction_tags(transaction_id=txn["id"], tag_ids=desired)
        applied += 1
        if applied % 25 == 0:
            print(f"  tagged {applied}...")

    print(f"\n✅ Tagged {applied} transactions ({skipped} already correct).")
    print("   Monarch → Transactions → filter by tag, or ask Claude to break it down.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("csv", nargs="?",
                   help="Capital One CSV export. Omit to use the newest one in --downloads.")
    p.add_argument("--card", action="append", metavar="LAST4=Name",
                   help="Map a card's last 4 digits to an owner. Repeatable. "
                        "Remembered in the config after the first run.")
    p.add_argument("--account-id", default=None,
                   help="Monarch account id of the shared card (remembered after the first run)")
    p.add_argument("--config", default=CONFIG_PATH,
                   help=f"Where owner defaults live (default: {CONFIG_PATH})")
    p.add_argument("--downloads", default="~/Downloads",
                   help="Directory to auto-discover the newest export from")
    p.add_argument("--start", help="YYYY-MM-DD, limit both sides of the join")
    p.add_argument("--end", help="YYYY-MM-DD")
    p.add_argument("--window", type=int, default=5,
                   help="Max days between CapOne and Monarch dates (default: 5)")
    p.add_argument("--apply", action="store_true", help="Actually write tags (default is a dry run)")
    asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    main()
