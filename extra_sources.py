"""Housing organisations other than DAB-Lejerbo that let homes directly, free to apply.

Rule for adding a source here: you must be able to apply for free (by email, phone or a
free form) without a paid waiting-list number or subscription. See CLAUDE.md, "Sources".

Each fetcher returns home dicts in the same shape as monitor.parse_ledige / parse_time_limited.
"""
from __future__ import annotations

import hashlib
import html
import re
import urllib.parse

import monitor

# A postcode at the end of an address line, after a space or a comma ("..., 2. 5, 3600 Frederikssund",
# "Nivåhøj 69,st. 2,2990 Nivå").
_POSTCODE = re.compile(r"(?:^|[\s,])(\d{4})\s+([A-ZÆØÅ][^\d\n,]*)$")
_MAILTO = re.compile(r"href=[\"']mailto:([^\"'?]+)(?:\?([^\"']*))?[\"']", re.I)


def _key(*parts: str) -> str:
    norm = re.sub(r"\W+", "", "".join(parts).lower())
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def _mailto(fragment: str) -> tuple[str, str]:
    """First mailto link in the fragment: (address, subject)."""
    m = _MAILTO.search(fragment)
    if not m:
        return "", ""
    query = urllib.parse.parse_qs(html.unescape(m.group(2) or ""))
    return m.group(1).strip(), (query.get("subject") or [""])[0].strip()


def _split_address(address: str) -> tuple[str, str | None, str]:
    """'Kirkegade 4D, 2. 5, 3600 Frederikssund' -> ('Kirkegade 4D, 2. 5', '3600', 'Frederikssund')."""
    m = _POSTCODE.search(address)
    if not m or not 1000 <= int(m.group(1)) <= 9999:
        return address.strip(" ,"), None, ""
    return address[:m.start()].strip(" ,"), m.group(1), m.group(2).strip(" .")


def _home(source: str, **fields) -> dict:
    home = {"source": source, "rooms": None, "sqm": None, "kind": "", "available": "", "period": "",
            "ends": None, "move_in": None, "flexible": False, "student_only": False, "first_come": True,
            "free_to_apply": True, "estate": "", "estate_link": "", "details": "", "requirements": "",
            "apply": "", "apply_subject": "", "apply_note": ""}
    home.update(fields)
    return home


# ---------------------------------------------------------------- KAB

def parse_kab(page: str) -> list[dict]:
    """kab-bolig.dk/ledige-boliger: one <div class="card"> per home, with emoji-led lines
    (📍 address, 💰 Husleje, 🔑 Indflytning) and a line 'Udlejes tidsbegrænset til <date>'.

    Only cards you apply to by email are free: the 'short waiting time' cards link to KAB's
    paid waiting list instead, so they are marked free_to_apply=False."""
    homes = []
    for chunk in re.split(r'<div class="card"', page)[1:]:
        lines = monitor.html_to_lines(chunk)
        address = next((ln.split("📍", 1)[1].strip() for ln in lines if "📍" in ln), "")
        text = "\n".join(lines)
        if not address or not monitor._RENT.search(text):
            continue  # an information card, not a home
        street, postcode, city = _split_address(address)
        h2 = re.search(r"<h2[^>]*>(.*?)</h2>", chunk, re.S | re.I)
        heading = " ".join(monitor.html_to_lines(h2.group(1))) if h2 else ""
        rent_m, dep_m = monitor._RENT.search(text), monitor._DEPOSIT.search(text)
        move = next((ln.split(":", 1)[1].strip() for ln in lines if re.search(r"indflytning\s*:", ln, re.I)), "")
        until = re.search(r"tidsbegrænset til\s*([^\n]+)", text, re.I)
        email, subject = _mailto(chunk)
        ends = monitor.end_date(until.group(1)) if until else None
        period = (f"until {ends.day}.{ends.month}.{ends.year}" if ends else
                  "time-limited, " + until.group(1)[:60] if until else "")
        homes.append(_home(
            "kab",
            key=_key(heading, address),
            title=street or heading,
            postcode=postcode,
            city=city,
            rent=monitor.danish_number(rent_m.group(1)) if rent_m else None,
            deposit=monitor.danish_number(dep_m.group(1)) if dep_m else None,
            kind="Tidsbegrænset" if re.search(r"tidsbegr", text, re.I) else "",
            period=period,
            ends=ends,
            move_in=monitor.move_in_date(move),
            student_only=monitor.is_student_only(text),
            free_to_apply=bool(email),
            allocation="Apply by email. Not through the waiting list.",
            apply=f"mailto:{email}" if email else "",
            apply_subject=subject or heading,
            apply_note="Write your name, phone number and the address of the home in the email.",
            estate=heading,
            details=text,
            link=monitor.KAB_PAGE,
        ))
    return homes


def fetch_kab() -> list[dict]:
    page = monitor.http(monitor.KAB_PAGE).decode("utf-8", "replace")
    homes = parse_kab(page)
    if "card" not in page or ("📍" in page and not homes):
        raise RuntimeError("KAB: listings page has an unexpected layout")
    return homes


# ---------------------------------------------------------------- VIBO

def parse_vibo(page: str) -> list[dict]:
    """vibo.dk ledige boliger: an <h2> per area, then one <details class="accordion"> per home with
    'Adresse:', 'Lejeperiode:' and a rent table. Let first come, first served, by email.
    A home without its own address line takes the postcode of the home above it in the same area."""
    homes, area, postcode, city = [], "", None, ""
    for m in re.finditer(r"<h2\b[^>]*>(.*?)</h2>|<details\b[^>]*>(.*?)</details>", page, re.S | re.I):
        if m.group(1) is not None:
            area, postcode, city = " ".join(monitor.html_to_lines(m.group(1))), None, ""
            continue
        block = m.group(2)
        lines = monitor.html_to_lines(block)
        text = "\n".join(lines)
        summary = re.search(r'class="accordion-title"[^>]*>(.*?)</div>', block, re.S | re.I)
        title_text = " ".join(monitor.html_to_lines(summary.group(1))) if summary else (lines[0] if lines else "")
        number = re.search(r"Bolignummer:?\s*([\d][\d\-]*)", text)
        address = next((ln.split(":", 1)[1].strip() for ln in lines if ln.lower().startswith("adresse:")), "")
        street, pc, ct = _split_address(address) if address else ("", None, "")
        if pc:
            postcode, city = pc, ct
        if not street:
            s = re.search(r"\bi (.+?)\s+udlejes", title_text)
            street = s.group(1).strip(" ,") if s else title_text
        period = next((ln.split(":", 1)[1].strip() for ln in lines if ln.lower().startswith("lejeperiode")), "")
        start = re.search(r"udlejes\s+fra\s+(.*)", title_text, re.I)
        rent_m, dep_m = monitor._RENT.search(" ".join(lines)), monitor._DEPOSIT.search(" ".join(lines))
        email, _ = _mailto(block)
        nr = number.group(1) if number else ""
        dates = monitor._dates(period)
        homes.append(_home(
            "vibo",
            key="vibo_" + (nr or _key(title_text)),
            title=street,
            postcode=postcode,
            city=city,
            rent=monitor.danish_number(rent_m.group(1)) if rent_m else None,
            deposit=monitor.danish_number(dep_m.group(1)) if dep_m else None,
            kind="Uden køkken" if re.search(r"uden køkken", text, re.I) else "",
            period=period,
            ends=dates[-1][1] if len(dates) >= 2 else None,  # a single date is the start, not the end
            move_in=monitor.move_in_date(start.group(1) if start else period),
            student_only=monitor.is_student_only(text),
            free_to_apply=bool(email),
            allocation="First come, first served.",
            apply=f"mailto:{email}" if email else "",
            apply_subject=f"Bolignummer {nr}" if nr else title_text,
            apply_note=("Mark the email with the Bolignummer and give your name, phone number and address. "
                        "VIBO only replies if you are considered. Phone 33 42 00 00 (Mon, Wed, Fri)."),
            requirements=("Special requirements apply (e.g. work, income or age). Read them on the listing."
                          if re.search(r"særlige krav", text, re.I) else ""),
            estate=area,
            details=title_text,
            link=monitor.VIBO_PAGE,
        ))
    return homes


def fetch_vibo() -> list[dict]:
    page = monitor.http(monitor.VIBO_PAGE).decode("utf-8", "replace")
    if "accordion" not in page and "ledige" not in page.lower():
        raise RuntimeError("VIBO: listings page has an unexpected layout")
    return parse_vibo(page)  # an empty list is normal: VIBO often has nothing to let


FETCHERS = {"kab": fetch_kab, "vibo": fetch_vibo}
