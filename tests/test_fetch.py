import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import check_tomorrow  # noqa: E402
import fetch_prices as fp  # noqa: E402

NOW = datetime(2026, 11, 23, 13, 0, tzinfo=timezone.utc)
# 2026-11-24 00:00 CET = 2026-11-23 23:00 UTC = 1795474800
T0 = 1795474800


def raw(n=96, start=T0, lic="CC BY 4.0 (creativecommons.org/licenses/by/4.0) from Bundesnetzagentur | SMARD.de"):
    return {"license_info": lic, "unix_seconds": [start + 900 * i for i in range(n)],
            "price": [10.0 + i for i in range(n)], "unit": "EUR / MWh"}


class FetchTests(unittest.TestCase):
    def test_validate_rejects_bad_license_and_lengths(self):
        with self.assertRaises(ValueError):
            fp.validate(raw(lic="private use only"))
        bad = raw(); bad["price"].pop()
        with self.assertRaises(ValueError):
            fp.validate(bad)
        out = raw(); out["price"][0] = 99999
        with self.assertRaises(ValueError):
            fp.validate(out)
        with self.assertRaises(ValueError):
            fp.validate({})

    def test_alert_when_tomorrow_missing_after_deadline(self):
        st = {"zones": {"DE": {"status": "ok", "age_hours": 1, "last_error": None,
                               "tomorrow_available": False, "last_data_date": "2026-11-23"}}}
        late = datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc)  # 17:00 Berlin
        early = datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)
        self.assertTrue(check_tomorrow.problems_for(st, late))
        self.assertFalse(check_tomorrow.problems_for(st, early))


class Clock:
    """Reloj simulado: nada espera de verdad."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


CODES = {cfg["bzn"]: code for code, cfg in fp.ZONES.items()}
TODAY = date(2026, 11, 23)  # NOW = 14:00 en las cuatro zonas
TOMORROW = date(2026, 11, 24)
BERLIN = ZoneInfo("Europe/Berlin")


def day_raw(day, n=None, tz=BERLIN):
    start = int(datetime.combine(day, time(), tz).timestamp())
    return raw(fp.expected_slots(day, tz, 15) if n is None else n, start)


def fill(root, codes=tuple(fp.ZONES), skip=(), first=0, last=1):
    """Guarda como completos los dias TODAY+first-40 .. TODAY+last."""
    for code in codes:
        tz = ZoneInfo(fp.ZONES[code]["tz"])
        for n in range(-40 + first, last + 1):
            day = TODAY + timedelta(days=n)
            if (code, day) in skip:
                continue
            fp.write_json(root / "v1" / code / f"{day}.json",
                          {"slots": fp.expected_slots(day, tz, 15), "resolution_minutes": 15})


class DownloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def run_download(self, now=NOW, fail=lambda code, day, n: None, cost=1.0, answer=None, smard=None):
        clock, calls = Clock(), []

        def fetcher(bzn, start, end):
            self.assertEqual(start, end)  # un dia por peticion
            code = CODES[bzn]
            n = sum((c[0], c[1]) == (code, start) for c in calls)
            begin = clock.t
            clock.t += cost
            calls.append((code, start, begin, clock.t))
            err = fail(code, start, n)
            if err:
                raise err
            return day_raw(start) if answer is None else answer(code, start)

        def no_smard(url):
            raise TimeoutError("sin SMARD")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            zones = fp.download(self.root, now, fetcher=fetcher, clock=clock, sleep=clock.sleep,
                                smard=smard or no_smard)
        self.log = out.getvalue().splitlines()
        return zones, calls, clock

    def assert_spaced(self, calls, gap=fp.PAUSE):
        for prev, cur in zip(calls, calls[1:]):
            self.assertGreaterEqual(cur[2] - prev[3], gap)

    def test_writes_day_and_index(self):
        fill(self.root, skip={("DE", TOMORROW)})
        zones, calls, _ = self.run_download()
        self.assertEqual([c[:2] for c in calls], [("DE", TOMORROW)])
        doc = json.loads((self.root / "v1/DE/2026-11-24.json").read_text())
        self.assertEqual(doc["slots"], 96)
        self.assertEqual(doc["license"]["url"], "https://creativecommons.org/licenses/by/4.0/")
        self.assertTrue(zones["DE"]["tomorrow_available"])
        self.assertEqual(zones["DE"]["status"], "ok")
        self.assertEqual(self.log, ["REQ zone=DE day=2026-11-24 code=200 secs=1.0"])

    def test_priority_today_then_tomorrow_then_newest_gaps(self):
        gap_new, gap_old = TODAY - timedelta(days=2), TODAY - timedelta(days=20)
        fill(self.root, skip={("DE", TODAY), ("NL", TODAY), ("AT", TOMORROW),
                              ("PL", gap_old), ("DE", gap_new)})
        _, calls, _ = self.run_download()
        self.assertEqual([c[:2] for c in calls], [
            ("DE", TODAY), ("NL", TODAY), ("AT", TOMORROW), ("DE", gap_new), ("PL", gap_old)])
        self.assert_spaced(calls)

    def test_tomorrow_only_after_publication_time(self):
        fill(self.root, last=0)
        _, calls, _ = self.run_download(now=datetime(2026, 11, 23, 11, 44, tzinfo=timezone.utc))
        self.assertEqual(calls, [])
        _, calls, _ = self.run_download(now=datetime(2026, 11, 23, 11, 45, tzinfo=timezone.utc))
        self.assertEqual({c[:2] for c in calls}, {(z, TOMORROW) for z in fp.ZONES})

    def test_dst_days_need_92_and_100_slots(self):
        self.assertEqual(fp.expected_slots(date(2027, 3, 28), BERLIN, 15), 92)
        self.assertEqual(fp.expected_slots(date(2026, 10, 25), BERLIN, 15), 100)
        path = self.root / "d.json"
        fp.write_json(path, {"slots": 92, "resolution_minutes": 15})
        self.assertTrue(fp.is_complete(path, date(2027, 3, 28), BERLIN))
        self.assertFalse(fp.is_complete(path, date(2026, 10, 25), BERLIN))

    def test_incomplete_day_is_requested_again_and_never_downgraded(self):
        fill(self.root, skip={("NL", TODAY)})
        self.run_download(answer=lambda c, d: day_raw(d, 40))
        _, calls, _ = self.run_download(answer=lambda c, d: day_raw(d, 20))
        self.assertEqual([c[:2] for c in calls], [("NL", TODAY)])
        self.assertEqual(json.loads((self.root / "v1/NL/2026-11-23.json").read_text())["slots"], 40)

    def test_retries_at_the_end_and_keeps_good_days(self):
        fill(self.root, skip={("AT", TODAY), ("AT", TOMORROW), ("NL", TODAY)})
        fail = lambda c, d, n: fp.FetchError("504", 504) if (c, d) == ("AT", TOMORROW) else None
        zones, calls, clock = self.run_download(fail=fail, cost=30)
        self.assertEqual([c[:2] for c in calls[:4]], [
            ("AT", TODAY), ("NL", TODAY), ("AT", TOMORROW), ("AT", TOMORROW)])
        self.assertTrue((self.root / "v1/AT/2026-11-23.json").exists())
        self.assertEqual(zones["AT"]["status"], "ok")
        self.assertIsNone(zones["AT"].get("fetched_at"))  # manana fallo
        self.assertIn("504", zones["AT"]["last_error"])
        self.assertIsNone(zones["NL"]["last_error"])
        self.assertLessEqual(clock.t, fp.BUDGET)
        self.assert_spaced(calls)
        self.assertIn("code=504 secs=30.0", self.log[2])

    def test_budget_limits_requests(self):
        zones, calls, clock = self.run_download(
            fail=lambda c, d, n: fp.FetchError("slow", "TimeoutError"), cost=fp.TIMEOUT)
        self.assertEqual({c[:2] for c in calls[:4]}, {(z, TODAY) for z in fp.ZONES})
        self.assertLessEqual(clock.t, fp.BUDGET)
        self.assertEqual({z["status"] for z in zones.values()}, {"stale"})
        self.assert_spaced(calls)

    def test_rate_limit_waits_longer(self):
        fill(self.root, skip={("DE", TODAY)})
        _, calls, _ = self.run_download(fail=lambda c, d, n: fp.RateLimited("429", 90) if n == 0 else None)
        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(calls[1][2] - calls[0][3], 90)

    def test_nothing_missing_stays_ok_without_requests(self):
        fill(self.root)
        fp.write_json(self.root / "v1/DE/index.json",
                      {"fetched_at": "2026-11-21T13:00:00Z", "last_error": "old"})
        zones, calls, _ = self.run_download()
        self.assertEqual(calls, [])
        self.assertEqual(zones["DE"]["status"], "ok")
        self.assertEqual(zones["DE"]["fetched_at"], "2026-11-23T13:00:00Z")
        self.assertEqual(zones["DE"]["age_hours"], 0)
        self.assertIsNone(zones["DE"]["last_error"])

    OLD = "2026-11-22T13:00:00Z"

    def run_freshness(self, missing, fail=lambda c, d, n: None, **kw):
        fill(self.root, skip={("DE", d) for d in missing}, **kw.pop("fill", {}))
        fp.write_json(self.root / "v1/DE/index.json", {"fetched_at": self.OLD})
        return self.run_download(fail=fail, **kw)[0]["DE"]["fetched_at"]

    def test_fetched_at_advances_when_today_or_tomorrow_arrive(self):
        self.assertEqual(self.run_freshness([TODAY, TOMORROW]), "2026-11-23T13:00:00Z")

    def test_fetched_at_advances_when_nothing_expected_is_missing(self):
        gap = TODAY - timedelta(days=3)
        down = lambda c, d, n: fp.FetchError("504", 504)
        self.assertEqual(self.run_freshness([gap], fail=down), "2026-11-23T13:00:00Z")
        # antes de las 12:45 manana todavia no se espera
        early = datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)
        self.assertEqual(self.run_freshness([TOMORROW], now=early, fill={"last": 0}), "2026-11-23T09:00:00Z")

    def test_fetched_at_stays_when_expected_day_fails_even_if_gaps_are_filled(self):
        gap = TODAY - timedelta(days=3)
        for day in (TOMORROW, TODAY):
            fail = lambda c, d, n, day=day: fp.FetchError("504", 504) if d == day else None
            for d in (gap, day):
                (self.root / "v1/DE" / f"{d}.json").unlink(missing_ok=True)
            self.assertEqual(self.run_freshness([gap, day], fail=fail), self.OLD)
            self.assertTrue((self.root / "v1/DE" / f"{gap}.json").exists())

    def test_fetched_at_advances_when_source_answers_that_tomorrow_is_not_out(self):
        self.assertEqual(self.run_freshness([TOMORROW], answer=lambda c, d: {}), "2026-11-23T13:00:00Z")

    def test_missing_today_is_stale(self):
        fill(self.root, skip={("PL", TODAY)})
        zones, _, _ = self.run_download(answer=lambda c, d: {})
        self.assertEqual(zones["PL"]["status"], "stale")
        self.assertIn("no content", zones["PL"]["last_error"])
        self.assertIn("code=404", self.log[0])

    def test_invalid_answer_is_not_retried(self):
        fill(self.root, skip={("PL", TODAY)})
        _, calls, _ = self.run_download(answer=lambda c, d: raw(lic="private"))
        self.assertEqual(len(calls), 1)

    def smard_stub(self, day, slots=None, price=5.0):
        """SMARD simulado con una sola semana que contiene `day`."""
        monday = day - timedelta(days=day.weekday())
        week = int(datetime.combine(monday, time(), BERLIN).timestamp())
        first = int(datetime.combine(day, time(), BERLIN).timestamp())
        n = fp.expected_slots(day, BERLIN, 15) if slots is None else slots
        self.urls = []

        def get(url):
            self.urls.append(url)
            if "index_" in url:
                return {"timestamps": [(week - 7 * 86400) * 1000, week * 1000]}
            return {"series": [[(first + 900 * i) * 1000, price] for i in range(n)]}
        return get

    def down(self, c, d, n):
        return fp.FetchError("504", 504)

    def test_smard_fills_what_energy_charts_could_not(self):
        fill(self.root, skip={("NL", TODAY)})
        zones, _, _ = self.run_download(fail=self.down, smard=self.smard_stub(TODAY))
        doc = json.loads((self.root / "v1/NL/2026-11-23.json").read_text())
        self.assertEqual(doc["source"], fp.SMARD_SOURCE)
        self.assertEqual(set(doc["source"]), set(fp.SOURCE))
        self.assertEqual((doc["slots"], doc["resolution_minutes"]), (96, 15))
        self.assertEqual(zones["NL"]["status"], "ok")
        self.assertEqual(zones["NL"]["fetched_at"], "2026-11-23T13:00:00Z")
        self.assertIsNone(zones["NL"]["last_error"])
        self.assertIn("SMARD OK zone=NL day=2026-11-23", self.log)
        self.assertTrue(all("/256/DE/" in u for u in self.urls))
        self.assertEqual(len(self.urls), 2)

    def test_smard_not_called_when_nothing_is_missing(self):
        fill(self.root, skip={("NL", TODAY)})
        stub = self.smard_stub(TODAY)
        self.run_download(smard=stub)
        self.assertEqual(self.urls, [])

    def test_smard_incomplete_or_invalid_day_is_not_saved(self):
        for stub in (self.smard_stub(TODAY, slots=95), self.smard_stub(TODAY, price=99999)):
            fill(self.root, skip={("NL", TODAY)})
            zones, _, _ = self.run_download(fail=self.down, smard=stub)
            self.assertFalse((self.root / "v1/NL/2026-11-23.json").exists())
            self.assertEqual(zones["NL"]["status"], "stale")
            self.assertIn("504", zones["NL"]["last_error"])

    def test_smard_failure_never_breaks_the_download(self):
        fill(self.root, skip={("NL", TODAY), ("PL", TODAY)})
        for bad in (lambda url: {"nada": 1}, lambda url: None):
            zones, _, _ = self.run_download(fail=self.down, smard=bad)
            self.assertEqual({zones["NL"]["status"], zones["PL"]["status"]}, {"stale"})
            self.assertTrue(any("SMARD fallo zone=PL" in line for line in self.log))

    def test_fetch_is_a_single_attempt_with_long_timeout(self):
        seen = []

        def opener(req, timeout):
            seen.append(timeout)
            raise TimeoutError("slow")

        with self.assertRaises(fp.FetchError):
            fp.fetch("NL", TODAY, TODAY, opener=opener)
        self.assertEqual(seen, [45])


if __name__ == "__main__":
    unittest.main()
