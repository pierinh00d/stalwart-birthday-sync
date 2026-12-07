# stalwart-birthday-sync

Automatically create a **Birthdays calendar** for every user of a [Stalwart](https://stalw.art) mail server, filled with the birthdays found in their address books.

The tool reads the `BDAY` field of every contact over **CardDAV** and keeps a dedicated **CalDAV** calendar in sync. Each birthday becomes an all-day, yearly recurring event. It's a lightweight, container-friendly equivalent of `mailcow-birthday-sync`, built for **Stalwart v1**.

---

## Features

- One yearly, all-day event per contact with a birthday
- Works for **all users** (auto-discovered through the Stalwart management API), **a list of users**, or **a single user**
- Incremental sync: events are created, updated, or removed only when something has changed
- Safe by design: it only touches events it created itself and never modifies your contacts or manually created events
- Handles the common `BDAY` formats, including dates without a year, Apple-style `X-APPLE-OMIT-YEAR`, and grouped properties (`item1.BDAY`)
- Correct handling of February 29 birthdays
- Optional reminder (VALARM) on every event
- `DRY_RUN` mode to preview changes without writing anything
- Small image (`python:3.13-slim` + `requests`), runs as a non-root user

---

## How it works

For each target user, the sync:

1. Lists the user's address books under `/dav/card/<user>/`.
2. Downloads every contact (`addressbook-query` REPORT, with a PROPFIND + GET fallback) and extracts `BDAY`.
3. Looks for a calendar whose display name matches `CALENDAR_NAME`, or whose path ends with `CALENDAR_SLUG`. If there is none, it creates `/dav/cal/<user>/<CALENDAR_SLUG>/` with `MKCALENDAR`.
4. Compares the birthdays with the events already in the calendar:
   - **new** birthday → `PUT` a new event
   - **changed** contact (name, date, template, reminder…) → the event is rewritten
   - contact **deleted**, or `BDAY` removed → the event is deleted
5. Waits `SYNC_INTERVAL` seconds and starts again, or exits if `RUN_ONCE=true`.

Every managed event has a UID that starts with `bdaysync-` and is derived from the address book and the contact UID, so it stays stable across runs. A content hash is stored in the `X-STALWART-BDAY-HASH` property, so unchanged events are never rewritten.

---

## Requirements

- Stalwart **v1** with CalDAV/CardDAV enabled (they're enabled by default on any HTTP listener)
- Docker and Docker Compose
- Credentials for one of the [authentication modes](#authentication-modes) below

---

## Quick start

```bash
git clone https://github.com/<your-user>/stalwart-birthday-sync.git
cd stalwart-birthday-sync

cp .env.example .env
$EDITOR .env          # set at least STALWART_URL, AUTH_USER and AUTH_PASSWORD

# First, a safe preview run: nothing is written
docker compose run --rm -e DRY_RUN=true -e RUN_ONCE=true -e LOG_LEVEL=DEBUG birthday-sync

# Then start it for real
docker compose up -d --build
docker compose logs -f
```

Sample output:

```
2026-12-07 06:22:46 INFO    syncing 2 users
2026-12-07 06:22:46 INFO    [alice@example.com] created calendar 'Birthdays' (/dav/cal/alice%40example.com/birthdays/)
2026-12-07 06:22:46 INFO    [alice@example.com] birthdays: 4 | added 4, updated 0, removed 0
2026-12-07 06:22:46 INFO    [bob@example.com] no birthdays in address books, calendar not created
```

> **Note:** the log messages and default calendar strings are currently in Italian. You can change all user-visible strings with the variables below, for example `CALENDAR_NAME=Birthdays` and `DESCRIPTION_TEMPLATE=Born in {year}`.

---

## Authentication modes

| Mode | `AUTH_USER` | `TARGET_USERS` | Notes |
|---|---|---|---|
| **All users** | admin / service account | *(empty)* | Users are listed through the JMAP management API (`x:Account/query`). |
| **Selected users** | admin / service account | `alice@example.com,bob@example.com` | No account listing is needed. |
| **Single user** | the user itself | the same user | No admin rights needed. The user's own password works. |

### How impersonation works

When `AUTH_USER` differs from the target user, the tool uses Stalwart's **master-user sign-in**. It authenticates as:

```
<target-user>%<AUTH_USER>
```

with the password of `AUTH_USER`. For example, `alice@example.com%sync@example.com`.

Stalwart only allows this when:

- the account has the **`impersonate`** permission (superusers have it by default);
- the account does **not** have two-factor authentication enabled;
- a real **password** is used. App passwords, API keys and OAuth tokens can't be used for impersonation.

To list users automatically, the account also needs **`sysAccountQuery`** and **`sysAccountGet`**.

### Recommended setup

Create a dedicated service account, for example `birthday-sync@example.com`, and give it:

- a long random password, with no 2FA;
- either the built-in **Admin** role, or (better) a custom role with only `authenticate`, `impersonate`, `sysAccountQuery` and `sysAccountGet`, plus the DAV permissions.

Then add it to `EXCLUDE_USERS` if you don't want it to get a calendar of its own.

---

## Configuration

All settings are environment variables, usually in `.env`.

### Connection & authentication

| Variable | Default | Description |
|---|---|---|
| `STALWART_URL` | — *(required)* | Base URL of Stalwart, e.g. `https://mail.example.com`, or `http://stalwart:8080` on a shared Docker network. |
| `AUTH_USER` | — | Account used to authenticate. Required unless `TARGET_USERS` is set and each user signs in as itself. |
| `AUTH_PASSWORD` | — *(required)* | Password of `AUTH_USER`. |
| `AUTH_PASSWORD_FILE` | — | Read the password from a file (Docker secrets). Used when `AUTH_PASSWORD` is empty. |
| `TARGET_USERS` | *(empty = all)* | Comma-separated list of email addresses to sync. |
| `EXCLUDE_USERS` | *(empty)* | Comma-separated list of email addresses to skip. |
| `VERIFY_TLS` | `true` | Verify the server's TLS certificate. |
| `HTTP_TIMEOUT` | `30` | HTTP timeout in seconds. |

### Calendar & events

| Variable | Default | Description |
|---|---|---|
| `CALENDAR_NAME` | `Compleanni` | Display name of the calendar. An existing calendar with this name is reused. |
| `CALENDAR_SLUG` | `compleanni` | Path segment used when creating the calendar: `/dav/cal/<user>/<slug>/`. |
| `CALENDAR_COLOR` | `#E91E63` | Calendar color (Apple `calendar-color` property). Leave empty to skip. |
| `SUMMARY_TEMPLATE` | `Compleanno di {name}` | Event title. Placeholders: `{name}`, `{year}` (empty if unknown). |
| `DESCRIPTION_TEMPLATE` | `Anno di nascita: {year}` | Event description. Only added when the birth year is known. Leave empty to disable. |
| `REMINDER` | *(empty)* | ISO 8601 duration relative to the start of the day. `PT9H` = 09:00 on the birthday, `-PT15H` = 09:00 the day before. Leave empty for no reminder. |
| `CREATE_EMPTY` | `false` | Also create the calendar for users who have no birthdays. |

### Runtime

| Variable | Default | Description |
|---|---|---|
| `SYNC_INTERVAL` | `3600` | Seconds between sync runs. |
| `RUN_ONCE` | `false` | Run a single sync and exit. The exit code is `1` if any user failed. Useful with cron or systemd timers. |
| `DRY_RUN` | `false` | Log what would change without writing anything. |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |

### Example `.env`

```dotenv
STALWART_URL=https://mail.example.com
AUTH_USER=birthday-sync@example.com
AUTH_PASSWORD=change-me
TARGET_USERS=
EXCLUDE_USERS=birthday-sync@example.com

CALENDAR_NAME=Birthdays
SUMMARY_TEMPLATE=🎂 {name}
DESCRIPTION_TEMPLATE=Born in {year}
REMINDER=PT9H

SYNC_INTERVAL=3600
```

---

## Deployment options

### Same Docker host as Stalwart

Join Stalwart's network and talk to it over the internal port, without going through the public endpoint. In `docker-compose.yaml`:

```yaml
services:
  birthday-sync:
    # ...
    networks: [stalwart]

networks:
  stalwart:
    external: true
    name: <stalwart_network_name>
```

```dotenv
STALWART_URL=http://stalwart:8080
```

> Plain HTTP only makes sense on a private Docker network: the admin password is sent with every request.

### Docker secrets

```yaml
services:
  birthday-sync:
    environment:
      AUTH_PASSWORD_FILE: /run/secrets/stalwart_password
    secrets: [stalwart_password]

secrets:
  stalwart_password:
    file: ./stalwart_password.txt
```

### Scheduled one-shot runs

Set `RUN_ONCE=true` and run the container from cron or a systemd timer:

```cron
0 3 * * * cd /opt/stalwart-birthday-sync && docker compose run --rm birthday-sync
```

### Keeping dependencies up to date

The image always installs the **latest** `requests` and `pip`. Docker caches build layers, so force a fresh install when rebuilding:

```bash
# Rebuild everything, pulling the latest base image
docker compose build --no-cache --pull && docker compose up -d

# Or invalidate only the pip layer
CACHEBUST=$(date +%s) docker compose up -d --build
```

---

## Birthday handling

### Supported `BDAY` formats

| vCard value | Interpreted as |
|---|---|
| `1980-03-15`, `19800315` | March 15, 1980 |
| `1980-03-15T00:00:00Z` | March 15, 1980 (time is ignored) |
| `--0315`, `--03-15` | March 15, year unknown |
| `item1.BDAY;X-APPLE-OMIT-YEAR=1604:1604-03-15` | March 15, year unknown (Apple) |

Years before 1800 are treated as "unknown".

### Generated events

- **All-day** (`DTSTART;VALUE=DATE`), recurring with `RRULE:FREQ=YEARLY`
- Start on the real birth date when the year is known, otherwise on the date in year 2000
- `TRANSP:TRANSPARENT`, so they don't show as "busy" in free/busy lookups
- `CLASS:PRIVATE` and `CATEGORIES:<CALENDAR_NAME>`
- **February 29** birthdays use `RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=-1`: they appear on Feb 29 in leap years and on Feb 28 in other years.

The contact name comes from `FN`, then `N` (given + family), then `ORG`.

### What the tool never touches

- Your contacts. Address books are read-only for this tool.
- Events in the birthday calendar whose UID doesn't start with `bdaysync-`. You can safely add your own events there, or point `CALENDAR_NAME` at an existing calendar.

---

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `HTTP 401` for every user | Wrong password, 2FA enabled on `AUTH_USER`, or an app password is being used for impersonation. |
| `HTTP 403` on impersonated users | `AUTH_USER` is missing the `impersonate` permission. |
| `JMAP q: ... forbidden` | `AUTH_USER` is missing `sysAccountQuery` / `sysAccountGet`. Set `TARGET_USERS` explicitly or grant the permissions. |
| `HTTP 404` on `/dav/card/...` | `TARGET_USERS` contains a bare username instead of the full email address. |
| `MKCALENDAR ... HTTP 403/507` | Calendar quota reached (`maxCalendars`) or CalDAV permission removed from the user's role. |
| Some contacts are missing | Run with `LOG_LEVEL=DEBUG`: contacts with an unparseable `BDAY` are logged. |
| TLS errors | Use a valid certificate, or `VERIFY_TLS=false` **only** on trusted internal networks. |

---

## Running without Docker

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install requests
set -a; . ./.env; set +a
python sync.py
```

---

## Security notes

- With impersonation, `AUTH_USER` can read every mailbox, calendar and address book on the server. Treat its password like a root password: use a dedicated account, keep it out of version control (`.env` is in `.gitignore` for that reason), and prefer `AUTH_PASSWORD_FILE` with Docker secrets.
- The container runs as an unprivileged user (UID `10001`) and needs no volumes and no inbound ports.

---

## Contributing

Issues and pull requests are welcome. Please include your Stalwart version, the relevant log lines (`LOG_LEVEL=DEBUG`, with credentials removed), and, for parsing problems, an anonymized example of the `BDAY` line.

## Acknowledgements

Inspired by `mailcow-birthday-sync`. Built for [Stalwart](https://stalw.art) by Stalwart Labs.
