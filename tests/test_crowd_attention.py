"""Tests for scripts/crowd_attention.py. All API answers are mocked and the numbers are invented.

Run: python3 -m unittest discover -s tests
"""
import contextlib
import datetime
import io
import json
import os
import sys
import unittest
import urllib.error
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import crowd_attention  # noqa: E402

KEY = "test-key"
# The latest day a response can carry may be the day before yesterday.
LAST_DAY = datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=2)
DATES = [(LAST_DAY - datetime.timedelta(days=6 - i)).isoformat() for i in range(7)]
MENTIONS = [40, 35, 50, 8, 6, 45, 38]
SENTIMENT = [55, 58, None, 61, 60, 57, 52]


def payload(identifier, values, asset_class="stock"):
    return {
        "success": True,
        "data": {
            "asset": {"class": asset_class, "identifier": identifier, "name": "Example"},
            "days": 7,
            "series": [{"date": d, "value": v} for d, v in zip(DATES, values)],
        },
        "meta": None,
    }


def http_error(status, code):
    body = json.dumps({"success": False, "error": {"code": code, "message": "example"}}).encode()
    return urllib.error.HTTPError("https://api.assetfeed.com/", status, "error", {}, io.BytesIO(body))


class FakeApi:
    """Stands in for the opener: answers by (identifier, kind) and records every request."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.full_url).query))
        default = MENTIONS if query["kind"] == "mentions" else SENTIMENT
        answer = self.answers.get((query["identifier"], query["kind"]))
        if answer is None:
            answer = payload(query["identifier"], default, query["class"])
        if isinstance(answer, BaseException):
            raise answer
        return io.BytesIO(json.dumps(answer).encode())

    def queries(self):
        return [dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(r.full_url).query)) for r in self.requests]


def run(argv, api, key=KEY):
    env = {} if key is None else {"ASSETFEED_API_KEY": key}
    out = io.StringIO()
    with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(crowd_attention, "open_url", api), \
            contextlib.redirect_stdout(out):
        code = crowd_attention.main(argv)
    return code, out.getvalue()


class CrowdAttentionTest(unittest.TestCase):
    def test_requests_seven_days_with_the_key_in_the_header_only(self):
        api = FakeApi()
        code, out = run(["--symbols", "AAPL"], api)
        self.assertEqual(code, 0)
        self.assertEqual([q["kind"] for q in api.queries()], ["mentions", "index"])
        for request, query in zip(api.requests, api.queries()):
            self.assertTrue(request.full_url.startswith("https://api.assetfeed.com/api/v2/get_chart_data?"))
            self.assertEqual(query["days"], "7")
            self.assertEqual(query["class"], "stock")
            self.assertEqual(request.get_header("Authorization"), "Bearer " + KEY)
            self.assertNotIn(KEY, request.full_url)
        self.assertNotIn(KEY, out)

    def test_reports_the_days_that_arrived(self):
        _, out = run(["--symbols", "aapl"], FakeApi())
        result = json.loads(out)["symbols"]["AAPL"]
        self.assertEqual(result["first_date"], DATES[0])
        self.assertEqual(result["last_date"], DATES[-1])
        self.assertEqual(result["mentions_total"], sum(MENTIONS))
        self.assertEqual([d["mentions"] for d in result["daily"]], MENTIONS)
        self.assertEqual(result["daily"][-1]["weekday"], LAST_DAY.strftime("%a"))

    def test_a_null_sentiment_day_stays_null(self):
        values = [50, None, 52, 53, None, 55, None]
        api = FakeApi({("AAPL", "index"): payload("AAPL", values)})
        _, out = run(["--symbols", "AAPL"], api)
        result = json.loads(out)["symbols"]["AAPL"]
        self.assertEqual([d["sentiment"] for d in result["daily"]], values)
        self.assertEqual(result["sentiment_latest"], {"date": DATES[5], "value": 55})
        self.assertEqual(result["sentiment_days"], 4)

    def test_no_sentiment_at_all_is_null_and_not_zero(self):
        api = FakeApi({("AAPL", "index"): payload("AAPL", [None] * 7)})
        _, out = run(["--symbols", "AAPL"], api)
        result = json.loads(out)["symbols"]["AAPL"]
        self.assertIsNone(result["sentiment_latest"])
        self.assertEqual(result["sentiment_days"], 0)

    def test_etf_prefix_and_symbol_cap(self):
        api = FakeApi()
        _, out = run(["--symbols", "etf:SPY,AAPL,MSFT", "--max-symbols", "2"], api)
        result = json.loads(out)
        self.assertEqual(list(result["symbols"]), ["SPY", "AAPL"])
        self.assertEqual(result["skipped_over_cap"], ["MSFT"])
        self.assertEqual(api.queries()[0]["class"], "etf")
        self.assertEqual(len(api.requests), 4)

    def test_another_company_in_the_answer_is_not_used(self):
        api = FakeApi({("ABCD", "mentions"): payload("WXYZ", MENTIONS)})
        _, out = run(["--symbols", "ABCD"], api)
        self.assertEqual(json.loads(out)["symbols"]["ABCD"], {"available": False, "reason": "symbol not covered"})
        self.assertEqual(len(api.requests), 1)

    def test_unknown_symbol_does_not_stop_the_others(self):
        api = FakeApi({("ZZZ", "mentions"): http_error(422, "unavailable")})
        code, out = run(["--symbols", "ZZZ,AAPL"], api)
        symbols = json.loads(out)["symbols"]
        self.assertEqual(code, 0)
        self.assertFalse(symbols["ZZZ"]["available"])
        self.assertTrue(symbols["AAPL"]["available"])

    def test_missing_sentiment_keeps_the_mentions(self):
        api = FakeApi({("AAPL", "index"): http_error(422, "unavailable")})
        _, out = run(["--symbols", "AAPL"], api)
        result = json.loads(out)["symbols"]["AAPL"]
        self.assertTrue(result["available"])
        self.assertEqual(result["mentions_total"], sum(MENTIONS))
        self.assertIsNone(result["sentiment_latest"])

    def test_refused_key_or_request_limit_stops_further_requests(self):
        for status, code_name in ((401, "invalid_api_key"), (429, "rate_limited")):
            api = FakeApi({("AAPL", "mentions"): http_error(status, code_name)})
            code, out = run(["--symbols", "AAPL,MSFT"], api)
            symbols = json.loads(out)["symbols"]
            self.assertEqual(code, 0)
            self.assertEqual(len(api.requests), 1)
            for symbol in ("AAPL", "MSFT"):
                self.assertEqual(symbols[symbol], {"available": False, "reason": code_name})

    def test_the_message_says_what_is_wrong_with_the_key(self):
        cases = (
            (401, "invalid_api_key", "did not accept the key"),
            (403, "tier_restricted", "does not include 30 days"),
            (429, "credits_exhausted", "no requests left for now"),
            (429, "rate_limited", "no requests left for now"),
        )
        for status, code_name, words in cases:
            api = FakeApi({("AAPL", "mentions"): http_error(status, code_name)})
            code, out = run(["--symbols", "AAPL,MSFT", "--days", "30"], api)
            self.assertEqual(code, 0)
            self.assertIn(words, json.loads(out)["message"])
            self.assertEqual(len(api.requests), 1)

    def test_a_longer_history_can_be_requested(self):
        api = FakeApi()
        _, out = run(["--symbols", "AAPL", "--days", "30"], api)
        self.assertEqual([q["days"] for q in api.queries()], ["30", "30"])
        self.assertNotIn("message", json.loads(out))

    def test_a_length_the_api_does_not_accept_is_refused_before_any_request(self):
        api = FakeApi()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run(["--symbols", "AAPL", "--days", "10"], api)
        self.assertEqual(api.requests, [])

    def test_network_failure_is_reported_and_not_raised(self):
        api = FakeApi({("AAPL", "mentions"): urllib.error.URLError("down")})
        code, out = run(["--symbols", "AAPL"], api)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["symbols"]["AAPL"], {"available": False, "reason": "request failed"})

    def test_unexpected_answer_is_reported_and_not_raised(self):
        for answer in ({"success": True, "data": None}, ["not", "an", "object"]):
            api = FakeApi({("AAPL", "mentions"): answer})
            code, out = run(["--symbols", "AAPL"], api)
            self.assertEqual(code, 0)
            self.assertFalse(json.loads(out)["symbols"]["AAPL"]["available"])

    def test_without_a_key_nothing_is_requested(self):
        api = FakeApi()
        code, out = run(["--symbols", "AAPL"], api, key=None)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"available": False, "reason": "ASSETFEED_API_KEY is not set"})
        self.assertEqual(api.requests, [])

    def test_redirects_are_not_followed_so_the_key_stays_with_assetfeed(self):
        handler = crowd_attention.NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://example.com/"))


if __name__ == "__main__":
    unittest.main()
