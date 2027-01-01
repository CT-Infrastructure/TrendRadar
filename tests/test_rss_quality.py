"""Offline tests for opt-in RSS feed-quality diagnostics (no network access)."""

import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from trendradar.crawler.public_http import FetchError

from trendradar.crawler.rss.fetcher import RSSFeedConfig, RSSFetcher
from trendradar.crawler.rss.parser import RSSParser
from trendradar.crawler.rss import quality as q
from trendradar.core.loader import _load_rss_config

AS_OF = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def rss(items_xml, extra_ns=""):
    return (
        '<?xml version="1.0"?><rss version="2.0" ' + extra_ns + '><channel><title>T</title>'
        + items_xml + "</channel></rss>"
    )


def item_xml(n, url=None, days_ago=1, summary="Body text", guid=True, extra=""):
    url = url or f"https://example.com/a/{n}"
    pub = (AS_OF - timedelta(days=days_ago)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    g = f"<guid>id-{n}</guid>" if guid else ""
    s = f"<description>{summary}</description>" if summary else ""
    return f"<item><title>Story {n}</title><link>{url}</link>{g}<pubDate>{pub}</pubDate>{s}{extra}</item>"


def view(n, url=None, days_ago=1, summary="Body", guid=None, source_url=""):
    return {
        "title": f"Story {n}",
        "url": url if url is not None else f"https://example.com/a/{n}",
        "guid": guid if guid is not None else f"id-{n}",
        "published_at": (AS_OF - timedelta(days=days_ago)).isoformat() if days_ago is not None else "",
        "summary": summary,
        "source_url": source_url,
        "source_title": "",
    }


def obs(feed_id, items, **kw):
    return q.FeedObservation(feed_id=feed_id, feed_name=feed_id.title(), items=tuple(items), **kw)


class TempCacheMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache_dir = os.path.join(self._tmp.name, "rss_quality")

    def tearDown(self):
        self._tmp.cleanup()

    def evaluator(self, **cfg):
        cfg.setdefault("enabled", True)
        cfg.setdefault("cache_dir", self.cache_dir)
        return q.FeedQualityEvaluator(q.QualityConfig.from_dict(cfg))


class ParserProvenanceTests(unittest.TestCase):
    def test_parser_only_supplies_in_memory_xml_to_feedparser(self):
        import feedparser

        parser = RSSParser()
        with patch.object(feedparser, "parse", wraps=feedparser.parse) as parse:
            items = parser.parse(rss(item_xml(1)))
        self.assertEqual(items[0].title, "Story 1")
        self.assertIsInstance(parse.call_args.args[0], io.BytesIO)

    def test_malformed_json_entries_do_not_discard_valid_items(self):
        parser = RSSParser()
        items = parser.parse(json.dumps({
            "version": "https://jsonfeed.org/version/1.1",
            "items": [None, {"title": 23}, {"title": "Valid", "url": "https://example.com/"}],
        }))
        self.assertEqual([i.title for i in items], ["Valid"])
        self.assertEqual(parser.last_stats["raw_entries"], 3)
        self.assertEqual(parser.last_stats["parsed_entries"], 1)

    def test_source_and_origlink_are_recorded_without_replacing_link(self):
        content = rss(
            item_xml(1, url="https://aggregator.test/r/1",
                     extra='<source url="https://origin.test/feed">Origin Daily</source>')
            + item_xml(2, url="https://feeds.test/~r/x/2",
                       extra="<feedburner:origLink>https://origin.test/story/2</feedburner:origLink>"),
            extra_ns='xmlns:feedburner="http://rssnamespace.org/feedburner/ext/1.0"',
        )
        parser = RSSParser()
        items = parser.parse(content)
        self.assertEqual(items[0].url, "https://aggregator.test/r/1")
        self.assertEqual(items[0].source_url, "https://origin.test/feed")
        self.assertEqual(items[0].source_title, "Origin Daily")
        self.assertEqual(items[1].url, "https://feeds.test/~r/x/2")
        self.assertEqual(items[1].source_url, "https://origin.test/story/2")
        self.assertEqual(parser.last_stats, {"format": "rss", "raw_entries": 2, "parsed_entries": 2, "bozo": False})

    def test_json_feed_external_url_kept_as_source(self):
        content = json.dumps({
            "version": "https://jsonfeed.org/version/1.1",
            "items": [
                {"id": "1", "url": "https://blog.test/p/1", "external_url": "https://origin.test/1", "title": "A"},
                {"id": "2", "external_url": "https://origin.test/2", "title": "B"},
                {"id": "3"},
            ],
        })
        parser = RSSParser()
        items = parser.parse(content)
        self.assertEqual([i.url for i in items], ["https://blog.test/p/1", "https://origin.test/2"])
        self.assertEqual(items[0].source_url, "https://origin.test/1")
        self.assertIsNone(items[1].source_url)
        self.assertEqual(parser.last_stats["raw_entries"], 3)
        self.assertEqual(parser.last_stats["parsed_entries"], 2)

    def test_dropped_entries_are_counted(self):
        content = rss(item_xml(1) + "<item><description></description></item>")
        parser = RSSParser()
        self.assertEqual(len(parser.parse(content)), 1)
        self.assertEqual(parser.last_stats["raw_entries"], 2)
        self.assertEqual(parser.last_stats["parsed_entries"], 1)

    def test_atom_source_provenance_recorded(self):
        atom = (
            '<?xml version="1.0"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            "<title>Agg</title>"
            "<entry>"
            "<title>Story 1</title>"
            '<link href="https://aggregator.test/atom/1"/>'
            "<id>atom-1</id>"
            "<source><title>Origin Atom</title><link href=\"https://origin.test/atom/feed\"/></source>"
            "</entry>"
            "</feed>"
        )
        items = RSSParser().parse(atom)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://aggregator.test/atom/1")
        self.assertEqual(items[0].source_url, "https://origin.test/atom/feed")
        self.assertEqual(items[0].source_title, "Origin Atom")

    def test_non_dict_guid_is_handled_safely(self):
        parser = RSSParser()
        for guid_val, expected in (("str-guid", "str-guid"), (None, "https://example.com/1")):
            with self.subTest(guid_val=guid_val):
                item = parser._parse_entry({
                    "title": "Story",
                    "link": "https://example.com/1",
                    "guid": guid_val,
                })
                self.assertIsNotNone(item)
                self.assertEqual(item.guid, expected)


class EvaluationTests(TempCacheMixin, unittest.TestCase):
    def test_healthy_feed(self):
        report = self.evaluator().evaluate([obs("good", [view(i) for i in range(6)])], AS_OF)
        feed = report["feeds"][0]
        self.assertEqual(feed["status"], "ok")
        self.assertEqual(feed["health_score"], 1.0)
        self.assertEqual(feed["metrics"]["duplicate_rate"], 0.0)
        self.assertEqual(feed["metrics"]["newest_age_days"], 1.0)

    def test_empty_feed(self):
        feed = self.evaluator().evaluate([obs("empty", [], raw_entries=0, parsed_entries=0)], AS_OF)["feeds"][0]
        self.assertEqual(feed["status"], "empty")
        self.assertEqual(feed["metrics"]["items"], 0)
        self.assertIsNone(feed["metrics"]["duplicate_rate"])

    def test_failed_feed_skips_data_checks(self):
        feed = self.evaluator().evaluate([obs("down", [], error="Parsing failed: bad xml")], AS_OF)["feeds"][0]
        self.assertEqual(feed["status"], "failed")
        self.assertEqual(feed["checks"]["fetch"]["status"], "warn")
        for name in ("freshness", "duplicates", "malformed", "content", "stable_urls"):
            self.assertEqual(feed["checks"][name]["status"], "skipped")

    def test_malformed_entries(self):
        items = [view(i) for i in range(4)] + [view(9, url="javascript:alert(1)"), view(10, url="")]
        feed = self.evaluator().evaluate(
            [obs("messy", items, raw_entries=8, parsed_entries=6)], AS_OF)["feeds"][0]
        # 2 dropped by parser + 2 kept without a valid http(s) link, out of 8 raw entries
        self.assertEqual(feed["metrics"]["malformed_entries"], 4)
        self.assertEqual(feed["metrics"]["malformed_rate"], 0.5)
        self.assertEqual(feed["checks"]["malformed"]["status"], "warn")
        self.assertEqual(feed["status"], "warn")

    def test_missing_metadata(self):
        items = [view(i, days_ago=None, guid="", summary="") for i in range(5)]
        feed = self.evaluator().evaluate([obs("bare", items)], AS_OF)["feeds"][0]
        self.assertEqual(feed["metrics"]["missing_date"], 5)
        self.assertEqual(feed["metrics"]["missing_guid"], 5)
        self.assertEqual(feed["checks"]["freshness"]["status"], "skipped")
        self.assertEqual(feed["checks"]["content"]["status"], "warn")

    def test_duplicates_within_feed_ignore_tracking_params(self):
        items = [view(i) for i in range(5)] + [
            view(1, url="https://www.example.com/a/1/?utm_source=x", guid="other"),
            view(2, url="https://example.com/a/2#frag", guid="other2"),
        ]
        feed = self.evaluator().evaluate([obs("dupes", items)], AS_OF)["feeds"][0]
        self.assertEqual(feed["metrics"]["duplicate_entries"], 2)

    def test_cross_feed_syndication_keeps_each_feeds_attribution(self):
        original = [view(i, url=f"https://origin.test/s/{i}") for i in range(5)]
        aggregator = [
            view(100, url="https://origin.test/s/1?utm_campaign=agg"),  # same article, tracking params
            view(101, url="https://agg.test/r/2", source_url="https://origin.test/s/2"),  # declared source
            view(102, url="https://agg.test/own/3"),
        ]
        observations = [obs("origin", original), obs("agg", aggregator)]
        before = copy.deepcopy(observations)
        report = self.evaluator().evaluate(observations, AS_OF)
        self.assertEqual(observations, before)  # inputs untouched
        feeds = {f["feed_id"]: f for f in report["feeds"]}
        self.assertEqual(feeds["agg"]["metrics"]["syndicated_entries"], 1)
        self.assertEqual(feeds["agg"]["metrics"]["declared_original_sources"], 1)
        self.assertEqual(feeds["agg"]["syndication"][0]["url"], "https://origin.test/s/1?utm_campaign=agg")
        self.assertEqual(feeds["agg"]["syndication"][0]["also_in"], ["origin"])
        origin_synd = {s["url"]: s["also_in"] for s in feeds["origin"]["syndication"]}
        self.assertEqual(origin_synd, {"https://origin.test/s/1": ["agg"], "https://origin.test/s/2": ["agg"]})
        # Syndication is reported, not penalized as a within-feed duplicate.
        self.assertEqual(feeds["agg"]["metrics"]["duplicate_entries"], 0)

    def test_stable_urls_across_runs(self):
        ev = self.evaluator()
        ev.evaluate([obs("f", [view(i) for i in range(5)])], AS_OF)
        moved = [view(i, url=f"https://example.com/moved/{i}") for i in range(3)] + [view(3), view(4)]
        feed = ev.evaluate([obs("f", moved)], AS_OF + timedelta(hours=1))["feeds"][0]
        self.assertEqual(feed["metrics"]["stable_url_compared"], 5)
        self.assertEqual(feed["metrics"]["stable_url_rate"], 0.4)
        self.assertEqual(feed["checks"]["stable_urls"]["status"], "warn")

    def test_fetch_success_rate_uses_history(self):
        ev = self.evaluator(thresholds={"min_fetch_history": 3, "min_fetch_success_rate": 0.8})
        t = AS_OF
        ev.evaluate([obs("f", [view(i) for i in range(5)])], t)
        for _ in range(2):
            t += timedelta(hours=1)
            ev.evaluate([obs("f", [], error="Request timed out (15s)")], t)
        t += timedelta(hours=1)
        feed = ev.evaluate([obs("f", [view(i) for i in range(5)])], t)["feeds"][0]
        self.assertEqual(feed["metrics"]["fetch_runs"], 4)
        self.assertEqual(feed["metrics"]["fetch_success_rate"], 0.5)
        self.assertEqual(feed["checks"]["fetch"]["status"], "warn")


class SafeguardTests(TempCacheMixin, unittest.TestCase):
    def slow_feed(self):
        return [obs("journal", [view(i, days_ago=60 + i) for i in range(5)])]

    def test_slow_feed_flagged_by_default(self):
        feed = self.evaluator().evaluate(self.slow_feed(), AS_OF)["feeds"][0]
        self.assertEqual(feed["checks"]["freshness"]["status"], "warn")

    def test_override_raises_stale_limit(self):
        feed = self.evaluator(feed_overrides={"journal": {"stale_after_days": 120}}).evaluate(
            self.slow_feed(), AS_OF)["feeds"][0]
        self.assertEqual(feed["checks"]["freshness"]["status"], "pass")
        self.assertEqual(feed["status"], "ok")

    def test_global_threshold_is_configurable(self):
        feed = self.evaluator(thresholds={"stale_after_days": 90}).evaluate(self.slow_feed(), AS_OF)["feeds"][0]
        self.assertEqual(feed["checks"]["freshness"]["status"], "pass")

    def test_exempt_check(self):
        items = [view(i, summary="") for i in range(5)]
        feed = self.evaluator(feed_overrides={"titles-only": {"exempt": ["content", "bogus"]}}).evaluate(
            [obs("titles-only", items)], AS_OF)["feeds"][0]
        self.assertEqual(feed["checks"]["content"], {"status": "skipped", "detail": "exempt for this feed"})
        self.assertEqual(feed["status"], "ok")

    def test_small_sample_not_penalized(self):
        items = [view(1), view(1, guid="x"), view(2, summary="")]  # 1 dup, 1 empty, but only 3 items
        feed = self.evaluator().evaluate([obs("tiny", items)], AS_OF)["feeds"][0]
        for name in ("duplicates", "malformed", "content"):
            self.assertEqual(feed["checks"][name]["status"], "skipped")
        self.assertEqual(feed["status"], "insufficient_data")

    def test_invalid_thresholds_fall_back_to_defaults(self):
        with redirect_stdout(io.StringIO()):
            t = q.QualityThresholds.from_dict({
                "min_items": "abc",
                "stale_after_days": -1,
                "max_duplicate_rate": "0.5",
                "min_content_rate": True,
                "min_stable_url_rate": float("nan"),
            })
        self.assertEqual(t.min_items, 5)
        self.assertEqual(t.stale_after_days, 30.0)
        self.assertEqual(t.max_duplicate_rate, 0.5)
        self.assertEqual(t.min_content_rate, 0.5)
        self.assertEqual(t.min_stable_url_rate, 0.9)

    def test_invalid_quality_config_and_overrides_fall_back_safely(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(q.QualityConfig.from_dict("bad"), q.QualityConfig())
            cfg = q.QualityConfig.from_dict({
                "enabled": True,
                "history_size": "abc",
                "thresholds": "bad",
                "feed_overrides": {
                    "bad-ov": "not-a-dict",
                    "journal": {
                        "stale_after_days": float("nan"),
                        "min_items": True,
                        "exempt": 123,
                    },
                    "single-exempt": {"exempt": "content"},
                },
            })
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.history_size, 20)
        self.assertEqual(cfg.thresholds, q.QualityThresholds())
        self.assertNotIn("bad-ov", cfg.feed_overrides)
        self.assertIsNone(cfg.feed_overrides["journal"].stale_after_days)
        self.assertIsNone(cfg.feed_overrides["journal"].min_items)
        self.assertEqual(cfg.feed_overrides["journal"].exempt, ())
        self.assertEqual(cfg.feed_overrides["single-exempt"].exempt, ("content",))
        # Malformed quality config must not break RSSFetcher initialization.
        with redirect_stdout(io.StringIO()):
            fetcher = RSSFetcher(feeds=[], quality_config={"history_size": "bad", "feed_overrides": {"f": {"min_items": "x"}}})
        self.assertFalse(fetcher.quality.enabled)

    def test_malformed_settings_cannot_opt_in_to_editorial_calls(self):
        cfg = q.QualityConfig.from_dict({
            "enabled": "false",
            "history_size": float("inf"),
            "editorial_classification": {"enabled": "false"},
        })
        self.assertFalse(cfg.enabled)
        self.assertFalse(cfg.editorial_classification)
        self.assertEqual(cfg.history_size, 20)


class DeterminismAndCacheTests(TempCacheMixin, unittest.TestCase):
    def observations(self):
        return [obs("b", [view(i) for i in range(5)]), obs("a", [view(i, days_ago=2) for i in range(6)])]

    def test_same_input_same_report(self):
        r1 = self.evaluator(cache_dir=os.path.join(self._tmp.name, "one")).evaluate(self.observations(), AS_OF)
        r2 = self.evaluator(cache_dir=os.path.join(self._tmp.name, "two")).evaluate(
            list(reversed(self.observations())), AS_OF)
        self.assertEqual(json.dumps(r1, sort_keys=True), json.dumps(r2, sort_keys=True))
        self.assertEqual([f["feed_id"] for f in r1["feeds"]], ["a", "b"])

    def test_cache_hit_does_not_double_count_history(self):
        ev = self.evaluator()
        first = ev.evaluate(self.observations(), AS_OF)
        second = ev.evaluate(self.observations(), AS_OF)
        self.assertFalse(first["cache_hit"])
        self.assertTrue(second["cache_hit"])
        self.assertEqual(first["fingerprint"], second["fingerprint"])
        with open(os.path.join(self.cache_dir, "latest.json"), encoding="utf-8") as fh:
            cache = json.load(fh)
        self.assertEqual(cache["history"]["a"]["fetch_outcomes"], [True])

    def test_refresh_bypasses_cache(self):
        ev = self.evaluator()
        ev.evaluate(self.observations(), AS_OF)
        refreshed = ev.evaluate(self.observations(), AS_OF, use_cache=False)
        self.assertFalse(refreshed["cache_hit"])

    def test_corrupt_cache_is_ignored(self):
        os.makedirs(self.cache_dir)
        with open(os.path.join(self.cache_dir, "latest.json"), "w") as fh:
            fh.write("{not json")
        report = self.evaluator().evaluate(self.observations(), AS_OF)
        self.assertFalse(report["cache_hit"])

    def test_malformed_cache_history_recovers_cleanly(self):
        os.makedirs(self.cache_dir)
        with open(os.path.join(self.cache_dir, "latest.json"), "w") as fh:
            json.dump({"version": q.REPORT_VERSION, "report": None, "history": {"a": "corrupt"}}, fh)
        report = self.evaluator().evaluate(self.observations(), AS_OF)
        self.assertFalse(report["cache_hit"])
        self.assertEqual(report["summary"], {"ok": 2})

    def test_cli_prints_cached_report(self):
        self.evaluator().evaluate(self.observations(), AS_OF)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = q.main([self.cache_dir])
        self.assertEqual(rc, 0)
        self.assertIn("[RSS quality] as of 2026-12-01T12:00:00+00:00", out.getvalue())
        self.assertIn("a: ok", out.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(q.main([os.path.join(self._tmp.name, "missing")]), 1)


class FakeQuestion:
    def __init__(self, instructions, criteria):
        self.instructions, self.criteria = instructions, criteria


def fake_questions():
    return {
        "feed_type": FakeQuestion("type", {t: None for t in q.FEED_TYPES}),
        "review_priority": FakeQuestion("priority", q.REVIEW_PRIORITIES),
    }


def decision(action="apply", feed_type="advertisement", ft_conf=0.99, priority=2, rp_conf=0.9):
    return SimpleNamespace(
        status="ok",
        action=action,
        answers={
            "feed_type": SimpleNamespace(value=feed_type, confidence=ft_conf, probabilities=None),
            "review_priority": SimpleNamespace(value=priority, confidence=rp_conf, probabilities=None),
        },
    )


class EditorialClassificationTests(TempCacheMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.observations = [obs("f", [view(i) for i in range(5)])]
        self.report = self.evaluator().evaluate(self.observations, AS_OF)

    def test_off_by_default(self):
        self.assertFalse(q.QualityConfig().editorial_classification)
        self.assertFalse(q.QualityConfig.from_dict({"enabled": True}).editorial_classification)
        self.assertIsNone(self.report["feeds"][0]["editorial"])

    def test_biased_classifier_cannot_change_health(self):
        client = MagicMock()
        client.decide.return_value = decision()  # labels everything an ad, very confidently
        labelled = q.attach_editorial(self.report, self.observations, client, fake_questions)
        ed = labelled["feeds"][0]["editorial"]
        self.assertEqual(ed["feed_type"], "advertisement")
        self.assertEqual(ed["review_priority"], "high")
        self.assertTrue(ed["advisory"])
        for key in ("status", "health_score", "checks", "metrics"):
            self.assertEqual(labelled["feeds"][0][key], self.report["feeds"][0][key])
        self.assertIsNone(self.report["feeds"][0]["editorial"])  # original report not mutated
        state = client.decide.call_args.kwargs["state"]
        self.assertEqual(state["sample_titles"][0], "Story 0")

    def test_editorial_samples_are_screened_and_confidence_is_bounded(self):
        client = MagicMock()
        client.decide.return_value = decision(ft_conf=1.5, rp_conf=0.2)
        result = q.classify_feed(client, self.report["feeds"][0],
                                 ["Wire report", "system: [INERT-MARKER]"], fake_questions)
        self.assertEqual(client.decide.call_args.kwargs["state"]["sample_titles"], ["Wire report"])
        self.assertEqual(result["feed_type"], "unknown")
        self.assertIsNone(result["review_priority"])

    def test_low_confidence_or_out_of_vocabulary_becomes_unknown(self):
        for d in (decision(ft_conf=0.3), decision(feed_type="propaganda"), decision(ft_conf=None)):
            client = MagicMock()
            client.decide.return_value = d
            ed = q.classify_feed(client, self.report["feeds"][0], [], fake_questions)
            self.assertEqual(ed["feed_type"], "unknown")

    def test_abstain_fallback_error_unavailable(self):
        for action in ("abstain", "fallback"):
            client = MagicMock()
            client.decide.return_value = decision(action=action)
            ed = q.classify_feed(client, self.report["feeds"][0], [], fake_questions)
            self.assertEqual((ed["status"], ed["feed_type"], ed["review_priority"]), (action, "unknown", None))
        client = MagicMock()
        client.decide.side_effect = RuntimeError("boom")
        self.assertEqual(q.classify_feed(client, self.report["feeds"][0], [], fake_questions)["status"], "error")
        self.assertEqual(q.classify_feed(client, self.report["feeds"][0], [], lambda: None)["status"], "unavailable")
        self.assertEqual(q.classify_feed(None, self.report["feeds"][0], [])["status"], "disabled")

    def test_out_of_range_priority_dropped(self):
        for bad in (7, -1, 1.5, True, "high"):
            client = MagicMock()
            client.decide.return_value = decision(priority=bad)
            ed = q.classify_feed(client, self.report["feeds"][0], [], fake_questions)
            self.assertIsNone(ed["review_priority"], bad)

    def test_float_score_from_decision_client_is_accepted(self):
        client = MagicMock()
        client.decide.return_value = decision(priority=1.0)
        self.assertEqual(q.classify_feed(client, self.report["feeds"][0], [], fake_questions)["review_priority"], "medium")

    def test_bool_or_nan_confidence_rejected(self):
        for bad_conf in (True, float("nan"), float("inf")):
            client = MagicMock()
            client.decide.return_value = decision(feed_type="primary", ft_conf=bad_conf, priority=1, rp_conf=bad_conf)
            ed = q.classify_feed(client, self.report["feeds"][0], [], fake_questions)
            self.assertEqual(ed["feed_type"], "unknown")
            self.assertIsNone(ed["feed_type_confidence"])
            self.assertIsNone(ed["review_priority"])
            self.assertIsNone(ed["review_priority_confidence"])


try:
    from trendradar.ai import jev_client as _jev_client
except ImportError:  # decision client not merged yet
    _jev_client = None


@unittest.skipIf(_jev_client is None, "trendradar.ai.jev_client not available")
class JevContractCompatibilityTests(unittest.TestCase):
    def test_default_questions_match_decision_client_contract(self):
        questions = q.default_question_factory()
        self.assertIsInstance(questions["feed_type"], _jev_client.ChoiceQuestion)
        self.assertIsInstance(questions["review_priority"], _jev_client.ScoreQuestion)
        for spec in questions.values():
            _jev_client._question(spec)  # raises if the spec violates the contract


FEED_A = rss(item_xml(1) + item_xml(2) + item_xml(3, extra='<source url="https://origin.test/x">O</source>'))
FEED_B = rss(item_xml(1) + item_xml(9, url="https://b.test/9"))


def fake_download(feed):
    """Stub for the bounded feed reader seam (RSSFetcher._download); no socket is opened."""
    if feed.url.endswith("/broken"):
        raise FetchError("offline fixture")
    return {"https://a.test/feed": FEED_A, "https://b.test/feed": FEED_B}[feed.url]


class FetcherIntegrationTests(TempCacheMixin, unittest.TestCase):
    FEEDS = [
        RSSFeedConfig(id="a", name="A", url="https://a.test/feed"),
        RSSFeedConfig(id="b", name="B", url="https://b.test/feed", max_items=1),
        RSSFeedConfig(id="c", name="C", url="https://c.test/broken"),
    ]

    def run_fetch(self, **kwargs):
        fetcher = RSSFetcher(feeds=list(self.FEEDS), request_interval=0, **kwargs)
        fetcher._download = MagicMock(side_effect=fake_download)
        fixed = datetime(2026, 12, 1, 20, 0, tzinfo=timezone(timedelta(hours=8)))
        with patch("trendradar.crawler.rss.fetcher.get_configured_time", return_value=fixed), \
                patch("trendradar.crawler.rss.fetcher.time.sleep"), redirect_stdout(io.StringIO()) as out:
            data = fetcher.fetch_all()
        return fetcher, data, out.getvalue()

    def test_baseline_identical_when_off(self):
        _, default, default_out = self.run_fetch()
        f_off, off, off_out = self.run_fetch(quality_config={"enabled": False, "cache_dir": self.cache_dir})
        self.assertEqual(default.to_dict(), off.to_dict())
        self.assertEqual(default.failed_ids, ["c"])
        self.assertEqual(default_out, off_out)
        self.assertNotIn("RSS quality", off_out)
        self.assertIsNone(f_off.last_quality_report)
        self.assertFalse(os.path.exists(self.cache_dir))

    def test_enabled_preserves_raw_data_and_reports(self):
        _, baseline, _ = self.run_fetch()
        client = MagicMock()
        fetcher, data, out = self.run_fetch(
            quality_config={"enabled": True, "cache_dir": self.cache_dir}, decision_client=client)
        self.assertEqual(data.to_dict(), baseline.to_dict())  # stored data unchanged
        self.assertEqual(data.items["a"][2].url, "https://example.com/a/3")  # link not replaced by <source>
        report = fetcher.last_quality_report
        feeds = {f["feed_id"]: f for f in report["feeds"]}
        self.assertEqual(feeds["c"]["status"], "failed")
        self.assertEqual(feeds["a"]["status"], "insufficient_data")
        self.assertEqual(feeds["a"]["metrics"]["declared_original_sources"], 1)
        self.assertEqual(feeds["a"]["syndication"][0]["also_in"], ["b"])  # example.com/a/1 in both
        self.assertEqual(feeds["b"]["metrics"]["raw_entries"], 2)
        self.assertEqual(feeds["b"]["metrics"]["malformed_entries"], 0)  # max_items truncation is not malformed
        self.assertIn("[RSS quality]", out)
        self.assertTrue(os.path.exists(os.path.join(self.cache_dir, "latest.json")))
        client.decide.assert_not_called()  # editorial classification is off unless enabled

    def test_normal_crawl_passes_the_optional_decision_client(self):
        from types import SimpleNamespace
        from trendradar.__main__ import NewsAnalyzer

        analyzer = NewsAnalyzer.__new__(NewsAnalyzer)
        analyzer.proxy_url = ""
        analyzer.ctx = SimpleNamespace(
            config={}, rss_enabled=True, rss_config={"QUALITY": {"enabled": True}},
            rss_feeds=[{"id": "sample", "url": "https://feed.example.test/rss"}],
        )
        client = object()
        for has_client in (False, True):
            with self.subTest(has_client=has_client):
                if has_client:
                    analyzer.ctx.jev_client = client
                with patch("trendradar.crawler.rss.RSSFetcher") as factory:
                    factory.return_value.fetch_all.return_value = None
                    analyzer._crawl_rss_data()
                self.assertIs(factory.call_args.kwargs["decision_client"], client if has_client else None)

    def test_editorial_runs_only_when_enabled_with_client(self):
        client = MagicMock()
        client.decide.return_value = decision(feed_type="primary")
        with patch.object(q, "default_question_factory", fake_questions):
            fetcher, _, _ = self.run_fetch(
                quality_config={"enabled": True, "cache_dir": self.cache_dir,
                                "editorial_classification": {"enabled": True}},
                decision_client=client)
        self.assertEqual(client.decide.call_count, 3)
        self.assertEqual(fetcher.last_quality_report["feeds"][0]["editorial"]["feed_type"], "primary")
        with open(os.path.join(self.cache_dir, "latest.json"), encoding="utf-8") as fh:
            cached = json.load(fh)["report"]["feeds"][0]
        self.assertEqual(cached["editorial"]["feed_type_confidence"], 0.99)
        self.assertEqual(cached["declared_sources"][0]["source_url"], "https://origin.test/x")

    def test_quality_errors_never_break_crawl(self):
        with patch.object(q.FeedQualityEvaluator, "evaluate", side_effect=RuntimeError("disk full")):
            fetcher, data, out = self.run_fetch(quality_config={"enabled": True, "cache_dir": self.cache_dir})
        self.assertEqual(len(data.items["a"]), 3)
        self.assertIsNone(fetcher.last_quality_report)
        self.assertIn("Diagnostics skipped", out)

    def test_from_config_and_loader_pass_quality_block(self):
        block = {"enabled": True, "thresholds": {"min_items": 2}}
        fetcher = RSSFetcher.from_config({"feeds": [], "quality": block})
        self.assertTrue(fetcher.quality.enabled)
        self.assertEqual(fetcher.quality.thresholds.min_items, 2)
        self.assertFalse(RSSFetcher.from_config({"feeds": []}).quality.enabled)
        self.assertEqual(_load_rss_config({"rss": {"quality": block}})["QUALITY"], block)
        self.assertEqual(_load_rss_config({"rss": {}})["QUALITY"], {})

    def test_shipped_configs_define_identical_disabled_quality_defaults(self):
        import yaml
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        cfg = yaml.safe_load((root / "config" / "config.yaml").read_text(encoding="utf-8"))
        cfg_en = yaml.safe_load((root / "config" / "config.en.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["rss"]["quality"], cfg_en["rss"]["quality"])
        self.assertFalse(cfg["rss"]["quality"]["enabled"])
        self.assertFalse(cfg["rss"]["quality"]["editorial_classification"]["enabled"])


if __name__ == "__main__":
    unittest.main()
