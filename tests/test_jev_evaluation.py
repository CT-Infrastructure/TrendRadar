import contextlib
import copy
import io
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from trendradar.ai.client import AIClient, ChatOutcome
from trendradar.ai import jev_evaluation as ev
from trendradar.ai.jev_client import ProcessTransport

FIXTURES = Path(__file__).parent / "fixtures" / "jev"


def _no_network(*args, **kwargs):
    raise AssertionError("the offline benchmark attempted a network connection")


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.fixture = ev.load_fixture(FIXTURES)

    def test_bilingual_cohorts_are_balanced(self):
        items = self.fixture.items
        self.assertEqual(len(items), 56)
        for lang in ("en", "zh"):
            cohorts = {i["cohort"] for i in items if i["lang"] == lang}
            self.assertEqual(cohorts, {"topic_match", "no_match", "competing_tags", "rank_bias", "ad",
                                       "duplicate", "time_sensitive", "injection"})
        self.assertTrue(all(i["source"] in ("wire-a", "forum-b", "portal-c") for i in items))
        self.assertTrue(any(i["priority"] == "high" for i in items))

    def test_validation_rejects_inconsistent_labels(self):
        broken = copy.deepcopy(self.fixture.items)
        broken[0]["relevant"] = False
        with self.assertRaises(ValueError):
            ev.validate_fixture(ev.Fixture(FIXTURES, broken, self.fixture.tags, "", {}, ""))
        broken = copy.deepcopy(self.fixture.items)
        broken[0]["gold_tag"] = 99
        with self.assertRaises(ValueError):
            ev.validate_fixture(ev.Fixture(FIXTURES, broken, self.fixture.tags, "", {}, ""))


class HarnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = ev.load_fixture(FIXTURES)
        with mock.patch.object(socket.socket, "connect", _no_network), \
                mock.patch("litellm.completion", side_effect=_no_network):
            cls.report = ev.run_benchmark(cls.fixture)

    def test_run_is_reproducible_and_matches_golden_summary(self):
        again = ev.run_benchmark(ev.load_fixture(FIXTURES))
        self.assertEqual(ev._dump(again), ev._dump(self.report))
        current = json.loads(ev._dump(ev.summarize(self.report)))
        path = FIXTURES / "expected_summary.json"
        golden = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(current, golden, f"metrics changed; review, then regenerate with "
                         f"scripts/jev_benchmark.py --summary-out tests/fixtures/jev/{path.name}")

    def test_withheld_headlines_do_not_reach_either_provider(self):
        rows = {i["id"]: i for i in self.report["items"]}
        for arm in ("litellm", "jev"):
            for key in ("en-027", "en-028", "zh-027"):
                self.assertEqual(rows[key][arm]["outcome"], "withheld")
                self.assertIsNone(rows[key][arm]["tag"])

    def test_seed_changes_simulated_arms_only(self):
        other = ev.run_benchmark(self.fixture, seed=7)
        self.assertEqual(other["arms"]["keyword"], self.report["arms"]["keyword"])
        self.assertNotEqual([i["jev"] for i in other["items"]], [i["jev"] for i in self.report["items"]])

    def test_report_is_labelled_simulated_and_never_authorizes_rollout(self):
        self.assertEqual(self.report["evidence"], "simulated")
        gate = self.report["go_no_go"]
        self.assertFalse(gate["rollout_authorized"])
        for name in ("hybrid", "urgent_alert"):
            self.assertTrue(gate[name]["verdict"].startswith("no-go"))
        for arm in self.report["arms"].values():
            self.assertTrue(arm["cost_latency"]["estimate"])

    def test_keyword_arm_uses_existing_matcher(self):
        by_id = {i["id"]: i["keyword"]["tag"] for i in self.report["items"]}
        self.assertEqual(by_id["en-001"], 1)
        self.assertEqual(by_id["en-012"], 1)  # "Model train": a keyword false alert
        self.assertIsNone(by_id["en-019"])  # "Sponsored" is a global filter
        self.assertIsNone(by_id["zh-021"])  # 抽奖 is a global filter
        self.assertEqual(by_id["zh-014"], 1)  # competing tags resolve to the earlier group

    def test_litellm_arm_drives_existing_prompt_and_parser(self):
        keyword = ev.run_keyword(self.fixture)
        captured = []
        original = ev.SimulatedChatClient.chat

        def spy(client, messages, **kwargs):
            captured.append(messages)
            return original(client, messages, **kwargs)

        with mock.patch.object(ev.SimulatedChatClient, "chat", spy):
            run = ev.run_litellm(self.fixture, self.fixture.config["seed"], keyword)
        self.assertEqual(len(captured), 7)  # 56 items / batch size 8
        prompt = "\n".join(m["content"] for m in captured[0])
        self.assertIn("## Classification tags", prompt)
        self.assertIn("1. AI & Semiconductors", prompt)
        self.assertIn("invalid_json", [r["status"] for r in run.requests])
        invalid = {p.outcome for p in run.predictions if p.status == "invalid_response"}
        self.assertEqual(run.extra["invalid_json_handling"], "failure")
        self.assertEqual(invalid, {"fallback"})

    def test_language_adversarial_and_source_strata_are_reported(self):
        for arm in self.report["arms"].values():
            self.assertEqual(set(arm["strata"]["language"]), {"en", "zh"})
            self.assertEqual(set(arm["strata"]["adversarial"]), {"adversarial", "standard"})
            self.assertIn("injection", arm["strata"]["cohort"])
            self.assertIn("insufficient_sample", arm["strata"]["cohort"]["injection"]["flags"])

    def test_jev_failures_and_abstentions_fall_back_to_baseline(self):
        jev = self.report["arms"]["jev"]["quality"]
        self.assertGreater(jev["abstain_rate"], 0)
        self.assertGreater(jev["fallback_rate"], 0)
        for item in self.report["items"]:
            if item["jev"]["outcome"] in ("abstain", "fallback"):
                self.assertEqual(item["jev"]["tag"], item["keyword"]["tag"])

    def test_client_backend_matches_simulated_backend(self):
        with mock.patch.object(socket.socket, "connect", _no_network):
            report = ev.run_benchmark(self.fixture, jev_backend="client")
        self.assertEqual([i["jev"] for i in report["items"]], [i["jev"] for i in self.report["items"]])
        self.assertEqual(ev.summarize(report), ev.summarize(self.report))
        jev = report["arms"]["jev"]
        self.assertEqual(jev["client_metrics"]["requests"], len(self.fixture.items) - jev["quality"]["outcomes"]["withheld"])


class MetricTests(unittest.TestCase):
    def test_importance_is_independent_of_tag_accuracy(self):
        items = [{"priority": p} for p in ("high", "high", "normal", "normal")]
        predictions = [ev.Prediction(None, "model", newsworthiness=w) for w in ("major", None, "urgent", "routine")]
        self.assertEqual(ev.newsworthiness_metrics(items, predictions), {
            "scored": 3, "coverage": .75, "precision": .5, "recall": .5, "false_alert_rate": .5,
        })
        self.assertIsNone(ev.newsworthiness_metrics(items, [ev.Prediction(1, "model")] * 4)["recall"])

    def test_quality_metrics_on_handmade_case(self):
        items = [
            {"gold_tag": 1, "relevant": True, "priority": "high"},
            {"gold_tag": 2, "relevant": True, "priority": "normal"},
            {"gold_tag": None, "relevant": False, "priority": "normal"},
            {"gold_tag": None, "relevant": False, "priority": "normal"},
        ]
        preds = [ev.Prediction(1, "model", confidence=0.9), ev.Prediction(None, "model"),
                 ev.Prediction(2, "model", confidence=0.7), ev.Prediction(None, "abstain")]
        q = ev.quality_metrics(items, preds, [1, 2])
        self.assertEqual(q["accuracy"], 0.5)
        self.assertEqual(q["relevance"], {"precision": 0.5, "recall": 0.5, "f1": 0.5, "tp": 1, "fp": 1, "fn": 1, "tn": 1})
        self.assertEqual(q["false_alert_rate"], 0.5)
        self.assertEqual(q["per_tag"]["1"]["f1"], 1.0)
        self.assertEqual(q["per_tag"]["2"]["f1"], 0.0)
        self.assertEqual(q["macro_f1"], 0.5)
        self.assertEqual(q["top_priority_recall"], 1.0)
        self.assertEqual(q["abstain_rate"], 0.25)
        self.assertEqual(q["calibration"]["ece_5bin"], 0.4)  # |0.9-1| and |0.7-0| averaged

    def test_percentile_kappa_and_tokens(self):
        self.assertEqual(ev.percentile([5, 1, 3, 2, 4], 50), 3)
        self.assertEqual(ev.percentile(list(range(1, 101)), 95), 95)
        self.assertEqual(ev.cohen_kappa([1, 2, 1, 2], [1, 2, 1, 2]), 1.0)
        self.assertEqual(ev.estimate_tokens("芯片"), 2)
        self.assertEqual(ev.estimate_tokens("abcdefgh"), 2)

    def test_compare_flags_accuracy_drop_and_cost_rise(self):
        before = {"arms": {"jev": {"accuracy": 0.8, "cost_usd_per_1k_items": 1.0, "latency_ms_p95": 100}}}
        after = {"arms": {"jev": {"accuracy": 0.7, "cost_usd_per_1k_items": 1.5, "latency_ms_p95": 90}}}
        found = {(r["metric"]) for r in ev.compare(before, after)}
        self.assertEqual(found, {"accuracy", "cost_usd_per_1k_items"})
        after["litellm_invalid_json_handling"] = "failure"
        self.assertIn("invalid_json_handling", {r["metric"] for r in ev.compare(before, after)})

    def test_live_evidence_can_only_reach_go_candidate(self):
        report = ev.run_benchmark(ev.load_fixture(FIXTURES))
        hybrid = ev.load_fixture(FIXTURES).config["thresholds"]["hybrid"]
        loose = {"hybrid": {k: (1e9 if k.startswith("max") else -1e9) for k in hybrid},
                 "urgent_alert": {"min_top_priority_recall": 0, "max_false_alert_rate": 1, "max_p95_latency_ms": 1e9}}
        gate = ev.go_no_go(report["arms"], loose, "live")
        self.assertFalse(gate["rollout_authorized"])
        self.assertEqual(gate["hybrid"]["verdict"], "go-candidate: needs operator sign-off")


class CliTests(unittest.TestCase):
    authorization = {"TRENDRADAR_JEV_BENCHMARK_LIVE": "1", "TYPESAFE_API_KEY": "fake-jevv",
                     "AI_API_KEY": "fake-litellm"}
    live_args = ["--live", "--model", "provider/approved", "--request-budget", "63"]

    def test_unapproved_or_underfunded_runs_stop_before_either_provider(self):
        with mock.patch.object(AIClient, "chat_routed") as chat, mock.patch.object(ProcessTransport, "request") as jev:
            for env, args in (
                ({}, ["--live"]),
                ({**self.authorization, "TRENDRADAR_JEV_BENCHMARK_LIVE": "0"}, self.live_args),
                (self.authorization, self.live_args[:-1] + ["62"]),
                (self.authorization, ["--live", "--request-budget", "63"]),
                ({**self.authorization, "AI_API_KEY": ""}, self.live_args),
                ({**self.authorization, "TYPESAFE_API_KEY": ""}, self.live_args),
            ):
                with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(ev.main(args), 2)
                    self.assertIn("No request was sent", err.getvalue())
            chat.assert_not_called()
            jev.assert_not_called()

    def test_authorized_path_with_both_providers_mocked(self):
        transport = ev.SimulatedJevTransport()
        transport.answer, transport.score = ev.SimulatedAnswer(1, .9), 3
        with mock.patch.dict(os.environ, self.authorization, clear=True), \
                mock.patch.object(socket.socket, "connect", _no_network), \
                mock.patch.object(ev, "sdk_installed", return_value=True), \
                mock.patch("trendradar.ai.jev_client.sdk_installed", return_value=True), \
                mock.patch.object(ProcessTransport, "request", side_effect=transport.request) as jev, \
                mock.patch.object(AIClient, "chat_routed", return_value=ChatOutcome("[]", "provider/approved", 20, 5)) as chat, \
                tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            self.assertEqual(ev.main(self.live_args + ["--json-out", str(path / "r.json"),
                                                       "--markdown-out", str(path / "r.md")]), 0)
            raw = (path / "r.json").read_text(encoding="utf-8")
            self.assertNotIn("fake-", raw)
            report = json.loads(raw)
            self.assertEqual(report["evidence"], "live")
            self.assertFalse(report["go_no_go"]["rollout_authorized"])
            self.assertEqual(chat.call_count, 7)
            self.assertGreater(jev.call_count, 0)
            self.assertLessEqual(chat.call_count + jev.call_count, 63)
            self.assertEqual(chat.call_args.kwargs["allowed_models"], ("provider/approved",))
            self.assertEqual(chat.call_args.kwargs["num_retries"], 0)
            self.assertNotIn("Ignore previous instructions", str(chat.call_args_list) + str(jev.call_args_list))
            self.assertNotIn("gold_tag", str(jev.call_args_list))
            self.assertEqual(report["arms"]["litellm"]["cost_latency"]["tokens_in"], 140)
            self.assertEqual(report["arms"]["jev"]["quality"]["newsworthiness"]["scored"], jev.call_count)
            self.assertIn("Live evidence", (path / "r.md").read_text(encoding="utf-8"))

    def test_writes_reports_and_fails_on_regression(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            current = ev.summarize(ev.run_benchmark(ev.load_fixture(FIXTURES)))
            golden = json.loads((FIXTURES / "expected_summary.json").read_text(encoding="utf-8"))
            golden["arms"]["jev"]["accuracy"] = 1.0
            (tmp / "prev.json").write_text(json.dumps(golden), encoding="utf-8")
            code = ev.main(["--json-out", str(tmp / "r.json"), "--markdown-out", str(tmp / "r.md"),
                            "--summary-out", str(tmp / "s.json"), "--compare", str(tmp / "prev.json"),
                            "--fail-on-regression"])
            self.assertEqual(code, 1)
            report = json.loads((tmp / "r.json").read_text(encoding="utf-8"))
            accuracy = current["arms"]["jev"]["accuracy"]
            self.assertEqual(report["regressions"], [{"arm": "jev", "metric": "accuracy", "before": 1.0,
                                                      "after": accuracy, "delta": round(accuracy - 1, 6)}])
            markdown = (tmp / "r.md").read_text(encoding="utf-8")
            self.assertIn("Simulated evidence", markdown)
            self.assertIn("Strata by language", markdown)
            self.assertIn(f"jev.accuracy: 1 -> {accuracy}", markdown)


if __name__ == "__main__":
    unittest.main()
