"""Scheduled market-moving events for the daily brief: what is due today and in the coming days.

The dates come from published calendars, never from the language model:

    forexfactory   this week's releases with forecast / previous and an impact grade
    nasdaq         US releases day by day, two weeks out (CPI, payrolls, PPI, ... with consensus)
    fed            FOMC meetings, press conferences, minutes, the Chair's speeches and testimony
    bea            GDP and the PCE report (Personal Income and Outlays)
    treasury       10-year / 30-year auctions
    earnings       report dates of the watchlist tickers (Nasdaq earnings calendar)
    computed       monthly options expiry, quarterly triple witching

Every source is optional: one that fails is listed in Calendar.failed and the rest still build.
RULES is the importance table. It decides which releases the brief shows and in which tier:

    tier 1   moves every asset: FOMC, CPI, payrolls, PCE, GDP
    tier 2   moves rates or a sector: PPI, retail sales, ISM, JOLTS, claims, minutes, long auctions ...
    tier 3   minor; kept for today's table only
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

import requests

ET_TZ = ZoneInfo("America/New_York")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
TIMEOUT = 20
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".calendar_cache")

FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NASDAQ_ECON_URL = "https://api.nasdaq.com/api/calendar/economicevents?date={date}"
NASDAQ_EARN_URL = "https://api.nasdaq.com/api/calendar/earnings?date={date}"
FED_URL = "https://www.federalreserve.gov/json/calendar.json"
BEA_URL = "https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics"
TREASURY_URL = "https://home.treasury.gov/system/files/221/Tentative-Auction-Schedule.xml"

# (key, tier, pattern, label, why it matters). First match wins, so the narrow rules come first.
# Several source rows with the same key on the same day (CPI m/m, CPI y/y, Core CPI ...) become
# one event; the rows stay on it as details.
RULES: list[tuple[str, int, str, str, str]] = [
    ("skip", 9, r"gdpnow|gdp by (county|state|industry)|\bcounty\b|cftc|redbook|mortgage|mba |bill auction"
                r"|cleveland cpi|cpi index|cpi, n\.s\.a|real earnings|experimental|outdoor recreation",
     "", ""),
    ("holiday", 2, r"^united states - |bank holiday|^holiday - ",
     "US market holiday", "Thin liquidity; data and auctions move to the neighbouring days."),
    ("adp", 2, r"adp non-?farm employment change",
     "ADP private payrolls", "Early read on the labour market two days before the official jobs report."),
    ("fomc_minutes", 2, r"fomc (meeting )?minutes",
     "FOMC minutes", "Shows how split the committee was; shifts the expected rate path."),
    ("fomc", 1, r"fed interest rate decision|federal funds rate|fomc statement|fomc meeting"
                r"|fomc press conference|fomc economic projections|interest rate projection",
     "FOMC rate decision + press conference",
     "Sets the policy rate; the statement, projections and press conference reprice stocks, bonds and the dollar."),
    ("fed_chair", 2, r"fed chair \w+ (speaks|testifies)|^(speech|testimony|discussion) - chair(man)? ",
     "Fed Chair speaks", "The Chair's guidance moves rate expectations between meetings."),
    ("cpi", 1, r"^(core )?cpi\b|consumer price index",
     "CPI inflation", "The main inflation print: decides whether rate cuts come sooner or later."),
    ("jobs", 1, r"non-?farm payrolls|non-?farm employment change|^(u6 )?unemployment rate"
                r"|average hourly earnings|employment situation",
     "Jobs report (payrolls, unemployment)", "The main labour print: growth scare or wage-inflation scare."),
    ("pce", 1, r"pce price|core pce|personal income and outlays",
     "PCE inflation", "The Fed's preferred inflation gauge."),
    ("gdp", 1, r"^(advance |prelim |final |second |third )?gdp\b",
     "GDP", "Growth vs. recession pricing; the advance estimate moves the most."),
    ("ppi", 2, r"^(core )?ppi\b", "PPI (producer prices)", "Feeds into the PCE estimate; an inflation pipeline signal."),
    ("retail_sales", 2, r"^(core )?retail sales", "Retail sales", "Consumer demand, about two thirds of GDP."),
    ("ism_mfg", 2, r"ism manufacturing pmi", "ISM manufacturing PMI", "First hard read of the month on factories and prices paid."),
    ("ism_svc", 2, r"ism (services|non-manufacturing) pmi", "ISM services PMI", "Services are most of the economy and of sticky inflation."),
    ("jolts", 2, r"jolts", "JOLTS job openings", "Labour demand; the Fed watches openings per unemployed."),
    ("claims", 2, r"^initial jobless claims|^unemployment claims", "Weekly jobless claims", "The fastest labour signal; a jump revives recession pricing."),
    ("eci", 2, r"employment cost index", "Employment Cost Index", "The wage measure the Fed trusts most."),
    ("umich", 2, r"michigan (consumer sentiment|1-year inflation)|uom (consumer sentiment|inflation expectations)",
     "Michigan sentiment + inflation expectations", "Inflation expectations feed the Fed's reaction."),
    ("conf", 3, r"cb consumer confidence", "Consumer confidence", ""),
    ("flash_pmi", 3, r"flash (manufacturing|services) pmi|s&p global (manufacturing|services|composite) pmi", "S&P Global PMI", ""),
    ("durable", 3, r"^durable goods orders", "Durable goods orders", ""),
    ("beige", 3, r"beige book", "Fed Beige Book", ""),
    ("opec", 2, r"opec", "OPEC meeting", "Oil supply decision: oil price, then inflation expectations."),
    ("foreign_cb", 2, r"main refinancing rate|boj policy rate|official bank rate|monetary policy statement|cash rate",
     "Foreign central bank decision", "Moves the dollar and global yields."),
]
_RULES = [(k, t, re.compile(p, re.I), label, why) for k, t, p, label, why in RULES]
# Rows worth showing as the numbers of an event (the headline series, not every sub-index).
_DETAIL = re.compile(
    r"^(core )?(cpi|ppi|retail sales)( [mqy]/[mqy])?$|^core pce price index|^pce price index"
    r"|^non-?farm payrolls$|^non-?farm employment change$|^unemployment rate$|^average hourly earnings( m/m)?$"
    r"|^(advance |prelim |final )?gdp( q/q)?$|pmi$|^jolts job openings$|jobless claims$|^unemployment claims$"
    r"|fed interest rate decision|federal funds rate|michigan (consumer sentiment|1-year inflation)"
    r"|uom (consumer sentiment|inflation expectations)|cb consumer confidence|^durable goods orders",
    re.I)


@dataclass
class Event:
    date: dt.date            # the day in New York
    time: str                # "08:30" ET; "" when all day / not published
    title: str
    tier: int
    key: str = ""
    why: str = ""
    sources: list[str] = field(default_factory=list)
    details: list[dict] = field(default_factory=list)   # {name, forecast, previous, actual}
    country: str = "US"

    def to_dict(self) -> dict:
        return {"date": self.date.isoformat(), "time": self.time, "title": self.title, "tier": self.tier,
                "key": self.key, "why": self.why, "sources": self.sources, "details": self.details,
                "country": self.country}


@dataclass
class Calendar:
    today: dt.date
    events: list[Event]
    ok: list[str]
    failed: dict[str, str]          # source -> error
    notes: list[str]

    def on(self, day: dt.date, max_tier: int = 3) -> list[Event]:
        return [e for e in self.events if e.date == day and e.tier <= max_tier]

    def between(self, first: dt.date, last: dt.date, max_tier: int = 2) -> list[Event]:
        return [e for e in self.events if first <= e.date <= last and e.tier <= max_tier]

    def results(self, lookback_days: int = 3) -> list[Event]:
        """The most recent past day that has published numbers for a tier 1-2 release."""
        for back in range(1, lookback_days + 1):
            day = self.today - dt.timedelta(days=back)
            hit = [e for e in self.on(day, 2) if any(d.get("actual") for d in e.details)]
            if hit:
                return hit
        return []


def classify(title: str) -> tuple[str, int, str, str] | None:
    """(key, tier, label, why) for a release name; None when no rule knows it."""
    t = _clean(title)
    for key, tier, rx, label, why in _RULES:
        if rx.search(t):
            return key, tier, label, why
    return None


def _clean(s) -> str:
    s = html.unescape(str(s or "")).replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def _get(url: str, **kw) -> requests.Response:
    r = requests.get(url, headers={"User-Agent": UA, "Accept": "application/json,text/html,*/*",
                                   "Accept-Language": "en-US,en;q=0.9"}, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


def _get_cached(url: str, name: str, max_age_h: float = 36) -> bytes:
    """Fetch; keep a copy on disk and fall back to it when the site refuses (forexfactory allows
    only a couple of requests per few minutes, and its file changes a few times a day)."""
    path = os.path.join(CACHE_DIR, name)
    try:
        body = _get(url).content
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(path, "wb") as f:
            f.write(body)
        return body
    except Exception:
        if os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age_h * 3600:
            with open(path, "rb") as f:
                return f.read()
        raise


def _row(source: str, day: dt.date, time: str, name: str, forecast="", previous="", actual="",
         country: str = "US", impact: str = "") -> dict:
    return {"source": source, "date": day, "time": time, "name": _clean(name), "forecast": _clean(forecast),
            "previous": _clean(previous), "actual": _clean(actual), "country": country, "impact": impact}


# ------------------------------------------------------------------ sources (each returns raw rows)
def parse_forexfactory(data: list[dict]) -> list[dict]:
    rows = []
    for e in data:
        try:
            when = dt.datetime.fromisoformat(e["date"]).astimezone(ET_TZ)
        except (KeyError, ValueError):
            continue
        cur, impact = e.get("country", ""), e.get("impact", "")
        if cur != "USD" and impact != "High":
            continue                                   # abroad: only the top-graded releases
        rows.append(_row("forexfactory", when.date(), when.strftime("%H:%M"), e.get("title", ""),
                         e.get("forecast", ""), e.get("previous", ""), "",
                         country="US" if cur == "USD" else cur, impact=impact))
    return rows


def parse_nasdaq(day_rows: dict[dt.date, list[dict]], shift: int) -> list[dict]:
    """day_rows: query date -> rows. The API files a release under (its day + shift)."""
    rows = []
    for qdate, items in day_rows.items():
        real = qdate - dt.timedelta(days=shift)
        for r in items:
            if r.get("country") != "United States":
                continue
            t = _clean(r.get("gmt"))
            rows.append(_row("nasdaq", real, t if re.fullmatch(r"\d\d:\d\d", t) else "", r.get("eventName", ""),
                             r.get("consensus", ""), r.get("previous", ""), r.get("actual", "")))
    return rows


def nasdaq_shift(day_rows: dict[dt.date, list[dict]], anchors: list[dict]) -> tuple[int, bool]:
    """How many days late the Nasdaq calendar files a release, measured against the other sources.

    Observed 2026-11: a release of day D is returned for the query date D+1. Rather than trust
    that, compare the keyed releases both sides know and take the majority. (shift, verified).
    """
    anchor_days: dict[str, set[dt.date]] = {}
    for a in anchors:
        c = classify(a["name"])
        if c and c[0] != "skip" and c[1] <= 2:
            anchor_days.setdefault(c[0], set()).add(a["date"])
    votes: dict[int, int] = {}
    for qdate, items in day_rows.items():
        seen = set()
        for r in items:
            if r.get("country") != "United States":
                continue
            c = classify(r.get("eventName", ""))
            if not c or c[0] in seen or c[0] not in anchor_days:
                continue
            seen.add(c[0])
            for s in (0, 1, -1):
                if qdate - dt.timedelta(days=s) in anchor_days[c[0]]:
                    votes[s] = votes.get(s, 0) + 1
                    break
    if not votes:
        return 1, False
    return max(votes, key=lambda s: (votes[s], s == 1)), True


def parse_fed(events: list[dict], first: dt.date, last: dt.date) -> list[dict]:
    rows = []
    for e in events:
        if e.get("type") not in ("FOMC", "Speeches", "Testimony", "Beige") or not e.get("month"):
            continue
        try:
            y, m = (int(x) for x in e["month"].split("-"))
        except ValueError:
            continue
        for d in re.findall(r"\d+", e.get("days", "")):
            try:
                day = dt.date(y, m, int(d))
            except ValueError:
                continue
            if first <= day <= last:
                rows.append(_row("fed", day, _ampm(e.get("time", "")), e.get("title", "")))
    return rows


def _ampm(s: str) -> str:
    m = re.match(r"\s*(\d{1,2}):(\d\d)\s*([ap])\.?m", s or "", re.I)
    if not m:
        return ""
    h = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "p" else 0)
    return f"{h:02d}:{m.group(2)}"


def parse_bea(ics: str, first: dt.date, last: dt.date) -> list[dict]:
    rows = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", ics, re.S):
        block = re.sub(r"\r?\n[ \t]", "", block)             # unfold continuation lines
        ms, mt = re.search(r"^SUMMARY:(.*)$", block, re.M), re.search(r"^DTSTART[^:]*:(\d{8}T\d{6})Z", block, re.M)
        if not ms or not mt:
            continue
        when = dt.datetime.strptime(mt.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=dt.timezone.utc).astimezone(ET_TZ)
        if first <= when.date() <= last:
            rows.append(_row("bea", when.date(), when.strftime("%H:%M"), ms.group(1).replace("\\,", ",").strip()))
    return rows


def parse_treasury(xml_text: str, first: dt.date, last: dt.date) -> list[Event]:
    out = []
    for node in ET.fromstring(xml_text).iter("AuctionCalendarDate"):
        term, kind = node.findtext("SecurityTermWeekYear") or "", node.findtext("SecurityType") or ""
        if term not in ("10-Year", "30-Year") or node.findtext("TIPS") == "Y":
            continue
        try:
            day = dt.date.fromisoformat(node.findtext("AuctionDate") or "")
        except ValueError:
            continue
        if first <= day <= last:
            reopen = " (reopening)" if node.findtext("ReOpeningIndicator") == "Y" else ""
            out.append(Event(day, "13:00", f"{term} Treasury {kind.lower()} auction{reopen}", 2, f"auction_{term}",
                             "Weak demand at a long auction pushes yields up and stocks down.", ["treasury"]))
    return out


def parse_earnings(day_rows: dict[dt.date, list[dict]], watchlist: list[str]) -> list[Event]:
    want = {w.upper() for w in watchlist}
    out = []
    for day, items in day_rows.items():
        for r in items:
            sym = (r.get("symbol") or "").upper()
            if sym not in want:
                continue
            when = {"time-pre-market": "before the open", "time-after-hours": "after the close"}.get(r.get("time"), "")
            det = [{"name": "EPS consensus", "forecast": _clean(r.get("epsForecast")), "previous": "", "actual": ""}] \
                if _clean(r.get("epsForecast")) else []
            out.append(Event(day, "", f"{sym} earnings" + (f" ({when})" if when else ""), 2, f"earn_{sym}",
                             f"{_clean(r.get('name'))} reports; guidance moves the sector.", ["nasdaq"], det))
    return out


def options_expiry(first: dt.date, last: dt.date) -> list[Event]:
    out, day = [], first
    while day <= last:
        if day.weekday() == 4 and 15 <= day.day <= 21:                 # third Friday
            if day.month in (3, 6, 9, 12):
                out.append(Event(day, "16:00", "Triple witching (index futures + options expiry)", 2, "opex",
                                 "Heavy volume and pinning into the close; index rebalances.", ["computed"]))
            else:
                out.append(Event(day, "16:00", "Monthly options expiry", 3, "opex", "", ["computed"]))
        day += dt.timedelta(days=1)
    return out


# ------------------------------------------------------------------ merge
def merge(rows: list[dict], today: dt.date | None = None) -> list[Event]:
    """Raw rows -> one Event per (day, key). Unknown US rows stay as tier 3 (tier 2 when
    forexfactory grades them High)."""
    by: dict[tuple, Event] = {}
    for r in sorted(rows, key=lambda r: (r["date"], r["source"] != "forexfactory", r["time"] or "99")):
        c = classify(r["name"])
        if c and c[0] == "skip":
            continue
        if c:
            key, tier, label, why = c
        elif r["country"] != "US":
            continue
        else:
            key, tier, label, why = "", (2 if r["impact"] == "High" else 3), r["name"], ""
        if r["country"] != "US" and key != "foreign_cb":
            continue
        if key == "holiday":
            label = re.sub(r"^(united states|holiday) - ", "", r["name"], flags=re.I)
            label = "US bank holiday" if label.lower() == "bank holiday" else f"US holiday: {label}"
        elif key == "foreign_cb":
            label = f"{r['country']} {r['name']}"
        elif key == "fed_chair":
            label = re.sub(r"^(speech|testimony|discussion) - ", lambda m: m.group(1).title() + ": ", r["name"], flags=re.I)
        ident = (r["date"], key or r["name"].lower(), r["country"] if key == "foreign_cb" else "")
        ev = by.get(ident)
        if ev is None:
            ev = by[ident] = Event(r["date"], r["time"], label, tier, key, why, [], [], r["country"])
        if r["source"] not in ev.sources:
            ev.sources.append(r["source"])
        if not ev.time and r["time"]:
            ev.time = r["time"]
        if key == "holiday" and (ev.title == "US bank holiday" or "early close" in r["name"].lower()):
            ev.title = label                          # the named holiday beats "bank holiday"
        if (r["forecast"] or r["previous"] or r["actual"]) and (not key or _DETAIL.search(r["name"])):
            _add_detail(ev, r)
    for ev in by.values():
        _pick_details(ev, today or dt.date.max)
    return list(by.values())


def _add_detail(ev: Event, r: dict) -> None:
    d = {"name": r["name"], "forecast": r["forecast"], "previous": r["previous"], "actual": r["actual"],
         "source": r["source"]}
    if d not in ev.details:
        ev.details.append(d)


def _pick_details(ev: Event, today: dt.date) -> None:
    """One source's numbers per event, so a release is not listed twice under two labellings.
    Past days: Nasdaq when it has the published actual. Otherwise forexfactory (it says m/m, y/y)."""
    by: dict[str, list[dict]] = {}
    for d in ev.details:
        by.setdefault(d["source"], []).append(d)
    if len(by) > 1:
        nq = by.get("nasdaq", [])
        if ev.date < today and any(d["actual"] for d in nq):
            ev.details = nq
        else:
            ev.details = by.get("forexfactory") or next(iter(by.values()))
    ev.details = ev.details[:4]
    _label_pairs(ev.details)


def _label_pairs(details: list[dict]) -> None:
    """Nasdaq lists the monthly and the yearly rate of a price index under one name. Where exactly
    two rows share a name and both are percentages, the smaller one is the monthly rate."""
    names: dict[str, list[dict]] = {}
    for d in details:
        names.setdefault(d["name"].lower(), []).append(d)
    for name, pair in names.items():
        if len(pair) != 2 or not re.search(r"cpi|pce|ppi|hourly earnings", name):
            continue
        try:
            vals = [abs(float((d["previous"] or d["forecast"]).rstrip("%"))) for d in pair]
        except ValueError:
            continue
        if vals[0] == vals[1] or not all((d["previous"] or d["forecast"]).endswith("%") for d in pair):
            continue
        lo, hi = (pair[0], pair[1]) if vals[0] < vals[1] else (pair[1], pair[0])
        lo["name"] += " m/m"
        hi["name"] += " y/y"


# ------------------------------------------------------------------ build
def build(today: dt.date | None = None, horizon_days: int = 14, watchlist: list[str] | None = None,
          lookback_days: int = 3) -> Calendar:
    """Fetch every source and merge. today is the New York date."""
    today = today or dt.datetime.now(ET_TZ).date()
    first, last = today - dt.timedelta(days=lookback_days), today + dt.timedelta(days=horizon_days)
    ok, failed, notes = [], {}, []
    rows: list[dict] = []
    events: list[Event] = []

    def attempt(name, fn):
        try:
            got = fn()
            ok.append(name)
            return got
        except Exception as e:                       # a source that is down must not sink the brief
            failed[name] = f"{type(e).__name__}: {e}"[:200]
            return None

    ff = attempt("forexfactory", lambda: parse_forexfactory(json.loads(_get_cached(FF_URL, "forexfactory_thisweek.json"))))
    fed = attempt("fed", lambda: parse_fed(json.loads(_get(FED_URL).content.decode("utf-8-sig"))["events"], first, last))
    bea = attempt("bea", lambda: parse_bea(_get(BEA_URL).text, first, last))
    anchors = [r for part in (ff, fed, bea) if part for r in part]
    rows += [r for r in anchors if first <= r["date"] <= last]

    def nasdaq_days(url):
        days = [first + dt.timedelta(days=i) for i in range((last - first).days + 2)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            got = pool.map(lambda d: (d, ((_get(url.format(date=d.isoformat())).json().get("data") or {})
                                          .get("rows") or [])), days)
            return dict(got)

    nd = attempt("nasdaq", lambda: nasdaq_days(NASDAQ_ECON_URL))
    if nd:
        shift, verified = nasdaq_shift(nd, anchors)
        if not verified:
            notes.append("Nasdaq calendar dates could not be cross-checked against another source today "
                         "(assumed its usual one-day offset).")
        rows += [r for r in parse_nasdaq(nd, shift) if first <= r["date"] <= last]

    events += merge(rows, today)
    tre = attempt("treasury", lambda: parse_treasury(_get(TREASURY_URL).text, first, last))
    events += tre or []
    if watchlist:
        earn = attempt("earnings", lambda: parse_earnings(
            {d: v for d, v in nasdaq_days(NASDAQ_EARN_URL).items() if today <= d <= last}, watchlist))
        events += earn or []
    events += options_expiry(today, last)
    events.sort(key=lambda e: (e.date, e.time or "99:99", e.tier, e.title))
    return Calendar(today, events, ok, failed, notes)
