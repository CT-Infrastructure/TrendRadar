"""Offline tests for local Jev operational metrics. No network, no credentials."""

import importlib
import json
import os
import tempfile
import threading
import unittest
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    from trendradar.ai import jev_metrics
    from trendradar.ai.jev_metrics import (
        NULL_METRICS, JevMetrics, MeteredDecisionClient, NullJevMetrics, flush, from_env, instrument,
    )


class Status(StrEnum):
    SUCCESS = "success"
    ABSTAIN = "abstain"
    TIMEOUT = "timeout"
    MISSING_KEY = "missing_key"
    INVALID_RESPONSE = "invalid_response"


@dataclass(frozen=True)
class Result:
    status: Status
    action: str
    answers: dict = field(default_factory=dict)


class FakeClient:
    """Shaped like JevClient: settings.request_budget plus metrics()['requests']."""

    def __init__(self, results, budget=25):
        self.settings = SimpleNamespace(request_budget=budget)
        self._results = list(results)
        self._requests = 0
        self.calls = []

    def decide(self, *, state, questions, failure_policy=None):
        self.calls.append((state, questions, failure_policy))
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        if result.status not in (Status.MISSING_KEY,):
            self._requests += 1
        return result

    def metrics(self):
        return {"requests": self._requests, "remaining": self.settings.request_budget - self._requests}


class Clock:
    def __init__(self, steps):
        self._values = iter(steps)

    def __call__(self):
        return next(self._values)


class DefaultOffTests(unittest.TestCase):
    def test_off_without_env(self):
        self.assertIs(from_env({}), NULL_METRICS)
        for value in ("", "0", "false", "off", "no", "maybe"):
            self.assertIs(from_env({jev_metrics.ENV_ENABLE: value}), NULL_METRICS, value)

    def test_on_with_truthy_env(self):
        for value in ("1", "true", "TRUE", " yes ", "on"):
            self.assertIsInstance(from_env({jev_metrics.ENV_ENABLE: value}), JevMetrics, value)

    def test_disabled_instrument_returns_same_client(self):
        client = FakeClient([])
        self.assertIs(instrument(client, NULL_METRICS), client)
        self.assertIsNone(instrument(None, JevMetrics()))

    def test_null_metrics_are_inert(self):
        null = NullJevMetrics()
        null.record_decision("success", "apply", 0.1)
        null.record_cache(True)
        null.record_budget(1, 2)
        null.record_agreement(False)
        with null.timer() as box:
            pass
        self.assertEqual(box, {})
        self.assertEqual(null.snapshot(), {"schema_version": 1, "enabled": False})

    def test_flush_writes_nothing_when_off_or_without_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp, "m.json")
            self.assertIsNone(flush(NULL_METRICS, {jev_metrics.ENV_FILE: str(target)}))
            self.assertIsNone(flush(JevMetrics(), {}))
            self.assertFalse(target.exists())

    def test_module_has_no_network_imports(self):
        source = Path(jev_metrics.__file__).read_text(encoding="utf-8")
        for name in ("requests", "socket", "urllib", "http", "litellm", "prometheus", "opentelemetry"):
            self.assertNotIn(f"import {name}", source)


class CounterTests(unittest.TestCase):
    def test_empty_snapshot_is_idle(self):
        snap = JevMetrics().snapshot()
        self.assertEqual(snap["availability"], "idle")
        self.assertEqual(snap["decisions"]["calls"], 0)
        self.assertIsNone(snap["latency_ms"]["p50"])
        self.assertIsNone(snap["cache"]["hit_rate"])
        self.assertIsNone(snap["budget"]["remaining"])
        self.assertIsNone(snap["drift"]["agreement_rate"])
        json.dumps(snap, allow_nan=False)

    def test_decision_counters(self):
        m = JevMetrics()
        m.record_decision(Status.SUCCESS, "apply", 0.1)
        m.record_decision("success", "fallback", 0.2)
        m.record_decision(Status.ABSTAIN, "abstain", 0.3)
        m.record_decision("invalid_response", "fallback", 0.4)
        m.record_decision("timeout", "fallback")
        m.record_decision("made_up_status", "made_up_action")
        snap = m.snapshot()
        d = snap["decisions"]
        self.assertEqual(d["calls"], 6)
        self.assertEqual(d["successes"], 2)
        self.assertEqual(d["abstentions"], 1)
        self.assertEqual(d["parse_errors"], 1)
        self.assertEqual(d["unavailable"], 1)
        self.assertEqual(d["by_status"]["other"], 1)
        self.assertNotIn("made_up_status", d["by_status"])
        self.assertEqual(snap["actions"], {"apply": 1, "fallback": 3, "abstain": 1, "other": 1})
        self.assertEqual(snap["availability"], "degraded")

    def test_unavailable_is_distinct_from_zero_relevant_news(self):
        down = JevMetrics()
        for _ in range(3):
            down.record_decision("missing_key", "fallback")
        self.assertEqual(down.snapshot()["availability"], "unavailable")
        # All calls answered, none relevant: still ok. Relevance is the caller's concern.
        quiet = JevMetrics()
        for _ in range(3):
            quiet.record_decision("success", "apply")
        self.assertEqual(quiet.snapshot()["availability"], "ok")
        self.assertEqual(JevMetrics().snapshot()["availability"], "idle")

    def test_latency_percentiles_nearest_rank(self):
        m = JevMetrics()
        for ms in range(1, 101):
            m.record_decision("success", "apply", ms / 1000)
        lat = m.snapshot()["latency_ms"]
        self.assertEqual(lat["count"], 100)
        self.assertEqual(lat["p50"], 50.0)
        self.assertEqual(lat["p95"], 95.0)
        self.assertEqual(lat["max"], 100.0)
        self.assertAlmostEqual(lat["mean"], 50.5)

    def test_latency_sample_is_bounded_but_count_and_max_are_total(self):
        m = JevMetrics(sample_size=10)
        m.record_decision("success", "apply", 5.0)
        for _ in range(20):
            m.record_decision("success", "apply", 0.001)
        lat = m.snapshot()["latency_ms"]
        self.assertEqual((lat["count"], lat["sampled"]), (21, 10))
        self.assertEqual(lat["p95"], 1.0)
        self.assertEqual(lat["max"], 5000.0)

    def test_invalid_latency_is_ignored(self):
        m = JevMetrics()
        for bad in (-1, float("nan"), float("inf"), "1", True):
            m.record_decision("success", "apply", bad)
        snap = m.snapshot()
        self.assertEqual(snap["decisions"]["calls"], 5)
        self.assertEqual(snap["latency_ms"]["count"], 0)

    def test_sample_size_validated(self):
        for bad in (0, -1, 1.5, "10"):
            with self.assertRaises(ValueError):
                JevMetrics(sample_size=bad)

    def test_cache_budget_and_drift(self):
        m = JevMetrics()
        for hit in (True, True, False, True):
            m.record_cache(hit)
        m.record_budget(7, 25)
        m.record_budget(-1, 25)  # ignored
        m.record_budget(30, 25)
        for agrees in (True, True, True, False):
            m.record_agreement(agrees)
        snap = m.snapshot()
        self.assertEqual(snap["cache"], {"hits": 3, "misses": 1, "hit_rate": 0.75})
        self.assertEqual(snap["budget"], {"used": 30, "limit": 25, "remaining": 0})
        self.assertEqual(snap["drift"], {"agree": 3, "disagree": 1, "agreement_rate": 0.75})

    def test_timer(self):
        m = JevMetrics()
        with m.timer() as box:
            pass
        self.assertGreaterEqual(box["seconds"], 0)

    def test_thread_safety(self):
        m = JevMetrics()

        def work():
            for _ in range(500):
                m.record_decision("success", "apply", 0.01)
                m.record_cache(True)

        threads = [threading.Thread(target=work) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        snap = m.snapshot()
        self.assertEqual(snap["decisions"]["calls"], 4000)
        self.assertEqual(snap["cache"]["hits"], 4000)
        self.assertEqual(snap["latency_ms"]["count"], 4000)


class MeteredClientTests(unittest.TestCase):
    def test_wrapper_passes_through_and_records(self):
        inner = FakeClient([Result(Status.SUCCESS, "apply"), Result(Status.TIMEOUT, "fallback")], budget=10)
        m = JevMetrics()
        client = MeteredDecisionClient(inner, m, clock=Clock([0.0, 0.25, 1.0, 1.5]))
        first = client.decide(state={"title": "t"}, questions={"q": object()}, failure_policy="abstain")
        client.decide(state={"title": "u"}, questions={"q": object()})
        self.assertIs(first.status, Status.SUCCESS)
        self.assertEqual(inner.calls[0][2], "abstain")
        self.assertIsNone(inner.calls[1][2])
        snap = m.snapshot()
        self.assertEqual(snap["decisions"]["by_status"], {"success": 1, "timeout": 1})
        self.assertEqual(snap["actions"]["apply"], 1)
        self.assertEqual(snap["actions"]["fallback"], 1)
        self.assertEqual(snap["latency_ms"]["p50"], 250.0)
        self.assertEqual(snap["latency_ms"]["max"], 500.0)
        self.assertEqual(snap["budget"], {"used": 2, "limit": 10, "remaining": 8})
        self.assertEqual(client.metrics(), inner.metrics())
        self.assertIs(client.inner, inner)

    def test_instrument_wraps_when_enabled(self):
        inner = FakeClient([Result(Status.MISSING_KEY, "fallback")])
        m = JevMetrics()
        client = instrument(inner, m)
        self.assertIsInstance(client, MeteredDecisionClient)
        client.decide(state={}, questions={})
        self.assertEqual(m.snapshot()["availability"], "unavailable")

    def test_exception_is_counted_and_reraised(self):
        inner = FakeClient([RuntimeError("boom")])
        m = JevMetrics()
        client = MeteredDecisionClient(inner, m, clock=Clock([0.0, 0.1]))
        with self.assertRaises(RuntimeError):
            client.decide(state={}, questions={})
        snap = m.snapshot()
        self.assertEqual(snap["decisions"]["by_status"], {"exception": 1})
        self.assertEqual(snap["availability"], "unavailable")

    def test_client_without_metrics_or_settings(self):
        class Bare:
            def decide(self, *, state, questions, failure_policy=None):
                return SimpleNamespace(status="success", action="apply")

        m = JevMetrics()
        client = MeteredDecisionClient(Bare(), m)
        client.decide(state={}, questions={})
        self.assertEqual(client.metrics(), {})
        self.assertIsNone(m.snapshot()["budget"]["used"])

    def test_snapshot_contains_no_request_content(self):
        secret_title = "Confidential headline about Fictional Corp"
        inner = FakeClient([Result(Status.SUCCESS, "apply", {"q": "answer-text"})])
        m = JevMetrics()
        with patch.dict(os.environ, {"TYPESAFE_API_KEY": "sk-test-not-a-real-key"}):
            instrument(inner, m).decide(state={"title": secret_title}, questions={"q": "instructions"})
        text = json.dumps(m.snapshot())
        for fragment in (secret_title, "answer-text", "instructions", "sk-test"):
            self.assertNotIn(fragment, text)


class FileOutputTests(unittest.TestCase):
    def test_flush_writes_atomic_json(self):
        m = JevMetrics()
        m.record_decision("success", "apply", 0.05)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp, "nested", "jev-metrics.json")
            written = flush(m, {jev_metrics.ENV_FILE: str(target)})
            self.assertEqual(written, target)
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(data["decisions"]["successes"], 1)
            self.assertEqual(data["schema_version"], 1)
            self.assertEqual([p.name for p in target.parent.iterdir()], ["jev-metrics.json"])
            m.record_decision("timeout", "fallback")
            m.write_json(target)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["decisions"]["calls"], 2)


class ClientCompatibilityTests(unittest.TestCase):
    """Run against the real decision client when the build includes it (#23)."""

    def _modules(self):
        try:
            return (importlib.import_module("trendradar.ai.jev_client"),
                    importlib.import_module("trendradar.core.jev_config"))
        except ImportError:
            self.skipTest("trendradar.ai.jev_client is not in this build (pending #23)")

    def test_known_statuses_cover_decision_client(self):
        client_module, _ = self._modules()
        values = {status.value for status in client_module.DecisionStatus}
        self.assertLessEqual(values, jev_metrics.KNOWN_STATUSES)

    def test_wraps_real_client_with_mock_transport(self):
        client_module, config_module = self._modules()

        class Transport:
            def request(self, payload, timeout):
                return {"status": "success", "answers": {"relevant": {"kind": "noul", "value": 0.9}}}

        settings = config_module.JevSettings(enabled=True, mode="shadow", request_budget=2)
        real = client_module.JevClient(settings, transport=Transport(), key_available=lambda: True)
        m = JevMetrics()
        client = instrument(real, m)
        question = {"relevant": client_module.NoulQuestion("Is this relevant?")}
        for _ in range(3):
            client.decide(state={"title": "Fictional headline"}, questions=question)
        snap = m.snapshot()
        self.assertEqual(snap["decisions"]["by_status"], {"budget_exhausted": 1, "success": 2})
        self.assertEqual(snap["actions"]["fallback"], 3)  # shadow mode never applies
        self.assertEqual(snap["budget"], {"used": 2, "limit": 2, "remaining": 0})
        self.assertEqual(snap["availability"], "degraded")
        self.assertEqual(client.metrics()["requests"], 2)


if __name__ == "__main__":
    unittest.main()
