#!/usr/bin/env python3
"""Scheduled daily market brief: the event calendar plus a news digest, sent by email.

    daily_brief.py                 run now and send
    daily_brief.py --dry-run       run now, write the HTML to outputs/, send nothing
    daily_brief.py --no-research   calendar only (no crawl, no language model)
    daily_brief.py --scheduled     what launchd calls: only acts at [schedule].time_et, once per day
    daily_brief.py --install       install the launchd job (~/Library/LaunchAgents)
    daily_brief.py --uninstall     remove it

The brief has three parts:
  1. the calendar (econ_calendar.py): today's releases, the latest results, the next two weeks.
     It needs neither the crawl nor the model, so it is sent even when those fail.
  2. the news digest: the tool's research pipeline (app.run_research) on a topic built from the
     calendar and the standing themes in daily_brief.toml, then a summary by the local model.
  3. run health: sites that blocked the crawl (bot protection / human check), sites and calendar
     sources that failed. Blocked sites also go into the subject line.

Settings: daily_brief.toml. State: .daily_brief_state.json. Log: .daily_brief.log.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import html
import json
import os
import plistlib
import re
import smtplib
import ssl
import subprocess
import sys
import threading
import time
import tomllib
import traceback
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import econ_calendar as ec

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "daily_brief.toml"
STATE_FILE = HERE / ".daily_brief_state.json"
HISTORY_FILE = HERE / ".daily_brief_history.json"
HISTORY_KEEP_DAYS = 21
LOG_FILE = HERE / ".daily_brief.log"
SMTP_ENV_FILE = HERE / ".smtp.env"
OUTPUT_DIR = HERE / "outputs"
LABEL = "com.webai.daily-brief"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
ET = ec.ET_TZ


def log(msg: str) -> None:
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        raise SystemExit(f"{CONFIG_FILE.name} is missing: copy daily_brief.example.toml to it and fill in [email].")
    with open(CONFIG_FILE, "rb") as f:
        return tomllib.load(f)


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=1))


# ------------------------------------------------------------------ history (the rolling week)
def load_history() -> list[dict]:
    """Past digests, oldest first: {date, regime, regime_reason, stories: [{headline, what, direction, url}]}."""
    try:
        return json.loads(HISTORY_FILE.read_text())
    except (OSError, ValueError):
        return []


def history_entry(day: dt.date, research: dict) -> dict | None:
    dg = (research or {}).get("digest") or {}
    if not dg.get("stories"):
        return None
    arts = {a["n"]: a for a in research.get("articles", [])}
    stories = []
    for st in dg["stories"][:5]:
        url = next((arts[n]["url"] for n in st.get("sources", []) if n in arts), "")
        stories.append({"headline": str(st.get("headline", "")), "what": str(st.get("what", "")),
                        "direction": str(st.get("direction", "neutral")).lower(), "url": url})
    return {"date": day.isoformat(), "regime": str(dg.get("regime", "mixed")).lower(),
            "regime_reason": str(dg.get("regime_reason", "")), "stories": stories}


def save_history(history: list[dict], entry: dict | None, today: dt.date) -> list[dict]:
    if entry:
        history = [h for h in history if h.get("date") != entry["date"]] + [entry]
    cutoff = (today - dt.timedelta(days=HISTORY_KEEP_DAYS)).isoformat()
    history = sorted((h for h in history if h.get("date", "") >= cutoff), key=lambda h: h["date"])
    HISTORY_FILE.write_text(json.dumps(history, indent=1, ensure_ascii=False))
    return history


def gap_since(history: list[dict], today: dt.date, max_days: int = 7) -> dt.date | None:
    """The day of the last digest when at least one day was missed since (None: yesterday is
    covered, or there is no history yet). Never further back than max_days."""
    past = [dt.date.fromisoformat(h["date"]) for h in history if h.get("date", "") < today.isoformat()]
    if not past or (today - max(past)).days <= 1:
        return None
    return max(max(past), today - dt.timedelta(days=max_days))


# ------------------------------------------------------------------ schedule
def _hhmm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def due(cfg: dict, state: dict, now_et: dt.datetime) -> tuple[bool, str]:
    """Should the scheduled run act now? (yes/no, why)."""
    sc = cfg.get("schedule", {})
    if sc.get("days", "all") == "weekdays" and now_et.weekday() >= 5:
        return False, "weekend"
    if state.get("last_sent_et") == now_et.date().isoformat():
        return False, "already sent today"
    h, m = _hhmm(sc.get("time_et", "07:00"))
    start = now_et.replace(hour=h, minute=m, second=0, microsecond=0)
    if now_et < start:
        return False, f"before {h:02d}:{m:02d} ET"
    if now_et > start + dt.timedelta(hours=float(sc.get("catch_up_hours", 6))):
        return False, "past the catch-up window"
    return True, "due"


def local_fire_times(time_et: str, year: int | None = None) -> list[tuple[int, int]]:
    """This Mac's wall-clock times that equal time_et in New York, in winter and in summer.
    launchd schedules in local time; the --scheduled gate picks the one that is right today."""
    h, m = _hhmm(time_et)
    year = year or dt.date.today().year
    out = []
    for month in (1, 7):
        local = dt.datetime(year, month, 15, h, m, tzinfo=ET).astimezone()
        if (local.hour, local.minute) not in out:
            out.append((local.hour, local.minute))
    return sorted(out)


def install(cfg: dict) -> None:
    times = local_fire_times(cfg.get("schedule", {}).get("time_et", "07:00"))
    plist = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(HERE / "daily_brief.py"), "--scheduled"],
        "WorkingDirectory": str(HERE),
        "StartCalendarInterval": [{"Hour": h, "Minute": m} for h, m in times],
        "StandardOutPath": str(LOG_FILE),
        "StandardErrorPath": str(LOG_FILE),
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                                 "PYTHONUNBUFFERED": "1"},
        "ProcessType": "Background",
    }
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    with open(PLIST, "wb") as f:
        plistlib.dump(plist, f)
    r = subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"launchctl bootstrap failed: {r.stderr.strip()}")
    print(f"Installed {PLIST}")
    print("Runs at " + " and ".join(f"{h:02d}:{m:02d}" for h, m in times) + " local time "
          f"(= {cfg['schedule']['time_et']} New York in winter / summer; the job sends once per day).")


def uninstall() -> None:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    PLIST.unlink(missing_ok=True)
    print(f"Removed {PLIST}")


# ------------------------------------------------------------------ calendar text
def fmt_details(e: ec.Event, with_actual: bool = False) -> str:
    parts = []
    for d in e.details:
        bits = []
        if with_actual and d.get("actual"):
            bits.append(f"actual {d['actual']}")
        if d.get("forecast"):
            bits.append(f"forecast {d['forecast']}")
        if d.get("previous"):
            bits.append(f"previous {d['previous']}")
        if bits:
            parts.append(f"{d['name']}: {', '.join(bits)}")
    return "; ".join(parts)


def events_text(cal: ec.Calendar, days: int) -> str:
    """The calendar as plain lines, for the model prompts."""
    lines = []
    for e in cal.between(cal.today, cal.today + dt.timedelta(days=days), 2):
        when = "today" if e.date == cal.today else e.date.strftime("%a %b %d")
        det = fmt_details(e)
        lines.append(f"- {when} {e.time + ' ET' if e.time else ''}: {e.title}" + (f" ({det})" if det else ""))
    for e in cal.results():
        det = fmt_details(e, with_actual=True)
        lines.append(f"- released {e.date.strftime('%a %b %d')}: {e.title}" + (f" ({det})" if det else ""))
    return "\n".join(lines) or "- no major scheduled events in this window"


# ------------------------------------------------------------------ research + digest
def _json_from(raw: str):
    raw = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S).replace("```json", "").replace("```", "").strip()
    try:
        return json.loads(raw)
    except ValueError:
        a, b = raw.find("{"), raw.rfind("}")
        if a >= 0 and b > a:
            return json.loads(raw[a:b + 1])
        raise


def classify_issues(app, issues: list[str]) -> tuple[list[dict], list[dict]]:
    """The pipeline's issue lines -> (blocked sites, other failures)."""
    blocked, failed = [], []
    for line in issues:
        m = re.match(r"(Crawl|Search)\s+(\S+?):\s*(.*)", line, re.S)
        site, err = (m.group(2), m.group(3)) if m else ("", line)
        item = {"site": site, "error": err.strip()[:220]}
        (blocked if app._looks_like_block(err) else failed).append(item)
    return blocked, failed


def run_research(cfg: dict, cal: ec.Calendar, since: dt.date | None = None) -> dict:
    """Crawl + score + summarize. Never raises: what went wrong is in the returned dict."""
    rc = cfg.get("research", {})
    out = {"ran": False, "error": "", "digest": None, "articles": [], "blocked": [], "failed": [],
           "models": "", "minutes": 0.0, "log_tail": "", "since": since.isoformat() if since else ""}
    # Days were missed: read and keep half as many articles again, to cover the gap.
    focus = int(cfg.get("calendar", {}).get("horizon_days", 14))    # the news looks at these days' events
    grow = 1.5 if since else 1.0
    n_read = int(int(rc.get("max_articles", 12)) * grow)
    n_digest = int(int(rc.get("digest_articles", 8)) * grow)
    t0 = time.time()
    try:
        import requests
        base = rc.get("provider_url", "http://localhost:1234").rstrip("/")
        try:
            models = [m["id"] for m in requests.get(f"{base}/v1/models", timeout=8).json().get("data", [])]
        except Exception as e:
            out["error"] = f"The language model server at {base} did not answer ({type(e).__name__}). Is LM Studio running with its local server on?"
            return out
        if not models:
            out["error"] = f"The language model server at {base} lists no models."
            return out

        log("loading the research pipeline (app.py)")
        import app                                   # builds the Gradio UI objects, does not start a server
        import prompts
        app.set_provider_base(base)
        app.set_interactive_resolve(False)           # nobody is there to solve a human check: record it instead
        app.save_sites = lambda *_a, **_k: None      # leave the UI's saved site list alone
        app._research_results = []
        model = rc.get("model", "auto")
        ext = app.pick_stage_model("extraction", models, model)
        ref = app.pick_stage_model("refinement", models, model)
        out["models"] = ext if ext == ref else f"{ext} + {ref}"

        topic = prompts.brief_topic(cal.today.isoformat(), cal.today.strftime("%A"),
                                    events_text(cal, focus), rc.get("themes", []),
                                    since=since.strftime("%A %B %d") if since else "")
        stop = app.StopFlag()
        limit = float(rc.get("max_minutes", 45)) * 60
        timer = threading.Timer(limit, stop.stop)
        timer.daemon = True
        timer.start()
        last_log, shown = "", 0
        try:
            for step in app.run_research(topic, list(rc.get("sites", [])), n_read,
                                         model, "", crawl_depth=int(rc.get("crawl_depth", 1)), stop_flag=stop):
                last_log = step[0] or last_log
                lines = last_log.split("\n")
                for line in lines[shown:]:
                    log("  " + line)
                shown = len(lines)
        finally:
            timer.cancel()
        out["ran"] = True
        out["log_tail"] = "\n".join(last_log.split("\n")[-8:])
        out["blocked"], out["failed"] = classify_issues(app, list(app._research_issues))
        for site in re.findall(r"Found 0 (?:links|results) from (\S+)", last_log):
            site = site.removeprefix("www.")
            if not any(x["site"] == site for x in out["blocked"] + out["failed"]):
                out["failed"].append({"site": site, "error": "returned nothing (no links / no search results)"})
        results = list(app._research_results)
        if stop.stopped:
            out["error"] = f"The crawl was stopped after {rc.get('max_minutes', 45)} minutes."
        if not results:
            out["error"] = out["error"] or "The crawl found no relevant articles."
            return out

        # Notes per article, then one synthesis.
        notes, fetch_fail = [], {}
        for r in results[: n_digest * 2]:
            if len(notes) >= n_digest:
                break
            url = r["url"]
            dom = urlparse(url).netloc.removeprefix("www.")
            try:
                body = app.fetch_url(url, app.build_session_for_url(url, ""))[:3500]
            except Exception as e:
                fetch_fail[dom] = str(e)[:160]
                continue
            try:
                note = _json_from(app.chat(prompts.brief_article_note(topic, r["title"], body), ext))
            except Exception as e:
                log(f"  note failed for {url}: {e}")
                continue
            if not note.get("relevant", True) or not note.get("what"):
                continue
            notes.append({"n": len(notes) + 1, "title": r["title"][:110], "url": app.resolve_google_news_url(url),
                          "site": dom, "what": str(note.get("what", "")), "why": str(note.get("why", "")),
                          "kind": str(note.get("kind", ""))})
            log(f"  note {len(notes)}: {r['title'][:70]}")
        for dom, err in fetch_fail.items():
            item = {"site": dom, "error": "article text could not be read: " + err}
            (out["blocked"] if app._looks_like_block(err) else out["failed"]).append(item)
        out["articles"] = notes
        if not notes:
            out["error"] = "No article text could be read for the digest."
            return out
        notes_text = "\n".join(f"{n['n']}. [{n['kind'] or 'note'}] {n['title']} ({n['site']})\n   {n['what']}\n   {n['why']}"
                               for n in notes)
        raw = app.chat(prompts.brief_synthesis(cal.today.isoformat(), events_text(cal, focus), notes_text,
                                               rc.get("language", "English")), ref)
        try:
            out["digest"] = _json_from(raw)
        except ValueError:
            out["digest"] = {"text": raw.strip()}
    except Exception as e:
        out["error"] = out["error"] or f"{type(e).__name__}: {e}"
        log(traceback.format_exc())
    finally:
        out["minutes"] = round((time.time() - t0) / 60, 1)
    return out


# ------------------------------------------------------------------ HTML
CSS = """
body{margin:0;padding:0;background:#f4f5f7;color:#1c1e21;font:15px/1.5 -apple-system,'Segoe UI',Helvetica,Arial,sans-serif}
.wrap{max-width:720px;margin:0 auto;padding:18px 16px 28px}
h1{font-size:21px;margin:0 0 2px}h2{font-size:16px;margin:26px 0 8px;padding-bottom:5px;border-bottom:1px solid #d5d8de}
.sub{color:#667085;font-size:13px}.card{background:#fff;border:1px solid #e1e4ea;border-radius:10px;padding:12px 14px;margin:10px 0}
table{border-collapse:collapse;width:100%}td,th{padding:7px 8px;text-align:left;vertical-align:top;border-bottom:1px solid #e6e8ee;font-size:14px}
th{font-size:12px;color:#667085;font-weight:600;text-transform:uppercase;letter-spacing:.03em}
td:first-child,th:first-child{width:96px}td:nth-child(2),th:nth-child(2){width:30px}td.day{width:auto}
.t{white-space:nowrap;font-variant-numeric:tabular-nums;color:#475467}.loc{color:#98a2b3;font-size:12px}
.t1{font-weight:700}.b1,.b2,.b3,.on,.off,.mix{display:inline-block;border-radius:4px;padding:0 6px;font-size:11px;font-weight:700;line-height:18px}
.b1{background:#fde2e1;color:#b42318}.b2{background:#fdf0d5;color:#93580a}.b3{background:#e7e9ee;color:#555e6c}
.on{background:#d9f2e1;color:#11633a}.off{background:#fde2e1;color:#b42318}.mix{background:#e7e9ee;color:#555e6c}
.num{color:#475467;font-size:13px}.why{color:#667085;font-size:13px}
.warn{background:#fff4e0;border:1px solid #f0c36d;color:#6b4500;border-radius:10px;padding:12px 14px;margin:12px 0}
.err{background:#fde9e7;border:1px solid #f0a59f;color:#7a1c14;border-radius:10px;padding:12px 14px;margin:12px 0}
.day{font-weight:700;background:#eef0f4}a{color:#1a5fb4}.foot{color:#667085;font-size:12px;margin-top:26px}
ul{margin:6px 0;padding-left:20px}li{margin:3px 0}
@media (prefers-color-scheme: dark){
body{background:#15171a;color:#e6e8eb}.card{background:#1e2126;border-color:#32363d}h2{border-color:#32363d}
td,th{border-color:#2c3036}.sub,.why,th,.foot{color:#9aa3af}.t,.num{color:#b6bdc8}.loc{color:#7d8591}
.b1,.off{background:#5a1f1b;color:#ffb4ab}.b2{background:#55400f;color:#ffd58a}.b3,.mix{background:#343941;color:#c3c9d2}
.on{background:#174a2c;color:#9be3b5}.warn{background:#3d2f10;border-color:#7a5c17;color:#ffdf9e}
.err{background:#4a1c18;border-color:#8a3a33;color:#ffc9c2}.day{background:#262a30}a{color:#7db4ff}}
"""


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def when_cell(e: ec.Event, local_tz) -> str:
    if not e.time:
        return '<span class="t">all day</span>'
    h, m = _hhmm(e.time)
    et = dt.datetime(e.date.year, e.date.month, e.date.day, h, m, tzinfo=ET)
    loc = et.astimezone(local_tz)
    plus = " +1d" if loc.date() > et.date() else (" -1d" if loc.date() < et.date() else "")
    return f'<span class="t">{e.time} ET</span><br><span class="loc">{loc:%H:%M}{plus} local</span>'


def numbers_html(e: ec.Event, with_actual: bool) -> str:
    rows = []
    for d in e.details:
        bits = []
        if with_actual and d.get("actual"):
            bits.append(f"<b>{esc(d['actual'])}</b>")
        if d.get("forecast"):
            bits.append(f"fcst {esc(d['forecast'])}")
        if d.get("previous"):
            bits.append(f"prev {esc(d['previous'])}")
        if bits:
            rows.append(f"{esc(d['name'])}: {' · '.join(bits)}")
    return "<br>".join(rows)


def event_row(e: ec.Event, local_tz, with_actual=False, show_why=True) -> str:
    nums = numbers_html(e, with_actual)
    why = f'<div class="why">{esc(e.why)}</div>' if show_why and e.why and e.tier == 1 else ""
    return (f'<tr><td>{when_cell(e, local_tz)}</td><td><span class="b{e.tier}">T{e.tier}</span></td>'
            f'<td><span class="{"t1" if e.tier == 1 else ""}">{esc(e.title)}</span>{why}'
            + (f'<div class="num">{nums}</div>' if nums else "") + "</td></tr>")


def render(cal: ec.Calendar, research: dict | None, cfg: dict, now_et: dt.datetime,
           history: list[dict] | None = None) -> tuple[str, str]:
    """(subject, html)."""
    local_tz = dt.datetime.now().astimezone().tzinfo
    horizon = int(cfg.get("calendar", {}).get("horizon_days", 14))
    far = max(horizon, int(cfg.get("calendar", {}).get("far_days", 28)))
    today = cal.today
    blocked = (research or {}).get("blocked", [])
    blocked_sites = sorted({b["site"] for b in blocked if b["site"]})
    p: list[str] = []
    p.append(f'<h1>Market Brief</h1><div class="sub">{today:%A, %B %d, %Y} (New York) · sent {now_et:%H:%M} ET</div>')

    if blocked_sites:
        items = "".join(f"<li><b>{esc(b['site'])}</b>: {esc(b['error'])}</li>" for b in blocked)
        p.append('<div class="warn"><b>Blocked by bot protection: ' + esc(", ".join(blocked_sites)) + "</b>"
                 f"<ul>{items}</ul>These sites asked for a human check or refused the crawler, so today's digest has "
                 "nothing from them. To clear it: open the Web AI Tool, start a research run on that site with "
                 "&ldquo;Solve human-checks manually&rdquo; ticked and pass the check in the Resolve panel "
                 "(the tool keeps the clearance for later runs), or sign in to the site in Chrome.</div>")

    # Countdown to the tier 1 events.
    t1 = [e for e in cal.between(today, today + dt.timedelta(days=far), 1)]
    if t1:
        def away(e):
            n = (e.date - today).days
            return "today" if n == 0 else ("tomorrow" if n == 1 else f"in {n} days")
        chips = " · ".join(f"<b>{esc(e.title)}</b> {away(e)} ({e.date:%a %b %d})" for e in t1[:5])
        p.append(f'<div class="card"><span class="sub">Next top-tier events</span><br>{chips}</div>')

    p.append("<h2>Today</h2>")
    todays = cal.on(today, 3)
    if todays:
        p.append('<table><tr><th>Time</th><th></th><th>Event</th></tr>'
                 + "".join(event_row(e, local_tz) for e in todays) + "</table>")
    else:
        p.append('<div class="sub">No scheduled US releases today.</div>')

    res = cal.results()
    if res:
        p.append(f"<h2>Latest results ({res[0].date:%a %b %d})</h2>")
        p.append('<table><tr><th>Time</th><th></th><th>Release</th></tr>'
                 + "".join(event_row(e, local_tz, with_actual=True, show_why=False) for e in res) + "</table>")

    p.append(f"<h2>Next {horizon} days</h2>")
    ahead = cal.between(today + dt.timedelta(days=1), today + dt.timedelta(days=horizon), 2)
    if ahead:
        rows, day = [], None
        for e in ahead:
            if e.date != day:
                day = e.date
                rows.append(f'<tr><td colspan="3" class="day">{day:%A, %b %d}</td></tr>')
            rows.append(event_row(e, local_tz, show_why=False))
        p.append("<table>" + "".join(rows) + "</table>")
    else:
        p.append('<div class="sub">Nothing major on the calendar.</div>')

    # Beyond the detailed window: the dates to plan around, so a brief stays useful for weeks
    # if the next ones do not arrive.
    if far > horizon:
        later = [e for e in cal.between(today + dt.timedelta(days=horizon + 1), today + dt.timedelta(days=far), 2)
                 if e.tier == 1 or e.key in ("fomc_minutes", "holiday", "opex") or e.key.startswith("earn_")]
        p.append(f"<h2>Worth noting: weeks 3-4 (to {today + dt.timedelta(days=far):%b %d})</h2>")
        if later:
            p.append("<table>" + "".join(
                f'<tr><td><span class="t">{e.date:%a %b %d}</span>' + (f'<br><span class="loc">{e.time} ET</span>' if e.time else "")
                + f'</td><td><span class="b{e.tier}">T{e.tier}</span></td>'
                f'<td><span class="{"t1" if e.tier == 1 else ""}">{esc(e.title)}</span></td></tr>' for e in later) + "</table>")
        else:
            p.append('<div class="sub">Nothing published yet for this window.</div>')

    # News digest.
    if research is not None:
        if research.get("since"):
            p.append(f'<div class="warn">No brief was written since {dt.date.fromisoformat(research["since"]):%A, %b %d}. '
                     "Today's crawl was widened to cover the gap, but it reads what the sites show today, "
                     "so news from the missed days may be incomplete.</div>")
        p.append("<h2>Market read</h2>")
        dg = research.get("digest")
        if dg and dg.get("text"):
            p.append(f'<div class="card">{esc(dg["text"]).replace(chr(10), "<br>")}</div>')
        elif dg:
            regime = str(dg.get("regime", "mixed")).lower()
            cls = {"risk-on": "on", "risk-off": "off"}.get(regime, "mix")
            p.append(f'<div class="card"><span class="{cls}">{esc(regime.upper())}</span> {esc(dg.get("regime_reason", ""))}</div>')
            arts = {a["n"]: a for a in research.get("articles", [])}
            for s in dg.get("stories", [])[:5]:
                d = str(s.get("direction", "neutral")).lower()
                cls = {"risk-on": "on", "risk-off": "off"}.get(d, "mix")
                src = " ".join(f'<a href="{esc(arts[n]["url"])}">[{n}]</a>' for n in s.get("sources", []) if n in arts)
                p.append(f'<div class="card"><b>{esc(s.get("headline", ""))}</b> <span class="{cls}">{esc(d)}</span>'
                         f'<div>{esc(s.get("what", ""))}</div>'
                         f'<div class="why"><b>Chain:</b> {esc(s.get("chain", ""))}</div>'
                         f'<div class="why"><b>Impact:</b> {esc(s.get("impact", ""))} {src}</div></div>')
            watch = [w for w in dg.get("watch", []) if w.get("event")]
            if watch:
                p.append("<h2>What to watch</h2>")
                for w in watch[:5]:
                    p.append(f'<div class="card"><b>{esc(w.get("event"))}</b>'
                             f'<div>{esc(w.get("expectation", ""))}</div>'
                             f'<div class="why"><b>If it surprises:</b> {esc(w.get("if_surprise", ""))}</div></div>')
        if research.get("error"):
            p.append(f'<div class="err"><b>News digest incomplete.</b> {esc(research["error"])}</div>')
        if research.get("articles"):
            p.append("<h2>Sources</h2><ul>" + "".join(
                f'<li>[{a["n"]}] <a href="{esc(a["url"])}">{esc(a["title"])}</a> <span class="sub">{esc(a["site"])}</span></li>'
                for a in research["articles"]) + "</ul>")
            p.append('<div class="sub">The written part is produced by a local language model from the articles above; '
                     "check a number against its source before acting on it. Calendar dates come from the published calendars.</div>")

    # The rolling week: what the previous briefs said, so one mail carries the week.
    week = [h for h in (history or []) if (today - dt.timedelta(days=7)).isoformat() <= h.get("date", "") < today.isoformat()]
    if week:
        p.append("<h2>Past 7 days</h2>")
        trail = " → ".join(f'{dt.date.fromisoformat(h["date"]):%a} <span class="{ {"risk-on": "on", "risk-off": "off"}.get(h["regime"], "mix") }">{esc(h["regime"])}</span>'
                            for h in week)
        p.append(f'<div class="card">{trail}</div>')
        for h in reversed(week):
            cls = {"risk-on": "on", "risk-off": "off"}.get(h["regime"], "mix")
            items = "".join(
                "<li>" + (f'<a href="{esc(st["url"])}">{esc(st["headline"])}</a>' if st.get("url") else f'<b>{esc(st["headline"])}</b>')
                + f' <span class="why">{esc(st.get("what", ""))}</span></li>' for st in h.get("stories", []))
            p.append(f'<div class="card"><b>{dt.date.fromisoformat(h["date"]):%A, %b %d}</b> <span class="{cls}">{esc(h["regime"])}</span> '
                     f'<span class="why">{esc(h.get("regime_reason", ""))}</span><ul>{items}</ul></div>')
        have = {h["date"] for h in week}
        missing = [d for d in (today - dt.timedelta(days=i) for i in range(1, 8)) if d.isoformat() not in have and d.weekday() < 5
                   and d.isoformat() > min(h["date"] for h in history)]      # not the days before the first brief
        if missing:
            p.append('<div class="sub">No digest on ' + ", ".join(f"{d:%a %b %d}" for d in sorted(missing)) + ".</div>")

    # Run health.
    health = []
    if research is not None:
        health.append(f"Research: {'ran' if research.get('ran') else 'did not run'}, {research.get('minutes', 0)} min"
                      + (f", model {esc(research['models'])}" if research.get("models") else ""))
        if blocked_sites:
            health.append("Blocked: " + esc(", ".join(blocked_sites)))
        for f in research.get("failed", []):
            health.append(f"Failed: {esc(f['site'])} ({esc(f['error'])})")
    health.append("Calendar sources: " + esc(", ".join(cal.ok) or "none"))
    for src, err in cal.failed.items():
        health.append(f"Calendar source failed: {esc(src)} ({esc(err)})")
    health += [esc(n) for n in cal.notes]
    p.append('<div class="foot"><b>Run health</b><br>' + "<br>".join(health)
             + "<br>T1 = moves every asset · T2 = moves rates or a sector · T3 = minor. Times are New York (ET) with this Mac's local time below.</div>")

    heads = [e.title for e in cal.on(today, 1)]
    subject = f"Market Brief {today:%a %b %d}"
    if heads:
        subject += ": " + ", ".join(heads[:2]) + " today"
    elif t1:
        n = (t1[0].date - today).days
        subject += f": {t1[0].title} " + ("tomorrow" if n == 1 else f"in {n} days")
    if blocked_sites:
        subject = f"[{len(blocked_sites)} site{'s' if len(blocked_sites) > 1 else ''} blocked] " + subject
    doc = ('<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
           '<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">'
           f"<style>{CSS}</style></head><body><div class=\"wrap\">{''.join(p)}</div></body></html>")
    return subject, doc


def html_to_text(doc: str) -> str:
    t = re.sub(r"<style.*?</style>", "", doc, flags=re.S)
    t = re.sub(r"<(br|/tr|/h1|/h2|/div|/li|/table)[^>]*>", "\n", t)
    t = re.sub(r"</t[dh]>", "  ", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    return re.sub(r"\n\s*\n+", "\n\n", t).strip()


# ------------------------------------------------------------------ mail
def build_message(cfg: dict, subject: str, doc: str) -> EmailMessage:
    em = cfg.get("email", {})
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = em.get("from", "Market Brief <brief@localhost>")
    msg["To"] = ", ".join(em.get("to", []))
    msg["Date"] = formatdate(localtime=True)
    msg["Auto-Submitted"] = "auto-generated"
    msg["X-ML-Kind"] = "brief"
    msg.set_content(html_to_text(doc))
    msg.add_alternative(doc, subtype="html")
    return msg


def _smtp_env() -> dict:
    env = {}
    for line in SMTP_ENV_FILE.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip().removeprefix("export ").strip()] = v.strip().strip("'\"")
    return env


def send(cfg: dict, msg: EmailMessage) -> str:
    """Deliver; returns how. Raises when no way worked."""
    if not msg["To"]:
        raise RuntimeError("no recipient in [email].to")
    errors = []
    relay = cfg.get("email", {}).get("relay", "")
    if relay and ":" in relay:
        host, folder = relay.split(":", 1)
        # zz_ sorts after the service's own mails: its outbox stops at the first mail that fails,
        # so a brief that cannot be delivered must never sit in front of a trading alert.
        name = f"zz_webai_brief_{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%S}_{os.getpid()}"
        cmd = f"cat > '{folder}/{name}.part' && mv '{folder}/{name}.part' '{folder}/{name}.eml'"
        try:
            r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, cmd],
                               input=bytes(msg), capture_output=True, timeout=90)
            if r.returncode == 0:
                return _await_relay(host, f"{folder}/{name}.eml")
            errors.append(f"relay {host}: {r.stderr.decode(errors='replace').strip()[:200]}")
        except Exception as e:
            errors.append(f"relay {host}: {type(e).__name__}: {e}")
    if SMTP_ENV_FILE.exists():
        try:
            env = _smtp_env()
            port = int(env.get("NOTIFY_SMTP_PORT", "587"))
            ctx = ssl.create_default_context()
            if port == 465:
                s = smtplib.SMTP_SSL(env["NOTIFY_SMTP_HOST"], port, context=ctx, timeout=30)
            else:
                s = smtplib.SMTP(env["NOTIFY_SMTP_HOST"], port, timeout=30)
                s.starttls(context=ctx)
            with s:
                if env.get("NOTIFY_SMTP_USER"):
                    s.login(env["NOTIFY_SMTP_USER"], env.get("NOTIFY_SMTP_PASSWORD", ""))
                s.send_message(msg)
            return "sent by SMTP from this Mac"
        except Exception as e:
            errors.append(f"smtp: {type(e).__name__}: {e}")
    raise RuntimeError("mail not sent: " + ("; ".join(errors) or "no [email].relay and no .smtp.env"))


def _await_relay(host: str, path: str, wait_s: int = 150) -> str:
    """The notify service deletes a mail from its outbox once it is delivered."""
    end = time.time() + wait_s
    while time.time() < end:
        time.sleep(15)
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, f"test -e '{path}'"],
                           capture_output=True, timeout=60)
        if r.returncode == 1:
            return f"delivered through {host}"
    return f"queued on {host} (not delivered within {wait_s}s; the notify service retries every minute)"


# ------------------------------------------------------------------ main
def run(args) -> int:
    cfg = load_config()
    if args.install:
        install(cfg)
        return 0
    if args.uninstall:
        uninstall()
        return 0
    state = load_state()
    now_et = dt.datetime.now(ET)
    if args.scheduled:
        ok, why = due(cfg, state, now_et)
        if not ok:
            log(f"scheduled: nothing to do ({why})")
            return 0
    lock = open(HERE / ".daily_brief.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another daily brief run is in progress; nothing to do")
        return 0
    state = load_state()                               # again, now that no other run can be finishing
    if args.scheduled and not due(cfg, state, now_et)[0]:
        return 0
    log(f"daily brief for {now_et.date()} (New York)")
    cal_cfg = cfg.get("calendar", {})
    horizon = max(int(cal_cfg.get("horizon_days", 14)), int(cal_cfg.get("far_days", 28)))
    cal = ec.build(now_et.date(), horizon, cal_cfg.get("watchlist", []))
    history = load_history()
    log(f"calendar: {len(cal.events)} events, sources ok {cal.ok}, failed {list(cal.failed)}")

    research = None
    if cfg.get("research", {}).get("enabled", True) and not args.no_research:
        research = run_research(cfg, cal, gap_since(history, now_et.date()))
        log(f"research: ran={research['ran']} articles={len(research['articles'])} "
            f"blocked={[b['site'] for b in research['blocked']]} error={research['error']!r}")

    subject, doc = render(cal, research, cfg, dt.datetime.now(ET), history)
    OUTPUT_DIR.mkdir(exist_ok=True)
    out = OUTPUT_DIR / f"daily_brief_{now_et.date()}.html"
    out.write_text(doc)
    log(f"wrote {out}")
    if args.dry_run:
        log(f"dry run, not sent. Subject: {subject}")
        return 0
    how = send(cfg, build_message(cfg, subject, doc))
    log(f"mail: {how}. Subject: {subject}")
    state["last_sent_et"] = now_et.date().isoformat()
    state["last_blocked"] = sorted({b["site"] for b in (research or {}).get("blocked", []) if b["site"]})
    save_state(state)
    save_history(history, history_entry(now_et.date(), research), now_et.date())
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Scheduled daily market brief by email")
    ap.add_argument("--scheduled", action="store_true", help="act only at the configured time, once per day")
    ap.add_argument("--dry-run", action="store_true", help="write the HTML, send nothing")
    ap.add_argument("--no-research", action="store_true", help="calendar only")
    ap.add_argument("--install", action="store_true", help="install the launchd job")
    ap.add_argument("--uninstall", action="store_true", help="remove the launchd job")
    args = ap.parse_args(argv)
    try:
        return run(args)
    except SystemExit:
        raise
    except Exception as e:
        log(traceback.format_exc())
        if args.dry_run or args.install or args.uninstall:
            return 1
        try:                                           # the job itself broke: say so by mail
            cfg = load_config()
            body = (f'<html><body><div class="wrap"><h1>Market Brief failed</h1><p>The daily brief could not be '
                    f"built: {esc(type(e).__name__)}: {esc(e)}</p><p>Log: {esc(LOG_FILE)}</p></div></body></html>")
            send(cfg, build_message(cfg, "Market Brief failed", body))
        except Exception:
            log(traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
