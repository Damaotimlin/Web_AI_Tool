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
from email.utils import formatdate, make_msgid, parseaddr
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
    mv = (research or {}).get("movers") or {}
    marts = {a["n"]: a for a in mv.get("articles", [])}
    highlights = [{"headline": str(h.get("headline", "")), "move": str(h.get("move", "")),
                   "url": next((marts[n]["url"] for n in h.get("sources", []) if n in marts), "")}
                  for h in mv.get("highlights", [])[:6] if h.get("headline")]
    if not dg.get("stories") and not highlights:
        return None
    arts = {a["n"]: a for a in research.get("articles", [])}
    stories = []
    for st in dg.get("stories", [])[:5]:
        url = next((arts[n]["url"] for n in st.get("sources", []) if n in arts), "")
        stories.append({"headline": str(st.get("headline", "")), "what": str(st.get("what", "")),
                        "direction": str(st.get("direction", "neutral")).lower(), "url": url})
    return {"date": day.isoformat(), "regime": str(dg.get("regime", "mixed")).lower(),
            "regime_reason": str(dg.get("regime_reason", "")), "stories": stories, "highlights": highlights}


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
        a = raw.find("{")
        if a < 0:
            raise
        try:
            return json.JSONDecoder().raw_decode(raw[a:])[0]     # the first object; the model may add text after it
        except ValueError:
            return json.loads(raw[a:raw.rfind("}") + 1])


def classify_issues(app, issues: list[str]) -> tuple[list[dict], list[dict]]:
    """The pipeline's issue lines -> (blocked sites, other failures)."""
    blocked, failed = [], []
    for line in issues:
        m = re.match(r"(Crawl|Search)\s+(\S+?):\s*(.*)", line, re.S)
        site, err = (m.group(2), m.group(3)) if m else ("", line)
        item = {"site": site, "error": err.strip()[:220]}
        (blocked if app._looks_like_block(err) else failed).append(item)
    return blocked, failed


_URL_DATE = re.compile(r"/(20\d\d)/(\d{1,2})/(\d{1,2})/")
_AGO = re.compile(r"^\s*\d+\s*(?:min(?:ute)?s?|hours?|days?)\s+ago", re.I)


def is_stale(url: str, today: dt.date, max_age_days: int) -> bool:
    """True when the URL carries a date (/2026/11/06/) older than max_age_days. Undated URLs pass."""
    m = _URL_DATE.search(url)
    if not m:
        return False
    try:
        return (today - dt.date(int(m[1]), int(m[2]), int(m[3]))).days > max_age_days
    except ValueError:
        return False


def clean_title(t: str) -> str:
    return _AGO.sub("", t or "").strip()


def crawl_pass(app, topic: str, sites: list[str], n_read: int, n_keep: int, model: str, ext: str,
               depth: int, minutes: float, chars: int, note_prompt, skip: set[str] = frozenset(),
               prefix: str = "", today: dt.date | None = None, max_age_days: int = 4) -> dict:
    """One crawl + one note per article. Returns {notes, blocked, failed, error, log_tail}."""
    r = {"notes": [], "blocked": [], "failed": [], "error": "", "log_tail": ""}
    if not sites:
        r["error"] = "No sites configured."
        return r
    app._research_results = []
    today = today or dt.date.today()
    # Drop links whose URL dates them as old before the model picks its articles, so the picks are recent.
    pick = app.ai_filter_titles
    def fresh_only(titles, *a, **k):
        keep = [t for t in titles if not is_stale(t.get("url", ""), today, max_age_days)]
        if len(keep) < len(titles):
            log(f"  {len(titles) - len(keep)} old links dropped before the model's pick")
        return pick(keep, *a, **k)
    app.ai_filter_titles = fresh_only
    stop = app.StopFlag()
    timer = threading.Timer(minutes * 60, stop.stop)
    timer.daemon = True
    timer.start()
    last_log, shown = "", 0
    try:
        for step in app.run_research(topic, sites, n_read, model, "", crawl_depth=depth, stop_flag=stop):
            last_log = step[0] or last_log
            lines = last_log.split("\n")
            for line in lines[shown:]:
                log("  " + line)
            shown = len(lines)
    finally:
        timer.cancel()
        app.ai_filter_titles = pick
    r["log_tail"] = "\n".join(last_log.split("\n")[-8:])
    r["blocked"], r["failed"] = classify_issues(app, list(app._research_issues))
    for site in re.findall(r"Found 0 (?:links|results) from (\S+)", last_log):
        site = site.removeprefix("www.")
        if not any(x["site"] == site for x in r["blocked"] + r["failed"]):
            r["failed"].append({"site": site, "error": "returned nothing (no links / no search results)"})
    results, titles = [], set()
    for x in app._research_results:
        key = re.sub(r"[^a-z0-9]", "", clean_title(x["title"]).lower())[:60]
        if x["url"] in skip or key in titles:
            continue
        if is_stale(x["url"], today, max_age_days):
            log(f"  skipped (old): {x['url']}")
            continue
        titles.add(key)
        results.append(x)
    if stop.stopped:
        r["error"] = f"The crawl was stopped after {minutes:g} minutes."
    if not results:
        r["error"] = r["error"] or "The crawl found no relevant articles."
        return r
    fetch_fail = {}
    for x in results[: n_keep * 2]:
        if len(r["notes"]) >= n_keep:
            break
        url = x["url"]
        dom = urlparse(url).netloc.removeprefix("www.")
        try:
            body = app.fetch_url(url, app.build_session_for_url(url, ""))[:chars]
        except Exception as e:
            fetch_fail[dom] = str(e)[:160]
            continue
        try:
            note = _json_from(app.chat(note_prompt(topic, x["title"], body), ext))
        except Exception as e:
            log(f"  note failed for {url}: {e}")
            continue
        if not note.get("relevant", True) or not note.get("what"):
            continue
        n = len(r["notes"]) + 1
        r["notes"].append({**{k: str(v) for k, v in note.items() if k != "relevant"},
                           "n": n, "id": f"{prefix}{n}", "title": clean_title(x["title"])[:110],
                           "url": app.resolve_google_news_url(url), "site": dom,
                           "what": str(note.get("what", "")), "why": str(note.get("why", "")),
                           "kind": str(note.get("kind", ""))})
        log(f"  note {prefix}{n}: {clean_title(x['title'])[:70]}")
    for dom, err in fetch_fail.items():
        item = {"site": dom, "error": "article text could not be read: " + err}
        (r["blocked"] if app._looks_like_block(err) else r["failed"]).append(item)
    if not r["notes"] and not r["error"]:
        r["error"] = "No article text could be read."
    return r


MOVERS_SITES = [
    "https://www.cnbc.com/markets/",
    "https://www.cnbc.com/technology/",
    "https://finance.yahoo.com",
    "https://www.marketwatch.com",
    "https://www.reuters.com/markets/",
    "https://www.reuters.com/technology/",
    "https://apnews.com/business",
]


def run_movers(app, prompts, cfg: dict, cal: ec.Calendar, model: str, ext: str, ref: str,
               since: dt.date | None, skip: set[str], chars: int) -> dict:
    """Company and sector highlights of the day: {highlights, articles, error, blocked, failed}."""
    mv, rc = cfg.get("movers", {}), cfg.get("research", {})
    log("market movers pass")
    topic = prompts.brief_movers_topic(cal.today.isoformat(), cal.today.strftime("%A"),
                                       cfg.get("calendar", {}).get("watchlist", []),
                                       since=since.strftime("%A %B %d") if since else "")
    grow = 1.5 if since else 1.0
    p = crawl_pass(app, topic, list(mv.get("sites", MOVERS_SITES)), int(int(mv.get("max_articles", 14)) * grow),
                   int(int(mv.get("digest_articles", 8)) * grow), model, ext, int(mv.get("crawl_depth", 2)),
                   float(mv.get("max_minutes", 25)), chars, prompts.brief_mover_note, skip=skip, prefix="M",
                   today=cal.today, max_age_days=(cal.today - since).days + 1 if since else 4)
    out = {"articles": p["notes"], "highlights": [], "error": p["error"],
           "blocked": p["blocked"], "failed": p["failed"]}
    if not p["notes"]:
        return out
    text = "\n".join(f"M{n['n']}. {n['title']} ({n['site']})\n   company: {n.get('company', '')}; stock move: "
                     f"{n.get('move', '') or 'not given'}\n   {n['what']}\n   {n['why']}" for n in p["notes"])
    base, writers, used = ref
    try:
        out["highlights"] = list(write_json(base, prompts.brief_movers_synthesis(cal.today.isoformat(), text,
                                            rc.get("language", "English")), writers,
                                            lambda j: bool(j.get("highlights")), used=used)["highlights"])
        out["error"] = ""
    except Exception as e:
        out["error"] = f"The highlights could not be written: {e}"
    return out


def run_research(cfg: dict, cal: ec.Calendar, since: dt.date | None = None) -> dict:
    """Crawl + score + summarize. Never raises: what went wrong is in the returned dict."""
    rc = cfg.get("research", {})
    out = {"ran": False, "error": "", "digest": None, "articles": [], "blocked": [], "failed": [],
           "models": "", "minutes": 0.0, "log_tail": "", "results_comment": None, "movers": None, "since": since.isoformat() if since else ""}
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
        cap_network_calls(app, rc)
        app.save_sites = lambda *_a, **_k: None      # leave the UI's saved site list alone
        app._research_results = []
        model = rc.get("model", "auto")
        ext = app.pick_stage_model("extraction", models, model)
        ref = app.pick_stage_model("refinement", models, model)
        # The parts the reader sees can be written by a stronger model; the crawl model is the fallback.
        writer = rc.get("writer_model", "")
        if writer and writer not in models:
            log(f"writer model {writer} is not in LM Studio's list; using {ref}")
            writer = ""
        writers, used = [writer or ref, ref], []
        out["models"] = ext if ext == ref else f"{ext} + {ref}"
        if writer:
            out["models"] += f", written by {writer}"

        res = cal.results()
        if res and results_text(res):
            try:
                out["results_comment"] = write_json(base, prompts.brief_results_comment(
                    results_text(res), events_text(cal, 7), rc.get("language", "English")), writers,
                    lambda j: bool(j.get("releases")), temperature=0, used=used)
                log("results comment written")
            except Exception as e:
                log(f"results comment failed: {type(e).__name__}: {e}")

        topic = prompts.brief_topic(cal.today.isoformat(), cal.today.strftime("%A"),
                                    events_text(cal, focus), rc.get("themes", []),
                                    since=since.strftime("%A %B %d") if since else "")
        chars = int(rc.get("article_chars", 6000))
        p1 = crawl_pass(app, topic, list(rc.get("sites", [])), n_read, n_digest, model, ext,
                        int(rc.get("crawl_depth", 1)), float(rc.get("max_minutes", 45)), chars,
                        prompts.brief_article_note, today=cal.today,
                        max_age_days=(cal.today - since).days + 1 if since else 4)
        out["ran"] = True
        out["log_tail"] = p1["log_tail"]
        out["blocked"], out["failed"] = p1["blocked"], p1["failed"]
        notes = p1["notes"]
        out["articles"] = notes

        # Second pass: company and sector stories that are not on any calendar (earnings reactions,
        # big single-stock moves, AI data-center news). Its failure never stops the macro digest.
        mv = cfg.get("movers", {})
        if mv.get("enabled", True):
            try:
                out["movers"] = run_movers(app, prompts, cfg, cal, model, ext, (base, writers, used), since,
                                           skip={n["url"] for n in notes}, chars=chars)
                for k in ("blocked", "failed"):
                    for item in out["movers"].pop(k, []):
                        if not any(x["site"] == item["site"] for x in out[k]):
                            out[k].append(item)
            except Exception as e:
                out["movers"] = {"error": f"{type(e).__name__}: {e}", "articles": [], "highlights": []}
                log(traceback.format_exc())

        if not notes:
            out["error"] = p1["error"] or "No article text could be read for the digest."
            return out
        if p1["error"]:
            out["error"] = p1["error"]
        notes_text = "\n".join(f"{n['n']}. [{n['kind'] or 'note'}] {n['title']} ({n['site']})\n   {n['what']}\n   {n['why']}"
                               for n in notes)
        try:
            out["digest"] = write_json(base, prompts.brief_synthesis(cal.today.isoformat(), events_text(cal, focus),
                                       notes_text, rc.get("language", "English")), writers,
                                       lambda j: bool(j.get("stories") or j.get("regime")), used=used)
        except Exception as e:
            out["error"] = out["error"] or f"The market read could not be written: {e}"
    except Exception as e:
        out["error"] = out["error"] or f"{type(e).__name__}: {e}"
        log(traceback.format_exc())
    finally:
        out["minutes"] = round((time.time() - t0) / 60, 1)
        fell_back = [m for m in locals().get("used", []) if m != locals().get("writers", [""])[0]]
        if fell_back:
            out["models"] += f" (fallback to {fell_back[0]} for {len(fell_back)} part(s))"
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
.num{color:#475467;font-size:13px}
table.nums{width:auto;margin:5px 0 2px}table.nums td,table.nums th{width:auto!important}
table.nums td.ind{min-width:150px;max-width:260px}
@media (max-width:520px){table.nums td.ind{min-width:0;max-width:140px}table.nums td,table.nums th{padding-right:8px}}.cmt{font-size:13px;color:#344054;margin-top:6px;line-height:1.45}table.nums td,table.nums th{padding:2px 12px 2px 0;border:0;font-size:13px}
table.nums th{font-size:11px;text-transform:none;letter-spacing:0}table.nums td.ind{color:#475467;padding-right:16px}
td.v{white-space:nowrap;font-variant-numeric:tabular-nums}.up,.dn{color:#1a5fb4}.eq{color:#667085}
.note{background:#f0f4fa;border-left:3px solid #1a5fb4;border-radius:6px;padding:8px 12px;margin:8px 0;font-size:14px}.why{color:#667085;font-size:13px}
.warn{background:#fff4e0;border:1px solid #f0c36d;color:#6b4500;border-radius:10px;padding:12px 14px;margin:12px 0}
.err{background:#fde9e7;border:1px solid #f0a59f;color:#7a1c14;border-radius:10px;padding:12px 14px;margin:12px 0}
.day{font-weight:700;background:#eef0f4}a{color:#1a5fb4}.foot{color:#667085;font-size:12px;margin-top:26px}
ul{margin:6px 0;padding-left:20px}li{margin:3px 0}
@media (prefers-color-scheme: dark){
body{background:#15171a;color:#e6e8eb}.card{background:#1e2126;border-color:#32363d}h2{border-color:#32363d}
td,th{border-color:#2c3036}.sub,.why,th,.foot{color:#9aa3af}.t,.num{color:#b6bdc8}.loc{color:#7d8591}
.b1,.off{background:#5a1f1b;color:#ffb4ab}.b2{background:#55400f;color:#ffd58a}.b3,.mix{background:#343941;color:#c3c9d2}
.on{background:#174a2c;color:#9be3b5}table.nums td.ind{color:#b6bdc8}.up,.dn{color:#7db4ff}
.note{background:#1c2633;border-left-color:#7db4ff}.cmt{color:#c9d0da}.warn{background:#3d2f10;border-color:#7a5c17;color:#ffdf9e}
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


_UNITS = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}


def parse_num(s: str) -> float | None:
    """'0.3%' -> 0.3, '-105.00B' -> -1.05e11, '$3.45' -> 3.45, '1,697K' -> 1.697e6; None if not a number."""
    m = re.fullmatch(r"\s*\$?\s*([-+]?[\d,]*\.?\d+)\s*([KMBT%]?)\s*", str(s or ""), re.I)
    if not m:
        return None
    v = float(m.group(1).replace(",", ""))
    return v * _UNITS.get(m.group(2).upper(), 1)


def versus(actual: str, forecast: str) -> str:
    """'above' / 'below' / 'in line' / '' (no forecast or not comparable)."""
    a, f = parse_num(actual), parse_num(forecast)
    if a is None or f is None:
        return ""
    if abs(a - f) <= 1e-9 * max(1.0, abs(f)):
        return "in line"
    return "above" if a > f else "below"


def numbers_html(e: ec.Event, with_actual: bool) -> str:
    """The numbers as a small table: Actual (released only), Forecast, Prior."""
    rows = [d for d in e.details if (with_actual and d.get("actual")) or d.get("forecast") or d.get("previous")]
    if not rows:
        return ""
    head = ("<th>Actual</th>" if with_actual else "") + "<th>Fcst</th><th>Prior</th>"
    body = []
    for d in rows:
        cells = ""
        if with_actual:
            v = versus(d.get("actual", ""), d.get("forecast", ""))
            mark = {"above": '<span class="up">▲</span>', "below": '<span class="dn">▼</span>',
                    "in line": '<span class="eq">=</span>'}.get(v, "")
            cells += f'<td class="v"><b>{esc(d.get("actual") or "–")}</b> {mark}</td>'
        cells += f'<td class="v">{esc(d.get("forecast") or "–")}</td><td class="v">{esc(d.get("previous") or "–")}</td>'
        body.append(f'<tr><td class="ind">{esc(d["name"])}</td>{cells}</tr>')
    return f'<table class="nums"><tr><th></th>{head}</tr>{"".join(body)}</table>'


def comments_by_release(res: list[ec.Event], answers: list[dict]) -> dict[str, str]:
    """The model's comments keyed by release title. It is asked for one per release, but a small model
    sometimes answers per indicator: those are joined under the release the indicator belongs to."""
    norm = lambda x: re.sub(r"[^a-z0-9]+", " ", str(x).lower()).strip()
    owner = {}
    for e in res:
        owner[norm(e.title)] = e.title
        for d in e.details:
            owner.setdefault(norm(d["name"]), e.title)
    out: dict[str, list[str]] = {}
    for a in answers or []:
        title = owner.get(norm(a.get("release", "")))
        if title and a.get("comment"):
            out.setdefault(title, []).append(str(a["comment"]).strip())
    return {t: " ".join(c) for t, c in out.items()}


def deterministic_chat(base: str, prompt: str, model: str, temperature: float = 0) -> str:
    """At temperature 0 with a fixed seed a re-run on the same numbers says the same thing."""
    import requests
    r = requests.post(f"{base}/v1/chat/completions", timeout=900,
                      json={"model": model, "messages": [{"role": "user", "content": prompt}],
                            "temperature": temperature, "seed": 7})
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def write_json(base: str, prompt: str, writers: list[str], ok, temperature: float = 0,
               used: list | None = None) -> dict:
    """The written parts (digest, movers, release comments): the writer model gets two tries, then the
    next model in the list one. ok(obj) says whether the answer is usable. Raises when nobody managed."""
    last = None
    for i, model in enumerate(dict.fromkeys(m for m in writers if m)):
        for attempt in range(2 if i == 0 else 1):
            try:
                obj = _json_from(deterministic_chat(base, prompt, model, temperature))
                if isinstance(obj, dict) and ok(obj):
                    if used is not None:
                        used.append(model)
                    return obj
                last = ValueError("answer without the expected fields")
            except Exception as e:
                last = e
            log(f"  {model} gave no usable answer (try {attempt + 1}): {last}")
    raise last or ValueError("no writer model")


# Which way a surprise pushes rate expectations: +1 a higher number is hawkish, -1 a higher number is dovish.
_HAWKISH_WHEN_HIGHER = [
    (-1, r"unemployment rate|jobless claims|unemployment claims|continuing claims"),
    (+1, r"cpi|pce|ppi|price|inflation|hourly earnings|wage|payroll|employment change|nonfarm|jobs|retail sales|gdp"
         r"|pmi|ism|jolts|job openings|sentiment|consumer confidence|durable|industrial production|housing starts"),
]


def surprise_sign(name: str, actual: str, forecast: str) -> int | None:
    """+1 hawkish, -1 dovish, 0 in line or too small to matter, None when the direction is not known."""
    a, f = parse_num(actual), parse_num(forecast)
    if a is None or f is None:
        return None
    pct = actual.strip().endswith("%")
    gap = a - f
    if (abs(gap) < 0.05) if pct else (abs(gap) < 0.03 * max(abs(f), 1e-9)):
        return 0
    for sign, pat in _HAWKISH_WHEN_HIGHER:
        if re.search(pat, name, re.I):
            return sign * (1 if gap > 0 else -1)
    return None


def rate_read(e: ec.Event) -> str:
    """The release's push on rate expectations, decided in code so re-runs agree: '' when unknown."""
    signs = [surprise_sign(d["name"], d["actual"], d.get("forecast", "")) for d in e.details if d.get("actual")]
    if not signs or None in signs:
        return ""
    up, down = signs.count(1), signs.count(-1)
    return "mixed" if up and down else "more hawkish" if up else "more dovish" if down else "unchanged"


def results_text(res: list[ec.Event]) -> str:
    """Released numbers for the model, with the comparison already worked out."""
    lines = []
    for e in res:
        lines.append(f"{e.title}:")
        votes = [versus(d["actual"], d.get("forecast", "")) for d in e.details if d.get("actual")]
        if votes and all(v == "in line" for v in votes):
            lines.append("  surprise: none - every figure matched its forecast, so the result was already priced in")
        elif any(v in ("above", "below") for v in votes):
            lines.append(f"  surprise: {votes.count('above')} figure(s) above forecast, {votes.count('below')} below, "
                         f"{votes.count('in line')} in line")
        rr = rate_read(e)
        if rr:
            lines.append(f"  rate read (fixed): {rr}" + (" - the misses are too small to matter" if rr == "unchanged" and
                                                          any(v in ("above", "below") for v in votes) else ""))
        for d in e.details:
            if not d.get("actual"):
                continue
            v = versus(d["actual"], d.get("forecast", ""))
            gap = ""
            a, f = parse_num(d["actual"]), parse_num(d.get("forecast", ""))
            if v in ("above", "below") and a is not None and f is not None:
                unit = re.search(r"([KMBT%])\s*$", d["actual"].strip(), re.I)
                u = unit.group(1).upper() if unit else ""
                diff = (a - f) / _UNITS.get(u, 1)
                gap = f" by {abs(diff):.3g}{' pt' if u == '%' else u}"
                if f and u != "%" and (a < 0) != (f < 0):
                    gap += " (sign flipped)"
            verdict = {"above": f"above forecast{gap}", "below": f"below forecast{gap}",
                       "in line": "in line with forecast"}.get(v, "")
            lines.append(f"  - {d['name']}: actual {d['actual']}, forecast {d.get('forecast') or 'n/a'}, "
                         f"prior {d.get('previous') or 'n/a'}" + (f" -> {verdict}" if verdict else ""))
    return "\n".join(lines)


_SPEAKER = re.compile(r"(?:FOMC Member|Fed(?:eral Reserve)?(?: Governor| Vice Chair)?|Governor)\s+(?:[A-Z][\w.]*\s+)*?([A-Z][a-z]+)\s+Speaks"
                      r"|^(?:Speech|Discussion|Testimony|Remarks)\s*-\s*(?:Vice Chair(?: for Supervision)?|Governor|President)\s+.*?([A-Z][a-z]+)$")


def minor_lines(events: list[ec.Event]) -> list[str]:
    """Tier 3 rows as short HTML lines: duplicates from different calendars merged, Fed speakers on one line."""
    speakers, lines, seen = {}, [], set()
    for e in events:
        m = _SPEAKER.search(e.title)
        if m:
            name = m.group(1) or m.group(2)
            speakers.setdefault(name, e.time)
            continue
        norm = re.sub(r"[^a-z0-9]", "", e.title.lower().replace("-year", "-y").replace("year", "y"))
        if norm in seen:
            continue
        seen.add(norm)
        num = fmt_details(e, with_actual=True)
        lines.append(f'<span class="t">{esc(e.time or "")}</span> {esc(e.title)}' + (f' <span class="num">· {esc(num)}</span>' if num else ""))
    if speakers:
        lines.append("Fed speakers: " + ", ".join(f"{esc(n)}" + (f' <span class="t">{esc(t)}</span>' if t else "")
                                                   for n, t in speakers.items()))
    return lines


def event_row(e: ec.Event, local_tz, with_actual=False, show_why=True, comment: str = "") -> str:
    nums = numbers_html(e, with_actual)
    why = f'<div class="why">{esc(e.why)}</div>' if show_why and e.why and e.tier == 1 else ""
    return (f'<tr><td>{when_cell(e, local_tz)}</td><td><span class="b{e.tier}">T{e.tier}</span></td>'
            f'<td><span class="{"t1" if e.tier == 1 else ""}">{esc(e.title)}</span>{why}'
            + nums + (f'<div class="cmt">{esc(comment)}</div>' if comment else "") + "</td></tr>")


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
    todays = cal.on(today, 2)
    minor = [e for e in cal.on(today, 3) if e.tier == 3]
    if todays:
        p.append('<table><tr><th>Time</th><th></th><th>Event</th></tr>'
                 + "".join(event_row(e, local_tz) for e in todays) + "</table>")
    else:
        p.append('<div class="sub">No major US releases today.</div>')
    if minor:
        p.append(f'<div class="sub">+ {len(minor_lines(minor))} minor item(s), listed at the end.</div>')

    res = cal.results()
    if res:
        ago = (today - res[0].date).days
        p.append(f"<h2>Already released: {res[0].date:%a %b %d} "
                 f"({'yesterday' if ago == 1 else f'{ago} days ago'})</h2>")
        comments = comments_by_release(res, ((research or {}).get("results_comment") or {}).get("releases", []))
        rows = []
        for e in res:
            rows.append(event_row(e, local_tz, with_actual=True, show_why=False, comment=comments.get(e.title, "")))
        p.append('<table><tr><th>Time</th><th></th><th>Release</th></tr>' + "".join(rows) + "</table>")
        overall = ((research or {}).get("results_comment") or {}).get("overall", "")
        if overall:
            p.append(f'<div class="note"><b>What it means:</b> {esc(overall)} '
                     '<span class="sub">(model reading of the numbers above)</span></div>')
        p.append('<div class="sub">▲ above forecast · ▼ below · = in line. Above is not always good for stocks: '
                 "a hot inflation print is bad news, a strong payrolls number can be either.</div>")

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
        mv = research.get("movers")
        if mv is not None:
            p.append("<h2>Market movers</h2>")
            marts = {a["n"]: a for a in mv.get("articles", [])}
            for h in mv.get("highlights", [])[:6]:
                d = str(h.get("direction", "mixed")).lower()
                cls = {"positive": "on", "negative": "off"}.get(d, "mix")
                src = " ".join(f'<a href="{esc(marts[n]["url"])}">[M{n}]</a>' for n in h.get("sources", []) if n in marts)
                move = f'<div class="why"><b>Move:</b> {esc(h["move"])}</div>' if h.get("move") else ""
                p.append(f'<div class="card"><b>{esc(h.get("headline", ""))}</b> <span class="{cls}">{esc(d)}</span>'
                         + (f' <span class="sub">{esc(h["company"])}</span>' if h.get("company") else "")
                         + f'<div>{esc(h.get("what", ""))}</div>{move}'
                         f'<div class="why"><b>Read:</b> {esc(h.get("read", ""))} {src}</div></div>')
            if mv.get("error"):
                p.append(f'<div class="err"><b>Market movers incomplete.</b> {esc(mv["error"])}</div>')
        srcs = [(str(a["n"]), a) for a in research.get("articles", [])] + \
               [(f'M{a["n"]}', a) for a in (mv or {}).get("articles", [])]
        if srcs:
            p.append("<h2>Sources</h2><ul>" + "".join(
                f'<li>[{n}] <a href="{esc(a["url"])}">{esc(a["title"])}</a> <span class="sub">{esc(a["site"])}</span></li>'
                for n, a in srcs) + "</ul>")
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
            if h.get("highlights"):
                items += "".join(
                    "<li>" + (f'<a href="{esc(st["url"])}">{esc(st["headline"])}</a>' if st.get("url") else f'<b>{esc(st["headline"])}</b>')
                    + (f' <span class="why">{esc(st["move"])}</span>' if st.get("move") else "") + "</li>"
                    for st in h["highlights"])
            p.append(f'<div class="card"><b>{dt.date.fromisoformat(h["date"]):%A, %b %d}</b> <span class="{cls}">{esc(h["regime"])}</span> '
                     f'<span class="why">{esc(h.get("regime_reason", ""))}</span><ul>{items}</ul></div>')
        have = {h["date"] for h in week}
        missing = [d for d in (today - dt.timedelta(days=i) for i in range(1, 8)) if d.isoformat() not in have and d.weekday() < 5
                   and d.isoformat() > min(h["date"] for h in history)]      # not the days before the first brief
        if missing:
            p.append('<div class="sub">No digest on ' + ", ".join(f"{d:%a %b %d}" for d in sorted(missing)) + ".</div>")

    if minor:
        p.append(f"<h2>Minor releases today (T3)</h2>")
        p.append('<div class="sub">' + "<br>".join(minor_lines(minor)) + "</div>")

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
    msg["Message-ID"] = make_msgid("brief", domain=parseaddr(msg["From"])[1].rpartition("@")[2] or "localhost")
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


# ------------------------------------------------------------------ network caps
def time_capped(fn, seconds: float, what: str, fallback):
    """fn, but a call still running after seconds is abandoned (left in a daemon thread) and fallback()
    is returned. requests' timeout only bounds the gap between bytes, so a server that keeps a
    connection open and trickles data (reuters.com, Dec 15 and 16) can block a call for hours."""
    def capped(*a, **k):
        box = {}
        def target():
            try:
                box["r"] = fn(*a, **k)
            except BaseException as e:              # noqa: BLE001 - handed back to the caller below
                box["e"] = e
        t = threading.Thread(target=target, daemon=True)
        t.start()
        t.join(seconds)
        if t.is_alive():
            log(f"  {what} {str(a[0])[:80] if a else ''} gave up after {seconds:.0f}s (no complete answer)")
            return fallback()
        if "e" in box:
            raise box["e"]
        return box.get("r")
    capped.__wrapped__ = fn
    return capped


def cap_network_calls(app, rc: dict) -> None:
    """Wall-clock caps on the pipeline's site crawls and article fetches (once per process)."""
    if getattr(app, "_brief_capped", False):
        return
    site_s = float(rc.get("site_seconds", 240))
    page_s = float(rc.get("page_seconds", 90))
    app.crawl_site_deep = time_capped(app.crawl_site_deep, site_s, "site crawl", list)
    app.crawl_site_links = time_capped(app.crawl_site_links, site_s, "site crawl", list)
    app.fetch_url = time_capped(app.fetch_url, page_s, "page fetch", str)
    app._brief_capped = True


# ------------------------------------------------------------------ main
def with_deadline(fn, minutes: float):
    """(fn(), False), or (None, True) when fn is still running after minutes. A crawl blocked inside a
    network read never sees the stop flag, so the run waits for it in a thread instead of forever."""
    box = {}
    t = threading.Thread(target=lambda: box.__setitem__("r", fn()), daemon=True)
    t.start()
    t.join(minutes * 60)
    return (None, True) if t.is_alive() else (box.get("r"), False)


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

    research, hung = None, False
    if cfg.get("research", {}).get("enabled", True) and not args.no_research:
        rc = cfg.get("research", {})
        limit = float(rc.get("deadline_minutes", float(rc.get("max_minutes", 45))
                                + float(cfg.get("movers", {}).get("max_minutes", 25)) + 20))
        research, hung = with_deadline(lambda: run_research(cfg, cal, gap_since(history, now_et.date())), limit)
        if hung:
            log(f"research did not finish within {limit:g} minutes; sending the calendar without it")
            research = {"ran": False, "articles": [], "blocked": [], "failed": [], "digest": None, "movers": None,
                        "results_comment": None, "models": "", "minutes": round(limit, 1), "since": "",
                        "error": f"The research did not finish within {limit:g} minutes (a site or the language "
                                 "model stopped answering), so this mail has the calendar only."}
        log(f"research: ran={research['ran']} articles={len(research['articles'])} "
            f"movers={len((research.get('movers') or {}).get('highlights', []))} "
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
    if hung:
        os._exit(0)                                    # the stuck research thread must not keep the run (and its lock) alive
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
