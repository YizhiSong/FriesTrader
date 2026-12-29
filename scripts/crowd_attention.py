#!/usr/bin/env python3
"""Optional context for Phase A: daily mention counts and sentiment per stock or
ETF from the AssetFeed API, over the last 7 days it has (or more with --days).
https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=FriesTrader

The output is context to read next to a thesis; it is not meant to be written
to a file or committed. It is not a signal, and nothing
in the screen, the conviction rubric, the ranking or the sizing reads it.

It reports the daily values only and compares no day with another: stocks are
usually mentioned much less at weekends. A sentiment of null means too few
posts to tell. It is not a zero.

The key is read from the ASSETFEED_API_KEY environment variable. Every outcome,
including a missing key or a failed request, prints one JSON object and exits 0,
so an unavailable source never stops a cycle.
"""
import argparse
import datetime
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API_URL = "https://api.assetfeed.com/api/v2/get_chart_data"
DAYS = 7
# The history lengths the API accepts.
DAY_CHOICES = (3, 7, 14, 30, 90, 180, 365)
# A refused key or a reached limit answers the same way for every symbol.
STOP_STATUSES = (401, 403, 429)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would repeat the Authorization header to wherever a redirect points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


open_url = urllib.request.build_opener(NoRedirect).open


class Unavailable(Exception):
    def __init__(self, reason, stop=False, message=None):
        super().__init__(reason)
        self.reason = reason
        self.stop = stop
        self.message = message


def explain(status, reason, days):
    """A sentence for the person who runs the cycle, when the key is the problem."""
    if status == 401:
        return "AssetFeed did not accept the key. Check ASSETFEED_API_KEY."
    if status == 403 and reason == "tier_restricted":
        return (f"AssetFeed: this key does not include {days} days. "
                "Set crowd_attention.days to 7 or fewer.")
    if status == 403:
        return "AssetFeed refused this key. Check the key in your AssetFeed account."
    if status == 429:
        return "AssetFeed: this key has no requests left for now. Try again later."
    return None


def error_reason(error):
    """The API's own error code, or the HTTP status when the body has none."""
    try:
        body = json.load(error)["error"]
        return body if isinstance(body, str) else str(body["code"])
    except Exception:
        return f"HTTP {error.code}"


def fetch_series(key, asset_class, symbol, kind, days=DAYS):
    """Return {date: value or None} for one symbol and one kind of series."""
    query = urllib.parse.urlencode(
        {"class": asset_class, "identifier": symbol, "kind": kind, "days": days})
    request = urllib.request.Request(f"{API_URL}?{query}", headers={
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": "FriesTrader-crowd-attention",
    })
    try:
        with open_url(request, timeout=20) as response:
            data = json.load(response)["data"]
        # The API can match a longer ticker to a company by name, so check it.
        if data["asset"]["identifier"].upper() != symbol:
            raise Unavailable("symbol not covered")
        series = {}
        for point in data["series"]:
            value = point["value"]
            series[str(point["date"])] = value if isinstance(value, (int, float)) else None
        return series
    except urllib.error.HTTPError as error:
        reason = error_reason(error)
        raise Unavailable(reason, stop=error.code in STOP_STATUSES,
                          message=explain(error.code, reason, days))
    except (urllib.error.URLError, OSError):
        raise Unavailable("request failed")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Unavailable("unexpected response")


def weekday(date):
    try:
        return datetime.date.fromisoformat(date).strftime("%a")
    except ValueError:
        return None


def summarize(mentions, sentiment):
    daily = [{"date": date, "weekday": weekday(date), "mentions": mentions[date],
              "sentiment": sentiment.get(date)} for date in sorted(mentions)]
    if not daily:
        return {"available": False, "reason": "no data"}
    scored = [day for day in daily if day["sentiment"] is not None]
    counted = [day["mentions"] for day in daily if day["mentions"] is not None]
    return {
        "available": True,
        "first_date": daily[0]["date"],
        "last_date": daily[-1]["date"],
        "mentions_total": sum(counted) if counted else None,
        "sentiment_latest": ({"date": scored[-1]["date"], "value": scored[-1]["sentiment"]}
                             if scored else None),
        "sentiment_days": len(scored),
        "daily": daily,
    }


def collect(key, wanted, days=DAYS):
    """Return (results by symbol, message about the key or None)."""
    results = {}
    stopped = message = None
    for asset_class, symbol in wanted:
        if stopped:
            results[symbol] = {"available": False, "reason": stopped}
            continue
        try:
            mentions = fetch_series(key, asset_class, symbol, "mentions", days)
        except Unavailable as error:
            results[symbol] = {"available": False, "reason": error.reason}
            stopped = error.reason if error.stop else None
            message = error.message or message
            continue
        try:
            sentiment = fetch_series(key, asset_class, symbol, "index", days)
        except Unavailable as error:
            sentiment = {}
            stopped = error.reason if error.stop else None
            message = error.message or message
        results[symbol] = summarize(mentions, sentiment)
    return results, message


def parse_symbols(text):
    """"AAPL,etf:SPY" -> [("stock", "AAPL"), ("etf", "SPY")], duplicates dropped."""
    wanted = {}
    for part in text.split(","):
        prefix, _, symbol = part.strip().rpartition(":")
        asset_class = prefix.lower() or "stock"
        if asset_class not in ("stock", "etf"):
            raise argparse.ArgumentTypeError(f"unknown asset class {prefix!r}")
        if symbol:
            wanted.setdefault(symbol.upper(), asset_class)
    return [(asset_class, symbol) for symbol, asset_class in wanted.items()]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", required=True, type=parse_symbols,
                        help="comma-separated tickers, most important first; prefix an ETF with etf:")
    parser.add_argument("--max-symbols", type=int, default=3,
                        help="risk_rules.json crowd_attention.max_symbols_per_run")
    parser.add_argument("--days", type=int, default=DAYS, choices=DAY_CHOICES,
                        help="risk_rules.json crowd_attention.days; the key must include this much history")
    args = parser.parse_args(argv)

    key = os.environ.get("ASSETFEED_API_KEY", "").strip()
    if not key:
        print(json.dumps({"available": False, "reason": "ASSETFEED_API_KEY is not set"}))
        return 0

    cap = max(args.max_symbols, 0)
    symbols, message = collect(key, args.symbols[:cap], args.days)
    output = {
        "source": "AssetFeed",
        "symbols": symbols,
        "skipped_over_cap": [symbol for _, symbol in args.symbols[cap:]],
    }
    if message:
        output["message"] = message
    print(json.dumps(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
