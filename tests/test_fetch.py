import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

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

    def test_writes_day_and_index(self):
        with tempfile.TemporaryDirectory() as d:
            idx = fp.update_zone("DE", Path(d), NOW, fetcher=lambda *a: raw())
            doc = json.loads((Path(d) / "v1/DE/2026-11-24.json").read_text())
            self.assertEqual(doc["slots"], 96)
            self.assertEqual(doc["license"]["url"], "https://creativecommons.org/licenses/by/4.0/")
            self.assertEqual(doc["resolution_minutes"], 15)
            self.assertTrue(idx["tomorrow_available"])
            self.assertEqual(idx["status"], "ok")

    def test_poland_zone_is_configured(self):
        self.assertIn("PL", fp.ZONES)
        self.assertEqual(fp.ZONES["PL"]["tz"], "Europe/Warsaw")
        with tempfile.TemporaryDirectory() as d:
            idx = fp.update_zone("PL", Path(d), NOW, fetcher=lambda *a: raw())
            self.assertTrue((Path(d) / "v1/PL/2026-11-24.json").exists())
            self.assertEqual(idx["status"], "ok")

    def test_failure_keeps_last_valid_and_marks_age(self):
        with tempfile.TemporaryDirectory() as d:
            fp.update_zone("AT", Path(d), NOW, fetcher=lambda *a: raw())

            def boom(*a):
                raise RuntimeError("down")
            later = datetime(2026, 11, 25, 13, 0, tzinfo=timezone.utc)
            idx = fp.update_zone("AT", Path(d), later, fetcher=boom)
            self.assertTrue((Path(d) / "v1/AT/2026-11-24.json").exists())
            self.assertEqual(idx["status"], "stale")
            self.assertGreater(idx["age_hours"], 40)
            self.assertIn("down", idx["last_error"])

    def test_no_downgrade_of_complete_day(self):
        with tempfile.TemporaryDirectory() as d:
            fp.update_zone("NL", Path(d), NOW, fetcher=lambda *a: raw(96))
            fp.update_zone("NL", Path(d), NOW, fetcher=lambda *a: raw(40))
            doc = json.loads((Path(d) / "v1/NL/2026-11-24.json").read_text())
            self.assertEqual(doc["slots"], 96)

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


class DownloadTests(unittest.TestCase):
    CODES = {cfg["bzn"]: code for code, cfg in fp.ZONES.items()}

    def run_download(self, root, fail=lambda code, n: None, cost=1.0):
        clock, calls = Clock(), []

        def fetcher(bzn, start, end):
            code = self.CODES[bzn]
            n = sum(c[0] == code for c in calls)
            begin = clock.t
            clock.t += cost
            calls.append((code, begin, clock.t, start))
            err = fail(code, n)
            if err:
                raise err
            return raw()

        zones = fp.download(root, NOW, fetcher=fetcher, clock=clock, sleep=clock.sleep)
        return zones, calls, clock

    def assert_spaced(self, calls, gap=fp.PAUSE):
        for prev, cur in zip(calls, calls[1:]):
            self.assertGreaterEqual(cur[1] - prev[2], gap)

    def seed(self, root, code, last, fetched):
        fp.write_json(root / "v1" / code / "index.json", {"last_data_date": last, "fetched_at": fetched})

    def test_retries_only_failed_zones_after_first_pass(self):
        with tempfile.TemporaryDirectory() as d:
            fail = lambda code, n: RuntimeError("504") if code in ("AT", "NL") and n == 0 else None
            zones, calls, _ = self.run_download(Path(d), fail)
            self.assertEqual([c[0] for c in calls], ["DE", "AT", "NL", "PL", "AT", "NL"])
            self.assertTrue(all(z["last_error"] is None for z in zones.values()))
            self.assert_spaced(calls)

    def test_oldest_data_goes_first_in_both_passes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.seed(root, "DE", "2026-11-23", "2026-11-23T10:00:00Z")
            self.seed(root, "AT", "2026-11-23", "2026-11-23T09:00:00Z")
            self.seed(root, "NL", "2026-11-19", "2026-11-18T10:00:00Z")
            self.seed(root, "PL", "2026-11-21", "2026-11-21T10:00:00Z")
            fail = lambda code, n: RuntimeError("504") if n == 0 else None
            _, calls, _ = self.run_download(root, fail)
            self.assertEqual([c[0] for c in calls], ["NL", "PL", "AT", "DE"] * 2)

    def test_budget_limits_retries(self):
        with tempfile.TemporaryDirectory() as d:
            fail = lambda code, n: RuntimeError("timeout")
            zones, calls, clock = self.run_download(Path(d), fail, cost=fp.TIMEOUT)
            self.assertEqual({c[0] for c in calls}, set(fp.ZONES))
            self.assertGreater(len(calls), len(fp.ZONES))
            self.assertLessEqual(clock.t, fp.BUDGET)
            self.assertEqual(set(zones), set(fp.ZONES))
            self.assert_spaced(calls)

    def test_rate_limit_waits_longer(self):
        with tempfile.TemporaryDirectory() as d:
            fail = lambda code, n: fp.RateLimited("429", 90) if code == "DE" and n == 0 else None
            _, calls, _ = self.run_download(Path(d), fail)
            self.assertGreaterEqual(calls[1][1] - calls[0][2], 90)

    def test_asks_from_last_saved_day_after_long_outage(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for day in range(10, 15):
                fp.write_json(root / "v1/DE" / f"2026-11-{day}.json", {})
            _, calls, _ = self.run_download(root)
            start = next(c[3] for c in calls if c[0] == "DE")
            self.assertEqual(start.isoformat(), "2026-11-14")

    def test_fetch_is_a_single_attempt_with_long_timeout(self):
        seen = []

        def opener(req, timeout):
            seen.append(timeout)
            raise TimeoutError("slow")

        with self.assertRaises(RuntimeError):
            fp.fetch("NL", NOW.date(), NOW.date(), opener=opener)
        self.assertEqual(seen, [45])


if __name__ == "__main__":
    unittest.main()
