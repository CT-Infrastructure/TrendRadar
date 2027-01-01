"""
no_push eligibility across every pushed digest section, in daily, current and incremental modes.

Real NewsAnalyzer entry point and real NotificationDispatcher; fake transport
only (see test_notification_policy_entrypoint). Storage and the HTML report
are built independently and must keep the muted story.
"""

import copy
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_notification_policy_entrypoint import (
    DAM,
    GOSSIP,
    MINISTER,
    NOW,
    _analyzer,
    _blocked,
    _Recorder,
    _record,
    _report,
    _schedule,
    _title,
)
from trendradar.ai.translator import AITranslator, BatchTranslationResult, TranslationResult
from trendradar.notification.dispatcher import NotificationDispatcher
from trendradar.notification.policy import prune_new_titles, prune_standalone, article_key
from trendradar.storage.base import NewsData, NewsItem
from trendradar.storage.local import LocalStorageBackend

KEPT_RSS = "Central bank holds rates steady"
MUTED_RSS = "Ten gadgets you need this winter"
MUTED_SOURCE = "Gossip C"
MUTED_FEED = "Feed M"
ID_TO_NAME = {"wirea": "Wire A", "wireb": "Wire B", "gossipc": MUTED_SOURCE}


def _rss_title(title, feed, rank):
    t = _title(title, feed, rank)
    t["time_display"] = "11:30"
    return t


def _inputs():
    stats = [
        {"word": "news", "count": 4, "position": 0, "titles": [
            _title(DAM, "Wire A", 1),
            _title(MINISTER, "Wire A", 4, is_new=False),
            _title(DAM, "Wire B", 2, is_new=False),
            _title(GOSSIP, MUTED_SOURCE, 3),
        ]},
    ]
    new_titles = {
        "wirea": {DAM: {"ranks": [1], "url": "https://news.invalid/1", "mobileUrl": ""}},
        "gossipc": {GOSSIP: {"ranks": [3], "url": "https://news.invalid/3", "mobileUrl": ""}},
    }
    rss_items = [{"word": "rss", "count": 2, "position": 0, "titles": [
        _rss_title(KEPT_RSS, "Feed K", 1), _rss_title(MUTED_RSS, MUTED_FEED, 2),
    ]}]
    rss_new_items = copy.deepcopy(rss_items)
    standalone = {
        "platforms": [
            {"id": "gossipc", "name": MUTED_SOURCE, "items": [
                {"title": GOSSIP, "url": "", "mobileUrl": "", "rank": 3, "ranks": [3],
                 "first_time": "11:00", "last_time": "11:50", "count": 1, "rank_timeline": []},
            ]},
            {"id": "wirea", "name": "Wire A", "items": [
                {"title": DAM, "url": "", "mobileUrl": "", "rank": 1, "ranks": [1],
                 "first_time": "11:00", "last_time": "11:50", "count": 1, "rank_timeline": []},
            ]},
        ],
        "rss_feeds": [
            {"id": "feedm", "name": MUTED_FEED, "items": [
                {"title": MUTED_RSS, "url": "", "published_at": "", "author": ""}]},
        ],
    }
    return stats, new_titles, rss_items, rss_new_items, standalone


def _significance():
    rss = dict(_record(MUTED_RSS, MUTED_FEED, 4, level="routine"), source_type="rss")
    kept_rss = dict(_record(KEPT_RSS, "Feed K", 3, level="noteworthy"), source_type="rss")
    return _report([
        _record(DAM, "Wire A", 0, level="noteworthy", diversity=2),
        _record(DAM, "Wire B", 1, level="noteworthy", diversity=2),
        _record(GOSSIP, MUTED_SOURCE, 2, level="routine"),
        _record(MINISTER, "Wire A", 5, level="noteworthy"),
        kept_rss,
        rss,
    ])


def _send(analyzer, mode, inputs, *, html_file_path=None, ai_result=None):
    stats, new_titles, rss_items, rss_new_items, standalone = copy.deepcopy(inputs)
    analyzer.report_mode = mode
    analyzer.ctx.config["DISPLAY"] = dict(analyzer.ctx.config.get("DISPLAY", {}))
    analyzer.ctx.config["DISPLAY"]["REGIONS"] = dict(
        analyzer.ctx.config["DISPLAY"].get("REGIONS", {}), STANDALONE=True, NEW_ITEMS=True, RSS=True, HOTLIST=True,
    )
    recorder = _Recorder()
    seen = []
    original = NotificationDispatcher.dispatch_all

    def spy(self, **kwargs):
        seen.append(copy.deepcopy(kwargs))
        return original(self, **kwargs)

    with patch("trendradar.notification.senders.requests.post", side_effect=recorder.post), patch(
        "trendradar.notification.senders.smtplib.SMTP", side_effect=_blocked
    ), patch("trendradar.notification.senders.smtplib.SMTP_SSL", side_effect=_blocked), patch(
        "trendradar.notification.senders.time.sleep"
    ), patch("socket.socket.connect", side_effect=_blocked), patch(
        "socket.getaddrinfo", side_effect=_blocked
    ), patch.object(NotificationDispatcher, "dispatch_all", spy), patch(
        "trendradar.__main__.NewsAnalyzer._get_mode_strategy", return_value={"mode_name": mode}
    ):
        if analyzer.ctx.config["AI_TRANSLATION"]["ENABLED"]:
            analyzer.filter_method = "keyword"
            analyzer.ctx.config["STORAGE"]["FORMATS"]["HTML"] = False
            with patch.object(analyzer, "_observe_significance", return_value=analyzer.significance_report):
                _, _, _, rss_items, standalone, rss_new_items, _, _ = analyzer._run_analysis_pipeline(
                    {}, mode, {}, new_titles, [], [], ID_TO_NAME,
                    rss_items=rss_items, rss_new_items=rss_new_items, standalone_data=standalone,
                )
        analyzer._send_notification_if_needed(
            stats, "Report", mode, failed_ids=[], new_titles=new_titles, id_to_name=ID_TO_NAME,
            html_file_path=html_file_path, rss_items=rss_items, rss_new_items=rss_new_items,
            standalone_data=standalone, ai_result=ai_result, current_results={}, schedule=_schedule(True),
        )
    return recorder.calls, seen, (stats, new_titles, rss_items, rss_new_items, standalone)


def _all_text(obj):
    return json.dumps(obj, ensure_ascii=False, default=str)


class AllSectionsTests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.policy = {"enabled": True, "routine_route": "no_push",
                       "dedup_state_file": str(Path(self._tmp.name) / "dedup.json")}

    def tearDown(self):
        self._tmp.cleanup()

    def test_control_disabled_pushes_the_muted_story_in_every_section(self):
        # Proves the fixture reaches each section, so absence below is meaningful.
        calls, seen, _ = _send(_analyzer(significance=_significance()), "daily", _inputs())
        kwargs = seen[0]
        self.assertIn(GOSSIP, _all_text(kwargs["report_data"]["stats"]))
        self.assertIn(GOSSIP, _all_text(kwargs["report_data"]["new_titles"]))
        self.assertIn(MUTED_RSS, _all_text(kwargs["rss_items"]))
        self.assertIn(MUTED_RSS, _all_text(kwargs["rss_new_items"]))
        self.assertIn(GOSSIP, _all_text(kwargs["standalone_data"]))
        self.assertIn(MUTED_RSS, _all_text(kwargs["standalone_data"]))
        self.assertTrue(any(GOSSIP in c["body"] for c in calls))

    def test_no_push_story_is_absent_from_every_pushed_section_in_all_modes(self):
        for mode in ("daily", "current", "incremental"):
            with self.subTest(mode=mode):
                inputs = _inputs()
                analyzer = _analyzer(policy=self.policy, significance=_significance())
                calls, seen, passed = _send(analyzer, mode, inputs)
                self.assertEqual(len(seen), 1)
                kwargs = seen[0]
                pushed = {
                    "stats": kwargs["report_data"]["stats"],
                    "new_titles": kwargs["report_data"]["new_titles"],
                    "rss_items": kwargs["rss_items"],
                    "rss_new_items": kwargs["rss_new_items"],
                    "standalone": kwargs["standalone_data"],
                }
                for name, section in pushed.items():
                    text = _all_text(section)
                    self.assertNotIn(GOSSIP, text, name)
                    self.assertNotIn(MUTED_RSS, text, name)
                self.assertIn(DAM, _all_text(pushed["stats"]))
                self.assertIn(KEPT_RSS, _all_text(pushed["rss_items"]))
                self.assertTrue(calls)
                for c in calls:
                    self.assertNotIn(GOSSIP, c["body"])
                    self.assertNotIn(MUTED_RSS, c["body"])
                    self.assertNotIn(MUTED_SOURCE, c["body"])
                # The caller's objects (used for HTML and storage) are not pruned.
                self.assertEqual(passed, inputs)

    def test_translated_rss_and_standalone_use_original_identity(self):
        analyzer = _analyzer(policy=self.policy, significance=_significance())
        analyzer.ctx.config["AI_TRANSLATION"].update(
            ENABLED=True, SCOPE={"RSS": True, "HOTLIST": False, "STANDALONE": True}
        )

        def translate(texts):
            return BatchTranslationResult(
                results=[TranslationResult("Translated " + text, text, True) for text in texts],
                success_count=len(texts), total_count=len(texts),
            )

        with patch.object(AITranslator, "translate_batch", side_effect=translate):
            _, seen, passed = _send(analyzer, "current", _inputs())
        self.assertIn("Translated " + MUTED_RSS, _all_text(passed))
        self.assertIn("Translated " + GOSSIP, _all_text(passed))
        self.assertIn("Translated " + KEPT_RSS, _all_text(seen))
        self.assertNotIn(MUTED_RSS, _all_text(seen))
        self.assertNotIn(GOSSIP, _all_text(seen))

    def test_email_uses_filtered_copy_and_omits_analysis_based_on_muted_stories(self):
        analyzer = _analyzer(policy=self.policy, significance=_significance())
        analyzer.ctx.config.update(EMAIL_FROM="a@example.invalid", EMAIL_PASSWORD="fake", EMAIL_TO="b@example.invalid")
        archive = Path(self._tmp.name) / "archive.html"
        archive.write_text(GOSSIP, encoding="utf-8")
        sent = []

        def capture(report_type, path):
            sent.append(Path(path).read_text(encoding="utf-8"))
            return True

        with patch.object(NotificationDispatcher, "_send_email", side_effect=capture):
            _, seen, _ = _send(analyzer, "daily", _inputs(), html_file_path=str(archive), ai_result=GOSSIP)
        self.assertEqual(len(sent), 1)
        self.assertIn(KEPT_RSS, sent[0])
        self.assertIn(DAM, sent[0])
        self.assertNotIn(GOSSIP, sent[0])
        self.assertNotIn(MUTED_RSS, sent[0])
        self.assertIsNone(seen[0]["ai_analysis"])
        self.assertFalse(Path(seen[0]["html_file_path"]).exists())
        self.assertEqual(archive.read_text(encoding="utf-8"), GOSSIP)

    def test_failed_filtered_email_never_falls_back_to_the_full_archive(self):
        analyzer = _analyzer(policy=self.policy, significance=_significance())
        analyzer.ctx.config.update(EMAIL_FROM="a@example.invalid", EMAIL_PASSWORD="fake", EMAIL_TO="b@example.invalid")
        archive = Path(self._tmp.name) / "archive.html"
        archive.write_text(GOSSIP, encoding="utf-8")
        with patch.object(analyzer.ctx, "render_html", side_effect=OSError), patch.object(
            NotificationDispatcher, "_send_email", return_value=False,
        ) as send_email:
            calls, _, _ = _send(analyzer, "daily", _inputs(), html_file_path=str(archive))
        send_email.assert_called_once_with("Report", None)
        self.assertTrue(any(KEPT_RSS in call["body"] for call in calls))
        self.assertFalse(any(GOSSIP in call["body"] for call in calls))

    def test_html_report_and_storage_keep_the_muted_story(self):
        inputs = _inputs()
        analyzer = _analyzer(policy=self.policy, significance=_significance())
        with TemporaryDirectory() as tmp:
            storage = LocalStorageBackend(Path(tmp) / "store")
            try:
                day = NOW.date().isoformat()
                storage.save_news_data(NewsData(
                    date=day, crawl_time="11:50",
                    items={"gossipc": [NewsItem(title=GOSSIP, source_id="gossipc", rank=3)]},
                    id_to_name=ID_TO_NAME,
                ))
                calls, _, passed = _send(analyzer, "daily", inputs)
                self.assertFalse(any(GOSSIP in c["body"] for c in calls))
                stored = storage.get_today_all_data(day)
                self.assertIn(GOSSIP, [i.title for items in stored.items.values() for i in items])
            finally:
                storage.cleanup()

        stats, new_titles, rss_items, rss_new_items, standalone = passed
        report = analyzer.ctx.prepare_report(stats, [], new_titles, ID_TO_NAME, "daily")
        with patch("trendradar.notification.senders.requests.post", side_effect=_blocked):
            html = analyzer.ctx.render_html(report, 4, "daily", None, rss_items, rss_new_items, standalone_data=standalone)
        self.assertIn(GOSSIP, html)
        self.assertIn(MUTED_RSS, html)


class PruneHelperTests(TestCase):
    def test_new_titles_pruned_by_source_not_just_title(self):
        # Same headline from a kept source stays; the muted source's copy goes.
        new_titles = {"gossipc": {GOSSIP: {}}, "wireb": {GOSSIP: {}}}
        muted = [article_key("hotlist", MUTED_SOURCE, GOSSIP)]
        self.assertEqual(prune_new_titles(new_titles, ID_TO_NAME, muted), {"wireb": {GOSSIP: {}}})
        self.assertIn("gossipc", new_titles)

    def test_standalone_pruning_drops_empty_groups(self):
        _, _, _, _, standalone = _inputs()
        muted = [article_key("hotlist", MUTED_SOURCE, GOSSIP), article_key("rss", MUTED_FEED, MUTED_RSS)]
        out = prune_standalone(standalone, muted)
        self.assertEqual([p["name"] for p in out["platforms"]], ["Wire A"])
        self.assertEqual(out["rss_feeds"], [])
        self.assertEqual(len(standalone["platforms"]), 2)
        self.assertIsNone(prune_standalone({"platforms": [standalone["platforms"][0]], "rss_feeds": []},
                                           muted))

    def test_no_exclusions_return_the_same_objects(self):
        _, new_titles, _, _, standalone = _inputs()
        self.assertIs(prune_new_titles(new_titles, ID_TO_NAME, []), new_titles)
        self.assertIs(prune_standalone(standalone, []), standalone)


class CrossSourceNewTitlesTests(TestCase):
    def test_muted_source_copy_leaves_new_titles_when_same_headline_is_kept_elsewhere(self):
        stats, new_titles, rss_items, rss_new_items, standalone = _inputs()
        stats[0]["titles"].append(_title(GOSSIP, "Wire B", 5, is_new=True))
        new_titles["wireb"] = {GOSSIP: {"ranks": [5], "url": "https://news.invalid/5", "mobileUrl": ""}}
        report = _significance()
        report["assessments"].append(_record(GOSSIP, "Wire B", 6, status="failed"))  # no signal: kept
        with TemporaryDirectory() as tmp:
            policy = {"enabled": True, "routine_route": "no_push",
                      "dedup_state_file": str(Path(tmp) / "dedup.json")}
            calls, seen, _ = _send(_analyzer(policy=policy, significance=report), "daily",
                                   (stats, new_titles, rss_items, rss_new_items, standalone))
        pushed_new = seen[0]["report_data"]["new_titles"]
        sources = {group.get("source_name") for group in pushed_new}
        self.assertIn("Wire B", sources)
        self.assertNotIn(MUTED_SOURCE, sources)
        for c in calls:
            self.assertNotIn(MUTED_SOURCE, c["body"])
