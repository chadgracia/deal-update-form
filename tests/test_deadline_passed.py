"""Passed deadlines on sell deals (counterpart of syndicate-dash's deadline gate)."""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("HMAC_SECRET", "test-hmac-key")  # fake key; the code has no fallback
import lambda_function as lf

FUTURE = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%d")
PAST = "2026-01-05"
STILL = 'value="still_active"'


def _deal(deadline=None, sell=True, spv=False):
    cf = {lf.DEAL_TYPE_FIELD: [lf.SELL_TYPE_ID if sell else lf.BUY_TYPE_ID],
          lf.STRUCTURE_FIELD: [lf.SPV_STRUCTURE_ID if spv else lf.DIRECT_STRUCTURE_ID]}
    if deadline:
        cf[lf.DEADLINE_FIELD] = deadline.replace("-", "/")
    return {"id": 9, "name": "Kraken: Sell", "company": {"id": 3, "name": "Kraken"},
            "primary_contact": {"id": 4, "full_name": "Pat Doe"}, "deal_stage": {"name": "Inquiry"},
            "custom_fields": cf}


class RenderTests(unittest.TestCase):
    def _body(self, **kw):
        return lf.render_form(_deal(**kw), {}, "u", [], "")["body"]

    def test_passed_deadline_notice_and_no_still_active(self):
        for spv in (True, False):
            b = self._body(deadline=PAST, spv=spv)
            self.assertIn('id="deadlinePassed"', b)
            self.assertNotIn(STILL, b)
            self.assertEqual(b.count('name="deadline"'), 1)

    def test_future_or_no_deadline_unchanged(self):
        for kw in ({"deadline": FUTURE}, {}, {"deadline": FUTURE, "spv": True}, {"deadline": PAST, "sell": False}):
            b = self._body(**kw)
            self.assertNotIn('id="deadlinePassed"', b)
            self.assertIn(STILL, b)
        self.assertNotIn('name="deadline"', self._body())

    def test_deadline_day_is_not_past(self):
        self.assertFalse(lf.deadline_is_past(datetime.now(timezone.utc).strftime("%Y/%m/%d")))
        self.assertFalse(lf.deadline_is_past(""))
        self.assertFalse(lf.deadline_is_past("soon"))


class SubmitTests(unittest.TestCase):
    def setUp(self):
        self.calls, self.deal = [], _deal(deadline=PAST)
        for name, val in (("get_jwt", "jwt"), ("publish_fresh_deal", None), ("confirmed_today", "2026-12-28"),
                          ("seller_landing_url", None), ("load_all_deals", []), ("send_email", None),
                          ("write_visibility_override", None)):
            p = mock.patch.object(lf, name, return_value=val)
            p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(lf, "call_pipeline_api", side_effect=self._api)
        p.start(); self.addCleanup(p.stop)

    def _api(self, method, endpoint, payload=None, jwt=None):
        self.calls.append((method, endpoint, payload))
        if method == "GET" and endpoint.startswith("/deals/"):
            return {"status": 200, "data": self.deal}
        return {"status": 200, "data": {"id": 9}}

    def _post(self, deadline):
        return lf.handle_post("deal_id=9&submit_action=confirm&net=37.5&share_count=10000&share_class=5077831"
                              f"&min_size=250000&max_size=375000&deadline={deadline}",
                              {"token": lf.make_deal_token(9)})

    def _puts(self):
        return [c for c in self.calls if c[0] == "PUT"]

    def test_past_date_refused_nothing_written(self):
        r = self._post(PAST)
        self.assertEqual(r["statusCode"], 400)
        self.assertIn(lf.DEADLINE_PAST_MSG.split(".")[0].split("'")[0], r["body"])
        self.assertEqual(self._puts(), [])

    def test_direct_sell_saves_new_deadline_and_confirms(self):
        self._post(FUTURE)
        cf = self._puts()[0][2]["deal"]["custom_fields"]
        self.assertEqual(cf[lf.DEADLINE_FIELD], FUTURE)
        self.assertEqual(cf[lf.LAST_CONFIRMED_FIELD], "2026-12-28")


if __name__ == "__main__":
    unittest.main()
