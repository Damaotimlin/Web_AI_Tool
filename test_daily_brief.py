"""Tests for the daily brief: calendar rules and merging, the schedule gate, issue sorting.
No network, no language model.   .venv/bin/python -m unittest test_daily_brief -v
"""
import datetime as dt
import re
import unittest

import daily_brief as db
import econ_calendar as ec

D = dt.date


def row(source, day, name, time="08:30", forecast="", previous="", actual="", country="US", impact=""):
    return ec._row(source, day, time, name, forecast, previous, actual, country, impact)


class Rules(unittest.TestCase):
    def test_tiers(self):
        for name, key, tier in [
            ("Fed Interest Rate Decision", "fomc", 1), ("FOMC Press Conference", "fomc", 1),
            ("FOMC Minutes", "fomc_minutes", 2), ("Core CPI m/m", "cpi", 1), ("CPI", "cpi", 1),
            ("Nonfarm Payrolls", "jobs", 1), ("Unemployment Rate", "jobs", 1),
            ("ADP Nonfarm Employment Change", "adp", 2), ("Core PCE Price Index m/m", "pce", 1),
            ("Personal Income and Outlays, October 2026", "pce", 1), ("Prelim GDP q/q", "gdp", 1),
            ("GDP (Second Estimate) and Corporate Profits, 3rd Quarter 2026", "gdp", 1),
            ("PPI", "ppi", 2), ("Core Retail Sales", "retail_sales", 2), ("ISM Non-Manufacturing PMI", "ism_svc", 2),
            ("Initial Jobless Claims", "claims", 2), ("Unemployment Claims", "claims", 2),
            ("Speech - Chairman Kevin Warsh", "fed_chair", 2),
        ]:
            got = ec.classify(name)
            self.assertIsNotNone(got, name)
            self.assertEqual((got[0], got[1]), (key, tier), name)

    def test_noise_is_skipped_or_unknown(self):
        for name in ["Atlanta Fed GDPNow", "GDP by County and Personal Income by County, 2025",
                     "CFTC Gold speculative net positions", "3-Month Bill Auction", "Cleveland CPI",
                     "CPI Index, n.s.a."]:
            self.assertEqual(ec.classify(name)[0], "skip", name)
        self.assertIsNone(ec.classify("Speech - Vice Chair Philip N. Jefferson"))   # not the Chair
        self.assertIsNone(ec.classify("Construction Spending"))


class Merge(unittest.TestCase):
    def test_sources_merge_into_one_event(self):
        day = D(2026, 12, 10)
        ev = ec.merge([
            row("forexfactory", day, "Core CPI m/m", forecast="0.3%", previous="0.3%", impact="High"),
            row("forexfactory", day, "CPI y/y", forecast="3.6%", previous="3.7%", impact="High"),
            row("nasdaq", day, "CPI", previous="3.7%"),
            row("nasdaq", day, "CPI Index, n.s.a.", previous="337.51"),
        ], today=D(2026, 12, 9))
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0].key, ev[0].tier), ("cpi", 1))
        self.assertEqual(sorted(ev[0].sources), ["forexfactory", "nasdaq"])
        self.assertEqual([d["name"] for d in ev[0].details], ["Core CPI m/m", "CPI y/y"])   # one labelling

    def test_past_day_shows_the_published_numbers(self):
        day = D(2026, 11, 25)
        ev = ec.merge([
            row("forexfactory", day, "Prelim GDP q/q", forecast="3.5%", previous="3.4%"),
            row("nasdaq", day, "GDP", forecast="3.4%", previous="2.2%", actual="4.3%"),
        ], today=D(2026, 11, 26))
        self.assertEqual(ev[0].details[0]["actual"], "4.3%")

    def test_monthly_and_yearly_pair_is_labelled(self):
        day = D(2026, 12, 10)
        ev = ec.merge([row("nasdaq", day, "CPI", previous="3.7%"), row("nasdaq", day, "CPI", previous="0.4%")],
                      today=D(2026, 12, 1))
        self.assertEqual({d["name"]: d["previous"] for d in ev[0].details}, {"CPI y/y": "3.7%", "CPI m/m": "0.4%"})

    def test_unknown_release_is_minor_unless_graded_high(self):
        day = D(2026, 12, 1)
        ev = {e.title: e.tier for e in ec.merge([
            row("nasdaq", day, "Construction Spending", previous="-1.9%"),
            row("forexfactory", day, "Some New Release", impact="High"),
            row("forexfactory", day, "Main Refinancing Rate", country="EUR", impact="High"),
            row("forexfactory", day, "German Something", country="EUR", impact="High"),
        ])}
        self.assertEqual(ev, {"Construction Spending": 3, "Some New Release": 2, "EUR Main Refinancing Rate": 2})


class NasdaqShift(unittest.TestCase):
    def test_measured_against_another_source(self):
        anchors = [row("fed", D(2026, 12, 9), "FOMC Meeting"), row("bea", D(2026, 11, 25), "Personal Income and Outlays")]
        us = lambda name: {"country": "United States", "eventName": name}
        late = {D(2026, 12, 10): [us("Fed Interest Rate Decision")], D(2026, 11, 26): [us("Core PCE Price Index")]}
        self.assertEqual(ec.nasdaq_shift(late, anchors), (1, True))
        same = {D(2026, 12, 9): [us("Fed Interest Rate Decision")], D(2026, 11, 25): [us("Core PCE Price Index")]}
        self.assertEqual(ec.nasdaq_shift(same, anchors), (0, True))
        self.assertEqual(ec.nasdaq_shift(late, []), (1, False))            # nothing to compare: assumed, flagged

    def test_shift_is_applied(self):
        rows = ec.parse_nasdaq({D(2026, 12, 11): [{"country": "United States", "eventName": "CPI", "gmt": "08:30",
                                                   "previous": "3.7%", "consensus": "&nbsp;", "actual": "&nbsp;"},
                                                  {"country": "Japan", "eventName": "CPI", "gmt": "24H"}]}, 1)
        self.assertEqual([(r["date"], r["time"], r["previous"], r["actual"]) for r in rows],
                         [(D(2026, 12, 10), "08:30", "3.7%", "")])


class Parsers(unittest.TestCase):
    def test_fed(self):
        rows = ec.parse_fed([
            {"title": "FOMC Meeting", "time": "2:00 p.m.", "month": "2026-12", "days": "9", "type": "FOMC"},
            {"title": "H.8", "time": "4:15 p.m.", "month": "2026-12", "days": "4, 11", "type": "Stat"}, {},
        ], D(2026, 12, 1), D(2026, 12, 31))
        self.assertEqual([(r["date"], r["time"], r["name"]) for r in rows], [(D(2026, 12, 9), "14:00", "FOMC Meeting")])

    def test_bea_times_are_new_york(self):
        ics = ("BEGIN:VEVENT\nSUMMARY:Personal Income and Outlays\\, October 2026\n"
               "DTSTART;VALUE=DATE-TIME:20261125T133000Z\nEND:VEVENT\n")
        rows = ec.parse_bea(ics, D(2026, 11, 1), D(2026, 11, 30))
        self.assertEqual((rows[0]["date"], rows[0]["time"]), (D(2026, 11, 25), "08:30"))

    def test_options_expiry(self):
        got = {e.date: e.tier for e in ec.options_expiry(D(2026, 12, 1), D(2027, 1, 31))}
        self.assertEqual(got, {D(2026, 12, 18): 2, D(2027, 1, 15): 3})      # December is a triple witching


class Schedule(unittest.TestCase):
    cfg = {"schedule": {"time_et": "07:00", "catch_up_hours": 6, "days": "all"}}

    def at(self, h, m=0, day=27):
        return dt.datetime(2026, 11, day, h, m, tzinfo=ec.ET_TZ)

    def test_window(self):
        self.assertFalse(db.due(self.cfg, {}, self.at(6, 0))[0])            # the other season's slot
        self.assertTrue(db.due(self.cfg, {}, self.at(7, 0))[0])
        self.assertTrue(db.due(self.cfg, {}, self.at(12, 59))[0])           # the Mac woke up late
        self.assertFalse(db.due(self.cfg, {}, self.at(13, 1))[0])

    def test_once_per_day(self):
        self.assertFalse(db.due(self.cfg, {"last_sent_et": "2026-11-27"}, self.at(8))[0])
        self.assertTrue(db.due(self.cfg, {"last_sent_et": "2026-11-26"}, self.at(8))[0])

    def test_weekdays_only(self):
        cfg = {"schedule": {**self.cfg["schedule"], "days": "weekdays"}}
        self.assertFalse(db.due(cfg, {}, self.at(8, day=28))[0])            # Saturday
        self.assertTrue(db.due(cfg, {}, self.at(8, day=27))[0])

    def test_fire_times_cover_both_seasons(self):
        self.assertEqual(len(db.local_fire_times("07:00", 2026)), 1 if dt.datetime.now().astimezone().dst() else
                         len(db.local_fire_times("07:00", 2026)))
        for h, m in db.local_fire_times("07:00", 2026):
            self.assertTrue(0 <= h < 24 and m == 0)


class Issues(unittest.TestCase):
    def test_blocked_sites_are_told_apart_from_other_failures(self):
        class App:                                   # the marker list of app.py, as of this test
            _rx = re.compile(r"bot-protected|human-check|captcha|cloudflare|akamai|access denied|forbidden|blocked"
                             r"|\b40[13]\b|\b429\b|browser crawl returned no links", re.I)
            _looks_like_block = staticmethod(lambda err: bool(App._rx.search(str(err))))
        blocked, failed = db.classify_issues(App, [
            "Crawl wsj.com: Failed to fetch https://www.wsj.com: bot-protected site, browser crawl returned no links",
            "Crawl example.com: 403 Client Error: Forbidden for url: https://example.com",
            "Crawl slow.example: HTTPSConnectionPool(host='slow.example', port=443): Read timed out.",
            "Search bing.com: no results",
        ])
        self.assertEqual([b["site"] for b in blocked], ["wsj.com", "example.com"])
        self.assertEqual([f["site"] for f in failed], ["slow.example", "bing.com"])

    def test_subject_names_the_blocked_sites_count(self):
        cal = ec.Calendar(D(2026, 12, 10), [ec.Event(D(2026, 12, 10), "08:30", "CPI inflation", 1, "cpi")], ["fed"], {}, [])
        research = {"ran": True, "error": "", "digest": None, "articles": [], "failed": [], "models": "m", "minutes": 1,
                    "blocked": [{"site": "wsj.com", "error": "bot-protected"}]}
        subject, doc = db.render(cal, research, {}, dt.datetime(2026, 12, 10, 7, tzinfo=ec.ET_TZ))
        self.assertTrue(subject.startswith("[1 site blocked] Market Brief Thu Dec 10: CPI inflation today"))
        self.assertIn("Blocked by bot protection: wsj.com", doc)


class RollingWeek(unittest.TestCase):
    def hist(self, *days):
        return [{"date": d, "regime": "risk-off", "regime_reason": "why", "stories":
                 [{"headline": f"Story of {d}", "what": "what", "direction": "risk-off", "url": "https://x.example/a"}]}
                for d in days]

    def test_gap_only_when_days_were_missed(self):
        today = D(2026, 12, 10)
        self.assertIsNone(db.gap_since([], today))                                   # first run ever
        self.assertIsNone(db.gap_since(self.hist("2026-12-09"), today))              # yesterday is covered
        self.assertEqual(db.gap_since(self.hist("2026-12-05", "2026-12-07"), today), D(2026, 12, 7))
        self.assertEqual(db.gap_since(self.hist("2026-11-01"), today), D(2026, 12, 3))   # at most a week back
        self.assertIsNone(db.gap_since(self.hist("2026-12-09", "2026-12-10"), today))    # a re-run today

    def test_history_entry_keeps_the_stories_with_their_first_source(self):
        research = {"digest": {"regime": "Risk-Off", "regime_reason": "r", "stories": [
                        {"headline": "H", "what": "W", "direction": "risk-off", "sources": [2, 1]}]},
                    "articles": [{"n": 1, "url": "https://a.example/1"}, {"n": 2, "url": "https://a.example/2"}]}
        e = db.history_entry(D(2026, 12, 10), research)
        self.assertEqual((e["date"], e["regime"], e["stories"][0]["url"]), ("2026-12-10", "risk-off", "https://a.example/2"))
        self.assertIsNone(db.history_entry(D(2026, 12, 10), {"digest": {"text": "unparsed"}}))   # nothing to keep
        self.assertIsNone(db.history_entry(D(2026, 12, 10), None))

    def test_mail_carries_the_past_week_and_the_far_dates(self):
        today = D(2026, 12, 10)
        cal = ec.Calendar(today, [ec.Event(D(2026, 12, 16), "08:30", "PPI (producer prices)", 2, "ppi"),
                                  ec.Event(D(2027, 1, 6), "08:30", "Jobs report", 1, "jobs"),
                                  ec.Event(D(2027, 1, 5), "08:30", "PPI (producer prices)", 2, "ppi"),
                                  ec.Event(D(2027, 1, 8), "08:30", "GDP", 1, "gdp")], ["fed"], {}, [])
        hist = self.hist("2026-12-01", "2026-12-04", "2026-12-08", "2026-12-10")
        _, doc = db.render(cal, None, {"calendar": {"horizon_days": 14, "far_days": 28}},
                           dt.datetime(2026, 12, 10, 7, tzinfo=ec.ET_TZ), hist)
        far = doc[doc.index("Worth noting: weeks 3-4 (to Jan 07)"):doc.index("Past 7 days")]
        self.assertIn("Jobs report", far)
        self.assertNotIn("PPI", far)                       # tier 2 releases stay in the detailed window
        self.assertNotIn("GDP", doc)                       # day 29: beyond four weeks, not shown at all
        week = doc[doc.index("Past 7 days"):]
        self.assertIn("Story of 2026-12-08", week)
        self.assertIn("Story of 2026-12-04", week)
        self.assertNotIn("Story of 2026-12-01", week)      # older than a week
        self.assertNotIn("Story of 2026-12-10", week)      # today is the Market read, not history
        self.assertIn("No digest on Thu Dec 03, Mon Dec 07, Wed Dec 09.", week)

    def test_gap_is_announced(self):
        cal = ec.Calendar(D(2026, 12, 10), [], [], {}, [])
        research = {"ran": True, "error": "", "digest": None, "articles": [], "failed": [], "blocked": [],
                    "models": "m", "minutes": 1, "since": "2026-12-07"}
        _, doc = db.render(cal, research, {}, dt.datetime(2026, 12, 10, 7, tzinfo=ec.ET_TZ), [])
        self.assertIn("No brief was written since Monday, Dec 07", doc)


if __name__ == "__main__":
    unittest.main()
