# Where things live

A map for picking this back up later. No figures or account numbers here on
purpose — this file points at the places that hold them.

## The money analysis

**`~/Dropbox/00 Inbox/finance.md`** is the ledger. Baselines, structural
findings, the plan, open questions, a changelog, and an error log of every
correction made to it. It syncs across machines, so it is the one place worth
remembering.

Read it **before** any money analysis. In particular:

- **§9 — data-integrity preflight.** Run these checks before computing anything.
  They exist because a series of confident, wrong answers all traced back to
  analysing a dirty dataset. The recurring known hazards:
  - Monarch can hold **two feeds for one account**, sharing a display name under
    different account ids. Dedup by `account.id`, never `displayName`. Duplicate
    feeds post the same charge 1–2 days apart, so a same-day dedup misses them.
  - `summary.sumIncome` **includes internal transfers** between his own buckets.
    Filter to known external payers or the deficit comes out far too small.
  - **Recurring streams are predictions, not bills.** Monarch extrapolates from
    past charges and cannot tell that a loan closed. Verify against a real
    transaction before quoting one.
- **§10 — error log.** Every wrong number this file has ever carried, with the
  cause. Worth reading to avoid repeating one.
- **§11 — retirement and investments.** Accounts, fees, and what is still open.

Backups sit beside it as `finance.md.bak*`.

**`~/Dropbox/00 Inbox/claude-todo.md`** — running log of work done across
machines, plus a **Needs Matt** section for anything blocked on him.

## Session memory

`~/.claude/projects/-Users-matt-dev-monarch-mcp-server/memory/` — short notes
that load automatically at the start of a session, indexed by `MEMORY.md`.

⚠️ **Machine-local. Not synced, not backed up.** `finance.md` is the durable
record; treat these as a convenience index that can be rebuilt from it.

## Tools in this repo

See `tools/README.md` for detail. All of them read; none move money.

| | |
|---|---|
| `bill_calendar.py` | Recurring charges → `.ics` calendar events |
| `caldav_sync.py` | Pushes those events straight to Fastmail over CalDAV |
| `sync_bills.sh` | What the scheduled job runs |
| `tag_by_cardholder.py` | Splits shared Capital One card spend by cardholder |
| `trip_report.py` | Totals what a trip cost, and tags it in Monarch |

Config that is deliberately **not** in git: `~/.config/monarch-mcp/` holds
`cardholders.json` (card last-four → person), `due_dates.json` (real due dates,
which beat the inferred ones for bills *and* cards), and `declared.json` (bills
and paydays that inference cannot reach at all — anything never charged to these
accounts, and any cadence that is not monthly). Auth is a
token in the system keyring — see `src/monarch_mcp_server/secure_session.py`.
Nothing credential-shaped belongs in this repo; `*.json` and `.env*` are
gitignored for that reason.

## Remotes

- `origin` → `iwaffles/monarch-mcp-private` — **the private fork; push here**
- `fork` → `iwaffles/monarch-mcp-server` (public)
- `upstream` → `robcerda/monarch-mcp-server`

## Known server bug

`get_transactions` advertises an `account_id` parameter, but the underlying
`monarchmoney` library rejects it. Filter client-side instead.
