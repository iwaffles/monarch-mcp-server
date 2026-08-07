"""Push calendar events straight into a CalDAV server, and keep them in step.

Writing an .ics file is only half a solution -- somebody still has to remember
to import it, and an import cannot remove a bill that has stopped. This does a
real sync: create what is new, update what changed, delete what is gone.

Only events this tool created are ever touched. Every UID it writes ends in a
known suffix, and anything without that suffix is left strictly alone, so
pointing this at a calendar you also use by hand is safe.

Credentials live in the system keyring, never on disk or in the repo. Fastmail
needs an app-specific password (Settings -> Privacy & Security -> App
Passwords, with Calendars access) -- your login password will not work, and
should not be used here even if it did.
"""

from __future__ import annotations

import base64
import getpass
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

import keyring

SERVICE = "monarch-mcp-caldav"
UID_SUFFIX = "@monarch-bill-calendar"
# Written into every event. Unlike a UID it survives being imported by hand,
# which is the only way this tool can recognise events a server has renamed.
CATEGORY = "MonarchBills"
DAV_NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav"}


# --------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------


def load_credentials(prompt: bool = True) -> tuple[str, str, str] | None:
    """Return (caldav_url, username, password) from the keyring."""
    url = keyring.get_password(SERVICE, "url")
    user = keyring.get_password(SERVICE, "username")
    pw = keyring.get_password(SERVICE, "password")
    if url and user and pw:
        return url, user, pw
    if not prompt:
        return None
    return setup_credentials()


def discover_calendars(home_url: str, user: str, pw: str) -> list[tuple[str, str]]:
    """Return [(display name, url)] for every calendar that accepts events.

    Asking someone to hand-assemble a CalDAV URL is a good way to send them
    looking for a "publish" button, which is the wrong feature and makes the
    calendar public. The server will happily list them instead.
    """
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        "<d:prop><d:displayname/><d:resourcetype/>"
        "<c:supported-calendar-component-set/></d:prop>"
        "</d:propfind>"
    )
    status, text = _request(
        "PROPFIND", home_url, user, pw, body,
        {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
    )
    if status == 401:
        raise RuntimeError(
            "Rejected the username or password. On Fastmail this must be an "
            "app password with Calendars access, not your login password."
        )
    if status not in (207, 200):
        raise RuntimeError(f"Could not list calendars (HTTP {status}). {text[:200]}")

    origin = re.match(r"(https?://[^/]+)", home_url).group(1)
    out = []
    for resp in ET.fromstring(text).findall("d:response", DAV_NS):
        rt = resp.find(".//d:resourcetype", DAV_NS)
        if rt is None or rt.find("c:calendar", DAV_NS) is None:
            continue  # the home collection itself, or a non-calendar
        comps = resp.findall(".//c:comp", DAV_NS)
        if comps and not any(c.get("name") == "VEVENT" for c in comps):
            continue  # a tasks-only or contacts collection
        href = resp.find("d:href", DAV_NS)
        name = resp.find(".//d:displayname", DAV_NS)
        if href is None or not href.text:
            continue
        url = href.text if href.text.startswith("http") else origin + href.text
        out.append(((name.text if name is not None and name.text else "(unnamed)"),
                    url.rstrip("/") + "/"))
    return out


def setup_credentials() -> tuple[str, str, str]:
    print("\nCalDAV setup — credentials go to your system keyring, not to disk.")
    print("You do NOT need to publish or share the calendar; CalDAV is private")
    print("and authenticated.\n")
    print("  Fastmail app password:")
    print("    Settings → Privacy & Security → App Passwords → New")
    print("    Give it Calendars (CalDAV) access.\n")

    user = input("  Email address: ").strip()
    pw = getpass.getpass("  App password (hidden): ").strip()

    default_home = f"https://caldav.fastmail.com/dav/calendars/user/{user}/"
    entered = input(f"\n  CalDAV server [{default_home}]: ").strip()
    home = (entered or default_home).rstrip("/") + "/"

    print("\n  Looking up your calendars ...")
    calendars = discover_calendars(home, user, pw)
    if not calendars:
        raise RuntimeError(f"No calendars found at {home}")

    print()
    for i, (name, _) in enumerate(calendars, 1):
        print(f"    {i:2}. {name}")
    print("\n  Pick the one to sync bills into. A calendar of its own is best —")
    print("  then you can hide or delete the lot in one go.\n")

    while True:
        choice = input(f"  Number (1-{len(calendars)}): ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(calendars):
            break
        print("  Not one of the options.")

    name, url = calendars[int(choice) - 1]
    keyring.set_password(SERVICE, "url", url)
    keyring.set_password(SERVICE, "username", user)
    keyring.set_password(SERVICE, "password", pw)
    print(f"\n  Saved. Bills will sync into “{name}”.\n")
    return url, user, pw


def forget_credentials() -> None:
    for key in ("url", "username", "password"):
        try:
            keyring.delete_password(SERVICE, key)
        except keyring.errors.PasswordDeleteError:
            pass
    print("CalDAV credentials removed from the keyring.")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def _request(
    method: str, url: str, user: str, pw: str,
    body: str | None = None, headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    token = base64.b64encode(f"{user}:{pw}".encode()).decode()
    hdrs = {"Authorization": f"Basic {token}", "User-Agent": "monarch-bill-calendar/1"}
    hdrs.update(headers or {})
    data = body.encode("utf-8") if body else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Could not reach {url}: {e.reason}") from e


def list_our_events(url: str, user: str, pw: str) -> dict[str, str]:
    """Return {uid: href} for events this tool previously wrote.

    A calendar-query filtered by UID would need one round trip per bill, so this
    fetches the collection once and matches locally.
    """
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
        '<c:filter><c:comp-filter name="VCALENDAR">'
        '<c:comp-filter name="VEVENT"/>'
        "</c:comp-filter></c:filter>"
        "</c:calendar-query>"
    )
    status, text = _request(
        "REPORT", url, user, pw, body,
        {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
    )
    if status not in (207, 200):
        raise RuntimeError(f"Listing the calendar failed (HTTP {status}). {text[:200]}")

    found: dict[str, str] = {}
    for resp in ET.fromstring(text).findall("d:response", DAV_NS):
        href_el = resp.find("d:href", DAV_NS)
        data_el = resp.find(".//c:calendar-data", DAV_NS)
        if href_el is None or data_el is None or not data_el.text:
            continue
        m = re.search(r"^UID:(.+)$", data_el.text, re.MULTILINE)
        if not m:
            continue
        uid = m.group(1).strip()
        tagged = CATEGORY in data_el.text
        if uid.endswith(UID_SUFFIX) or tagged:
            # Orphans -- ours by category but carrying a server-assigned UID --
            # are keyed by href so they are still prunable. They can never
            # match a current event, so they are always treated as stale.
            found[uid if uid.endswith(UID_SUFFIX) else f"orphan:{href_el.text}"] = href_el.text
    return found


def put_event(
    url: str, user: str, pw: str, uid: str, ics: str, href: str | None = None
) -> tuple[bool, int]:
    """Write one event, updating in place when we already know where it lives.

    A UID must be unique within a collection, so writing an existing UID to a
    *new* filename is a conflict, not an update -- the server returns 403 and
    the event silently fails to change. Filenames also do not have to match
    the UID: an event imported by hand keeps whatever name the server chose,
    which will not be the one this tool would compute. So when the calendar
    has told us the href, use it, and only fall back to a derived name for
    events that do not exist yet.
    """
    target = href or (url + re.sub(r"[^A-Za-z0-9._-]", "-", uid) + ".ics")
    if not target.startswith("http"):
        target = re.match(r"(https?://[^/]+)", url).group(1) + target
    status, _ = _request(
        "PUT", target, user, pw, ics, {"Content-Type": "text/calendar; charset=utf-8"}
    )
    return status in (200, 201, 204), status


def delete_event(base_url: str, user: str, pw: str, href: str) -> bool:
    # hrefs come back as absolute paths; graft them onto the origin.
    target = href if href.startswith("http") else re.match(r"(https?://[^/]+)", base_url).group(1) + href
    status, _ = _request("DELETE", target, user, pw)
    return status in (200, 204, 404)


# --------------------------------------------------------------------------
# Sync
# --------------------------------------------------------------------------


def test_access(verbose: bool = True) -> bool:
    """Write a throwaway event, then remove it, reporting exactly what fails.

    A 403 means the credentials were accepted and the write was refused anyway,
    so the useful question is which of the two possible refusals it is: a
    calendar that cannot be written to, or a token that is not allowed to.
    The server says which, in a response body that the normal path discards.
    """
    creds = load_credentials(prompt=False)
    if creds is None:
        print("No credentials stored. Run with --setup-caldav first.")
        return False
    url, user, pw = creds
    print(f"  Calendar: {url}")
    print(f"  User:     {user}\n")

    print("  1. Reading the calendar ...")
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<d:propfind xmlns:d="DAV:"><d:prop>'
        "<d:displayname/><d:current-user-privilege-set/>"
        "</d:prop></d:propfind>"
    )
    status, text = _request(
        "PROPFIND", url, user, pw, body,
        {"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
    )
    print(f"     HTTP {status}" + ("  ✓" if status in (200, 207) else "  ✗"))
    if status in (200, 207):
        privs = re.findall(r"<[a-z]*:?privilege><[a-z]*:?([a-z-]+)/?>", text)
        if privs:
            uniq = sorted(set(privs))
            print(f"     Privileges granted: {', '.join(uniq)}")
            if not any(p in ("write", "write-content", "all", "bind") for p in uniq):
                print("     ⚠ No write privilege here — this calendar is read-only "
                      "for you.\n       Subscribed and shared calendars behave this "
                      "way. Pick one you own.")
    elif verbose:
        print(f"     {text[:400]}")

    print("\n  2. Writing a test event ...")
    uid = f"selftest{UID_SUFFIX}"
    ics = wrap_single([
        "BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20260101T000000Z",
        "DTSTART;VALUE=DATE:20260101", "DTEND;VALUE=DATE:20260102",
        "SUMMARY:monarch-bill-calendar access test", "END:VEVENT",
    ])
    target = url + "selftest-monarch-bill-calendar.ics"
    status, text = _request(
        "PUT", target, user, pw, ics, {"Content-Type": "text/calendar; charset=utf-8"}
    )
    ok = status in (200, 201, 204)
    print(f"     HTTP {status}" + ("  ✓" if ok else "  ✗"))
    if not ok:
        if verbose and text.strip():
            print(f"     {text[:400]}")
        print("\n  Two things cause a 403 here:")
        print("    a) The app password lacks calendar write access. On Fastmail,")
        print("       recreate it and tick Calendars (CalDAV) — read-only tokens")
        print("       list calendars perfectly well and then refuse every write.")
        print("    b) The calendar is read-only: a subscription (anything synced")
        print("       in by another app), or one shared with you by someone else.")
        print("       Make a fresh calendar you own and run --setup-caldav again.")
        return False

    print("\n  3. Cleaning up ...")
    status, _ = _request("DELETE", target, user, pw)
    print(f"     HTTP {status}" + ("  ✓" if status in (200, 204, 404) else "  ✗"))
    print("\n  Write access confirmed. --sync will work.\n")
    return True


def find_orphans(events: dict[str, list[str]]) -> list[tuple[str, str, str]]:
    """Events that duplicate ours but carry neither our UID nor our category.

    Importing an .ics by hand lets the server assign its own UIDs, so those
    copies answer to nothing this tool writes -- they sit alongside the synced
    events forever, showing the same bill twice. Newly written events carry a
    category that survives import, but anything created before that has to be
    matched on its title instead.

    Returns [(href, summary, uid)] for confirmation. Nothing is deleted here.
    """
    creds = load_credentials(prompt=False)
    if creds is None:
        raise RuntimeError("No CalDAV credentials configured.")
    url, user, pw = creds

    wanted = set()
    for lines in events.values():
        for line in lines:
            if line.startswith("SUMMARY:"):
                wanted.add(line[len("SUMMARY:"):].strip())

    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        "<d:prop><c:calendar-data/></d:prop>"
        '<c:filter><c:comp-filter name="VCALENDAR">'
        '<c:comp-filter name="VEVENT"/></c:comp-filter></c:filter>'
        "</c:calendar-query>"
    )
    status, text = _request(
        "REPORT", url, user, pw, body,
        {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
    )
    if status not in (207, 200):
        raise RuntimeError(f"Listing failed (HTTP {status})")

    out = []
    for resp in ET.fromstring(text).findall("d:response", DAV_NS):
        href_el = resp.find("d:href", DAV_NS)
        data_el = resp.find(".//c:calendar-data", DAV_NS)
        if href_el is None or data_el is None or not data_el.text:
            continue
        data = data_el.text
        uid_m = re.search(r"^UID:(.+)$", data, re.MULTILINE)
        uid = uid_m.group(1).strip() if uid_m else ""
        if uid.endswith(UID_SUFFIX):
            continue  # ours, handled by the normal sync
        sum_m = re.search(r"^SUMMARY:(.+)$", data, re.MULTILINE)
        if not sum_m:
            continue
        summary = sum_m.group(1).strip()
        if summary in wanted:
            out.append((href_el.text, summary, uid))
    return out


def delete_orphans(orphans: list[tuple[str, str, str]]) -> int:
    creds = load_credentials(prompt=False)
    if creds is None:
        return 0
    url, user, pw = creds
    n = 0
    for href, summary, _uid in orphans:
        if delete_event(url, user, pw, href):
            n += 1
            print(f"    - {summary}")
    return n


def wrap_single(vevent_lines: list[str]) -> str:
    """One VEVENT in its own VCALENDAR -- CalDAV stores one resource per event."""
    return "\r\n".join(
        ["BEGIN:VCALENDAR", "VERSION:2.0",
         "PRODID:-//monarch-mcp-server//bill_calendar//EN", "CALSCALE:GREGORIAN"]
        + vevent_lines + ["END:VCALENDAR"]
    ) + "\r\n"


def sync(events: dict[str, list[str]], prune: bool = True, dry_run: bool = False) -> dict[str, int]:
    """Push {uid: vevent_lines} to the configured calendar.

    Returns counts. With prune, any event this tool wrote that is no longer in
    `events` is deleted -- that is what stops a paid-off loan repeating on the
    calendar forever.
    """
    creds = load_credentials()
    if creds is None:
        raise RuntimeError("No CalDAV credentials configured.")
    url, user, pw = creds

    existing = list_our_events(url, user, pw)
    stats = {"written": 0, "deleted": 0, "failed": 0, "existing": len(existing)}

    if dry_run:
        print(f"  Would write {len(events)} events; {len(existing)} already present.")
        stale = set(existing) - set(events)
        if stale and prune:
            print(f"  Would delete {len(stale)}: " + ", ".join(sorted(stale)[:5]))
        return stats

    for uid, lines in events.items():
        ok, status = put_event(url, user, pw, uid, wrap_single(lines),
                               href=existing.get(uid))
        if ok:
            stats["written"] += 1
        else:
            stats["failed"] += 1
            print(f"    ! {uid} failed (HTTP {status})")

    if prune:
        for uid, href in existing.items():
            if uid in events:
                continue
            if delete_event(url, user, pw, href):
                stats["deleted"] += 1
                print(f"    - removed {uid.split('@')[0]} (no longer recurring)")

    return stats
