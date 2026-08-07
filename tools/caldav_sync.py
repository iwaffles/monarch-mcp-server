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


def setup_credentials() -> tuple[str, str, str]:
    print("\nCalDAV setup — stored in your system keyring, not on disk.\n")
    print("  Fastmail: Settings → Privacy & Security → App Passwords → New")
    print("            Give it Calendars (CalDAV) access.")
    print("  Find the calendar URL under Settings → Calendars → the calendar")
    print("            → Sharing/Export. It ends in a long id and a slash.\n")
    url = input("  Calendar URL: ").strip().rstrip("/") + "/"
    user = input("  Username (usually your email): ").strip()
    pw = getpass.getpass("  App password (hidden): ").strip()
    keyring.set_password(SERVICE, "url", url)
    keyring.set_password(SERVICE, "username", user)
    keyring.set_password(SERVICE, "password", pw)
    print("  Saved.\n")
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
        if m and m.group(1).strip().endswith(UID_SUFFIX):
            found[m.group(1).strip()] = href_el.text
    return found


def put_event(url: str, user: str, pw: str, uid: str, ics: str) -> tuple[bool, int]:
    target = url + re.sub(r"[^A-Za-z0-9._-]", "-", uid) + ".ics"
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
        ok, status = put_event(url, user, pw, uid, wrap_single(lines))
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
