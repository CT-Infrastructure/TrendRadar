"""
Notification policy through the real entry point (NewsAnalyzer._send_notification_if_needed).

Fake senders only: ``requests.post`` is a recorder, SMTP and sockets raise,
and sleeps are no-ops. Channel values are ``.invalid`` placeholders held in
memory; no config file or recipient is changed. The significance input uses
the JV-06 (#8) ``significance-assessment/1`` record schema.
"""

import copy
import json
import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    from trendradar.__main__ import NewsAnalyzer
    from trendradar.context import AppContext
    from trendradar.core import load_config
    from trendradar.core.scheduler import ResolvedSchedule

from tests.test_notification_policy import _blocked


REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 3, 12, 0, 0)
FAKE_CHANNELS = {
    "SLACK_WEBHOOK_URL": "https://slack.invalid/hook",
    "GENERIC_WEBHOOK_URL": "https://webhook.invalid/hook",
    "TELEGRAM_BOT_TOKEN": "fake-token",
    "TELEGRAM_CHAT_ID": "fake-chat",
}

DAM = "Dam breach forces evacuation downstream"
GOSSIP = "Celebrity shares breakfast photo"
MINISTER = "Finance minister resigns"


def _title(title, source, rank, is_new=True):
    return {
        "title": title, "source_name": source, "time_display": "11:50", "count": 1,
        "ranks": [rank], "rank_threshold": 5, "url": "https://news.invalid/" + str(rank),
        "mobile_url": "", "is_new": is_new, "last_time": "11:50",
    }


STATS = [
    {"word": "news", "count": 4, "position": 0, "titles": [
        _title(DAM, "Wire A", 1),
        _title(DAM, "Wire B", 2),
        _title(MINISTER, "Wire A", 3),
        _title(GOSSIP, "Gossip C", 4),
    ]},
]


def _record(title, source, position, status="success", level=None, diversity=1, review=None):
    ok = status == "success"
    return {
        "source_type": "hotlist", "source_name": source, "title": title, "position": position,
        "original_rank": position + 1, "rank_history": [position + 1], "appearances": 1,
        "is_new": True, "cluster_size": diversity, "source_diversity": diversity,
        "status": status, "error_code": None if ok or status != "failed" else "timeout",
        "origin": "computed" if status != "skipped" else "skipped",
        "level": level if ok else None, "display_level": level if ok else None,
        "review_requested": review if ok else None,
        "corroborated": diversity >= 2, "label": ("corroborated" if diversity >= 2 else "uncorroborated") if ok else "uncertain",
        "breaking_candidate": ok and level in ("major", "urgent") and diversity >= 2,
        "needs_review": ok and level in ("major", "urgent"), "alert_eligible": False,
    }


def _report(records, error=None):
    return {
        "schema_version": "significance-assessment/1",
        "policy_version": "significance-v1+000000000000",
        "error": error, "counts": {}, "assessments": records,
        "prioritized_positions": [r["position"] for r in records],
    }


SIGNIFICANCE = _report([
    _record(DAM, "Wire A", 0, level="urgent", diversity=2),
    _record(DAM, "Wire B", 1, level="urgent", diversity=2),
    _record(MINISTER, "Wire A", 2, level="major", diversity=1),
    _record(GOSSIP, "Gossip C", 3, level="routine", diversity=1),
])


class _FakeResponse:
    status_code = 200
    text = "ok"

    def json(self):
        return {"ok": True, "code": 0, "errcode": 0, "StatusCode": 0, "result": {}}


class _Recorder:
    def __init__(self):
        self.calls = []

    def post(self, url, *args, **kwargs):
        body = kwargs.get("json")
        if body is None:
            body = kwargs.get("data")
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        self.calls.append({"url": url, "body": json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)})
        return _FakeResponse()


def _load_base_config():
    with patch.dict(os.environ, {}, clear=True):
        return load_config(str(REPO / "config" / "config.yaml"))


BASE_CONFIG = None


def _analyzer(policy=None, significance=None, drop_policy_key=False):
    global BASE_CONFIG
    if BASE_CONFIG is None:
        BASE_CONFIG = _load_base_config()
    config = copy.deepcopy(BASE_CONFIG)
    config.update(FAKE_CHANNELS)
    config["ENABLE_NOTIFICATION"] = True
    config["SHOW_VERSION_UPDATE"] = False
    config["BATCH_SEND_INTERVAL"] = 0
    config["AI_ANALYSIS"] = dict(config.get("AI_ANALYSIS", {}), ENABLED=False)
    config["AI_TRANSLATION"] = dict(config.get("AI_TRANSLATION", {}), ENABLED=False)
    config["JEV"] = dict(config["JEV"], enabled=True, mode="hybrid")
    if drop_policy_key:
        config.pop("NOTIFICATION_POLICY", None)
    elif policy is not None:
        config["NOTIFICATION_POLICY"] = policy

    ctx = AppContext(config)
    ctx.get_time = lambda: NOW
    analyzer = NewsAnalyzer.__new__(NewsAnalyzer)
    analyzer.ctx = ctx
    analyzer.report_mode = "current"
    analyzer.frequency_file = None
    analyzer.update_info = None
    analyzer.proxy_url = None
    analyzer._hotlist_total_count = 4
    analyzer._rss_matched_count = 0
    analyzer._rss_total_count = 0
    analyzer._rss_source_total = 0
    analyzer._rss_source_failed = 0
    analyzer._search_topic_total = analyzer._search_topic_failed = 0
    analyzer._search_total_count = analyzer._search_matched_count = analyzer._search_new_count = 0
    if significance is not None:
        analyzer.significance_report = significance
    return analyzer


def _schedule(push=True):
    return ResolvedSchedule(
        period_key=None, period_name=None, day_plan="default", collect=True, analyze=True,
        push=push, report_mode="current", ai_mode="follow_report", once_analyze=False, once_push=False,
    )


def _send(analyzer, push=True, *, schedule=None, stats=None, search_items=None):
    recorder = _Recorder()
    with patch("trendradar.notification.senders.requests.post", side_effect=recorder.post), patch(
        "trendradar.notification.senders.smtplib.SMTP", side_effect=_blocked
    ), patch("trendradar.notification.senders.smtplib.SMTP_SSL", side_effect=_blocked), patch(
        "trendradar.notification.senders.time.sleep"
    ), patch("socket.socket.connect", side_effect=_blocked), patch(
        "socket.getaddrinfo", side_effect=_blocked
    ), patch("trendradar.__main__.NewsAnalyzer._get_mode_strategy", return_value={"mode_name": "current"}):
        returned = analyzer._send_notification_if_needed(
            copy.deepcopy(STATS if stats is None else stats), "Current Rankings", "current",
            failed_ids=[], new_titles={}, id_to_name={}, html_file_path=None,
            rss_items=None, rss_new_items=None, standalone_data=None, ai_result=None,
            current_results={}, schedule=schedule or _schedule(push), search_items=search_items,
        )
    return returned, recorder.calls


def _urgent(calls):
    return [c for c in calls if "Urgent Alert" in c["body"]]


def _digest(calls):
    return [c for c in calls if "Urgent Alert" not in c["body"]]


class DisabledEntryPointTests(TestCase):
    def test_disabled_policy_is_byte_identical_to_no_policy_config(self):
        with TemporaryDirectory() as tmp:
            dedup = str(Path(tmp) / "dedup.json")
            reference = _send(_analyzer(drop_policy_key=True))
            loaded_default = _send(_analyzer())
            explicit_off = _send(_analyzer(
                policy={"enabled": False, "routine_route": "no_push", "dedup_state_file": dedup},
                significance=SIGNIFICANCE,
            ))
            stringy = _send(_analyzer(policy={"enabled": "true"}, significance=SIGNIFICANCE))

            self.assertTrue(reference[0])
            self.assertEqual(len(reference[1]), 3)  # slack, telegram, generic webhook
            for other in (loaded_default, explicit_off, stringy):
                self.assertEqual(other, reference)
            self.assertEqual(_urgent(reference[1]), [])
            self.assertFalse(Path(dedup).exists())

    def test_shipped_config_keeps_the_policy_off(self):
        for name in ("config.yaml", "config.en.yaml"):
            with patch.dict(os.environ, {}, clear=True):
                config = load_config(str(REPO / "config" / name))
            self.assertIs(config["NOTIFICATION_POLICY"].get("enabled"), False, name)


class EnabledEntryPointTests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.dedup = str(Path(self._tmp.name) / "state" / "dedup.json")
        self.policy = {"enabled": True, "routine_route": "no_push", "dedup_state_file": self.dedup}

    def tearDown(self):
        self._tmp.cleanup()

    def test_routes_urgent_digest_and_mutes_routine(self):
        analyzer = _analyzer(policy=self.policy, significance=SIGNIFICANCE)
        returned, calls = _send(analyzer)
        self.assertTrue(returned)

        urgent = _urgent(calls)
        self.assertEqual(sorted(c["url"] for c in urgent), sorted([
            "https://slack.invalid/hook", "https://webhook.invalid/hook",
            "https://api.telegram.org/botfake-token/sendMessage",
        ]))
        for c in urgent:
            self.assertIn(DAM, c["body"])
            self.assertNotIn(MINISTER, c["body"])

        digest = _digest(calls)
        self.assertEqual(len(digest), 3)
        for c in digest:
            self.assertIn(DAM, c["body"])
            self.assertIn(MINISTER, c["body"])
            self.assertNotIn(GOSSIP, c["body"])

        routes = {(d.article_key.split("\x1f")[1], d.title): d.route.value for d in analyzer.notification_policy_result.decisions}
        self.assertEqual(routes, {
            ("Wire A", DAM): "urgent_candidate",
            ("Wire B", DAM): "digest",  # same cluster, alerted once
            ("Wire A", MINISTER): "review",  # single source: needs corroboration
            ("Gossip C", GOSSIP): "no_push",
        })
        dumped = json.dumps(analyzer.notification_policy_result.to_dict())
        for secret in FAKE_CHANNELS.values():
            self.assertNotIn(secret, dumped)
        self.assertTrue(Path(self.dedup).exists())

    def test_unchanged_urgent_item_is_not_re_alerted_on_the_next_run(self):
        _send(_analyzer(policy=self.policy, significance=SIGNIFICANCE))
        reordered = copy.deepcopy(SIGNIFICANCE)
        reordered["assessments"][:2] = reversed(reordered["assessments"][:2])
        second = _analyzer(policy=self.policy, significance=reordered)
        returned, calls = _send(second)
        self.assertTrue(returned)
        self.assertEqual(_urgent(calls), [])
        self.assertEqual(len(_digest(calls)), 3)
        first = second.notification_policy_result.decisions[0]
        self.assertEqual(first.dedup, "unchanged_since_last_alert")

    def test_shadow_and_disabled_jev_leave_the_digest_unchanged(self):
        reference = _send(_analyzer(drop_policy_key=True))
        for enabled, mode in ((True, "shadow"), (True, "off"), (False, "hybrid")):
            analyzer = _analyzer(policy=self.policy, significance=SIGNIFICANCE)
            analyzer.ctx.config["JEV"].update(enabled=enabled, mode=mode)
            self.assertEqual(_send(analyzer), reference)
        self.assertFalse(Path(self.dedup).exists())

    def test_already_sent_period_blocks_alerts_as_well_as_the_digest(self):
        analyzer = _analyzer(policy=self.policy, significance=SIGNIFICANCE)
        schedule = _schedule()
        schedule.period_key, schedule.once_push = "morning", True
        with patch.object(analyzer.ctx, "create_scheduler") as scheduler:
            scheduler.return_value.already_executed.return_value = True
            self.assertEqual(_send(analyzer, schedule=schedule), (False, []))
        self.assertFalse(Path(self.dedup).exists())

    def test_web_search_digest_survives_an_empty_policy_input(self):
        analyzer = _analyzer(policy=self.policy)
        search = [{"word": "search", "count": 1, "titles": [_title(MINISTER, "Wire A", 1)]}]
        with patch("trendradar.notification.dispatcher.NotificationDispatcher.dispatch_all",
                   return_value={"slack": True}) as dispatch:
            sent, _ = _send(analyzer, stats=[], search_items=search)
        self.assertTrue(sent)
        self.assertEqual(dispatch.call_args.kwargs["search_items"], search)

    def test_quiet_period_sends_nothing(self):
        analyzer = _analyzer(policy=self.policy, significance=SIGNIFICANCE)
        returned, calls = _send(analyzer, push=False)
        self.assertFalse(returned)
        self.assertEqual(calls, [])
        self.assertIn("quiet_period_deferred", analyzer.notification_policy_result.decisions[0].reasons)
        self.assertFalse(Path(self.dedup).exists())

    def test_non_success_records_never_route_to_urgent(self):
        records = [
            _record(DAM, "Wire A", 0, status="failed", diversity=2),
            _record(DAM, "Wire B", 1, status="abstain", diversity=2),
            _record(MINISTER, "Wire A", 2, status="skipped"),
            _record(GOSSIP, "Gossip C", 3, status="failed"),
        ]
        analyzer = _analyzer(policy=self.policy, significance=_report(records))
        _, calls = _send(analyzer)
        self.assertEqual(_urgent(calls), [])
        self.assertEqual({d.route.value for d in analyzer.notification_policy_result.decisions}, {"digest"})
        self.assertTrue(all(d.reasons == ["no_signal"] for d in analyzer.notification_policy_result.decisions))

    def test_unknown_schema_or_observation_error_gives_no_signal(self):
        for report in (dict(SIGNIFICANCE, schema_version="significance-assessment-v0"),
                       dict(SIGNIFICANCE, schema_version="significance-assessment/2"),
                       dict(SIGNIFICANCE, error="observation_error")):
            analyzer = _analyzer(policy=self.policy, significance=report)
            _, calls = _send(analyzer)
            self.assertEqual(_urgent(calls), [])

    def test_enabled_without_significance_sends_the_same_digest(self):
        reference = _send(_analyzer(drop_policy_key=True))
        enabled = _send(_analyzer(policy=self.policy))
        self.assertEqual(enabled, reference)

    def test_policy_errors_fall_back_to_unchanged_digest(self):
        reference = _send(_analyzer(drop_policy_key=True))
        analyzer = _analyzer(policy=self.policy, significance=SIGNIFICANCE)
        with patch("trendradar.notification.policy.NotificationPolicy.evaluate", side_effect=RuntimeError("x")):
            self.assertEqual(_send(analyzer), reference)

    def test_urgent_cap_and_allowlist_apply_through_entry_point(self):
        policy = dict(self.policy, urgent_channels=["slack", "pagerduty-from-model"])
        analyzer = _analyzer(policy=policy, significance=SIGNIFICANCE)
        _, calls = _send(analyzer)
        self.assertEqual([c["url"] for c in _urgent(calls)], ["https://slack.invalid/hook"])


try:  # JV-06 (#8); present only when combined with that branch
    from trendradar.ai import jev_significance as _sig
    from trendradar.ai.jev_client import DecisionAnswer, DecisionResult, DecisionStatus
    from trendradar.core.significance_config import SignificanceSettings
except ImportError:  # pragma: no cover - depends on branch
    _sig = None


class _FakeJevClient:
    """Fake Jev decision client: fixed levels per headline, no network."""

    LEVELS = {DAM: 3, MINISTER: 2, GOSSIP: 0}

    def __init__(self, status=None):
        self.status = status
        self.calls = 0

    def decide(self, *, state, questions, failure_policy=None):
        self.calls += 1
        if self.status is not None:
            return DecisionResult(self.status, "fallback")
        value = float(self.LEVELS.get(state["headline"], 0))
        legend = {str(i): text for i, text in enumerate(_sig.SCORE_RUBRIC)}
        answer = DecisionAnswer("score", value, .9, {k: float(int(k) == int(value)) for k in legend}, legend)
        return DecisionResult(DecisionStatus.SUCCESS, "fallback", {"significance": answer})


@__import__("unittest").skipIf(_sig is None, "needs JV-06 significance scoring (#8)")
class CombinedWithSignificanceTests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.policy = {"enabled": True, "routine_route": "no_push",
                       "dedup_state_file": str(Path(self._tmp.name) / "dedup.json")}
        self.settings = SignificanceSettings.from_mapping({"enabled": True})

    def tearDown(self):
        self._tmp.cleanup()

    def _observe(self, client):
        return _sig.SignificanceObserver(self.settings, client).observe(copy.deepcopy(STATS), None)

    def test_schema_version_is_supported(self):
        report = self._observe(_FakeJevClient())
        self.assertEqual(report.to_dict()["schema_version"], "significance-assessment/1")

    def test_real_significance_report_routes_through_entry_point(self):
        report = self._observe(_FakeJevClient())
        analyzer = _analyzer(policy=self.policy, significance=report)
        _, calls = _send(analyzer)
        urgent = _urgent(calls)
        self.assertEqual(len(urgent), 3)
        self.assertTrue(all(DAM in c["body"] for c in urgent))
        self.assertTrue(all(GOSSIP not in c["body"] for c in _digest(calls)))
        routes = [d.route.value for d in analyzer.notification_policy_result.decisions]
        self.assertEqual(routes, ["urgent_candidate", "digest", "review", "no_push"])

    def test_real_failed_scores_never_alert(self):
        report = self._observe(_FakeJevClient(status=DecisionStatus.TIMEOUT))
        analyzer = _analyzer(policy=self.policy, significance=report)
        _, calls = _send(analyzer)
        self.assertEqual(_urgent(calls), [])
        self.assertEqual({d.route.value for d in analyzer.notification_policy_result.decisions}, {"digest"})

    def test_disabled_policy_ignores_real_report(self):
        reference = _send(_analyzer(drop_policy_key=True))
        report = self._observe(_FakeJevClient())
        self.assertEqual(_send(_analyzer(significance=report)), reference)
