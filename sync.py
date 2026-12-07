#!/usr/bin/env python3
"""
stalwart-birthday-sync
Legge i compleanni (BDAY) dalle rubriche CardDAV di Stalwart e li scrive
come eventi annuali in un calendario CalDAV "Compleanni" per ogni utente.
Equivalente di mailcow-birthday-sync, per Stalwart v1.
"""
import hashlib
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urljoin, urlparse

import requests

# --------------------------------------------------------------------------- config

def env(name, default=None):
    v = os.environ.get(name)
    return v if v not in (None, "") else default

def env_bool(name, default=False):
    v = env(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")

BASE_URL = env("STALWART_URL", "").rstrip("/")
AUTH_USER = env("AUTH_USER")
AUTH_PASSWORD = env("AUTH_PASSWORD")
if not AUTH_PASSWORD and env("AUTH_PASSWORD_FILE"):
    with open(env("AUTH_PASSWORD_FILE")) as fh:
        AUTH_PASSWORD = fh.read().strip()
TARGET_USERS = [u.strip() for u in env("TARGET_USERS", "").split(",") if u.strip()]
EXCLUDE_USERS = {u.strip().lower() for u in env("EXCLUDE_USERS", "").split(",") if u.strip()}

CALENDAR_NAME = env("CALENDAR_NAME", "Compleanni")
CALENDAR_SLUG = env("CALENDAR_SLUG", "birthdays")
CALENDAR_COLOR = env("CALENDAR_COLOR", "#E91E63")
SUMMARY_TEMPLATE = env("SUMMARY_TEMPLATE", "🎂 {name}")
DESCRIPTION_TEMPLATE = env("DESCRIPTION_TEMPLATE", "Anno di nascita: {year}")
REMINDER = env("REMINDER", "")            # es. "PT9H" = alle 9:00 del giorno, "-PT15H" = 9:00 del giorno prima
CREATE_EMPTY = env_bool("CREATE_EMPTY", False)
SYNC_INTERVAL = int(env("SYNC_INTERVAL", "3600"))
RUN_ONCE = env_bool("RUN_ONCE", False)
VERIFY_TLS = env_bool("VERIFY_TLS", True)
DRY_RUN = env_bool("DRY_RUN", False)
TIMEOUT = int(env("HTTP_TIMEOUT", "30"))

UID_PREFIX = "bdaysync-"
HASH_PROP = "X-STALWART-BDAY-HASH"

logging.basicConfig(
    level=env("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-7s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("bdaysync")

NS = {
    "d": "DAV:",
    "cal": "urn:ietf:params:xml:ns:caldav",
    "card": "urn:ietf:params:xml:ns:carddav",
}

# --------------------------------------------------------------------------- vCard parsing

def unfold(text):
    return re.sub(r"\r?\n[ \t]", "", text)

def vcard_props(card):
    """Ritorna lista di (NOME, {param: valore}, valore) per una singola vCard."""
    out = []
    for line in unfold(card).splitlines():
        if ":" not in line:
            continue
        head, value = line.split(":", 1)
        parts = head.split(";")
        name = parts[0].split(".")[-1].upper()   # rimuove eventuale group (item1.BDAY)
        params = {}
        for p in parts[1:]:
            if "=" in p:
                k, v = p.split("=", 1)
                params[k.upper()] = v.strip('"')
            else:
                params[p.upper()] = ""
        out.append((name, params, value))
    return out

def vcard_unescape(v):
    return v.replace("\\n", " ").replace("\\N", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\").strip()

BDAY_PATTERNS = [
    re.compile(r"^(?P<y>\d{4})-?(?P<m>\d{2})-?(?P<d>\d{2})"),   # 19800315, 1980-03-15, 1980-03-15T00:00:00Z
    re.compile(r"^--(?P<m>\d{2})-?(?P<d>\d{2})"),                # --0315, --03-15 (senza anno)
]

def parse_bday(value, params):
    value = value.strip()
    for rx in BDAY_PATTERNS:
        m = rx.match(value)
        if not m:
            continue
        year = int(m.group("y")) if "y" in m.groupdict() and m.group("y") else None
        month, day = int(m.group("m")), int(m.group("d"))
        # Apple usa 1604 come "anno sconosciuto"
        if year is not None and (params.get("X-APPLE-OMIT-YEAR") == str(year) or year < 1800):
            year = None
        try:
            date(year or 2000, month, day)   # 2000 è bisestile -> 29/02 valido
        except ValueError:
            return None
        return year, month, day
    return None

def parse_contact(card):
    props = vcard_props(card)
    get = lambda n: next(((p, v) for (k, p, v) in props if k == n), (None, None))
    _, bday_raw = get("BDAY")
    bday_params, _ = get("BDAY")
    if not bday_raw:
        return None
    bday = parse_bday(bday_raw, bday_params or {})
    if not bday:
        log.debug("BDAY non interpretabile: %r", bday_raw)
        return None
    _, fn = get("FN")
    name = vcard_unescape(fn) if fn else ""
    if not name:
        _, n = get("N")
        if n:
            parts = [vcard_unescape(x) for x in n.split(";")]
            name = " ".join(x for x in (parts[1:2] + parts[0:1]) if x)
    if not name:
        _, org = get("ORG")
        name = vcard_unescape(org.split(";")[0]) if org else "Senza nome"
    _, uid = get("UID")
    return {"name": name, "uid": (uid or "").strip(), "year": bday[0], "month": bday[1], "day": bday[2]}

def split_vcards(data):
    return re.findall(r"BEGIN:VCARD.*?END:VCARD", data, flags=re.S | re.I)

# --------------------------------------------------------------------------- iCalendar

def ical_escape(s):
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")

def fold(line):
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    chunks, cur = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > (75 if not chunks else 74):
            chunks.append(cur.decode("utf-8"))
            cur = b""
        cur += b
    chunks.append(cur.decode("utf-8"))
    return "\r\n ".join(chunks)

def build_event(uid, contact):
    y, m, d = contact["year"], contact["month"], contact["day"]
    start = date(y or 2000, m, d)
    if (m, d) == (2, 29) and y and not _is_leap(y):
        start = date(2000, 2, 29)
    end = start + timedelta(days=1)
    rrule = "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=-1" if (m, d) == (2, 29) else "FREQ=YEARLY"
    summary = SUMMARY_TEMPLATE.format(name=contact["name"], year=y or "")
    body = [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        "DTSTAMP:@@DTSTAMP@@",
        f"DTSTART;VALUE=DATE:{start:%Y%m%d}",
        f"DTEND;VALUE=DATE:{end:%Y%m%d}",
        f"RRULE:{rrule}",
        f"SUMMARY:{ical_escape(summary)}",
    ]
    if y and DESCRIPTION_TEMPLATE:
        body.append(f"DESCRIPTION:{ical_escape(DESCRIPTION_TEMPLATE.format(name=contact['name'], year=y))}")
    body += ["TRANSP:TRANSPARENT", "CLASS:PRIVATE", f"CATEGORIES:{ical_escape(CALENDAR_NAME)}"]
    if REMINDER:
        body += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{ical_escape(summary)}",
                 f"TRIGGER;RELATED=START:{REMINDER}", "END:VALARM"]
    digest = hashlib.sha256("\n".join(body).encode()).hexdigest()[:16]
    body.append(f"{HASH_PROP}:{digest}")
    body.append("END:VEVENT")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//stalwart-birthday-sync//IT", "CALSCALE:GREGORIAN"] + body + ["END:VCALENDAR"]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ics = "\r\n".join(fold(l.replace("@@DTSTAMP@@", stamp)) for l in lines) + "\r\n"
    return ics, digest

def _is_leap(y):
    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)

# --------------------------------------------------------------------------- DAV client

class DavError(Exception):
    pass

class Dav:
    def __init__(self, login, password):
        self.s = requests.Session()
        self.s.auth = (login, password)
        self.s.verify = VERIFY_TLS
        self.s.headers["User-Agent"] = "stalwart-birthday-sync/1.0"

    def req(self, method, url, body=None, depth=None, ok=(200, 201, 204, 207), headers=None):
        h = dict(headers or {})
        if body is not None and "Content-Type" not in h:
            h["Content-Type"] = "application/xml; charset=utf-8"
        if depth is not None:
            h["Depth"] = str(depth)
        r = self.s.request(method, url, data=body.encode("utf-8") if isinstance(body, str) else body,
                           headers=h, timeout=TIMEOUT, allow_redirects=False)
        if r.status_code not in ok:
            raise DavError(f"{method} {url} -> HTTP {r.status_code}: {r.text[:300]}")
        return r

    @staticmethod
    def multistatus(r):
        """[(href, {tag: Element})] con le sole prop in stato 200."""
        root = ET.fromstring(r.content)
        out = []
        for resp in root.findall("d:response", NS):
            href = resp.findtext("d:href", namespaces=NS)
            props = {}
            for ps in resp.findall("d:propstat", NS):
                status = ps.findtext("d:status", default="", namespaces=NS)
                if " 200 " not in status + " ":
                    continue
                prop_el = ps.find("d:prop", NS)
                if prop_el is None:
                    continue
                for prop in prop_el:
                    props[prop.tag] = prop
            out.append((href, props))
        return out


def abs_url(href):
    return urljoin(BASE_URL + "/", href)

def same_path(a, b):
    return urlparse(abs_url(a)).path.rstrip("/") == urlparse(abs_url(b)).path.rstrip("/")

# --------------------------------------------------------------------------- CardDAV

PROPFIND_RT = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:displayname/></d:prop></d:propfind>"""

def card_home(user):
    return f"{BASE_URL}/dav/card/{quote(user, safe='')}/"

def cal_home(user):
    return f"{BASE_URL}/dav/cal/{quote(user, safe='')}/"

def list_addressbooks(dav, user):
    home = card_home(user)
    r = dav.req("PROPFIND", home, PROPFIND_RT, depth=1)
    books = []
    for href, props in Dav.multistatus(r):
        rt = props.get("{DAV:}resourcetype")
        if rt is not None and rt.find("card:addressbook", NS) is not None:
            books.append(href)
    return books

def fetch_contacts(dav, book_href):
    url = abs_url(book_href)
    q = """<?xml version="1.0" encoding="utf-8"?>
<card:addressbook-query xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">
  <d:prop><d:getetag/><card:address-data/></d:prop>
</card:addressbook-query>"""
    cards = []
    try:
        r = dav.req("REPORT", url, q, depth=1)
        for href, props in Dav.multistatus(r):
            ad = props.get("{urn:ietf:params:xml:ns:carddav}address-data")
            if ad is not None and ad.text:
                cards.append((href, ad.text))
    except DavError as e:
        log.debug("REPORT fallito (%s), uso PROPFIND+GET", e)
        r = dav.req("PROPFIND", url, PROPFIND_RT, depth=1)
        for href, _ in Dav.multistatus(r):
            if same_path(href, book_href):
                continue
            g = dav.req("GET", abs_url(href), ok=(200,))
            cards.append((href, g.text))
    return cards

def collect_birthdays(dav, user):
    birthdays = {}
    for book in list_addressbooks(dav, user):
        for href, data in fetch_contacts(dav, book):
            for card in split_vcards(data):
                c = parse_contact(card)
                if not c:
                    continue
                key = c["uid"] or href
                uid = UID_PREFIX + hashlib.sha1(f"{book}|{key}".encode()).hexdigest()[:24]
                birthdays[uid] = c
    return birthdays

# --------------------------------------------------------------------------- CalDAV

def find_calendar(dav, user):
    home = cal_home(user)
    r = dav.req("PROPFIND", home, PROPFIND_RT, depth=1)
    slug_href = None
    for href, props in Dav.multistatus(r):
        rt = props.get("{DAV:}resourcetype")
        if rt is None or rt.find("cal:calendar", NS) is None:
            continue
        dn = props.get("{DAV:}displayname")
        if dn is not None and (dn.text or "").strip() == CALENDAR_NAME:
            return href
        if href.rstrip("/").split("/")[-1] == CALENDAR_SLUG:
            slug_href = href
    return slug_href

def create_calendar(dav, user):
    url = f"{cal_home(user)}{quote(CALENDAR_SLUG)}/"
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<cal:mkcalendar xmlns:d="DAV:" xmlns:cal="urn:ietf:params:xml:ns:caldav">
  <d:set><d:prop><d:displayname>{CALENDAR_NAME}</d:displayname></d:prop></d:set>
</cal:mkcalendar>"""
    dav.req("MKCALENDAR", url, body, ok=(201,))
    if CALENDAR_COLOR:
        color = f"""<?xml version="1.0" encoding="utf-8"?>
<d:propertyupdate xmlns:d="DAV:" xmlns:a="http://apple.com/ns/ical/">
  <d:set><d:prop><a:calendar-color>{CALENDAR_COLOR}</a:calendar-color></d:prop></d:set>
</d:propertyupdate>"""
        try:
            dav.req("PROPPATCH", url, color)
        except DavError as e:
            log.debug("colore non impostato: %s", e)
    return urlparse(url).path

def existing_events(dav, cal_href):
    q = """<?xml version="1.0" encoding="utf-8"?>
<cal:calendar-query xmlns:d="DAV:" xmlns:cal="urn:ietf:params:xml:ns:caldav">
  <d:prop><d:getetag/><cal:calendar-data/></d:prop>
  <cal:filter><cal:comp-filter name="VCALENDAR"><cal:comp-filter name="VEVENT"/></cal:comp-filter></cal:filter>
</cal:calendar-query>"""
    r = dav.req("REPORT", abs_url(cal_href), q, depth=1)
    events = {}
    for href, props in Dav.multistatus(r):
        cd = props.get("{urn:ietf:params:xml:ns:caldav}calendar-data")
        if cd is None or not cd.text:
            continue
        text = unfold(cd.text)
        m = re.search(r"^UID:(.+)$", text, re.M)
        if not m or not m.group(1).strip().startswith(UID_PREFIX):
            continue   # eventi non nostri: non li tocchiamo
        h = re.search(rf"^{HASH_PROP}:(\S+)", text, re.M)
        events[m.group(1).strip()] = {"href": href, "hash": h.group(1) if h else None}
    return events

# --------------------------------------------------------------------------- sync

def login_for(user):
    if not AUTH_USER or user.lower() == AUTH_USER.lower():
        return user
    return f"{user}%{AUTH_USER}"      # master-user sign-in (permesso "impersonate")

def sync_user(user):
    dav = Dav(login_for(user), AUTH_PASSWORD)
    birthdays = collect_birthdays(dav, user)
    cal = find_calendar(dav, user)
    if not cal:
        if not birthdays and not CREATE_EMPTY:
            log.info("[%s] nessun compleanno in rubrica, calendario non creato", user)
            return
        if DRY_RUN:
            log.info("[%s] DRY_RUN: creerei il calendario '%s'", user, CALENDAR_NAME)
            existing = {}
        else:
            cal = create_calendar(dav, user)
            log.info("[%s] creato calendario '%s' (%s)", user, CALENDAR_NAME, cal)
            existing = {}
    else:
        existing = existing_events(dav, cal)

    added = updated = deleted = 0
    for uid, contact in birthdays.items():
        ics, digest = build_event(uid, contact)
        cur = existing.get(uid)
        if cur and cur["hash"] == digest:
            continue
        url = abs_url(cur["href"]) if cur else urljoin(abs_url(cal) if cal else "", f"{uid}.ics")
        if not DRY_RUN:
            dav.req("PUT", url, ics.encode("utf-8"), ok=(200, 201, 204),
                    headers={"Content-Type": "text/calendar; charset=utf-8"})
        if cur:
            updated += 1
        else:
            added += 1
        log.debug("[%s] %s %s (%02d/%02d)", user, "aggiornato" if cur else "aggiunto",
                  contact["name"], contact["day"], contact["month"])

    for uid, ev in existing.items():
        if uid not in birthdays:
            if not DRY_RUN:
                dav.req("DELETE", abs_url(ev["href"]), ok=(200, 204, 404))
            deleted += 1

    log.info("[%s] compleanni: %d | aggiunti %d, aggiornati %d, rimossi %d%s",
             user, len(birthdays), added, updated, deleted, " (DRY_RUN)" if DRY_RUN else "")

def list_all_users():
    """Elenca gli account User via API di gestione JMAP (x:Account/query + get)."""
    s = requests.Session()
    s.auth = (AUTH_USER, AUTH_PASSWORD)
    s.verify = VERIFY_TLS
    sess = s.get(f"{BASE_URL}/jmap/session", timeout=TIMEOUT)
    sess.raise_for_status()
    sess = sess.json()
    api = sess.get("apiUrl") or f"{BASE_URL}/jmap/"
    if api.startswith("/"):
        api = BASE_URL + api
    acct = sess.get("primaryAccounts", {}).get("urn:stalwart:jmap") \
        or next(iter(sess.get("primaryAccounts", {}).values()), None)
    users, position = [], 0
    while True:
        query = {"filter": {}, "position": position, "limit": 500}
        if acct:
            query["accountId"] = acct
        get_args = {"#ids": {"resultOf": "q", "name": "x:Account/query", "path": "/ids"}}
        if acct:
            get_args["accountId"] = acct
        body = {
            "using": ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"],
            "methodCalls": [["x:Account/query", query, "q"], ["x:Account/get", get_args, "g"]],
        }
        r = s.post(api, json=body, timeout=TIMEOUT)
        r.raise_for_status()
        resp = {c: (n, a) for n, a, c in r.json()["methodResponses"]}
        for c in ("q", "g"):
            if resp[c][0] == "error":
                raise RuntimeError(f"JMAP {c}: {resp[c][1]}")
        ids = resp["q"][1].get("ids", [])
        for obj in resp["g"][1].get("list", []):
            if obj.get("@type", "User") == "User" and obj.get("emailAddress"):
                users.append(obj["emailAddress"])
        position += len(ids)
        total = resp["q"][1].get("total")
        if not ids or (total is not None and position >= total) or len(ids) < 500:
            break
    return users

def run_once():
    users = TARGET_USERS or list_all_users()
    users = [u for u in users if u.lower() not in EXCLUDE_USERS]
    log.info("sincronizzo %d utenti", len(users))
    errors = 0
    for u in users:
        try:
            sync_user(u)
        except Exception as e:   # un utente in errore non blocca gli altri
            errors += 1
            log.error("[%s] errore: %s", u, e)
    return errors

def main():
    if not BASE_URL or not AUTH_PASSWORD or not (AUTH_USER or TARGET_USERS):
        log.error("Configura almeno STALWART_URL, AUTH_PASSWORD e AUTH_USER (o TARGET_USERS)")
        sys.exit(2)
    while True:
        try:
            errors = run_once()
        except Exception as e:
            log.error("sync fallito: %s", e)
            errors = 1
        if RUN_ONCE:
            sys.exit(1 if errors else 0)
        time.sleep(SYNC_INTERVAL)

if __name__ == "__main__":
    main()
