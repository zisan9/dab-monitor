"""DAB-Lejerbo vacant home monitor.

Checks three public sources on dab-lejerbo.dk, keeps the homes that fall in the
configured area and rent limit, and sends a Telegram message for each one it
has not seen before. Standard library only.

    python monitor.py               full check of every source
    python monitor.py --fast        quick check of the first-come sources (office hours only)
    python monitor.py --status      send the summary message now
    python monitor.py --dry-run     print matches, send nothing, save nothing
    python monitor.py --test-message  send a test message to Telegram
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = "https://dab-lejerbo.dk"
USER_AGENT = "Mozilla/5.0 (compatible; vacant-home-monitor)"

# The member-portal API returns the site's 404 page unless this header is sent.
# 3500 is the value used by the "Ledige boliger" web component.
LEDIGE_MODULE = "3500"
LEDIGE_URL = f"{BASE}/api/memberportal/availabletenancies/getAllAvailableTenancies"
LEDIGE_PAGE = f"{BASE}/boligsoegende/ledige-boliger/"
TIME_LIMITED_PATH = "/boligsoegende/tidsbegraensede-boliger/"
TIME_LIMITED_FORM = f"{BASE}{TIME_LIMITED_PATH}blanket-til-tidsbegraenset-bolig/"
PAGE_CONTENT_URL = f"{BASE}/api/PageContent/GetPageContent"
SITEMAP_URL = f"{BASE}/api/Sitemap/GetXmlSitemap"
NEW_BUILD_PREFIX = f"{BASE}/boligsoegende/her-bygger-vi-nyt/"
LLMS_PAGE_URL = f"{BASE}/api/llms/page-content"

SOURCE_LABELS = {
    "ledige": "Ledige boliger",
    "time_limited": "Time-limited home",
    "new_builds": "New-build project",
    "kab": "KAB time-limited home",
    "vibo": "VIBO time-limited home",
}
SOURCE_PLURALS = {
    "ledige": "vacant homes",
    "time_limited": "time-limited homes",
    "new_builds": "new-build projects",
    "kab": "KAB time-limited homes",
    "vibo": "VIBO time-limited homes",
}
KAB_PAGE = "https://www.kab-bolig.dk/ledige-boliger"
VIBO_PAGE = "https://vibo.dk/boligsoegende/ledige-boliger/"
LIST_LABELS = {"time_limited": "All time-limited homes", "kab": "All KAB listings", "vibo": "All VIBO listings"}
BATCH_FOOTERS = {
    "time_limited": f"First come, first served. Apply: {TIME_LIMITED_FORM}\nListings: {BASE}{TIME_LIMITED_PATH}",
    "kab": f"Apply free by email (address on each line). Listings: {KAB_PAGE}",
    "vibo": f"First come, first served. Apply free by email; mark it with the Bolignummer. Listings: {VIBO_PAGE}",
}
LEDIGE_NOTE = ("Apply on the listing page. Not verified: DAB-Lejerbo may require a paid "
               "waiting-list membership for these homes.")
MESSAGE_LIMIT = 3500  # Telegram allows 4096 characters


# ---------------------------------------------------------------- HTTP

def http(url: str, *, data: dict | None = None, headers: dict | None = None,
         timeout: int = 60, tries: int = 3) -> bytes:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*"}
    hdrs.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    last: Exception | None = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data=body, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            if attempt < tries - 1:
                time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"request failed: {url}: {last}")


def api_json(url: str, **kw) -> dict:
    raw = http(url, **kw)
    try:
        payload = json.loads(raw)
    except ValueError:
        raise RuntimeError(f"expected JSON from {url}, got {raw[:80]!r}")
    if not isinstance(payload, dict) or not payload.get("succeeded"):
        raise RuntimeError(f"API reported failure for {url}")
    return payload["data"]


# ---------------------------------------------------------------- zones

class Zones:
    """Postcode table with three tiers: core (zones 1-2), extended (adjacent zones)
    and wide (the rest of Greater Copenhagen, applied only to the sources listed
    in wide_sources)."""

    def __init__(self, table: list[dict], extra: list[int], include_extended: bool,
                 include_wide: bool = False, wide_sources=("time_limited",)):
        self.table = table
        self.extra = {int(p) for p in extra}
        self.include_extended = include_extended
        self.include_wide = include_wide
        self.wide_sources = set(wide_sources)

    def _enabled(self, row: dict, source: str | None) -> bool:
        if row["tier"] == "extended":
            return self.include_extended
        if row["tier"] == "wide":
            return self.include_wide and (source is None or source in self.wide_sources)
        return True

    def lookup(self, postcode, source: str | None = None) -> dict | None:
        """Return the zone entry if the postcode is inside the area watched for this source."""
        try:
            pc = int(str(postcode).strip())
        except (TypeError, ValueError):
            return None
        if pc in self.extra:
            return {"tier": "core", "zones": "custom", "area": "", "border": False}
        for row in self.table:  # first match wins, so narrow rows come before wide ranges
            if row["from"] <= pc <= row["to"]:
                return row if self._enabled(row, source) else None
        return None

    def postcodes(self, wide: bool = False) -> set[int]:
        out: set[int] = set()
        for row in reversed(self.table):  # reversed so that earlier rows win, as in lookup
            codes = range(row["from"], row["to"] + 1)
            if row["tier"] == "wide":
                keep = wide and self.include_wide
            else:
                keep = self._enabled(row, None)
            if keep:
                out.update(codes)
            else:
                out.difference_update(codes)
        return out | self.extra

    def describe(self) -> str:
        text = "zones 1-2" + (" plus adjacent zones" if self.include_extended else " only")
        wide = [SOURCE_PLURALS[s] for s in SOURCE_PLURALS if s in self.wide_sources]
        if self.include_wide and wide:
            text += "; all of Greater Copenhagen for " + " and ".join(wide)
        return text


def tier_label(zone: dict) -> str:
    if zone["tier"] == "core":
        return f"zone 1-2 (zones {zone['zones']})"
    if zone["tier"] == "extended":
        return f"adjacent zone (zones {zone['zones']})"
    return f"wider area, {zone['area']}"


def load_config(path: Path) -> tuple[dict, Zones]:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    zones_path = path.parent / cfg.get("zones_file", "zones.json")
    table = json.loads(zones_path.read_text(encoding="utf-8"))["postcodes"]
    zones = Zones(table, cfg.get("extra_postcodes", []), cfg.get("include_extended", True),
                  cfg.get("include_wide", False), cfg.get("wide_sources", ["time_limited"]))
    return cfg, zones


# ---------------------------------------------------------------- time

def copenhagen_now(utc: dt.datetime | None = None) -> dt.datetime:
    """Danish local time, computed without a timezone database (EU summer-time rule)."""
    utc = utc or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

    def last_sunday(month: int) -> dt.datetime:
        d = dt.datetime(utc.year, month, 31, 1)
        return d - dt.timedelta(days=(d.weekday() + 1) % 7)

    summer = last_sunday(3) <= utc < last_sunday(10)
    return utc + dt.timedelta(hours=2 if summer else 1)


def in_office_hours(cfg: dict, now: dt.datetime) -> bool:
    """Time-limited homes are only posted while the office is open."""
    oh = cfg.get("office_hours", {})
    if now.weekday() not in oh.get("weekdays", [0, 1, 2, 3, 4]):
        return False
    return oh.get("start", "07:30") <= now.strftime("%H:%M") < oh.get("end", "17:30")


# ---------------------------------------------------------------- sources

def fetch_ledige() -> list[dict]:
    homes, page, size = [], 1, 500
    while True:
        data = api_json(LEDIGE_URL, headers={"Module-Enum": LEDIGE_MODULE}, data={
            "selectedNumberOfRooms": 0, "selectedMinimumSize": 0, "selectedMaxRent": 0,
            "selectedMainRegion": "", "selectedRegion": "",
            "fallbackDescriptionToDepartmentDescription": False,
            "pageNumber": page, "pageSize": size, "sortBy": "moveInDate",
            "selectedApartmentTypeGroupIds": [], "selectedTenancyTypeGroupIds": [],
        })
        try:
            batch = data["data"]["availableTenancies"]
            total = int(data["totalRecords"])
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("Ledige boliger: response has an unexpected shape")
        if not isinstance(batch, list):
            raise RuntimeError("Ledige boliger: response has an unexpected shape")
        homes.extend(parse_ledige(t) for t in batch)
        if len(homes) >= total or not batch or page >= 20:
            return homes
        page += 1


def parse_ledige(t: dict) -> dict:
    addr = t.get("address") or {}
    key = f"{t['companyId']}_{t['departmentId']}_{t['tenancyId']}"
    kind = ", ".join(x for x in (t.get("tenancyType"), t.get("apartmentType")) if x)
    return {
        "source": "ledige",
        "key": key,
        "title": " ".join(x for x in (addr.get("street"), addr.get("location")) if x),
        "postcode": addr.get("zipCode"),
        "city": addr.get("city") or "",
        "rent": t.get("rentNet"),
        "deposit": t.get("deposit"),
        "rooms": t.get("rooms"),
        "sqm": t.get("sqm"),
        "kind": kind,
        "available": t.get("rentalNote") or "",
        "move_in": move_in_date(t.get("rentalNote") or ""),
        "estate": t.get("departmentName") or "",
        "details": "",
        "link": f"{LEDIGE_PAGE}?ten={key}",
        "apply_note": LEDIGE_NOTE,
    }


def fetch_time_limited() -> list[dict]:
    url = PAGE_CONTENT_URL + "?" + urllib.parse.urlencode({"pageUrl": TIME_LIMITED_PATH, "query": ""})
    data = api_json(url)
    content = data.get("htmlContent") if isinstance(data, dict) else None
    if not content:
        raise RuntimeError("Time-limited homes: page content missing")
    homes = parse_time_limited(content)
    if not homes:
        raise RuntimeError("Time-limited homes: no listings could be read from the page")
    return homes


_POSTCODE_LINE = re.compile(r"(?:^|\s)(\d{4})\s+([A-ZÆØÅ][^\d\n]*)$")
_POSTCODE_TAIL = re.compile(r"[,\s]*(?:postnummer og by\s*)?\b\d{4}\s+[A-ZÆØÅ][^\d\n]*$", re.I)
_RENT = re.compile(r"husleje[^\d\n]*([\d.]+(?:,\d+)?)", re.I)
_DEPOSIT = re.compile(r"indskud[^\d\n]*([\d.]+(?:,\d+)?)", re.I)
_PERIOD = re.compile(r"(?:udlejnings)?periode:?\s*(.*)", re.I)
_LINK = re.compile(r"<a\b[^>]*\bhref=[\"']([^\"']+)[\"']", re.I)
_MONTHS = ["jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]
_DATE_NUM = re.compile(r"(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{4}|\d{2})(?!\d)")
_DATE_NAME = re.compile(r"(\d{1,2})\.?\s*(" + "|".join(_MONTHS) + r")[a-zæøå]*\.?\s*(\d{4}|\d{2})(?!\d)", re.I)


_NOW_WORDS = re.compile(r"hurtigst muligt|snarest|straks|omgående|\bnu\b", re.I)


def _dates(text: str) -> list[tuple[int, dt.date | None]]:
    """Every full date written in the text, as (position, date), in reading order."""
    found = [(m.start(), m.group(1), m.group(2), m.group(3)) for m in _DATE_NUM.finditer(text or "")]
    found += [(m.start(), m.group(1), str(_MONTHS.index(m.group(2).lower()) + 1), m.group(3))
              for m in _DATE_NAME.finditer(text or "")]
    out = []
    for pos, day, month, year in sorted(found):
        try:
            out.append((pos, dt.date(int(year) + (2000 if len(year) == 2 else 0), int(month), int(day))))
        except ValueError:
            out.append((pos, None))
    return out


def end_date(period: str) -> dt.date | None:
    """Last date written in a rental period such as '1. okt. 26 - 15. juni 27' or 'nu - 31.08.2027'."""
    found = _dates(period)
    return found[-1][1] if found else None


def move_in_date(text: str):
    """When you can move in: a date, "now" ('hurtigst muligt', 'nu', 'straks' ...), or None if not stated.
    Takes whichever comes first in the text, so 'nu - 31.08.2027' is "now"."""
    first = _dates(text)[:1]
    now = _NOW_WORDS.search(text or "")
    if now and (not first or now.start() < first[0][0]):
        return "now"
    return first[0][1] if first else None


def urgent(home: dict, cfg: dict) -> bool:
    """Deadline mode: you can move in before cfg['move_in_deadline'] (as soon as possible or no date stated counts)."""
    deadline = cfg.get("move_in_deadline")
    if not deadline:
        return False
    when = home.get("move_in")
    return when is None or when == "now" or when < dt.date.fromisoformat(deadline)


def move_in_text(home: dict) -> str:
    when = home.get("move_in")
    if when == "now":
        return "as soon as possible"
    if when is None:
        return "not stated, ask"
    return f"{when.day}.{when.month}.{when.year}"


_STUDENT_ONLY = re.compile(r"studiedokumentation|studiebolig|ungdomsbolig|kun for studerende"
                           r"|skal være studerende|skal være under uddannelse", re.I)


def is_student_only(text: str) -> bool:
    return bool(_STUDENT_ONLY.search(text or ""))


def danish_number(text: str) -> float | None:
    try:
        return float(text.strip(".").replace(".", "").replace(",", "."))
    except ValueError:
        return None


def html_to_lines(fragment: str) -> list[str]:
    text = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ")
    return [re.sub(r"\s+", " ", ln).strip() for ln in text.split("\n") if ln.strip()]


def split_homes(lines: list[str]) -> list[list[str]]:
    """A paragraph sometimes holds several homes. Each home ends with its rental-period line."""
    chunks, cur, i = [], [], 0
    while i < len(lines):
        cur.append(lines[i])
        pm = _PERIOD.search(lines[i])
        if pm:
            if not re.search(r"\d", pm.group(1)) and i + 1 < len(lines):  # dates on the next line
                i += 1
                cur.append(lines[i])
            chunks.append(cur)
            cur = []
        i += 1
    if cur:
        chunks.append(cur)
    homes: list[list[str]] = []
    for chunk in chunks:
        if homes and not _RENT.search("\n".join(chunk)):
            homes[-1].extend(chunk)  # trailing note or link: belongs to the home before it
        else:
            homes.append(chunk)
    return homes


def parse_time_limited(content: str) -> list[dict]:
    """The page is hand-written: an <h3> per estate, then <p> blocks holding one or more homes."""
    homes, estate, seen = [], "", set()
    estate_links: dict[str, str] = {}  # the "Læs mere" link under each estate heading
    for m in re.finditer(r"<(h[2-4]|p)\b[^>]*>(.*?)</\1>", content, flags=re.S | re.I):
        tag, lines = m.group(1).lower(), html_to_lines(m.group(2))
        if not lines:
            continue
        if tag != "p":
            estate = " ".join(lines)
            continue
        link = _LINK.search(m.group(2))
        if link and estate:
            href = html.unescape(link.group(1))
            estate_links.setdefault(estate, urllib.parse.urljoin(BASE, href))
        postcode = city = None  # a home without its own postcode line takes the one above it
        for chunk in split_homes(lines):
            for ln in chunk:
                pm = _POSTCODE_LINE.search(ln)
                if pm and 1000 <= int(pm.group(1)) <= 9999:
                    postcode, city = pm.group(1), pm.group(2).strip(" .")
                    break
            if not postcode:
                continue
            text = "\n".join(chunk)
            rent_m, dep_m = _RENT.search(text), _DEPOSIT.search(text)
            norm = re.sub(r"\W+", "", (estate + text).lower())
            key = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]
            if key in seen:
                continue
            seen.add(key)
            period = ""
            for i, ln in enumerate(chunk):
                pm = _PERIOD.search(ln)
                if pm:
                    period = pm.group(1)
                    if not re.search(r"\d", period) and i + 1 < len(chunk):
                        period = (period + " " + chunk[i + 1]).strip()
                    break
            homes.append({
                "source": "time_limited",
                "key": key,
                "title": _POSTCODE_TAIL.sub("", chunk[0]).strip(" ,") or estate,
                "postcode": postcode,
                "city": city,
                "rent": danish_number(rent_m.group(1)) if rent_m else None,
                "deposit": danish_number(dep_m.group(1)) if dep_m else None,
                "rooms": None, "sqm": None, "kind": "", "available": "",
                "period": period.strip(" ."),
                "ends": end_date(period),
                "move_in": move_in_date(period) if len(_dates(period)) != 1 or _NOW_WORDS.search(period) else None,
                "flexible": bool(re.search(r"fleksib", text, re.I)),
                "student_only": is_student_only(text),
                "first_come": True,
                "allocation": "First come, first served.",
                "apply": TIME_LIMITED_FORM,
                "estate": estate,
                "details": text,
                "link": BASE + TIME_LIMITED_PATH,
            })
    for home in homes:
        home["estate_link"] = estate_links.get(home["estate"], "")
    return homes


def fetch_new_builds() -> list[dict]:
    xml = http(SITEMAP_URL).decode("utf-8", "replace")
    urls = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml)
    if not urls:
        raise RuntimeError("New builds: sitemap is empty or unreadable")
    out = []
    for u in sorted(set(urls)):
        if u.startswith(NEW_BUILD_PREFIX) and u.rstrip("/") != NEW_BUILD_PREFIX.rstrip("/"):
            out.append({"source": "new_builds", "key": u, "link": u})
    return out


def new_build_title(url: str) -> str:
    path = urllib.parse.urlparse(url).path
    try:
        text = http(LLMS_PAGE_URL + "?" + urllib.parse.urlencode({"path": path}), tries=1).decode("utf-8", "replace")
        m = re.search(r"^#\s+(.+)$", text, flags=re.M)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return path.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").capitalize()


FETCHERS = {"ledige": fetch_ledige, "time_limited": fetch_time_limited, "new_builds": fetch_new_builds}


def all_fetchers() -> dict:
    """DAB-Lejerbo sources plus the other housing organisations (extra_sources.py)."""
    import extra_sources  # imported here: extra_sources imports this module
    return {**FETCHERS, **extra_sources.FETCHERS}


# ---------------------------------------------------------------- filter / format

def match(home: dict, cfg: dict, zones: Zones) -> dict | None:
    """Return the zone entry when the home is in the area and within the rent cap."""
    zone = zones.lookup(home.get("postcode"), home.get("source"))
    if zone is None:
        return None
    rent = home.get("rent")
    if rent is not None and rent > cfg["max_rent"]:
        return None
    if not eligible(home, cfg):
        return None
    return zone


def eligible(home: dict, cfg: dict) -> bool:
    """Rules other than area and rent: the tenancy lasts long enough, you can apply for free,
    and it is not student-only (when skip_student_only is on)."""
    if ends_too_soon(home, cfg):
        return False
    if home.get("free_to_apply") is False:
        return False
    if cfg.get("skip_student_only", True) and home.get("student_only"):
        return False
    return True


def ends_too_soon(home: dict, cfg: dict) -> bool:
    """Time-limited homes (any source): the tenancy ends before cfg['time_limited_min_end'].
    A home whose end date could not be read is kept."""
    limit, ends = cfg.get("time_limited_min_end"), home.get("ends")
    if not limit or ends is None:
        return False
    return ends < dt.date.fromisoformat(limit)


def near_miss(home: dict, cfg: dict, zones: Zones) -> bool:
    """In the area, but a little over the rent cap. Reported in the daily summary only."""
    rent, top = home.get("rent"), cfg.get("near_miss_rent", 0)
    if rent is None or not cfg["max_rent"] < rent <= top or not eligible(home, cfg):
        return False
    return zones.lookup(home.get("postcode"), home.get("source")) is not None


def rank(home: dict, cfg: dict) -> tuple:
    """Sort order for lists: can move in before the deadline first, then cheapest."""
    return (not urgent(home, cfg), home.get("rent") is None, home.get("rent") or 0)


def map_link(home: dict) -> str:
    query = f"{home['title']}, {home['postcode']} {home['city']}, Denmark"
    return "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(query)


def anchor(url: str, text: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{html.escape(text)}</a>'


def kr(value) -> str:
    return f"{value:,.0f}".replace(",", ".") + " kr"


def deadline_banner(cfg: dict) -> str:
    d = dt.date.fromisoformat(cfg["move_in_deadline"])
    return f"🚨 <b>CAN MOVE IN BEFORE {d.day} {d:%b}</b>".replace(f"{d:%b}", f"{d:%b}".upper())


def format_home(home: dict, zone: dict, cfg: dict) -> str:
    e = html.escape
    first_come = home.get("first_come", home["source"] == "time_limited")
    icon = "⚡" if first_come else "🏠"
    lines = [deadline_banner(cfg)] if urgent(home, cfg) else []
    lines += [f"{icon} <b>{e(SOURCE_LABELS[home['source']])}</b>",
              f"<b>{e(home['title'])}</b>, {e(str(home['postcode']))} {e(home['city'])}"]
    zline = "Area: " + tier_label(zone)
    if zone.get("border"):
        zline += " — postcode crosses a zone border, check the address"
    lines.append(e(zline))
    rent = home.get("rent")
    if rent is None:
        lines.append("Rent: could not be read, check the listing")
    else:
        note = f" (above {kr(cfg['preferred_rent'])})" if rent > cfg.get("preferred_rent", rent) else ""
        lines.append(f"Rent: {kr(rent)}/month{note}")
    if home.get("deposit") is not None:
        lines.append(f"Deposit: {kr(home['deposit'])}")
    if cfg.get("move_in_deadline") or home.get("move_in") is not None:
        lines.append(e("Move-in: " + move_in_text(home)))
    if not first_come:
        facts = []
        if home.get("rooms"):
            facts.append(f"{home['rooms']} rooms")
        if home.get("sqm"):
            facts.append(f"{home['sqm']:g} m²")
        if home.get("kind"):
            facts.append(home["kind"])
        if facts:
            lines.append(e(", ".join(facts)))
        if home.get("available"):
            lines.append(e(f"Status: {home['available']}"))
        if home.get("estate"):
            lines.append(e(f"Estate: {home['estate']}"))
        lines.append(anchor(map_link(home), "Map"))
        lines.append("Listing: " + home["link"])
        if home.get("apply_note"):
            lines.append(e(home["apply_note"]))
        return "\n".join(lines)

    if home.get("period"):
        lines.append(e(f"Period: {home['period']}"))
    elif home.get("ends") is None:
        lines.append("Period: could not be read, check the listing")
    if home.get("estate"):
        lines.append(e(f"Estate: {home['estate']}"))
    if home.get("flexible"):
        lines.append("Let by flexible rules (job, study or similar criteria apply)")
    if home.get("requirements"):
        lines.append("⚠️ " + e(home["requirements"]))
    lines.append("<i>" + e(home["details"][:1200]) + "</i>")
    lines.append(f"<b>{e(home.get('allocation') or 'Apply directly.')}</b> Apply now (free):")
    apply = home.get("apply") or ""
    if apply.startswith("mailto:"):
        # Telegram turns a bare address into a tap-to-mail link; a mailto anchor could be rejected.
        lines.append("✉️ " + e(apply[len("mailto:"):]))
        if home.get("apply_subject"):
            lines.append(e(f"Subject: {home['apply_subject']}"))
    elif apply:
        lines.append(apply)
    if home.get("apply_note"):
        lines.append(e(home["apply_note"]))
    if home.get("estate_link"):
        lines.append("Estate page and photos: " + home["estate_link"])
    lines.append(anchor(map_link(home), "Map") + " · " + anchor(home["link"], LIST_LABELS.get(
        home["source"], "All listings")))
    return "\n".join(lines)


def short_line(home: dict, cfg: dict | None = None) -> str:
    """One list line. The address opens the home's own page where there is one."""
    rent = kr(home["rent"]) if home.get("rent") is not None else "rent ?"
    address = f"{home['title']}, {home['postcode']} {home['city']}"
    page = home.get("estate_link") or (home["link"] if home["source"] == "ledige" else "")
    bits = [rent]
    if home.get("rooms"):
        bits.append(f"{home['rooms']} rooms")
    if home.get("period"):
        bits.append(home["period"])
    if home.get("move_in") is not None:
        bits.append("move in " + move_in_text(home))
    if (home.get("apply") or "").startswith("mailto:"):
        bits.append("✉️ " + home["apply"][len("mailto:"):])
    line = ("• 🚨 " if cfg and urgent(home, cfg) else "• ") + (anchor(page, address) if page else html.escape(address))
    return line + html.escape(" — " + " — ".join(bits))


def chunk_lines(header: str, entries: list[tuple[str, str]], footer: str = "") -> list[tuple[str, list[str]]]:
    """Pack (key, line) entries into as few messages as fit. Returns (text, keys) per message."""
    out, keys, body = [], [], []
    for key, line in entries:
        if body and len(header) + len(footer) + sum(len(x) + 1 for x in body) + len(line) > MESSAGE_LIMIT:
            out.append(("\n".join([header, *body, footer]).strip(), keys))
            keys, body = [], []
        keys.append(key)
        body.append(line)
    if body:
        out.append(("\n".join([header, *body, footer]).strip(), keys))
    return out


def format_batch(source: str, new: list[tuple[dict, dict]], cfg: dict | None = None) -> list[tuple[str, list[str]]]:
    """Many new homes at once (first run, or a wider area) are sent as lists, not one by one."""
    cfg = cfg or {}
    new = sorted(new, key=lambda hz: rank(hz[0], cfg))
    n_urgent = sum(urgent(h, cfg) for h, _ in new)
    header = f"🏠 <b>{len(new)} new {SOURCE_PLURALS[source]} in your area and budget</b>"
    if n_urgent:
        header += f"\n🚨 {n_urgent} can be moved into before the deadline (listed first)"
    footer = "\n" + BATCH_FOOTERS.get(source, LEDIGE_PAGE)
    return chunk_lines(header, [(h["key"], short_line(h, cfg)) for h, _ in new], footer)


def format_summary(cfg: dict, zones: Zones, now: dt.datetime, report: dict) -> str:
    lines = [f"📊 <b>Daily summary, {now.day} {now:%B}</b>",
             "The monitor is running. You only get other messages when a new home matches.",
             f"Watching {html.escape(zones.describe())}, rent up to {kr(cfg['max_rent'])}.", ""]
    for source, info in report.items():
        label = SOURCE_PLURALS[source][:1].upper() + SOURCE_PLURALS[source][1:]
        if info.get("error"):
            lines.append(f"• {label}: check FAILED")
        elif source == "new_builds":
            lines.append(f"• {label}: {info['listed']} tracked")
        else:
            lines.append(f"• {label}: {info['listed']} listed, {len(info['matches'])} match")
    for title, field, cap in (("Open right now", "matches", 10),
                              (f"Just over budget (up to {kr(cfg.get('near_miss_rent', 0))})", "near", 5)):
        homes = [h for info in report.values() for h in info.get(field, [])]
        if not homes:
            continue
        homes.sort(key=lambda h: rank(h, cfg))
        lines += ["", f"<b>{title}</b>"]
        shown = 0
        for home in homes[:cap]:  # whole lines only: a cut-off link would make Telegram reject the message
            line = short_line(home, cfg)
            if sum(len(x) + 1 for x in lines) + len(line) > MESSAGE_LIMIT:
                break
            lines.append(line)
            shown += 1
        if len(homes) > shown:
            lines.append(f"…and {len(homes) - shown} more")
    return "\n".join(lines)


# ---------------------------------------------------------------- Telegram

def telegram_send(text: str) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")
    try:
        raw = http(f"https://api.telegram.org/bot{token}/sendMessage", timeout=30, data={
            "chat_id": chat, "text": text[:4000], "parse_mode": "HTML",
            "disable_web_page_preview": True})
    except RuntimeError:
        # Never let the token (part of the URL) reach the logs.
        raise RuntimeError("Telegram request failed") from None
    if not json.loads(raw).get("ok"):
        raise RuntimeError("Telegram rejected the message")


# ---------------------------------------------------------------- state

def load_state(path: Path) -> dict:
    state = {"initialized": False, "seen": {}, "failures": {}, "broken_alerted": {},
             "heartbeat": "", "daily": ""}
    if path.exists():
        state.update(json.loads(path.read_text(encoding="utf-8")))
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- main run

def run(cfg: dict, zones: Zones, state: dict, *, dry_run: bool, send=telegram_send,
        fetchers: dict | None = None, log=print, fast: bool = False, force_summary: bool = False,
        now: dt.datetime | None = None) -> bool:
    """One check. Returns True when every checked source worked and all alerts were sent.

    fast=True checks only cfg["fast_sources"], and only for news: it does not count
    failures and sends no summaries. The full check does those.
    """
    fetchers = fetchers or all_fetchers()
    now = now or copenhagen_now()
    today = now.date().isoformat()
    first_run = not state["initialized"]
    if fast:
        if first_run:
            return True  # the first full check sets the baseline
        wanted = set(cfg.get("fast_sources", ["time_limited"]))
        fetchers = {s: f for s, f in fetchers.items() if s in wanted}
    ok = True
    report: dict = {}

    def deliver(text: str) -> bool:
        if dry_run:
            log("--- would send ---\n" + text + "\n")
            return True
        try:
            send(text)
            return True
        except Exception as exc:
            log(f"send failed: {exc}")
            return False

    for source, fetch in fetchers.items():
        if not cfg.get("sources", {}).get(source, True):
            continue
        try:
            items = fetch()
        except Exception as exc:
            ok = False
            report[source] = {"error": True}
            if fast:
                log(f"{source}: failed: {exc}")
                continue
            n = state["failures"].get(source, 0) + 1
            state["failures"][source] = n
            log(f"{source}: FAILED ({n} in a row): {exc}")
            if n >= cfg.get("failure_threshold", 3) and not state["broken_alerted"].get(source):
                if deliver(f"⚠️ <b>Monitor problem</b>\n{html.escape(SOURCE_LABELS[source])} has failed "
                           f"{n} checks in a row, so new homes there may be missed.\n"
                           f"Last error: {html.escape(str(exc))[:300]}"):
                    state["broken_alerted"][source] = True
            continue

        if state["failures"].get(source) and state["broken_alerted"].get(source):
            deliver(f"✅ {html.escape(SOURCE_LABELS[source])} is working again.")
        state["failures"][source] = 0
        state["broken_alerted"][source] = False

        seen = state["seen"].get(source, {})
        current = {}
        if source == "new_builds":
            for it in items:
                if it["key"] in seen or first_run:
                    current[it["key"]] = seen.get(it["key"], today)
                    continue
                title = new_build_title(it["link"])
                if deliver(f"🏗 <b>New-build project announced</b>\n{html.escape(title)}\n{it['link']}"):
                    current[it["key"]] = today
                else:
                    ok = False
            report[source] = {"listed": len(items)}
            log(f"{source}: {len(items)} projects tracked")
        else:
            matches, new = [], []
            for home in items:
                zone = match(home, cfg, zones)
                if zone is None:
                    continue
                matches.append(home)
                if home["key"] in seen:
                    current[home["key"]] = seen[home["key"]]
                else:
                    new.append((home, zone))
            if len(new) > cfg.get("batch_over", 5):
                messages = format_batch(source, new, cfg)
            else:
                new.sort(key=lambda hz: rank(hz[0], cfg))
                messages = [(format_home(h, z, cfg), [h["key"]]) for h, z in new]
            for text, keys in messages:
                if deliver(text):
                    current.update((k, today) for k in keys)
                else:
                    ok = False
            report[source] = {"listed": len(items), "matches": matches,
                              "near": [h for h in items if near_miss(h, cfg, zones)]}
            log(f"{source}: {len(items)} homes listed, {len(matches)} in your area and budget, {len(new)} new")
        # Keys that left the feed are dropped, so a home that comes back is alerted again.
        state["seen"][source] = current

    if fast:
        return ok

    if first_run and ok:
        counts = "\n".join(
            f"• {SOURCE_LABELS[s]}: " + (f"{r['listed']} projects tracked" if s == "new_builds" else
                                         f"{r['listed']} homes listed, {len(r['matches'])} in your area and budget")
            for s, r in report.items())
        if deliver(f"✅ <b>DAB-Lejerbo monitor is live</b>\nWatching {html.escape(zones.describe())}, "
                   f"rent up to {kr(cfg['max_rent'])}.\n{counts}"):
            state["initialized"] = True
        else:
            ok = False

    due = (cfg.get("daily_summary", True) and state.get("daily") != today
           and now.hour >= cfg.get("daily_summary_hour", 8) and state["initialized"])
    if force_summary or due:
        if deliver(format_summary(cfg, zones, now, report)):
            state["daily"] = today
        else:
            ok = False

    year, week, _ = now.date().isocalendar()
    state["heartbeat"] = f"{year}-W{week:02d}"
    return ok


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="DAB-Lejerbo vacant home monitor")
    ap.add_argument("--config", default=str(ROOT / "config.json"))
    ap.add_argument("--state", default=str(ROOT / "state" / "seen.json"))
    ap.add_argument("--dry-run", action="store_true", help="print matches; send and save nothing")
    ap.add_argument("--fast", action="store_true",
                    help="check only the first-come sources, and only during office hours")
    ap.add_argument("--status", action="store_true", help="full check, then send the summary now")
    ap.add_argument("--in-office-hours", action="store_true",
                    help="exit 0 if the Danish office is open now, 1 otherwise")
    ap.add_argument("--test-message", action="store_true", help="send a test message and exit")
    args = ap.parse_args(argv)

    if args.test_message:
        telegram_send("✅ Test message from the DAB-Lejerbo monitor. Telegram is set up correctly.")
        print("test message sent")
        return 0

    cfg, zones = load_config(Path(args.config))
    now = copenhagen_now()
    if args.in_office_hours:
        return 0 if in_office_hours(cfg, now) else 1
    if args.fast and not in_office_hours(cfg, now):
        print("outside office hours, nothing to do")
        return 0

    state_path = Path(args.state)
    state = load_state(state_path)
    ok = run(cfg, zones, state, dry_run=args.dry_run, fast=args.fast, force_summary=args.status, now=now)
    if not args.dry_run:
        save_state(state_path, state)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.modules.setdefault("monitor", sys.modules["__main__"])  # so extra_sources shares this module
    sys.exit(main())
