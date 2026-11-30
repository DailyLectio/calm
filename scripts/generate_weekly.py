#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Generate public/weeklyfeed.json

Updates:
- Uses reviewed local saints first, with the deployed JSON as fallback.
- Robust Psalm extraction (header-proximity + page-wide fallback).
- Second reading only when truly present (or Sunday + real ref).
- Proper liturgical cycles (Year A/B/C, Cycle I/II).
- CatholicGallery / Catholic.org / EWTN as fallbacks for readings.
- USCCB parsing based on visible headers.
"""

import os, re, json, time, zoneinfo, datetime as dt
from typing import Dict, Any, Tuple, List
import requests
from bs4 import BeautifulSoup, NavigableString, Tag
from collections import Counter
from pathlib import Path
import sys
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.liturgical_calendar import first_sunday_of_advent, sunday_cycle, weekday_cycle
from scripts.saints_feed import select_saint, reflection
from scripts.validate_publication import validate_rows
from scripts.feed_io import read_array, write_json, normalize_display_paragraphs

# ===== Config =====
APP_TZ = os.getenv("APP_TZ", "America/New_York")
TZ = zoneinfo.ZoneInfo(APP_TZ)

USCCB_STRICT       = os.getenv("USCCB_STRICT", "0") == "1"
USE_EWTN_FALLBACK  = os.getenv("USE_EWTN_FALLBACK", "1") == "1"   # default ON to be safe
SAINT_JSON_URL     = os.getenv("SAINT_JSON_URL", "https://dailylectio.org/saint.json")

GEN_MODEL          = os.getenv("GEN_MODEL", "gpt-5.6-terra")
GEN_FALLBACK       = os.getenv("GEN_FALLBACK", "gpt-5.4-mini")
GEN_TEMP           = float(os.getenv("GEN_TEMP", "1"))
WEEKLY_PATH        = Path("public/weeklyfeed.json")

# Use a "real" browser UA to avoid weird mobile/anti-bot versions of USCCB/Catholic.org
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}

# ===== Utils =====
def _s(x: object) -> str:
    return x if isinstance(x, str) else ("" if x is None else str(x))

def log(*a): print("[info]", *a, flush=True)
def today_local() -> dt.date: return dt.datetime.now(TZ).date()
def ymd(d: dt.date) -> str: return d.isoformat()
def daterange(start: dt.date, days: int) -> List[dt.date]:
    return [start + dt.timedelta(days=i) for i in range(days)]
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default
def is_sunday(d: dt.date) -> bool: return d.weekday() == 6

# ===== Liturgical cycles =====
def _first_sunday_of_advent(year: int) -> dt.date:
    return first_sunday_of_advent(year)

def compute_year_cycle(d: dt.date) -> str:
    return sunday_cycle(d)

def compute_weekday_cycle(d: dt.date) -> str:
    return weekday_cycle(d)

# ===== Regex =====
REF_RE = re.compile(
    r'\b(?:[1-3]\s*)?'
    r'(?:Genesis|Exodus|Leviticus|Numbers|Deuteronomy|Joshua|Judges|Ruth|Samuel|Kings|Chronicles|Ezra|Nehemiah|Tobit|Judith|Esther|Job|Psalms?|Proverbs|Ecclesiastes|Qoheleth|Song(?: of Songs)?|Wisdom|Sirach|Isaiah|Jeremiah|Lamentations|Baruch|Ezekiel|Daniel|Hosea|Joel|Amos|Obadiah|Jonah|Micah|Nahum|Habakkuk|Zephaniah|Haggai|Zechariah|Malachi|Matthew|Mark|Luke|John|Acts|Romans|Corinthians|Galatians|Ephesians|Philippians|Colossians|Thessalonians|Timothy|Titus|Philemon|Hebrews|James|Peter|Jude|Revelation)'
    r'\s+\d+(?::\d+[a-z]*?(?:-\d+)?(?:,\s*\d+[a-z]*?(?:-\d+)?)*)?',
    re.I,
)

# Psalm *book* detection (for safety checks)
PSALM_REF_RE = re.compile(r'^(?:Ps|Psalm|Psalms)\s+\d+', re.I)

# ===== DOM helpers =====
def text_of(node: Tag) -> str:
    return node.get_text(" ", strip=True) if isinstance(node, Tag) else str(node).strip()

def siblings_text_until_next_heading(h: Tag) -> str:
    out: List[str] = []
    for sib in h.next_siblings:
        if isinstance(sib, NavigableString):
            t = str(sib).strip()
            if t:
                out.append(t)
            continue
        if isinstance(sib, Tag):
            t = text_of(sib)
            if not t:
                continue
            out.append(t)
    return " ".join(out)

def pagewide_psalm_fallback(html: str) -> str:
    m = re.search(
        r'(?:^|\s)((?:Ps(?:alm|alms)?|Psalm|Psalms)\s+\d+'
        r'(?::\d+[a-z]*?(?:-\d+)?(?:,\s*\d+[a-z]*?(?:-\d+)?)*)?)',
        html,
        re.I,
    )
    return m.group(1).strip() if m else ""

# ===== tiny voter Helper =====
def _canon(ref: str) -> str:
    """Canonicalize a scripture ref for comparison."""
    if not ref:
        return ""
    ref = re.sub(r'\s+', ' ', ref)          # collapse whitespace
    ref = ref.replace("First ", "1 ")
    ref = ref.replace("Second ", "2 ")
    ref = ref.replace("Third ", "3 ")
    return ref.strip(" .,")

def _vote_slot(*candidates: str) -> str:
    """
    Pick a reference by majority vote.
    If ≥2 sources agree (after canonicalization), use that.
    Otherwise fall back to first non-empty candidate in priority order.
    """
    clean = [c for c in map(_canon, candidates) if c]
    if not clean:
        return ""
    counts = Counter(clean)
    best, freq = counts.most_common(1)[0]
    if freq >= 2:
        return best
    # No agreement, fall back to first in original order
    return clean[0]

# ===== USCCB parser (text-first) =====
def parse_usccb_dom(html: str, sunday: bool) -> Tuple[str, str, str, str]:
    soup = BeautifulSoup(html, "html.parser")

    found = {
        "first": "",
        "second": "",
        "psalm": "",
        "gospel": ""
    }

    def get_citation_after_header(header_text_pattern: str) -> str:
        header = soup.find(string=re.compile(header_text_pattern, re.I))
        if not header:
            return ""
        container = header.parent
        internal_link = container.find("a")
        if internal_link:
            return internal_link.get_text(" ", strip=True)
        sibling = container.next_sibling
        for _ in range(5):
            if not sibling:
                break
            if isinstance(sibling, Tag):
                text = sibling.get_text(" ", strip=True)
                if any(ch.isdigit() for ch in text):
                    return text
            sibling = sibling.next_sibling
        return ""

    found["first"] = get_citation_after_header(r"Reading\s+(1|I)(\s|$)")
    found["second"] = get_citation_after_header(r"Reading\s+(2|II)(\s|$)")
    found["psalm"] = get_citation_after_header(r"(Responsorial\s+Psalm|Responsorial|Psalm)")
    found["gospel"] = get_citation_after_header(r"^Gospel(\s|$)")
    if not found["gospel"]:
        found["gospel"] = get_citation_after_header(r"Alleluia")

    for k in found:
        txt = found[k] or ""
        txt = re.sub(r"Lectionary.*", "", txt, flags=re.I)
        txt = txt.replace("\n", " ").strip()
        found[k] = txt

    if not sunday:
        found["second"] = ""

    return found["first"] or "", found["second"] or "", found["psalm"] or "", found["gospel"] or ""

def fetch_readings_usccb(date: dt.date) -> Tuple[str, str, str, str]:
    url = f"https://bible.usccb.org/bible/readings/{date.strftime('%m%d%y')}.cfm"
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()

    # Detect Cloudflare/Obolus bot-protection challenge page (served as 200 or 403)
    if "X_Obolus_Proof" in r.text or "Checking connection" in r.text:
        raise ValueError(f"USCCB bot-protection challenge for {ymd(date)} — skipping")

    first, second, psalm, gospel = parse_usccb_dom(r.text, sunday=is_sunday(date))

    if not any([first, psalm, gospel]):
        log(f"!! FAIL parsing {ymd(date)} – empty readings from USCCB.")
    return first, second, psalm, gospel

# --- CatholicGallery secondary source ---
def fetch_readings_catholicgallery(date: dt.date) -> Tuple[str, str, str, str]:
    slug = date.strftime("%d%m%y")
    url = f"https://www.catholicgallery.org/mass-reading/{slug}/"
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    text = soup.get_text(" ", strip=True)

    def grab(label: str, next_labels: List[str]) -> str:
        stops = list(next_labels) + ["Lectionary:", "First Reading:", "Second Reading:"]
        alt = "|".join(map(re.escape, stops))
        pattern = rf"{re.escape(label)}\s*(.+?)(?={alt}|$)"
        m = re.search(pattern, text, re.DOTALL)
        return m.group(1).strip() if m else ""

    first  = grab("First Reading:", ["Responsorial Psalm:", "Gospel:"])
    psalm  = grab("Responsorial Psalm:", ["Alleluia:", "Gospel:"])
    second = grab("Second Reading:", ["Alleluia:", "Responsorial Psalm:", "Gospel:"])
    gosp   = grab("Gospel:", ["Also Read:", "Lectionary:", "First Reading:"])

    def norm(s: str) -> str:
        # The heading has already been removed by grab(). Keep the ordinal in
        # book names such as First Corinthians; removing it corrupts the citation.
        return _canon(s).strip(" :.,")
    return norm(first), norm(second), norm(psalm), norm(gosp)

def fetch_readings_catholicorg(date: dt.date) -> Tuple[str, str, str, str]:
    url = f"https://www.catholic.org/bible/daily_reading/?select_date={date.isoformat()}"
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    text = soup.get_text(" ", strip=True)

    def grab(label: str) -> str:
        m = re.search(
            rf"{re.escape(label)}\s*(.+?)(?=\s+(?:Reading\s+\d+,|Responsorial Psalm,|Gospel,|Alleluia,|Printable)|$)",
            text,
            re.DOTALL,
        )
        return m.group(1).strip() if m else ""

    first  = grab("Reading 1,")
    psalm  = grab("Responsorial Psalm,")
    # Catholic.org labels the Sunday epistle as "Reading 2,".  This source is
    # often the only reachable fallback from GitHub-hosted runners when the
    # USCCB and CatholicGallery reject automated requests, so discarding it
    # made otherwise complete Sundays fail closed.
    second = grab("Reading 2,") if is_sunday(date) else ""
    gosp   = grab("Gospel,")

    def norm(s: str) -> str:
        s = re.sub(r'\s+', ' ', s)
        return s.strip(" .,")

    return norm(first), norm(second), norm(psalm), norm(gosp)

def fetch_readings_ewtn(date: dt.date) -> Tuple[str, str, str, str]:
    url = "https://www.ewtn.com/catholicism/daily-readings"
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    label = f"{date:%B} {date.day}"
    txt = ""
    for el in soup.find_all(string=re.compile(label, re.I)):
        try:
            txt = el.parent.get_text(" ", strip=True)
            break
        except Exception:
            pass
    html = txt or soup.get_text(" ", strip=True)
    return parse_usccb_dom(html, sunday=is_sunday(date))

def resolve_readings(date: dt.date) -> Tuple[str, str, str, str]:
    src = {
        "usccb":   ("", "", "", ""),
        "gallery": ("", "", "", ""),
        "corg":    ("", "", "", ""),
        "ewtn":    ("", "", "", ""),
    }

    try:
        src["usccb"] = fetch_readings_usccb(date)
    except Exception as e:
        log("USCCB fetch issue", ymd(date), e)

    try:
        src["gallery"] = fetch_readings_catholicgallery(date)
    except Exception as e:
        log("CatholicGallery fetch issue", ymd(date), e)

    try:
        src["corg"] = fetch_readings_catholicorg(date)
    except Exception as e:
        log("Catholic.org fetch issue", ymd(date), e)

    if USE_EWTN_FALLBACK:
        try:
            src["ewtn"] = fetch_readings_ewtn(date)
        except Exception as e:
            log("EWTN fetch issue", ymd(date), e)

    f_u, s_u, p_u, g_u = src["usccb"]
    f_g, s_g, p_g, g_g = src["gallery"]
    f_c, s_c, p_c, g_c = src["corg"]
    f_e, s_e, p_e, g_e = src["ewtn"]

    first  = _vote_slot(f_u, f_g, f_c, f_e)
    psalm  = _vote_slot(p_u, p_g, p_c, p_e)
    second = _vote_slot(s_u, s_g, s_c, s_e)
    gospel = _vote_slot(g_u, g_g, g_c, g_e)

    if first and PSALM_REF_RE.match(first):
        log("first reading looks like psalm; clearing first", first)
        first = ""

    if psalm and not re.search(r'\d', psalm):
        log("psalm ref looks wrong; clearing psalm", psalm)
        psalm = ""

    log("resolved", ymd(date), "|",
        "F:", first or "—", "|",
        "S:", second or "—", "|",
        "P:", psalm or "—", "|",
        "G:", gospel or "—")

    return first or "", second or "", psalm or "", gospel or ""

# ===== Saints (Online Primary, JSON Backup) =====
def fetch_saint_online(date: dt.date) -> Dict[str, Any]:
    """
    Scrape Catholic.org for the Saint of the Day.
    Uses: https://www.catholic.org/saints/day.php?day=DD&month=MM
    """
    try:
        url = f"https://www.catholic.org/saints/day.php?day={date.day}&month={date.month}"
        r = requests.get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return {}
        
        soup = BeautifulSoup(r.text, "html.parser")
        
        # Catholic.org lists saints in a clean list or a "Saint of the Day" block
        # Strategy: Look for the first <h3> or <h4> inside the content area that has a link
        
        saint_name = ""
        saint_link = ""
        saint_profile = ""
        
        # Attempt 1: Look for "Saint of the Day" specific header
        # Sometimes there is a 'h1' with the date, then list of saints.
        # We usually pick the first one as it is often the most prominent.
        
        # Find the main container (often varies, so we search generically for saint links)
        # Catholic.org links usually look like /saints/saint.php?saint_id=...
        
        candidates = []
        for a in soup.find_all("a", href=re.compile(r"/saints/saint\.php\?saint_id=")):
            name = a.get_text(" ", strip=True)
            if name and len(name) > 3:
                # Basic filter to avoid navigation links
                candidates.append((name, "https://www.catholic.org" + a["href"]))
        
        if candidates:
            # We pick the first one, but if there's a "Feast" mentioned nearby, that's better.
            # For simplicity, the first candidate on the "Day" page is usually the primary saint.
            saint_name, saint_link = candidates[0]
            
            # Try to get a tiny profile snippet? 
            # It's hard without visiting the detailed page. 
            # We will rely on the AI to generate the reflection based on the Name.
            saint_profile = f"Feast day of {saint_name}."

        if saint_name:
            # Normalize name
            clean_name = saint_name.replace("St.", "Saint").strip()
            return {
                "date": ymd(date),
                "saintName": clean_name,
                "link": saint_link,
                "profile": saint_profile,
                "memorial": "Memorial" # Generic fallback, refined by AI or manual overrides
            }
            
    except Exception as e:
        log(f"Online saint fetch failed for {ymd(date)}: {e}")
    
    return {}

def saints_local() -> List[Dict[str, Any]]:
    return load_json("public/saint.json", [])

def saints_remote() -> List[Dict[str, Any]]:
    try:
        r = requests.get(SAINT_JSON_URL, headers=HEADERS, timeout=20)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        log("saints remote fail:", e)
    return []

def saint_for_date(d: dt.date) -> Dict[str, Any]:
    return select_saint(d, remote_url=SAINT_JSON_URL)

# ===== OpenAI =====
def openai_client():
    from openai import OpenAI
    project = os.getenv("OPENAI_PROJECT") or None
    return OpenAI(project=project) if project else OpenAI()

def gen_json(client, sys_msg: str, user_lines: List[str], temp: float) -> Dict[str, Any]:
    from openai import BadRequestError
    messages = [{"role": "system", "content": sys_msg},
                {"role": "user", "content": "\n".join(user_lines)}]

    def _create(model, use_temp):
        kw = {
            "model": model,
            "messages": messages,
            "response_format": {"type": "json_object"}
        }
        if use_temp:
            kw["temperature"] = temp
        return client.chat.completions.create(**kw)

    def _raise_quota(error):
        message = str(error)
        code = getattr(error, "code", "") or ""
        if code == "insufficient_quota" or "credit_balance_exhausted" in message or "no credits remaining" in message.lower():
            print("::error title=OpenAI API credits exhausted::Generation cannot continue until the API project credit balance is restored.", flush=True)
            raise RuntimeError("OpenAI API credits exhausted; restore the configured project credit balance") from error

    try:
        try:
            r = _create(GEN_MODEL, not GEN_MODEL.startswith("gpt-5.6"))
        except BadRequestError as e:
            if "temperature" in str(e).lower():
                r = _create(GEN_MODEL, False)
            else:
                raise
    except Exception as primary_error:
        _raise_quota(primary_error)
        try:
            r = _create(GEN_FALLBACK, not GEN_FALLBACK.startswith("gpt-5.6"))
        except BadRequestError as e2:
            if "temperature" in str(e2).lower():
                r = _create(GEN_FALLBACK, False)
            else:
                raise
        except Exception as fallback_error:
            _raise_quota(fallback_error)
            raise
    return json.loads(r.choices[0].message.content)

STYLE_CARD = """ROLE: Catholic editor & theologian for FaithLinks.
RULES:
- Focus on Catholic theological exegesis and the saint's life, teachings, and principles.
- Do not use personal, professional, or financial metaphors or secular self-help analogies.
- The supplied SAINT_NAME and reviewed SAINT_PROFILE are authoritative editorial content.
- Relate the Saints paragraph to that saint; never say no saint is assigned when one is supplied.
- Do not invent historical details beyond the supplied profile. Distinguish later tradition from history.
- Use the exact references I provide. Do not invent or swap.
- `firstReading` MUST summarize ONLY FIRST_READING_REF.
- `psalmSummary` MUST summarize ONLY PSALM_REF.
- If SECOND_READING_REF is empty, `secondReading` MUST be "".
- Never treat the Alleluia as the Psalm.
- Summarize Scripture; ≤10 quoted words total.
- Output only JSON with the contract keys.
LENGTHS (words):
- quote 9–25; firstReading 50–100; secondReading 0 or 50–100; psalmSummary 50–100; gospelSummary 100–200;
- saintReflection: use the supplied reviewed profile without shortening it;
- dailyPrayer 150–200; theologicalSynthesis 150–200;
- exegesis 750–1000 in 6–8 short paragraphs (Context:, Psalm:, Gospel:, Saints:, Today:).
"""

# ===== Builder =====
def build_day_payload(date: dt.date) -> Dict[str, Any]:
    iso = ymd(date)
    usccb_link = f"https://bible.usccb.org/bible/readings/{date.strftime('%m%d%y')}.cfm"

    first_ref, second_ref, psalm_ref, gospel_ref = resolve_readings(date)

    overrides = load_json("public/readings-overrides.json", {})
    over = overrides.get(iso, {})
    first_ref  = over.get("firstRef",  first_ref)
    second_ref = over.get("secondRef", second_ref)
    psalm_ref  = over.get("psalmRef",  psalm_ref)
    gospel_ref = over.get("gospelRef", gospel_ref)

    # === HARD INVARIANTS ===
    core_missing = []
    if not first_ref:
        core_missing.append("first")
    if not psalm_ref:
        core_missing.append("psalm")
    if not gospel_ref:
        core_missing.append("gospel")

    if core_missing:
        msg = f"{iso}: missing core reading(s): {', '.join(core_missing)}"
        raise ValueError(msg)

    if is_sunday(date) and not second_ref:
        raise ValueError(f"{iso}: Sunday missing second reading")

    saint = saint_for_date(date)
    # Selection has already required a complete reviewed saint record.
    saint_name = saint.get('saintName', '')
    saint_profile = saint.get('profile', '')
    saint_link = saint.get('link', '')
    feast = saint.get("memorial", "")

    lines = [
        f"DATE: {iso}",
        f"USCCB_LINK: {usccb_link}",
        f"FIRST_READING_REF: {first_ref}",
        f"SECOND_READING_REF: {second_ref}",
        f"PSALM_REF: {psalm_ref}",
        f"GOSPEL_REF: {gospel_ref}",
        f"SAINT_NAME: {saint_name}",
        f"SAINT_PROFILE: {saint_profile}",
        f"SAINT_LINK: {saint_link}",
        "RETURN KEYS: [date, quote, quoteCitation, firstReading, secondReading, psalmSummary, gospelSummary, "
        "saintReflection, dailyPrayer, theologicalSynthesis, exegesis, tags, usccbLink, cycle, weekdayCycle, feast, "
        "gospelReference, firstReadingRef, secondReadingRef, psalmRef, gospelRef, lectionaryKey]"
    ]

    client = openai_client()
    out = gen_json(client, STYLE_CARD, lines, GEN_TEMP)
    if not isinstance(out, dict):
        out = {}

    out["date"] = iso
    out["usccbLink"] = usccb_link
    out["firstReadingRef"]  = first_ref
    out["secondReadingRef"] = second_ref
    out["psalmRef"]         = psalm_ref
    out["gospelRef"]        = gospel_ref
    out["gospelReference"]  = gospel_ref
    out["cycle"]        = compute_year_cycle(date)
    out["weekdayCycle"] = compute_weekday_cycle(date)
    out["feast"]        = feast
    out["lectionaryKey"] = f"{iso}:{first_ref}|{second_ref}|{psalm_ref}|{gospel_ref}"

    # Reviewed biography is deterministic, not rewritten by the model.
    out["saintReflection"] = reflection(saint)

    if not _s(second_ref):
        out["secondReading"] = ""

    for k in [
        "date", "quote", "quoteCitation", "firstReading", "secondReading", "psalmSummary", "gospelSummary",
        "saintReflection", "dailyPrayer", "theologicalSynthesis", "exegesis", "usccbLink", "cycle", "weekdayCycle",
        "feast", "gospelReference", "firstReadingRef", "secondReadingRef", "psalmRef", "gospelRef", "lectionaryKey"
    ]:
        out[k] = _s(out.get(k, ""))

    tags = out.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    
    # Auto-tag the saint name if present
    if saint_name:
        tags.insert(0, saint_name)
        
    out["tags"] = [str(t).strip().lower().replace(" ", "-")[:32] for t in tags][:12]
    normalize_display_paragraphs(out)
    validate_rows([out], expected_dates=[iso])
    return out

# ===== Final normalize =====
REQ = [
    "date", "quote", "quoteCitation", "firstReading", "secondReading", "psalmSummary", "gospelSummary",
    "saintReflection", "dailyPrayer", "theologicalSynthesis", "exegesis", "usccbLink", "cycle", "weekdayCycle",
    "feast", "gospelReference", "firstReadingRef", "secondReadingRef", "psalmRef", "gospelRef", "lectionaryKey"
]

def normalize_rows(rows: List[Dict[str, Any]]):
    for r in rows:
        for k in REQ:
            r[k] = _s(r.get(k, ""))
        tags = r.get("tags", [])
        if not isinstance(tags, list):
            tags = []
        r["tags"] = [str(t).strip().lower().replace(" ", "-")[:32] for t in tags][:12]

# ===== Main =====
def main():
    # Optional precheck mode
    if os.getenv("USCCB_PRECHECK") == "1":
        start_env = os.getenv("START_DATE", "").strip()
        days_str = (os.getenv("DAYS", "") or "").strip()
        days = int(days_str or "7")

        if start_env:
            start = dt.date(*map(int, start_env.split("-")))
        else:
            start = today_local()

        for d in daterange(start, days):
            f, s, p, g = resolve_readings(d)
            saint = saint_for_date(d)
            print(
                "[precheck]", d.isoformat(), "|",
                f or "—", "|",
                s or "—", "|",
                p or "MISSING-PSALM", "|",
                g or "—", "|",
                f"Saint: {saint.get('saintName', 'None')}"
            )
        return

    # Normal generation mode
    start_env = os.getenv("START_DATE", "").strip()
    days_str = (os.getenv("DAYS", "") or "").strip()
    days = int(days_str or "7")

    if start_env:
        start = dt.date(*map(int, start_env.split("-")))
    else:
        start = today_local()

    log(f"tz={APP_TZ} start={start} days={days} model={GEN_MODEL}")

    if not 1 <= days <= 14:
        raise ValueError("DAYS must be 1..14")
    target = WEEKLY_PATH
    existing = read_array(target) if target.exists() else []
    if existing:
        validate_rows(existing)
    by_date = {r["date"]: r for r in existing}
    missing = [d for d in daterange(start, days) if ymd(d) not in by_date]
    for d in missing:
        saint_for_date(d)  # Preflight the whole window before any paid calls.
    rows = []
    for d in missing:
        t0 = time.time()
        rows.append(build_day_payload(d))
        elapsed = time.time() - t0
        if elapsed < 0.7:
            time.sleep(0.7 - elapsed)

    normalize_rows(rows)
    if rows:
        validate_rows(rows, expected_dates=[ymd(d) for d in missing])
        by_date.update({r["date"]: r for r in rows})
        merged = sorted(by_date.values(), key=lambda r: r["date"])
        validate_rows(merged)
        write_json(target, merged)
    log(f"Prepared {len(rows)} new days; retained {len(existing)} existing records")

if __name__ == "__main__":
    main()
