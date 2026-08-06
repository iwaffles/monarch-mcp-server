# tools/

Helper scripts that sit alongside the MCP server. They talk to Monarch through
the same `monarchmoney` client and the same keyring session, so if the MCP
server works, these work — no extra auth.

---

## `tag_by_cardholder.py`

**Splits a shared credit card's spending by who actually swiped it.**

### The problem

Plaid reports a Capital One card and all of its authorized-user cards as a
single account. Monarch faithfully shows you what Plaid sends, so a household
card looks like one undifferentiated stream of transactions. There is no
cardholder field anywhere in the payload — not on the transaction, not on the
account. The `plaidName` field carries the raw statement text, but the only
numbers in it are store numbers (`SAMS CLUB #6357`, `AMC 0633 ANNAPOLIS 11`).

This is not a Monarch bug and no client can work around it. The data never
leaves Capital One.

### The fix

Capital One's own CSV export *does* include a `Card No.` column with the last
four digits of the physical card. This script joins that export to Monarch and
writes the answer back as a per-owner tag.

Tags are used deliberately instead of categories. A category answers *what the
spending was* (Clothing, Education, Auto); an owner is a different axis
entirely. Encoding the owner as a category destroys the category — you learn
who spent it and lose what they spent it on. Tags are orthogonal, so you keep
both and can finally ask "clothing spend, split by person."

### How the matching works

Amount must match **exactly** — it is the only high-entropy field both sides
share. Dates cannot match exactly, because Capital One reports the
*transaction* date while Plaid usually hands Monarch the *posted* date, so
there is a `--window` (default 5 days).

Every plausible `(csv_row, monarch_txn)` pair is generated, then resolved
greedily by date distance. Resolving in that order matters: a naive
first-match-wins loop lets a July 3rd CSV row claim a July 8th transaction and
orphan the July 8th row that was the true match, and one bad pairing cascades
through the rest.

Observed match rate on a real 301-row export: **301/301**.

### Setup (once)

1. Sign in to Capital One → select the card → **Download Transactions** → CSV.
   Confirm the file has a **`Card No.`** column. Both Debit/Credit-style and
   single-`Amount`-style exports are handled.
2. Run it once with the card mapping. It remembers.

```bash
cd /path/to/monarch-mcp-server
./venv/bin/python tools/tag_by_cardholder.py ~/Downloads/2026-07-29_transaction_download.csv \
    --card 1234=Alice --card 5678=Bob --account-id <monarch-account-id>
```

Don't know the account id? Run it without `--account-id` and it lists your
credit accounts and their ids.

Defaults are written to `~/.config/monarch-mcp/cardholders.json` — deliberately
outside the repo, because it holds card digits and family names. Nothing
identifying is ever stored in the working tree, so this is safe to use from a
public fork.

### Monthly use

After setup there is nothing to remember. It finds the newest
`*transaction_download*.csv` in `~/Downloads` and reads the owners from config:

```bash
./venv/bin/python tools/tag_by_cardholder.py            # dry run
./venv/bin/python tools/tag_by_cardholder.py --apply    # write the tags
```

If the export contains a card it hasn't seen before, it asks who owns it and
saves the answer.

**It always dry-runs unless you pass `--apply`.** It is idempotent — already
correct transactions are skipped — so overlapping date ranges are harmless and
re-running is safe.

### Options

| Flag | Default | Purpose |
|---|---|---|
| `csv` (positional) | newest in `~/Downloads` | The Capital One export |
| `--card LAST4=Name` | from config | Map a card to an owner. Repeatable. |
| `--apply` | off (dry run) | Actually write tags |
| `--window N` | `5` | Max days between CapOne and Monarch dates |
| `--start` / `--end` | CSV min/max | Narrow both sides of the join |
| `--account-id` | from config | A different shared card |
| `--config` | `~/.config/monarch-mcp/cardholders.json` | Where defaults live |
| `--downloads` | `~/Downloads` | Where to auto-discover the export |

### Things worth knowing

- **`set_transaction_tags` overwrites.** The Monarch mutation takes a full tag
  list, not an add/remove delta, and there is no warning in its signature. Pass
  it one tag and it silently deletes every other tag on that transaction. This
  script read-merges-writes, preserving unrelated tags. Any other bulk-tagging
  code you write must do the same.
- **Tag counts lag.** A tag's `transactionCount` is a denormalized counter that
  updates on its own schedule. When verifying, read the transactions, not the
  badge.
- **Verify wider than you wrote.** Filtering a verification read by the same
  account and date range you just wrote to will hide anything that landed
  outside it.
- **Rules are not a substitute.** Monarch rules match on merchant, amount, and
  account — and both physical cards *are* the same account, so a rule can only
  infer the owner from the merchant. On real data, the 18 highest-volume
  single-owner merchants covered just 34% of charges, and ~20% of charges are
  at merchants both people use. That is a heuristic that fails silently. This
  join reads the actual card number and is exact.
- The Monarch GraphQL API is private and undocumented; introspection is
  disabled for non-admin users. It can change without notice.

### The permanent fix

None of this is necessary if the second cardholder has their **own account**
rather than an authorized-user card on yours. A separate account gets its own
Plaid connection and Monarch splits it automatically, forever, with no
maintenance. This script is the workaround for not doing that.

---

## `trip_report.py`

**Works out what a trip actually cost, and tags it so the number stays.**

### The problem

A trip's cost is scattered across every card in your wallet, files itself under
a dozen categories, and starts before you leave. On a real five-day trip:

| | |
|---|---|
| Actual cost | $3,190 |
| Landed in "Travel & Vacation" | $1,172 — **37%** |
| Cards involved | 5 |
| Days between first and last charge | 22 |

The Airbnb was booked eleven days ahead on a different card from the hotels.
The pet sitter was paid seventeen days ahead and filed under Pets. Restaurants,
petrol, souvenirs and tickets all land in their own categories. No statement,
no category and no account shows the total, so the trip reliably feels cheaper
than it was.

### What it does

Walks a date range, discards everything that would have been charged anyway,
and asks about the rest. What you keep gets a `Trip: <name>` tag in Monarch and
a markdown note on disk.

Three filters do the discarding:

1. **Category** — rent, loan payments, insurance, annual fees and the like are
   never trip spending.
2. **Recurring detection** — merchants billing on a 25–35 day cadence with a
   coefficient of variation under 0.30. Subscriptions charge the same amount
   every time; restaurants don't. Detected from six months of history rather
   than hard-coded, so it fits whatever you happen to subscribe to.
3. **The lookback filter** — inside the trip dates everything counts. Before
   them, only advance bookings do (hotels, airlines, cruise lines, car hire).
   Without this, a three-week lookback drags in three weeks of ordinary life:
   the first version billed a four-figure medical bill, a hardware store run
   and a property tax payment to a long weekend away.

4. **Home regulars** — merchants you visit three or more times outside the
   window. Departure day is ambiguous: you're home in the morning, and the
   grocery run on the way out of town is stocking the house, not the trip.
   The giveaway is that you shop there every week regardless.

Filters 3 and 4 don't discard — they move a charge to a second list you're
asked about. A pet sitter is a real trip cost no merchant pattern will catch,
and a chain can be both a local habit and a genuine stop on the road.

### Using it

```bash
cd /path/to/monarch-mcp-server
./venv/bin/python tools/trip_report.py "Niagara Falls" \
    --start 2026-07-31 --end 2026-08-05 --lookback 21
```

Two lists appear. **IN** is on by default, **OUT** is off. Type numbers to flip
either way — ranges like `4-7` work. Nothing is written without `--apply`.

```bash
# tag it
./venv/bin/python tools/trip_report.py "Niagara Falls" \
    --start 2026-07-31 --end 2026-08-05 --lookback 21 --apply

# replay the same choices without the prompt
./venv/bin/python tools/trip_report.py "Niagara Falls" \
    --start 2026-07-31 --end 2026-08-05 --toggle "1 2 4 6 11-14" --apply

# re-print something already tagged
./venv/bin/python tools/trip_report.py "Niagara Falls" --report-only

# every trip on file
./venv/bin/python tools/trip_report.py --list
```

### Options

| Flag | Default | Purpose |
|---|---|---|
| `name` (positional) | — | Trip name; becomes the tag `Trip: <name>` |
| `--start` | required | First day away |
| `--end` | today | Last day |
| `--lookback N` | `21` | Days before `--start` to scan for advance bookings |
| `--toggle "..."` | — | Skip the prompt; replay a selection |
| `--apply` | off | Write the tags |
| `--report-only` | — | Rebuild from an existing tag |
| `--list` | — | List tagged trips |
| `--out` | `~/Documents/Trips` | Where the markdown goes |

### Output

A terminal report — totals, per-day, category bars, per-card split, biggest
charges — and a markdown note with YAML frontmatter:

```yaml
---
trip: Niagara Falls
start: 2026-07-31
end: 2026-08-05
total: 3190.19
days: 8
per_day: 398.77
tags: [trip]
---
```

Point an Obsidian vault at that directory and every trip becomes a note.
Dataview can then total the frontmatter across all of them.

### Things worth knowing

- **Refunds are netted, but only against a matching charge.** A cancelled tour
  or a duplicated fare comes back as a credit days later. Counting every credit
  in the window would let an unrelated refund deflate the trip; ignoring them
  overstates it. A credit only counts when the same merchant has a charge of
  the same amount in the selection, and each charge absorbs at most one.
- **The note is named after `--start`, not the earliest charge.** Otherwise an
  advance booking renames the file on every re-run and you accumulate
  near-duplicate notes.
- **`set_transaction_tags` overwrites.** Same trap as the cardholder script —
  it takes a whole tag list, not a delta. This read-merges-writes, so cardholder
  tags survive trip tagging and vice versa.
- **Re-running is safe.** Already-tagged transactions are skipped.
- **The recurring detector needs history.** It reads six months before the
  window. On a brand-new Monarch account it will find less and you'll have more
  to toggle off by hand.
