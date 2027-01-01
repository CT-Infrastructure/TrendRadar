"""
Notification policy tests.

Every test uses fake senders. ``requests.post`` and ``smtplib`` are replaced,
``time.sleep`` is a no-op, and sockets are blocked, so nothing can be
delivered for real. Channel values are placeholder ``.invalid`` hosts.
"""

import copy
import functools
import json
import socket
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from trendradar.notification.dispatcher import NotificationDispatcher
from trendradar.notification.policy import (
    ArticleCandidate,
    DedupRecord,
    InMemoryDedupStore,
    JsonFileDedupStore,
    NotificationPolicy,
    NotificationPolicyConfig,
    Route,
    SignificanceLevel,
    SignificanceSignal,
    configured_channel_names,
    deliver_urgent,
    dispatch_with_policy,
    load_policy_config,
)
from trendradar.notification.splitter import split_content_into_batches


NOW = datetime(2026, 12, 3, 12, 0, 0)

FAKE_CHANNEL_CONFIG = {
    "FEISHU_WEBHOOK_URL": "https://feishu.invalid/hook-a;https://feishu.invalid/hook-b",
    "DINGTALK_WEBHOOK_URL": "https://dingtalk.invalid/hook",
    "WEWORK_WEBHOOK_URL": "https://wework.invalid/hook",
    "TELEGRAM_BOT_TOKEN": "fake-token",
    "TELEGRAM_CHAT_ID": "fake-chat",
    "NTFY_SERVER_URL": "https://ntfy.invalid",
    "NTFY_TOPIC": "fake-topic",
    "BARK_URL": "https://bark.invalid/fake",
    "SLACK_WEBHOOK_URL": "https://slack.invalid/hook",
    "GENERIC_WEBHOOK_URL": "https://webhook.invalid/hook",
    "MAX_ACCOUNTS_PER_CHANNEL": 3,
    "BATCH_SEND_INTERVAL": 0,
    "DISPLAY": {"REGIONS": {}},
}

REPORT_DATA = {
    "stats": [
        {
            "word": "earthquake",
            "count": 2,
            "position": 0,
            "titles": [
                {
                    "title": "Magnitude 7 earthquake reported offshore",
                    "source_name": "Fixture Wire",
                    "time_display": "11:50",
                    "count": 1,
                    "ranks": [1],
                    "rank_threshold": 5,
                    "url": "https://news.invalid/a",
                    "mobile_url": "",
                    "is_new": True,
                },
                {
                    "title": "Celebrity shares breakfast photo",
                    "source_name": "Fixture Gossip",
                    "time_display": "11:40",
                    "count": 1,
                    "ranks": [3],
                    "rank_threshold": 5,
                    "url": "https://news.invalid/b",
                    "mobile_url": "",
                    "is_new": False,
                },
            ],
        }
    ],
    "failed_ids": [],
    "new_titles": [],
    "id_to_name": {},
}


class _FakeResponse:
    status_code = 200
    text = '{"ok":true}'

    def json(self):
        return {"ok": True, "code": 0, "errcode": 0, "StatusCode": 0, "result": {}}


class _Recorder:
    """Fake transport: records each POST instead of sending it."""

    def __init__(self):
        self.calls = []

    def post(self, url, *args, **kwargs):
        body = kwargs.get("json")
        if body is None:
            body = kwargs.get("data")
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        self.calls.append(
            {
                "url": url,
                "body": json.dumps(body, sort_keys=True, ensure_ascii=False, default=str),
                "headers": json.dumps(kwargs.get("headers"), sort_keys=True, default=str),
            }
        )
        return _FakeResponse()


def _blocked(*_args, **_kwargs):
    raise AssertionError("Network is disabled in notification policy tests")


def _make_dispatcher(config=None):
    cfg = copy.deepcopy(config if config is not None else FAKE_CHANNEL_CONFIG)
    get_time = lambda: NOW  # noqa: E731
    split = functools.partial(split_content_into_batches, get_time_func=get_time)
    return NotificationDispatcher(cfg, get_time, split, translator=None)


def _dispatch_kwargs():
    return {
        "report_data": copy.deepcopy(REPORT_DATA),
        "report_type": "Current Rankings",
        "update_info": None,
        "proxy_url": None,
        "mode": "current",
        "html_file_path": None,
        "rss_items": None,
        "rss_new_items": None,
        "ai_analysis": None,
        "standalone_data": None,
        "skip_translation": True,
    }


def _run_with_fake_transport(fn):
    recorder = _Recorder()
    with patch("trendradar.notification.senders.requests.post", side_effect=recorder.post), patch(
        "trendradar.notification.senders.smtplib.SMTP", side_effect=_blocked
    ), patch("trendradar.notification.senders.smtplib.SMTP_SSL", side_effect=_blocked), patch(
        "trendradar.notification.senders.time.sleep"
    ), patch("trendradar.notification.dispatcher.time.sleep"), patch(
        "socket.socket.connect", side_effect=_blocked
    ), patch("socket.getaddrinfo", side_effect=_blocked):
        out = fn()
    return out, recorder.calls


def _signal(**overrides):
    base = dict(
        level=SignificanceLevel.URGENT,
        score=0.95,
        relevance=0.9,
        observed_at=NOW - timedelta(minutes=10),
        verified_source=False,
        corroborating_sources=3,
        cluster_id=None,
        human_approved=False,
    )
    base.update(overrides)
    return SignificanceSignal(**base)


def _cand(key, title=None, **signal_overrides):
    return ArticleCandidate(
        article_key=key,
        title=title or ("Headline " + key),
        source_id="fixture",
        signal=_signal(**signal_overrides),
    )


def _enabled(**overrides):
    return NotificationPolicy(NotificationPolicyConfig(enabled=True, **overrides))


CHANNELS = ("slack", "telegram")


class DisabledByDefaultTests(TestCase):
    def test_default_and_missing_config_are_disabled(self):
        self.assertFalse(NotificationPolicyConfig().enabled)
        self.assertFalse(load_policy_config(None).enabled)
        self.assertFalse(load_policy_config({}).enabled)
        self.assertFalse(load_policy_config({"min_relevance": 0.1}).enabled)

    def test_only_a_literal_true_enables_the_policy(self):
        for value in ("true", "yes", 1, "1", None, False):
            self.assertFalse(load_policy_config({"enabled": value}).enabled, value)
        self.assertTrue(load_policy_config({"ENABLED": True}).enabled)

    def test_disabled_policy_returns_no_decisions(self):
        result = NotificationPolicy().evaluate([_cand("a")], now=NOW, configured_channels=CHANNELS)
        self.assertFalse(result.enabled)
        self.assertEqual(result.decisions, [])

    def test_disabled_seam_sends_byte_identical_payloads(self):
        baseline_results, baseline_calls = _run_with_fake_transport(
            lambda: _make_dispatcher().dispatch_all(**_dispatch_kwargs())
        )

        urgent_sender_calls = []

        def run_seam():
            return dispatch_with_policy(
                _make_dispatcher(),
                NotificationPolicy(load_policy_config(None)),
                _dispatch_kwargs(),
                candidates=[_cand("a")],
                now=NOW,
                urgent_senders={"slack": lambda d: urgent_sender_calls.append(d) or True},
                dedup_store=InMemoryDedupStore(),
            )

        (seam_results, policy_result, attempts), seam_calls = _run_with_fake_transport(run_seam)

        self.assertGreater(len(baseline_calls), 0)
        self.assertEqual(seam_results, baseline_results)
        self.assertEqual(seam_calls, baseline_calls)
        self.assertIsNone(policy_result)
        self.assertEqual(attempts, [])
        self.assertEqual(urgent_sender_calls, [])

    def test_disabled_seam_passes_the_same_objects_through(self):
        class FakeDispatcher:
            config = FAKE_CHANNEL_CONFIG

            def __init__(self):
                self.received = None

            def dispatch_all(self, **kwargs):
                self.received = kwargs
                return {"slack": True}

        fake = FakeDispatcher()
        kwargs = _dispatch_kwargs()
        results, policy_result, _ = dispatch_with_policy(fake, NotificationPolicy(), kwargs)
        self.assertEqual(results, {"slack": True})
        self.assertIsNone(policy_result)
        self.assertIs(fake.received["report_data"], kwargs["report_data"])
        self.assertEqual(fake.received, kwargs)

    def test_enabled_policy_keeps_the_digest_payload_unchanged(self):
        baseline_results, baseline_calls = _run_with_fake_transport(
            lambda: _make_dispatcher().dispatch_all(**_dispatch_kwargs())
        )
        sent = []

        def run_seam():
            return dispatch_with_policy(
                _make_dispatcher(),
                _enabled(),
                _dispatch_kwargs(),
                candidates=[_cand("a"), _cand("b", relevance=0.1)],
                now=NOW,
                urgent_senders={"slack": lambda d: sent.append(d.article_key) or True},
            )

        (results, policy_result, _), calls = _run_with_fake_transport(run_seam)
        self.assertEqual(calls, baseline_calls)
        self.assertEqual(results, baseline_results)
        self.assertEqual(sent, ["a"])
        self.assertEqual(
            [d.route for d in policy_result.decisions], [Route.URGENT_CANDIDATE, Route.NO_PUSH]
        )


class RoutingTests(TestCase):
    def evaluate(self, candidates, policy=None, **kwargs):
        kwargs.setdefault("configured_channels", CHANNELS)
        return (policy or _enabled()).evaluate(candidates, now=NOW, **kwargs)

    def test_routine_story_goes_to_digest_and_can_be_archived(self):
        r = self.evaluate([_cand("r", level=SignificanceLevel.ROUTINE, score=0.2)])
        self.assertEqual(r.decisions[0].route, Route.DIGEST)
        self.assertEqual(r.decisions[0].reasons, ["routine"])

        archive = _enabled(routine_route=Route.NO_PUSH)
        r = self.evaluate([_cand("r", level=SignificanceLevel.ROUTINE, score=0.2)], policy=archive)
        self.assertEqual(r.decisions[0].route, Route.NO_PUSH)

    def test_noteworthy_story_goes_to_digest(self):
        r = self.evaluate([_cand("n", level=SignificanceLevel.NOTEWORTHY)])
        self.assertEqual(r.decisions[0].route, Route.DIGEST)
        self.assertIn("below_urgent_threshold", r.decisions[0].reasons)

    def test_supported_urgent_candidate_follows_alert_policy(self):
        r = self.evaluate([_cand("u")])
        d = r.decisions[0]
        self.assertEqual(d.route, Route.URGENT_CANDIDATE)
        self.assertEqual(d.channels, CHANNELS)

    def test_irrelevant_item_is_muted_not_dropped(self):
        r = self.evaluate([_cand("x", relevance=0.2)])
        self.assertEqual(r.decisions[0].route, Route.NO_PUSH)
        self.assertEqual(len(r.decisions), 1)

    def test_missing_signal_falls_back_to_digest(self):
        r = self.evaluate([ArticleCandidate(article_key="s", title="No signal")])
        self.assertEqual(r.decisions[0].route, Route.DIGEST)
        self.assertEqual(r.decisions[0].reasons, ["no_signal"])

    def test_threshold_equality_is_eligible(self):
        r = self.evaluate([_cand("e", score=0.8, relevance=0.5, level=SignificanceLevel.MAJOR)])
        self.assertEqual(r.decisions[0].route, Route.URGENT_CANDIDATE)
        r = self.evaluate([_cand("e", score=0.7999)])
        self.assertEqual(r.decisions[0].route, Route.DIGEST)

    def test_stale_and_unknown_freshness_are_digest(self):
        r = self.evaluate(
            [_cand("old", observed_at=NOW - timedelta(minutes=181)), _cand("unk", observed_at=None)]
        )
        self.assertEqual([d.route for d in r.decisions], [Route.DIGEST, Route.DIGEST])
        self.assertEqual(r.decisions[0].reasons, ["stale"])
        self.assertEqual(r.decisions[1].reasons, ["freshness_unknown"])

    def test_high_score_false_positive_is_held_for_review(self):
        clickbait = _cand(
            "clickbait", "SHOCKING: you won't believe this", score=0.99,
            corroborating_sources=0, verified_source=False,
        )
        r = self.evaluate([clickbait])
        self.assertEqual(r.decisions[0].route, Route.REVIEW)
        self.assertEqual(r.decisions[0].reasons, ["needs_corroboration"])
        self.assertEqual(r.decisions[0].channels, ())

    def test_verified_source_counts_as_corroboration_when_configured(self):
        cand = _cand("v", corroborating_sources=0, verified_source=True)
        self.assertEqual(self.evaluate([cand]).decisions[0].route, Route.URGENT_CANDIDATE)
        strict = _enabled(accept_verified_source=False)
        self.assertEqual(self.evaluate([cand], policy=strict).decisions[0].route, Route.REVIEW)

    def test_a_single_unverified_source_is_never_enough_for_an_alert(self):
        for minimum in (0, 1):
            policy = _enabled(min_corroborating_sources=minimum, accept_verified_source=False)
            single = _cand("s", corroborating_sources=1)
            self.assertEqual(self.evaluate([single], policy=policy).decisions[0].route, Route.REVIEW)

    def test_human_approval_gate(self):
        policy = _enabled(require_human_approval=True)
        r = self.evaluate([_cand("h"), _cand("ok", human_approved=True)], policy=policy)
        self.assertEqual(r.decisions[0].route, Route.REVIEW)
        self.assertEqual(r.decisions[0].reasons, ["needs_human_approval"])
        self.assertEqual(r.decisions[1].route, Route.URGENT_CANDIDATE)

    def test_quiet_period_defers_urgent_to_digest(self):
        r = self.evaluate([_cand("q")], push_allowed=False)
        self.assertEqual(r.decisions[0].route, Route.DIGEST)
        self.assertEqual(r.decisions[0].reasons, ["quiet_period_deferred"])

        bypass = _enabled(urgent_respects_quiet_hours=False)
        r = self.evaluate([_cand("q")], policy=bypass, push_allowed=False)
        self.assertEqual(r.decisions[0].route, Route.URGENT_CANDIDATE)

    def test_channel_cap_limits_urgent_alerts_per_run(self):
        r = self.evaluate([_cand(k) for k in "abcd"], policy=_enabled(max_urgent_per_run=2))
        routes = [d.route for d in r.decisions]
        self.assertEqual(routes[:2], [Route.URGENT_CANDIDATE] * 2)
        self.assertEqual(routes[2:], [Route.DIGEST] * 2)
        self.assertEqual(r.decisions[3].reasons, ["urgent_cap_reached"])

    def test_empty_report_produces_no_decisions_and_no_sends(self):
        r = self.evaluate([])
        self.assertTrue(r.enabled)
        self.assertEqual(r.decisions, [])
        sent = []
        self.assertEqual(deliver_urgent(r, {"slack": sent.append}, now=NOW), [])
        self.assertEqual(sent, [])
        self.assertEqual(r.to_dict()["counts"]["urgent_candidate"], 0)


class ChannelSafetyTests(TestCase):
    def test_configured_channel_names_match_dispatcher_presence_checks(self):
        names = configured_channel_names(FAKE_CHANNEL_CONFIG)
        self.assertEqual(
            names,
            ("feishu", "dingtalk", "wework", "telegram", "ntfy", "bark", "slack", "generic_webhook"),
        )
        self.assertEqual(configured_channel_names({"TELEGRAM_BOT_TOKEN": "t"}), ())
        self.assertEqual(configured_channel_names({}), ())

    def test_multi_channel_allowlist_only_narrows_configured_channels(self):
        policy = _enabled(urgent_channels=("slack", "pager-from-model", "telegram"))
        configured = configured_channel_names(FAKE_CHANNEL_CONFIG)
        r = policy.evaluate([_cand("m")], now=NOW, configured_channels=configured)
        self.assertEqual(r.decisions[0].channels, ("telegram", "slack"))

    def test_no_configured_channel_means_no_urgent_alert(self):
        r = _enabled().evaluate([_cand("n")], now=NOW, configured_channels=())
        self.assertEqual(r.decisions[0].route, Route.DIGEST)
        self.assertEqual(r.decisions[0].reasons, ["no_urgent_channel"])

    def test_decision_output_contains_no_credentials(self):
        configured = configured_channel_names(FAKE_CHANNEL_CONFIG)
        r = _enabled().evaluate(
            [_cand("a"), _cand("b", relevance=0.1)], now=NOW, configured_channels=configured
        )
        dumped = json.dumps(r.to_dict())
        for key, value in FAKE_CHANNEL_CONFIG.items():
            if isinstance(value, str):
                for part in value.split(";"):
                    self.assertNotIn(part, dumped, key)
        self.assertIn("urgent_eligible", dumped)
        self.assertIn("below_min_relevance", dumped)

    def test_config_parsing_of_urgent_channels(self):
        cfg = load_policy_config({"enabled": True, "urgent_channels": "Slack; telegram"})
        self.assertEqual(cfg.urgent_channels, ("slack", "telegram"))
        cfg = load_policy_config({"enabled": True, "routine_route": "urgent_candidate"})
        self.assertEqual(cfg.routine_route, Route.DIGEST)


class DeduplicationTests(TestCase):
    def test_duplicate_cluster_members_alert_once_per_run(self):
        r = _enabled().evaluate(
            [_cand("a", cluster_id="quake"), _cand("b", cluster_id="quake"), _cand("c")],
            now=NOW,
            configured_channels=CHANNELS,
        )
        self.assertEqual(
            [d.route for d in r.decisions],
            [Route.URGENT_CANDIDATE, Route.DIGEST, Route.URGENT_CANDIDATE],
        )
        self.assertEqual(r.decisions[1].dedup, "duplicate_in_run")
        self.assertEqual(r.decisions[1].reasons, ["duplicate_cluster_member:a"])

    def test_unchanged_item_is_not_re_alerted_across_runs(self):
        store = InMemoryDedupStore()
        policy = _enabled()
        sent = []
        senders = {"slack": lambda d: sent.append(d.article_key) or True}

        first = policy.evaluate([_cand("a")], now=NOW, configured_channels=("slack",), dedup_store=store)
        deliver_urgent(first, senders, now=NOW, dedup_store=store)
        later = NOW + timedelta(minutes=30)
        second = policy.evaluate([_cand("a")], now=later, configured_channels=("slack",), dedup_store=store)
        deliver_urgent(second, senders, now=later, dedup_store=store)

        self.assertEqual(sent, ["a"])
        self.assertEqual(second.decisions[0].route, Route.DIGEST)
        self.assertEqual(second.decisions[0].dedup, "unchanged_since_last_alert")

    def test_changed_item_may_alert_again(self):
        store = InMemoryDedupStore()
        policy = _enabled()
        store.put("article:a", DedupRecord(_cand("a").fingerprint(), "urgent_candidate", NOW.isoformat()))
        updated = _cand("a", title="Headline a: death toll revised")
        r = policy.evaluate([updated], now=NOW, configured_channels=CHANNELS, dedup_store=store)
        self.assertEqual(r.decisions[0].route, Route.URGENT_CANDIDATE)
        self.assertEqual(r.decisions[0].dedup, "changed_since_last_alert")

    def test_dedup_record_expires_after_ttl(self):
        store = InMemoryDedupStore()
        old = (NOW - timedelta(hours=49)).isoformat()
        store.put("article:a", DedupRecord(_cand("a").fingerprint(), "urgent_candidate", old))
        r = _enabled().evaluate([_cand("a")], now=NOW, configured_channels=CHANNELS, dedup_store=store)
        self.assertEqual(r.decisions[0].route, Route.URGENT_CANDIDATE)

    def test_json_store_persists_between_instances(self):
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state" / "dedup.json")
            store = JsonFileDedupStore(path)
            store.put("article:a", DedupRecord("fp", "urgent_candidate", NOW.isoformat()))
            reloaded = JsonFileDedupStore(path)
            self.assertEqual(reloaded.get("article:a"), DedupRecord("fp", "urgent_candidate", NOW.isoformat()))
            Path(path).write_text("not json", encoding="utf-8")
            self.assertIsNone(JsonFileDedupStore(path).get("article:a"))


class DeliveryRetryTests(TestCase):
    def _urgent(self, channels=CHANNELS):
        return _enabled().evaluate([_cand("a")], now=NOW, configured_channels=channels)

    def test_retries_until_success_then_records_dedup(self):
        store = InMemoryDedupStore()
        outcomes = iter([False, RuntimeError("boom"), True])

        def flaky(_decision):
            value = next(outcomes)
            if isinstance(value, Exception):
                raise value
            return value

        log = deliver_urgent(self._urgent(("slack",)), {"slack": flaky}, now=NOW, max_attempts=3, dedup_store=store)
        self.assertEqual([a.to_dict() for a in log], [
            {"article_key": "a", "channel": "slack", "attempts": 3, "success": True, "error": None}
        ])
        self.assertIsNotNone(store.get("article:a"))

    def test_exhausted_retries_do_not_record_dedup(self):
        store = InMemoryDedupStore()
        calls = []
        log = deliver_urgent(
            self._urgent(("slack",)),
            {"slack": lambda d: calls.append(1) and False},
            now=NOW,
            max_attempts=2,
            dedup_store=store,
        )
        self.assertEqual(len(calls), 2)
        self.assertFalse(log[0].success)
        self.assertEqual(log[0].error, "sender_returned_false")
        self.assertIsNone(store.get("article:a"))

    def test_partial_channel_failure_still_counts_as_delivered(self):
        store = InMemoryDedupStore()
        log = deliver_urgent(
            self._urgent(),
            {"slack": lambda d: False, "telegram": lambda d: True},
            now=NOW,
            max_attempts=1,
            dedup_store=store,
        )
        self.assertEqual([(a.channel, a.success) for a in log], [("slack", False), ("telegram", True)])
        self.assertIsNotNone(store.get("article:a"))

    def test_sender_not_on_decision_is_never_called(self):
        rogue = []
        log = deliver_urgent(
            self._urgent(("slack",)),
            {"slack": lambda d: True, "attacker": lambda d: rogue.append(d) or True},
            now=NOW,
        )
        self.assertEqual(rogue, [])
        self.assertEqual([a.channel for a in log], ["slack"])

    def test_missing_sender_is_reported(self):
        log = deliver_urgent(self._urgent(("slack",)), {}, now=NOW)
        self.assertEqual(log[0].error, "no_sender")
        self.assertFalse(log[0].success)


class SimulationTests(TestCase):
    def test_mixed_run_end_to_end_with_fake_senders(self):
        store = InMemoryDedupStore()
        sent = []
        candidates = [
            _cand("quake-1", cluster_id="quake"),
            _cand("quake-2", cluster_id="quake"),
            _cand("routine", level=SignificanceLevel.ROUTINE, score=0.1),
            _cand("rumour", score=0.99, corroborating_sources=1),
            _cand("off-topic", relevance=0.05),
        ]

        class FakeDispatcher:
            config = FAKE_CHANNEL_CONFIG
            calls = 0

            def dispatch_all(self, **_kwargs):
                FakeDispatcher.calls += 1
                return {"slack": True}

        results, policy_result, attempts = dispatch_with_policy(
            FakeDispatcher(),
            _enabled(urgent_channels=("slack",)),
            {"report_data": REPORT_DATA, "report_type": "Current Rankings"},
            candidates=candidates,
            now=NOW,
            urgent_senders={"slack": lambda d: sent.append(d.article_key) or True},
            dedup_store=store,
        )
        self.assertEqual(results, {"slack": True})
        self.assertEqual(FakeDispatcher.calls, 1)
        self.assertEqual(sent, ["quake-1"])
        self.assertEqual(
            policy_result.to_dict()["counts"],
            {"no_push": 1, "digest": 2, "review": 1, "urgent_candidate": 1},
        )
        self.assertEqual(len(attempts), 1)

    def test_quiet_period_skips_digest_and_urgent(self):
        class FakeDispatcher:
            config = FAKE_CHANNEL_CONFIG

            def dispatch_all(self, **_kwargs):
                raise AssertionError("digest must not be sent during a quiet period")

        sent = []
        results, policy_result, attempts = dispatch_with_policy(
            FakeDispatcher(),
            _enabled(),
            {},
            candidates=[_cand("a")],
            now=NOW,
            push_allowed=False,
            urgent_senders={"slack": lambda d: sent.append(d) or True},
        )
        self.assertEqual(results, {})
        self.assertEqual(sent, [])
        self.assertEqual(attempts, [])
        self.assertEqual(policy_result.decisions[0].reasons, ["quiet_period_deferred"])

    def test_network_guard_is_active(self):
        def try_connect():
            s = socket.socket()
            try:
                s.connect(("192.0.2.1", 80))
            finally:
                s.close()

        with self.assertRaises(AssertionError):
            _run_with_fake_transport(try_connect)
