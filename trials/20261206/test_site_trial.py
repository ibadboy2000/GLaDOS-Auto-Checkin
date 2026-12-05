import json
import time
import unittest
from datetime import datetime
from unittest.mock import Mock

from playwright.sync_api import sync_playwright
import site_trial as t


class Evidence(unittest.TestCase):
    def test_mismatch_missing_response_extra_entries_and_clock(self):
        now = int(time.time() * 1000)
        ok = {"code": 0, "message": "Checkin! Got 7 Points"}
        for reply, rows in [(ok, [(now, 6)]), (None, [(now, 7)]), (ok, None),
                            (ok, [(now, 7), (now, 7)]), (ok, [(now - 60000, 7)]),
                            ({"code": 1, "message": "Already checked"}, [])]:
            with self.subTest(reply=reply, rows=rows):
                r = t.reconcile(reply, [], rows, now, now, 1, 200)
                self.assertEqual(r["outcome"], "UNCONFIRMED")
        repeat = {"code": 1, "repeated": True}
        self.assertEqual(t.reconcile(repeat, [], [(now, 7)], now, now, 1, 200)["outcome"], "REPEAT_NO_AWARD_ATTRIBUTED")

    def test_day_filter_exchange_and_deduplication(self):
        day = "2026-12-06"
        midnight = int(datetime.fromisoformat(day + "T00:00:00+08:00").timestamp() * 1000)
        item = {"id": "x", "time": midnight, "business": "checkin", "change": "7"}
        old = {**item, "id": "y", "time": midnight - 1}
        exchange = {**item, "id": "z", "business": "exchange"}
        self.assertEqual(t.daily_rows({"code": 0, "history": [item, item, old, exchange]}, day), [(midnight, 7)])
        with self.assertRaises(t.Uncertain):
            t.daily_rows({"code": 0, "history": [exchange] * 10}, day)

    def test_sessions_and_date_guard(self):
        self.assertEqual(t.account_cookies("key=a=b|||key=b")[0][0]["value"], "a=b")
        with self.assertRaises(t.Uncertain):
            t.account_cookies("key=a|||key=a")
        self.assertEqual(t.trial(None, history=lambda _: self.fail(), today=lambda: "2099-01-01")["posts"], 0)


class BrowserFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def scenario(self, challenge, histories, double=False, award=7, client_reply=None, delays=(0,)):
        day = t.site_day()
        now = int(time.time() * 1000)
        history = Mock(side_effect=[{"code": 0, "history": [
            {"id": "test", "business": "checkin", "time": now, "change": n} for n in values
        ]} for values in histories])
        context = self.browser.new_context(service_workers="block")
        requests = []
        def serve(route):
            req = route.request
            if req.url.endswith("/console/checkin"):
                # Only local fixtures are fulfilled; no traffic is sent to GLaDOS.
                html = """<button class="ckb">Check in</button><script>
                fetch('/api/user/checkin/challenge');
                document.querySelector('button').onclick = () => {
                    fetch('/api/user/checkin', {method:'POST'});
                    if (DOUBLE) fetch('/api/user/checkin', {method:'POST'}).catch(()=>{});
                };
                </script>""".replace("DOUBLE", json.dumps(double))
                return route.fulfill(content_type="text/html", body=html)
            if req.url.endswith("/challenge"):
                return route.fulfill(json={"code": 0, "nonce": "fixture", "turnstile": challenge})
            if req.url.endswith("/api/user/checkin"):
                requests.append(req.method)
                return route.fulfill(json=client_reply if client_reply is not None else {"code": 0, "message": f"Checkin! Got {award} Points"})
            return route.abort()
        context.route("**/*", serve)
        try:
            res = t.trial(context, history=history, day=day, poll_delays=delays)
        finally:
            context.close()
        return res, requests

    def test_clear_site_confirmed_first_once(self):
        res, submitted = self.scenario(False, [[], [], [7]], double=True)
        self.assertEqual((res["outcome"], res["response_points"], res["new_ledger_points"], submitted),
                         ("CONFIRMED_FIRST_CHECKIN", 7, [7], ["POST"]))

    def test_signed_before_or_during_load_no_post(self):
        for histories in [[[7]], [[], [7]]]:
            res, submitted = self.scenario(False, histories)
            self.assertEqual((res["outcome"], submitted), ("SKIPPED_ALREADY_CHECKED", []))

    def test_turnstile_stops_no_post(self):
        res, submitted = self.scenario(True, [[]])
        self.assertEqual((res["outcome"], submitted), ("HUMAN_VERIFICATION_REQUIRED", []))

    def test_delayed_visibility_only_repeats_read(self):
        res, posted = self.scenario(False, [[], [], [], [7]], delays=(0, 0))
        self.assertEqual((res["outcome"], posted), ("CONFIRMED_FIRST_CHECKIN", ["POST"]))

    def test_rejected_or_mismatched_never_confirms(self):
        for actual, reply, expected in [(4, {"code": 0, "message": "Checkin! Got 7 Points"}, "UNCONFIRMED"),
                                        (7, {"code": 2, "reason": "turnstile"}, "HUMAN_VERIFICATION_REQUIRED")]:
            res, posted = self.scenario(False, [[], [], [actual]], client_reply=reply)
            self.assertEqual((res["outcome"], posted), (expected, ["POST"]))


if __name__ == "__main__":
    unittest.main()
