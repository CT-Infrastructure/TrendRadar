"""Offline tests for local Jev operational metrics. No network, no credentials."""

from contextlib import redirect_stdout
from datetime import datetime
import io
import json
import os
import tempfile
import threading
import unittest
from enum import StrEnum
from pathlib import Path
from unittest.mock import Mock, patch

with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    from trendradar.ai import jev_metrics
    from trendradar.ai.filter_pipeline import AIFilterPipeline
    from trendradar.ai.jev_client import DecisionStatus, JevClient, NoulQuestion
    from trendradar.ai.jev_metrics import NULL_METRICS, JevMetrics, NullJevMetrics, flush, from_env
    from trendradar.commands.doctor import _check_with_config
    from trendradar.context import AppContext
    from trendradar.core.jev_config import JevSettings
    from tests.test_jev_shadow import FakeAIFilter, FakeClient, FakeStorage, config as shadow_config


class Status(StrEnum):
    SUCCESS = "success"
    ABSTAIN = "abstain"
    TIMEOUT = "timeout"
    MISSING_KEY = "missing_key"
    INVALID_RESPONSE = "invalid_response"


class DefaultOffTests(unittest.TestCase):
    def test_off_without_env(self):
        self.assertIs(from_env({}), NULL_METRICS)
        for value in ("", "0", "false", "off", "no", "maybe"):
            self.assertIs(from_env({jev_metrics.ENV_ENABLE: value}), NULL_METRICS, value)

    def test_on_with_truthy_env(self):
        for value in ("1", "true", "TRUE", " yes ", "on"):
            self.assertIsInstance(from_env({jev_metrics.ENV_ENABLE: value}), JevMetrics, value)

    def test_null_metrics_are_inert(self):
        null = NullJevMetrics()
        null.record_decision("success", "apply", 0.1)
        null.record_budget(1, 2)
        null.record_agreement(False)
        with null.timer() as box:
            pass
        self.assertEqual(box, {})
        self.assertEqual(null.snapshot(), {"schema_version": 1, "enabled": False})
        self.assertEqual(null.summary_line(), "")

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
        self.assertIsNone(snap["budget"]["remaining"])
        self.assertIsNone(snap["drift"]["agreement_rate"])
        json.dumps(snap, allow_nan=False)

    def test_app_ledger_counts_hits_and_misses_without_content(self):
        from tests.test_jev_decisions import article, MATCH
        from trendradar.storage.manager import StorageManager

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {jev_metrics.ENV_ENABLE: "true"}):
            storage = StorageManager(backend_type="local", data_dir=folder)
            ctx = AppContext({})
            with patch("trendradar.context.get_storage_manager", return_value=storage):
                manager = ctx.get_storage_manager()
            try:
                classify = Mock(return_value=MATCH)
                for _ in range(2):
                    self.assertEqual(manager.get_or_compute_jev_decision(article(), classify), MATCH)
                classify.assert_called_once_with()
                self.assertEqual(ctx.jev_metrics.snapshot()["cache"], {"hits": 1, "misses": 1})
                self.assertIn("cache_hits=1 cache_misses=1", ctx.jev_metrics.summary_line())
                self.assertNotIn("headline", json.dumps(ctx.jev_metrics.snapshot()))
            finally:
                manager.cleanup()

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

    def test_budget_and_drift(self):
        m = JevMetrics()
        m.record_budget(7, 25)
        m.record_budget(-1, 25)  # ignored
        m.record_budget(30, 25)
        for agrees in (True, True, True, False):
            m.record_agreement(agrees)
        snap = m.snapshot()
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
                m.record_agreement(True)

        threads = [threading.Thread(target=work) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        snap = m.snapshot()
        self.assertEqual(snap["decisions"]["calls"], 4000)
        self.assertEqual(snap["drift"]["agree"], 4000)
        self.assertEqual(snap["latency_ms"]["count"], 4000)


SUCCESS_REPLY = {"status": "success", "answers": {"relevant": {"kind": "noul", "value": 0.9}}}
QUESTION = {"relevant": NoulQuestion("Is this relevant?")}


def real_client(metrics, *, budget=2, replies=None, mode="shadow"):
    transport = Mock()
    transport.request.side_effect = list(replies or [SUCCESS_REPLY] * 10)
    settings = JevSettings(enabled=True, mode=mode, request_budget=budget, max_retries=0)
    return JevClient(settings, transport=transport, key_available=lambda: True, metrics=metrics), transport


class ClientMetricsTests(unittest.TestCase):
    """The production JevClient with a mock transport. No SDK process, no network."""

    def test_counts_latency_and_budget_through_real_client(self):
        m = JevMetrics()
        client, transport = real_client(m, replies=[SUCCESS_REPLY, {"status": "api_error"}])
        for _ in range(3):
            client.decide(state={"title": "Fictional headline"}, questions=QUESTION)
        snap = m.snapshot()
        self.assertEqual(snap["decisions"]["by_status"], {"api_error": 1, "budget_exhausted": 1, "success": 1})
        self.assertEqual(snap["actions"]["fallback"], 3)  # shadow never applies
        self.assertEqual(snap["budget"], {"used": 2, "limit": 2, "remaining": 0})
        self.assertEqual(snap["latency_ms"]["count"], 3)
        self.assertIsNotNone(snap["latency_ms"]["p95"])
        self.assertEqual(snap["availability"], "degraded")
        self.assertEqual(transport.request.call_count, 2)
        self.assertEqual(client.metrics()["requests"], 2)

    def test_hybrid_actions_and_setup_failures(self):
        m = JevMetrics()
        client, _ = real_client(m, mode="hybrid")
        client.decide(state={}, questions=QUESTION)
        missing = JevClient(JevSettings(enabled=True, mode="hybrid"), transport=Mock(),
                            key_available=lambda: False, metrics=m)
        missing.decide(state={}, questions=QUESTION)
        snap = m.snapshot()
        self.assertEqual(snap["actions"]["apply"], 1)
        self.assertEqual(snap["decisions"]["by_status"], {"missing_key": 1, "success": 1})

    def test_disabled_collector_changes_nothing(self):
        results = []
        for metrics in (None, NULL_METRICS, JevMetrics()):
            client, _ = real_client(metrics)
            results.append([client.decide(state={"t": i}, questions=QUESTION) for i in range(3)] + [client.metrics()])
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], results[2])
        self.assertIsNone(real_client(NULL_METRICS)[0]._metrics)
        self.assertIs(real_client(NULL_METRICS)[0].metrics_collector, NULL_METRICS)

    def test_default_collector_follows_environment(self):
        settings = JevSettings(enabled=True, mode="shadow")
        with patch.dict(os.environ, {}, clear=True):
            self.assertIs(JevClient(settings, transport=Mock()).metrics_collector, NULL_METRICS)
        with patch.dict(os.environ, {jev_metrics.ENV_ENABLE: "1"}, clear=True):
            self.assertIsInstance(JevClient(settings, transport=Mock()).metrics_collector, JevMetrics)

    def test_statuses_are_known_to_the_collector(self):
        self.assertLessEqual({s.value for s in DecisionStatus}, jev_metrics.KNOWN_STATUSES)

    def test_snapshot_contains_no_request_content(self):
        m = JevMetrics()
        client, _ = real_client(m)
        with patch.dict(os.environ, {"TYPESAFE_API_KEY": "sk-test-not-a-real-key"}):
            client.decide(state={"title": "Confidential headline about Fictional Corp"}, questions=QUESTION)
        text = json.dumps(m.snapshot()) + m.summary_line()
        for fragment in ("Confidential", "Fictional", "Is this relevant", "sk-test"):
            self.assertNotIn(fragment, text)


def jev_config(**jev):
    return {"JEV": {"enabled": True, "mode": "shadow", "request_budget": 3, "max_retries": 0, **jev}}


class AppContextEntryPointTests(unittest.TestCase):
    """AppContext builds the real client; cleanup() is the run-completion hook of NewsAnalyzer.run."""

    def run_context(self, environ, config=None):
        out = io.StringIO()
        with patch.dict(os.environ, environ, clear=True), \
                patch("trendradar.ai.jev_client.sdk_installed", return_value=True), \
                patch("trendradar.ai.jev_client.ProcessTransport.request", return_value=SUCCESS_REPLY) as request, \
                redirect_stdout(out):
            ctx = AppContext(config or jev_config())
            results = [ctx.jev_client.decide(state={"t": i}, questions=QUESTION) for i in range(2)]
            ctx.cleanup()
            ctx.cleanup()  # idempotent
        return ctx, results, out.getvalue(), request

    def test_default_off_identical_output_and_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp, "metrics.json")
            off, off_results, off_out, _ = self.run_context({"TYPESAFE_API_KEY": "x",
                                                            jev_metrics.ENV_FILE: str(target)})
            self.assertIs(off.jev_metrics, NULL_METRICS)
            self.assertIsNone(off.jev_client._metrics)
            self.assertEqual(off_out, "")
            self.assertFalse(target.exists())
            on, on_results, on_out, _ = self.run_context({"TYPESAFE_API_KEY": "x", jev_metrics.ENV_ENABLE: "1"})
            self.assertEqual(off_results, on_results)  # metrics never change decisions

    def test_enabled_run_prints_summary_and_saves_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp, "out", "jev-metrics.json")
            ctx, _, out, request = self.run_context({
                "TYPESAFE_API_KEY": "sk-test-not-a-real-key", jev_metrics.ENV_ENABLE: "true",
                jev_metrics.ENV_FILE: str(target),
            })
            self.assertIsInstance(ctx.jev_metrics, JevMetrics)
            self.assertEqual(request.call_count, 2)
            self.assertEqual(out.count("[Jev Metrics] availability=ok calls=2"), 1)
            self.assertIn(f"Snapshot saved: {target}", out)
            self.assertNotIn("sk-test", out)
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(data["decisions"]["successes"], 2)
            self.assertEqual(data["budget"], {"used": 2, "limit": 3, "remaining": 1})
            self.assertNotIn("sk-test", target.read_text(encoding="utf-8"))

    def test_disabled_jev_with_metrics_on_reports_unavailable_without_requests(self):
        ctx, results, out, request = self.run_context({jev_metrics.ENV_ENABLE: "1"},
                                                      config={"JEV": {"enabled": False}})
        self.assertEqual(request.call_count, 0)
        self.assertTrue(all(r.status == DecisionStatus.DISABLED for r in results))
        self.assertIn("availability=unavailable", out)

    def test_save_failure_never_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp, "file")
            blocker.write_text("x")
            _, _, out, _ = self.run_context({jev_metrics.ENV_ENABLE: "1",
                                             jev_metrics.ENV_FILE: str(blocker / "metrics.json")})
            self.assertIn("Could not save the snapshot", out)


class DoctorTests(unittest.TestCase):
    def doctor_lines(self, environ):
        results = []
        with patch.dict(os.environ, environ, clear=True), redirect_stdout(io.StringIO()):
            _check_with_config(results, {"JEV": {}})
        return {name: (state, detail) for state, name, detail in results}

    def test_doctor_reports_metrics_state_without_requests(self):
        off = self.doctor_lines({})["Jev metrics"]
        self.assertEqual(off[0], "pass")
        self.assertTrue(off[1].startswith("Off"))
        on = self.doctor_lines({jev_metrics.ENV_ENABLE: "1", jev_metrics.ENV_FILE: "output/jev/m.json"})["Jev metrics"]
        self.assertIn("output/jev/m.json", on[1])
        self.assertIn("no exporter", on[1])


class PipelineAgreementTests(unittest.TestCase):
    """Shadow-vs-LiteLLM agreement through the ordinary AIFilterPipeline.run entry point."""

    def run_pipeline(self, metrics, fail_rss=False):
        storage = FakeStorage()
        client = FakeClient()
        if metrics is not None:
            client.metrics_collector = metrics  # as exposed by JevClient
        pipeline = AIFilterPipeline(shadow_config(True), storage, lambda: datetime(2026, 12, 3, 9, 0),
                                    jev_client=client)
        with patch("trendradar.ai.filter_pipeline.AIFilter", FakeAIFilter), \
                patch.object(FakeAIFilter, "fail_rss", fail_rss), redirect_stdout(io.StringIO()):
            result = pipeline.run("interests.txt")
            report = pipeline.convert_to_report_data(result, mode="daily")
        return result, report, storage.writes

    def test_agreement_recorded_and_outputs_unchanged(self):
        m = JevMetrics()
        self.assertEqual(self.run_pipeline(None), self.run_pipeline(m))
        self.assertEqual(self.run_pipeline(NULL_METRICS), self.run_pipeline(None))
        # 1: 11 vs 11, 2: tie resolves to 11 vs 12, 3: unmatched vs none, 5: 13 vs 13.
        # Abstain, failures and the unknown RSS tag are not comparable.
        self.assertEqual(m.snapshot()["drift"], {"agree": 3, "disagree": 1, "agreement_rate": 0.75})

    def test_failed_baseline_batch_is_not_compared(self):
        original = FakeAIFilter.classify_batch

        def first_batch_fails(self, titles, tags, interests):
            return None if titles and titles[0]["id"] == 1 else original(self, titles, tags, interests)

        m = JevMetrics()
        with patch.object(FakeAIFilter, "classify_batch", first_batch_fails):
            self.run_pipeline(m)
        # Headlines 1-3 had no LiteLLM decision this run; only headline 5 is comparable.
        self.assertEqual(m.snapshot()["drift"], {"agree": 1, "disagree": 0, "agreement_rate": 1.0})


class FileOutputTests(unittest.TestCase):
    def test_flush_writes_atomic_json(self):
        m = JevMetrics()
        m.record_decision("success", "apply", 0.05)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp, "nested", "jev-metrics.json")
            self.assertEqual(flush(m, {jev_metrics.ENV_FILE: str(target)}), target)
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual((data["schema_version"], data["decisions"]["successes"]), (1, 1))
            self.assertEqual([p.name for p in target.parent.iterdir()], ["jev-metrics.json"])
            m.record_decision("timeout", "fallback")
            m.write_json(target)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["decisions"]["calls"], 2)


if __name__ == "__main__":
    unittest.main()
