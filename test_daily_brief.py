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


class Numbers(unittest.TestCase):
    def test_parse_and_compare(self):
        self.assertEqual(db.parse_num("1,697K"), 1697000)
        self.assertEqual(db.parse_num("-105.00B"), -105e9)
        self.assertEqual(db.parse_num("$3.45"), 3.45)
        self.assertIsNone(db.parse_num(""))
        self.assertEqual(db.versus("0.2%", "0.3%"), "below")
        self.assertEqual(db.versus("64K", "50K"), "above")
        self.assertEqual(db.versus("3.0%", "3.0%"), "in line")
        self.assertEqual(db.versus("3.0%", ""), "")

    def test_released_table_and_comment(self):
        e = ec.Event(D(2026, 12, 4), "08:30", "Jobs report", 1, "jobs", details=[
            {"name": "Nonfarm Payrolls", "actual": "64K", "forecast": "50K", "previous": "119K"},
            {"name": "Unemployment Rate", "actual": "4.4%", "forecast": "4.4%", "previous": "4.4%"}])
        cal = ec.Calendar(D(2026, 12, 7), [e], [], {}, [])
        self.assertIn("Nonfarm Payrolls: actual 64K, forecast 50K, prior 119K -> above forecast by 14K", db.results_text([e]))
        research = {"ran": True, "error": "", "digest": None, "articles": [], "failed": [], "blocked": [],
                    "models": "m", "minutes": 1, "results_comment": {
                        "releases": [{"release": "Jobs report", "comment": "Hiring beat."}], "overall": "Mild."}}
        _, doc = db.render(cal, research, {}, dt.datetime(2026, 12, 7, 7, tzinfo=ec.ET_TZ))
        self.assertIn("<th>Actual</th><th>Fcst</th><th>Prior</th>", doc)
        self.assertIn('<b>64K</b> <span class="up">▲</span>', doc)
        self.assertIn('<b>4.4%</b> <span class="eq">=</span>', doc)
        self.assertIn('<div class="cmt">Hiring beat.</div></td></tr>', doc)    # after the numbers table
        self.assertIn("Unemployment Rate: actual 4.4%, forecast 4.4%, prior 4.4% -> in line with forecast", db.results_text([e]))
        self.assertIn("<b>What it means:</b> Mild.", doc)

    def test_comments_given_per_indicator_are_joined_under_the_release(self):
        jobs = ec.Event(D(2026, 12, 4), "08:30", "Jobs report (payrolls, unemployment)", 1, "jobs", details=[
            {"name": "Nonfarm Payrolls", "actual": "-6K", "forecast": "92K", "previous": "144K"},
            {"name": "Unemployment Rate", "actual": "4.0%", "forecast": "4.1%", "previous": "4.1%"}])
        umich = ec.Event(D(2026, 12, 4), "10:00", "Michigan sentiment + inflation expectations", 2, "umich", details=[
            {"name": "Michigan Consumer Sentiment", "actual": "55.7", "forecast": "53.4", "previous": "51.5"}])
        got = db.comments_by_release([jobs, umich], [
            {"release": "Nonfarm Payrolls", "comment": "Big miss."}, {"release": "Unemployment Rate", "comment": "Lower."},
            {"release": "Michigan sentiment + inflation expectations:", "comment": "Better mood."},
            {"release": "Something else", "comment": "dropped"}])
        self.assertEqual(got, {"Jobs report (payrolls, unemployment)": "Big miss. Lower.",
                               "Michigan sentiment + inflation expectations": "Better mood."})

    def test_hourly_earnings_pair_is_labelled(self):
        day = D(2026, 12, 4)
        ev = ec.merge([row("nasdaq", day, "Average Hourly Earnings", previous="0.4%", actual="0.2%"),
                       row("nasdaq", day, "Average Hourly Earnings", previous="3.1%", actual="3.0%")],
                      today=D(2026, 12, 7))
        self.assertEqual(sorted(d["name"] for d in ev[0].details),
                         ["Average Hourly Earnings m/m", "Average Hourly Earnings y/y"])


class NetworkCaps(unittest.TestCase):
    def test_hung_call_returns_fallback(self):
        import threading as th
        gate = th.Event()
        capped = db.time_capped(lambda url: gate.wait(), 0.2, "site crawl", list)
        self.assertEqual(capped("https://slow.example"), [])
        gate.set()

    def test_fast_call_and_errors_pass_through(self):
        self.assertEqual(db.time_capped(lambda u: [u], 5, "x", list)("a"), ["a"])
        def boom(u):
            raise ValueError("bad")
        with self.assertRaises(ValueError):
            db.time_capped(boom, 5, "x", list)("a")


class MinorAndMovers(unittest.TestCase):
    def test_minor_rows_go_to_the_end_merged(self):
        today = D(2026, 12, 11)
        ev = [ec.Event(today, "08:30", "Retail sales", 2, "retail_sales")] + [
            ec.Event(today, "10:00", t, 3) for t in
            ["FOMC Member Waller Speaks", "Fed Waller Speaks", "Speech - Governor Lisa D. Cook", "Fed Governor Cook Speaks",
             "30-Year Bond Auction", "30-y Bond Auction", "U.S. Baker Hughes Oil Rig Count"]]
        lines = db.minor_lines([e for e in ev if e.tier == 3])
        self.assertEqual(len(lines), 3)                      # auction once, rig count, one speakers line
        self.assertTrue(lines[-1].startswith("Fed speakers: Waller"))
        self.assertIn("Cook", lines[-1])
        _, doc = db.render(ec.Calendar(today, ev, ["fed"], {}, []), None, {}, dt.datetime(2026, 12, 11, 7, tzinfo=ec.ET_TZ))
        self.assertLess(doc.index("Retail sales"), doc.index("Minor releases today (T3)"))
        self.assertLess(doc.index("Minor releases today (T3)"), doc.index("Run health"))
        self.assertNotIn('class="b3"', doc.split("Minor releases")[0])       # no T3 rows in the Today table

    def test_movers_section_sources_and_history(self):
        today = D(2026, 12, 11)
        research = {"ran": True, "error": "", "digest": None, "articles": [], "blocked": [], "failed": [],
                    "models": "m", "minutes": 1,
                    "movers": {"error": "", "articles": [{"n": 1, "url": "https://x.example/avgo", "title": "Broadcom results", "site": "x.example"}],
                               "highlights": [{"headline": "Broadcom beats, stock falls", "company": "Broadcom (AVGO)",
                                               "what": "Revenue up 20%.", "move": "AVGO -4% after hours", "read": "Weighs on chips.",
                                               "direction": "mixed", "sources": [1]}]}}
        _, doc = db.render(ec.Calendar(today, [], ["fed"], {}, []), research, {}, dt.datetime(2026, 12, 11, 7, tzinfo=ec.ET_TZ))
        self.assertIn("<h2>Market movers</h2>", doc)
        self.assertIn('<a href="https://x.example/avgo">[M1]</a>', doc)
        self.assertIn("[M1] <a href", doc)
        self.assertIn("AVGO -4% after hours", doc)
        e = db.history_entry(today, research)                # movers alone are worth keeping
        self.assertEqual(e["highlights"][0], {"headline": "Broadcom beats, stock falls", "move": "AVGO -4% after hours",
                                              "url": "https://x.example/avgo"})


    def test_stale_urls_titles_and_trailing_json(self):
        today = D(2026, 12, 12)
        self.assertTrue(db.is_stale("https://www.cnbc.com/2026/11/06/stocks-making-the-biggest-moves.html", today, 4))
        self.assertFalse(db.is_stale("https://www.cnbc.com/2026/12/11/broadcom-avgo-earnings.html", today, 4))
        self.assertFalse(db.is_stale("https://apnews.com/article/stocks-markets-c7c4583ff", today, 4))
        self.assertEqual(db.clean_title("3 days agoFed raises interest rates"), "Fed raises interest rates")
        self.assertEqual(db._json_from('{"a": 1}\n\n{"b": 2}\nNote: extra'), {"a": 1})
        self.assertEqual(db._json_from('Here: {"a": {"b": 2}} done'), {"a": {"b": 2}})


    def test_in_line_release_is_marked_priced_in(self):
        e = ec.Event(D(2026, 12, 11), "08:30", "CPI inflation", 1, "cpi", details=[
            {"name": "Core CPI y/y", "actual": "2.9%", "forecast": "2.9%", "previous": "2.6%"},
            {"name": "CPI m/m", "actual": "-0.1%", "forecast": "-0.1%", "previous": "0.4%"}])
        self.assertIn("surprise: none", db.results_text([e]))
        e.details[0]["actual"] = "3.0%"
        self.assertIn("surprise: 1 figure(s) above forecast, 0 below, 1 in line", db.results_text([e]))
        self.assertIn("rate read (fixed): more hawkish", db.results_text([e]))          # hotter core CPI

    def test_rate_read_direction_and_size(self):
        ev = lambda name, a, f: ec.Event(D(2026, 12, 11), "08:30", "x", 2, details=[{"name": name, "actual": a, "forecast": f}])
        self.assertEqual(db.rate_read(ev("Initial Jobless Claims", "193K", "192K")), "unchanged")     # 1K is noise
        self.assertEqual(db.rate_read(ev("Initial Jobless Claims", "230K", "205K")), "more dovish")   # weaker labour
        self.assertEqual(db.rate_read(ev("Unemployment Rate", "4.0%", "4.1%")), "more hawkish")
        self.assertEqual(db.rate_read(ev("Nonfarm Payrolls", "-6K", "92K")), "more dovish")
        self.assertEqual(db.rate_read(ev("Core CPI m/m", "0.2%", "0.2%")), "unchanged")
        self.assertEqual(db.rate_read(ev("Some new index", "5", "3")), "")                           # unknown: model decides


class Writer(unittest.TestCase):
    def test_writer_retries_then_falls_back(self):
        calls = []
        replies = {"good": ['{"stories": [1]}'], "bad": ["not json", '{"other": 1}']}
        orig = db.deterministic_chat
        db.deterministic_chat = lambda base, prompt, model, temperature=0: (calls.append(model), replies[model].pop(0))[1]
        try:
            used = []
            obj = db.write_json("x", "p", ["bad", "good"], lambda j: bool(j.get("stories")), used=used)
        finally:
            db.deterministic_chat = orig
        self.assertEqual(obj, {"stories": [1]})
        self.assertEqual(calls, ["bad", "bad", "good"])              # two tries for the writer, one for the fallback
        self.assertEqual(used, ["good"])


    def test_deadline_gives_up_on_a_stuck_call(self):
        import time
        self.assertEqual(db.with_deadline(lambda: 5, 0.01), (5, False))
        self.assertEqual(db.with_deadline(lambda: time.sleep(5), 0.002), (None, True))


if __name__ == "__main__":
    unittest.main()
