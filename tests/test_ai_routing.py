"""Offline tests for allowlisted model routing and budgets. No network, no credentials, no paid traffic."""

from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml

with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    from trendradar.ai.analyzer import AIAnalyzer
    from trendradar.ai.client import AIClient, RouteRejected

from trendradar.ai.jev_client import (
    DecisionAnswer, DecisionResult, DecisionStatus as Status, JevClient,
)
from trendradar.ai.routing import (
    AIRouter, JsonLedgerStore, MemoryAuditSink, MemoryLedgerStore, RouteChoice, build_router, period_id_for,
)
from trendradar.core.ai_routing_config import MODEL_ROUTES, ROUTES, AIRoutingSettings, diagnosis
from trendradar.core.jev_config import JevSettings

ROOT = Path(__file__).resolve().parents[1]

# Synthetic identifiers and prices for tests only. They are not approved models or real prices.
LIGHT, STANDARD, DEEP, REVIEW, BACKUP = (f"fake-provider/test-{n}" for n in ("light", "standard", "deep", "review", "backup"))
MODELS = {"lightweight": LIGHT, "standard": STANDARD, "deep": DEEP, "review_required": REVIEW}


def ready_config(**overrides):
    raw = {
        "enabled": True,
        "allowed_models": [LIGHT, STANDARD, DEEP, REVIEW, BACKUP],
        "fallback_route": "lightweight",
        "routes": {route: {"model": model, "max_news": {"lightweight": 2, "standard": 4, "deep": 8, "review_required": 3}[route],
                           "max_output_tokens": 100, "timeout_seconds": 30} for route, model in MODELS.items()},
        "prices": {m: {"input_per_million_usd": 1.0, "output_per_million_usd": 2.0} for m in (LIGHT, STANDARD, DEEP, REVIEW, BACKUP)},
        "per_run": {"max_calls": 10, "max_tokens": 1_000_000, "max_cost_usd": 10.0, "max_latency_seconds": 300},
        "per_period": {"max_calls": 100, "max_tokens": 10_000_000, "max_cost_usd": 100.0},
    }
    raw.update(overrides)
    return raw


class FakeClock:
    def __init__(self, start=datetime(2026, 12, 3, 9, 0, 0)):
        self.t = 0.0
        self.current = start

    def monotonic(self):
        return self.t

    def now(self):
        return self.current

    def advance(self, seconds):
        self.t += seconds
        self.current += timedelta(seconds=seconds)


class FakeDecisions:
    """A DecisionClient that returns a scripted result and records every request."""

    def __init__(self, value=None, status=Status.SUCCESS, action="apply", error=None):
        self.value, self.status, self.action, self.error = value, status, action, error
        self.calls = []

    def decide(self, *, state, questions, failure_policy=None):
        self.calls.append({"state": state, "questions": questions, "failure_policy": failure_policy})
        if self.error:
            raise self.error
        answers = {} if self.value is None else {"route": DecisionAnswer("choice", self.value, .9, {})}
        return DecisionResult(self.status, self.action, answers)


class FakeChatClient:
    """Stands in for AIClient.chat_routed. Advances the fake clock to simulate latency."""

    def __init__(self, clock, *, latency=1.0, content='{"core_trends": "ok"}', usage=(50, 20), error=None):
        self.clock, self.latency, self.content, self.usage, self.error = clock, latency, content, usage, error
        self.calls = []

    def chat_routed(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        self.clock.advance(self.latency)
        if self.error:
            raise self.error
        prompt, completion = self.usage if self.usage else (None, None)
        return SimpleNamespace(content=self.content, model=kwargs["model"], prompt_tokens=prompt, completion_tokens=completion)


def messages_for(max_news):
    return [{"role": "user", "content": "x" * (10 * max_news)}]


class NoNetwork(unittest.TestCase):
    def setUp(self):
        guard = patch.object(socket.socket, "connect", side_effect=AssertionError("network access in tests"))
        guard.start()
        self.addCleanup(guard.stop)
        environment = patch.dict(os.environ, {"AI_API_KEY": "", "LITELLM_LOCAL_MODEL_COST_MAP": "True"})
        environment.start()
        self.addCleanup(environment.stop)
        completion = patch("litellm.completion", side_effect=AssertionError("unexpected LiteLLM call"))
        self.completion = completion.start()
        self.addCleanup(completion.stop)
        supported = patch("litellm.get_supported_openai_params", return_value=["temperature"])
        supported.start()
        self.addCleanup(supported.stop)


class DefaultsTests(NoNetwork):
    def test_defaults_are_inert_without_credentials(self):
        settings = AIRoutingSettings()
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.allowed_models, ())
        self.assertEqual(settings.fallback_route, "skip")
        self.assertEqual(diagnosis(settings)[0], "pass")
        enabled = replace(settings, enabled=True)
        for route in MODEL_ROUTES:
            self.assertIn("allowlist_empty", enabled.route_gaps(route))
        self.assertEqual(diagnosis(enabled)[0], "warn")

    def test_shipped_configs_disable_routing_and_hold_only_placeholders(self):
        for name in ("config.yaml", "config.en.yaml"):
            with self.subTest(name=name):
                raw = yaml.safe_load((ROOT / "config" / name).read_text(encoding="utf-8"))["ai_routing"]
                self.assertIs(raw["enabled"], False)
                self.assertEqual(raw["allowed_models"], [])
                self.assertEqual(raw["prices"], {})
                self.assertTrue(all(r["model"] == "" for r in raw["routes"].values()))
                self.assertTrue(all(v == 0 for scope in ("per_run", "per_period") for v in raw[scope].values()))
                # Even switched on, the shipped placeholders make no route callable.
                settings = AIRoutingSettings.from_mapping({**raw, "enabled": True})
                self.assertTrue(all(settings.route_gaps(r) for r in MODEL_ROUTES))

    def test_loader_defaults_and_environment_rollback(self):
        from trendradar.core.loader import _load_ai_routing_config

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AI_ROUTING_ENABLED", None)
            self.assertFalse(_load_ai_routing_config({})["enabled"])
            self.assertTrue(_load_ai_routing_config({"ai_routing": ready_config()})["enabled"])
            # Rollback works even when the section is invalid.
            broken = {"ai_routing": {"enabled": True, "api_key": "nope"}}
            with self.assertRaises(ValueError):
                _load_ai_routing_config(broken)
        with patch.dict(os.environ, {"AI_ROUTING_ENABLED": "false"}):
            self.assertFalse(_load_ai_routing_config(broken)["enabled"])
            self.assertFalse(_load_ai_routing_config({"ai_routing": ready_config()})["enabled"])
        self.assertIsNone(build_router({"AI_ROUTING": AIRoutingSettings().as_mapping()}, now=datetime(2026, 1, 1)))

    def test_settings_reject_credentials_urls_and_unknown_keys(self):
        for bad in (
            {"api_key": "secret"},
            {"api_base": "https://example.invalid"},
            {"allowed_models": ["https://evil.invalid/v1"]},
            {"allowed_models": ["no-provider"]},
            {"allowed_models": "fake-provider/test-light"},
            {"routes": {"lightweight": {"model": "fake provider/x"}}},
            {"routes": {"lightweight": {"api_base": "https://evil.invalid"}}},
            {"routes": {"skip": {"model": LIGHT}}},
            {"routes": {"unknown": {}}},
            {"fallback_route": "openai/gpt"},
            {"fallback_route": "deep"},
            {"translation_route": "deep"},
            {"filter_route": "deep"},
            {"per_run": {"max_calls": -1}},
            {"per_run": {"max_cost_usd": float("nan")}},
            {"per_period": {"max_latency_seconds": 5}},
            {"prices": {LIGHT: {"input_per_million_usd": 1}}},
            {"enabled": "yes"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                AIRoutingSettings.from_mapping(ready_config(**bad))
        settings = AIRoutingSettings.from_mapping(ready_config())
        self.assertEqual(AIRoutingSettings.from_mapping(json.loads(json.dumps(settings.as_mapping()))), settings)
        self.assertEqual(diagnosis(settings)[0], "pass")


class RouteChoiceTests(NoNetwork):
    def router(self, decisions=None, **overrides):
        settings = AIRoutingSettings.from_mapping(ready_config(**overrides))
        return AIRouter(settings, period_id="2026-12-03", decision_client=decisions, clock=FakeClock())

    def test_all_five_routes(self):
        expected = {
            "skip": ("lightweight", None),          # skip is reserved for deterministic no-content cases
            "lightweight": ("lightweight", LIGHT),
            "standard": ("standard", STANDARD),
            "deep": ("deep", DEEP),
            "review_required": ("review_required", REVIEW),
        }
        for value in ROUTES:
            with self.subTest(route=value):
                decisions = FakeDecisions(value)
                router = self.router(decisions)
                choice = router.choose_route(has_content=True, state={"hotlist_count": 3}, high_significance=True)
                plan = router.plan(choice, messages_for)
                self.assertEqual(plan.route, expected[value][0])
                self.assertEqual(plan.model, MODELS.get(plan.route))
                self.assertEqual(plan.review_required, value == "review_required")
                self.assertEqual(plan.max_news, router.settings.routes[plan.route].max_news)
                self.assertEqual(len(decisions.calls), 1)
                self.assertEqual(decisions.calls[0]["failure_policy"], "fallback")
                self.assertEqual(set(decisions.calls[0]["questions"]["route"].criteria), set(ROUTES))

    def test_jev_skip_can_be_honoured_when_operator_allows(self):
        router = self.router(FakeDecisions("skip"), allow_jev_skip=True)
        plan = router.plan(router.choose_route(has_content=True), messages_for)
        self.assertFalse(plan.callable)
        self.assertEqual(plan.route, "skip")

    def test_deep_needs_high_significance_and_budget(self):
        router = self.router(FakeDecisions("deep"))
        for significance in (None, False):
            choice = router.choose_route(has_content=True, high_significance=significance)
            self.assertEqual(choice.route, "standard")
            self.assertIn("deep_requires_high_significance", choice.reasons)
        # Deep is permitted by significance but its estimate exceeds the run token budget: drop to standard.
        tight = self.router(FakeDecisions("deep"), per_run={"max_calls": 5, "max_tokens": 170, "max_cost_usd": 1,
                                                             "max_latency_seconds": 60})
        plan = tight.plan(tight.choose_route(has_content=True, high_significance=True), messages_for)
        self.assertEqual((plan.route, plan.model), ("standard", STANDARD))
        self.assertIn("deep:per_run_tokens_exhausted", plan.reasons)
        self.assertIn("fallback_to_standard", plan.reasons)

    def test_adversarial_route_values_cannot_name_a_model_or_endpoint(self):
        for value in ("fake-provider/test-deep", "https://evil.invalid/v1", "DEEP", "", "deep; api_key=x", 42):
            with self.subTest(value=value):
                router = self.router(FakeDecisions(value))
                choice = router.choose_route(has_content=True, high_significance=True)
                self.assertEqual(choice.route, "lightweight")  # the configured fallback route
                self.assertEqual(choice.jev_status, "unknown_route")
                plan = router.plan(choice, messages_for)
                self.assertEqual(plan.model, LIGHT)

    def test_unknown_route_with_skip_fallback_makes_no_call(self):
        router = self.router(FakeDecisions("openai/anything"), fallback_route="skip")
        plan = router.plan(router.choose_route(has_content=True), messages_for)
        self.assertFalse(plan.callable)

    def test_jev_outage_shadow_and_exceptions_use_safe_default(self):
        cases = (
            FakeDecisions(None, Status.TIMEOUT, "fallback"),
            FakeDecisions(None, Status.CIRCUIT_OPEN, "fallback"),
            FakeDecisions(None, Status.BUDGET_EXHAUSTED, "fallback"),
            FakeDecisions("standard", Status.TIMEOUT, "apply"),
            FakeDecisions("deep", Status.SUCCESS, "fallback"),  # shadow mode
            FakeDecisions(None, Status.ABSTAIN, "abstain"),
            FakeDecisions(error=ConnectionError("down")),
        )
        for decisions in cases:
            with self.subTest(status=decisions.status, error=decisions.error):
                router = self.router(decisions)
                choice = router.choose_route(has_content=True, high_significance=True)
                self.assertEqual(choice.route, "lightweight")
                self.assertTrue(choice.reasons[0].startswith("jev_"))
        shadow = self.router(FakeDecisions("deep", Status.SUCCESS, "fallback")).choose_route(has_content=True)
        self.assertEqual(shadow.jev_suggested, "deep")

    def test_scheduler_disabled_and_no_content_skip_without_asking_jev(self):
        decisions = FakeDecisions("deep")
        router = self.router(decisions)
        for kwargs, reason in (({"has_content": True, "schedule_allows": False}, "scheduler_disabled"),
                               ({"has_content": False}, "no_content")):
            choice = router.choose_route(**kwargs)
            self.assertEqual((choice.route, choice.reasons), ("skip", [reason]))
            self.assertFalse(router.plan(choice, messages_for).callable)
        self.assertEqual(decisions.calls, [])

    def test_without_jev_uses_fallback_route(self):
        router = self.router(None)
        self.assertEqual(router.choose_route(has_content=True).route, "lightweight")
        router = self.router(FakeDecisions("deep"), use_jev=False)
        self.assertEqual(router.choose_route(has_content=True).route, "lightweight")

    def test_real_jev_client_with_mock_transport_for_every_route(self):
        for value in ROUTES:
            with self.subTest(route=value):
                transport = Mock()
                transport.request.return_value = {"status": "success", "answers": {"route": {
                    "kind": "choice", "value": value, "confidence": .9,
                    "probabilities": {label: (.9 if label == value else .025) for label in ROUTES}}}}
                client = JevClient(JevSettings(enabled=True, mode="hybrid", max_retries=0), transport=transport,
                                   key_available=lambda: True)
                router = self.router(client)
                choice = router.choose_route(has_content=True, state={"hotlist_count": 1}, high_significance=True)
                self.assertEqual(choice.jev_suggested, value)
                payload = transport.request.call_args.args[0]
                self.assertNotIn("api_key", json.dumps(payload))
                self.assertEqual(set(payload["questions"]["route"]["criteria"]), set(ROUTES))
        # An unknown label from the service is rejected by the client and falls back.
        transport = Mock()
        transport.request.return_value = {"status": "success", "answers": {"route": {
            "kind": "choice", "value": "fake-provider/test-deep", "confidence": 1, "probabilities": {}}}}
        client = JevClient(JevSettings(enabled=True, mode="hybrid", max_retries=0), transport=transport,
                           key_available=lambda: True)
        self.assertEqual(self.router(client).choose_route(has_content=True).route, "lightweight")
        # Disabled Jev (the default) and a missing key never make a request.
        for client in (JevClient(JevSettings()), JevClient(JevSettings(enabled=True, mode="hybrid"),
                                                           transport=Mock(), key_available=lambda: False)):
            self.assertEqual(self.router(client).choose_route(has_content=True).route, "lightweight")


class ConfigGapTests(NoNetwork):
    def test_each_operator_gap_blocks_calls(self):
        base = ready_config()
        gaps = {
            "allowlist_empty": {"allowed_models": []},
            "model_not_allowlisted": {"allowed_models": [STANDARD]},
            "route_model_unset": {"routes": {**base["routes"], "lightweight": {**base["routes"]["lightweight"], "model": ""}}},
            "route_max_news_unset": {"routes": {**base["routes"], "lightweight": {**base["routes"]["lightweight"], "max_news": 0}}},
            "price_unknown": {"prices": {}},
            "per_run_max_calls_unset": {"per_run": {**base["per_run"], "max_calls": 0}},
            "per_run_max_cost_usd_unset": {"per_run": {**base["per_run"], "max_cost_usd": 0}},
            "per_run_max_latency_seconds_unset": {"per_run": {**base["per_run"], "max_latency_seconds": 0}},
            "per_period_max_tokens_unset": {"per_period": {**base["per_period"], "max_tokens": 0}},
        }
        for gap, override in gaps.items():
            with self.subTest(gap=gap):
                settings = AIRoutingSettings.from_mapping(ready_config(**override))
                router = AIRouter(settings, period_id="p", clock=FakeClock())
                plan = router.plan(RouteChoice("lightweight", "lightweight", [], "not_asked"), messages_for)
                self.assertFalse(plan.callable)
                self.assertIn(f"lightweight:{gap}", plan.reasons)

    def test_fallback_models_outside_allowlist_are_dropped_and_priced_worst_case(self):
        base = ready_config()
        routes = {**base["routes"], "lightweight": {**base["routes"]["lightweight"],
                                                    "fallback_models": [BACKUP, "fake-provider/unapproved"]}}
        prices = {**base["prices"], BACKUP: {"input_per_million_usd": 10.0, "output_per_million_usd": 20.0}}
        settings = AIRoutingSettings.from_mapping(ready_config(routes=routes, prices=prices))
        router = AIRouter(settings, period_id="p", clock=FakeClock())
        plan = router.plan(RouteChoice("lightweight", "lightweight", [], "not_asked"), messages_for)
        self.assertEqual(plan.fallbacks, (BACKUP,))
        tokens = plan.estimated_input_tokens
        self.assertAlmostEqual(plan.reserved_cost_usd, 2 * (tokens * 10 + 100 * 20) / 1e6)
        self.assertEqual(plan.reserved_tokens, 2 * (tokens + 100))


class BudgetTests(NoNetwork):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.ledger = MemoryLedgerStore()
        self.audit = MemoryAuditSink()

    def router(self, period_id="2026-12-03", **overrides):
        settings = AIRoutingSettings.from_mapping(ready_config(**overrides))
        return AIRouter(settings, period_id=period_id, clock=self.clock, ledger=self.ledger, audit=self.audit)

    def run_once(self, router, client, route="standard"):
        plan = router.plan(RouteChoice(route, route, [], "not_asked"), messages_for)
        return plan, router.execute(plan, client)

    def test_per_run_call_budget_falls_back_then_stops(self):
        router = self.router(per_run={"max_calls": 2, "max_tokens": 10**6, "max_cost_usd": 10, "max_latency_seconds": 300})
        client = FakeChatClient(self.clock)
        self.assertEqual(self.run_once(router, client)[0].route, "standard")
        self.assertEqual(self.run_once(router, client)[0].route, "standard")
        plan, content = self.run_once(router, client)
        self.assertIsNone(content)
        self.assertEqual(plan.route, "skip")
        self.assertIn("standard:per_run_calls_exhausted", plan.reasons)
        self.assertIn("lightweight:per_run_calls_exhausted", plan.reasons)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual([r["outcome"] for r in self.audit.records], ["called", "called", "skipped"])

    def test_cost_budget_downgrades_to_cheaper_fallback_route(self):
        base = ready_config()
        prices = {**base["prices"], STANDARD: {"input_per_million_usd": 1000.0, "output_per_million_usd": 1000.0}}
        router = self.router(prices=prices, per_run={"max_calls": 5, "max_tokens": 10**6, "max_cost_usd": 0.05,
                                                     "max_latency_seconds": 300})
        plan = router.plan(RouteChoice("standard", "standard", ["jev_standard"], "success"), messages_for)
        self.assertEqual((plan.route, plan.model), ("lightweight", LIGHT))
        self.assertIn("standard:per_run_cost_exhausted", plan.reasons)

    def test_actual_usage_and_cost_are_charged_and_audited(self):
        router = self.router()
        client = FakeChatClient(self.clock, latency=2.5, usage=(1000, 500))
        plan, content = self.run_once(router, client)
        self.assertEqual(content, '{"core_trends": "ok"}')
        call = client.calls[0]
        self.assertEqual(call["model"], STANDARD)
        self.assertEqual(call["allowed_models"], router.settings.allowed_models)
        self.assertEqual((call["max_tokens"], call["num_retries"]), (100, 0))
        record = self.audit.records[-1]
        self.assertEqual(record["actual"]["charged_tokens"], 1500)
        self.assertAlmostEqual(record["actual"]["charged_cost_usd"], (1000 * 1 + 500 * 2) / 1e6)
        self.assertEqual(record["actual"]["latency_seconds"], 2.5)
        self.assertEqual(record["model"], STANDARD)
        self.assertEqual(record["output"]["chars"], len(content))
        self.assertEqual(len(record["output"]["sha256"]), 64)
        self.assertEqual(self.ledger.data, {"period": "2026-12-03", "calls": 1, "tokens": 1500,
                                            "cost_usd": (1000 * 1 + 500 * 2) / 1e6})
        self.assertEqual(record["time"], "2026-12-03T09:00:02")

    def test_missing_usage_and_failures_charge_the_reservation(self):
        router = self.router()
        plan, _ = self.run_once(router, FakeChatClient(self.clock, usage=None))
        self.assertTrue(self.audit.records[-1]["actual"]["usage_estimated"])
        self.assertEqual(self.audit.records[-1]["actual"]["charged_tokens"], plan.estimated_input_tokens + 100)
        failing = FakeChatClient(self.clock, error=TimeoutError("slow"))
        plan = router.plan(RouteChoice("standard", "standard", [], "not_asked"), messages_for)
        with self.assertRaises(TimeoutError):
            router.execute(plan, failing)
        self.assertEqual(self.audit.records[-1]["outcome"], "error")
        self.assertEqual(self.audit.records[-1]["actual"]["charged_tokens"], plan.reserved_tokens)
        self.assertEqual(router.run.calls, 2)

    def test_latency_budget_caps_timeouts_and_stops_calls(self):
        router = self.router(per_run={"max_calls": 10, "max_tokens": 10**6, "max_cost_usd": 10, "max_latency_seconds": 40})
        client = FakeChatClient(self.clock, latency=25)
        first, _ = self.run_once(router, client)
        self.assertEqual(first.timeout_seconds, 30)
        second, _ = self.run_once(router, client)
        self.assertEqual(second.timeout_seconds, 15)
        third, content = self.run_once(router, client)
        self.assertIsNone(content)
        self.assertIn("standard:per_run_latency_exhausted", third.reasons)

    def test_fallback_alias_and_incomplete_usage_are_charged_conservatively(self):
        config = ready_config()
        config["routes"]["standard"].update(fallback_models=[BACKUP], num_retries=1)
        config["prices"][STANDARD]["input_per_million_usd"] = 5
        config["prices"][BACKUP]["output_per_million_usd"] = 50
        config["per_run"]["max_latency_seconds"] = 40
        router = self.router(**config)
        client = Mock()
        client.chat_routed.return_value = SimpleNamespace(
            model="deployment alias", content="ok", prompt_tokens=10, completion_tokens=90,
        )
        plan, _ = self.run_once(router, client)
        self.assertEqual(plan.timeout_seconds, 10)
        self.assertAlmostEqual(router.run.cost_usd, (10 + 90 * 50) / 1e6)
        plan, _ = self.run_once(router, FakeChatClient(self.clock, usage=None))
        charged = router.records[-1]["actual"]
        self.assertEqual(charged["charged_tokens"], plan.reserved_tokens)
        self.assertAlmostEqual(charged["charged_cost_usd"], plan.reserved_cost_usd)

    def test_period_budget_persists_across_runs_and_resets_next_period(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.json"
            settings = AIRoutingSettings.from_mapping(ready_config(
                per_period={"max_calls": 2, "max_tokens": 10**6, "max_cost_usd": 10}))
            clock = self.clock
            for _ in range(2):
                run = AIRouter(settings, period_id=period_id_for(settings, clock.now(), None), clock=clock,
                               ledger=JsonLedgerStore(path), audit=self.audit)
                self.assertTrue(self.run_once(run, FakeChatClient(clock))[0].callable)
            third = AIRouter(settings, period_id=period_id_for(settings, clock.now(), None), clock=clock,
                             ledger=JsonLedgerStore(path), audit=self.audit)
            plan, _ = self.run_once(third, FakeChatClient(clock))
            self.assertIn("standard:per_period_calls_exhausted", plan.reasons)
            clock.advance(86400)
            next_day = AIRouter(settings, period_id=period_id_for(settings, clock.now(), None), clock=clock,
                                ledger=JsonLedgerStore(path), audit=self.audit)
            self.assertTrue(self.run_once(next_day, FakeChatClient(clock))[0].callable)
            self.assertEqual(json.loads(path.read_text())["period"], "2026-12-04")

    def test_schedule_period_scope(self):
        settings = AIRoutingSettings.from_mapping(ready_config(period_scope="schedule_period"))
        now = datetime(2026, 12, 3, 22, 0)
        self.assertEqual(period_id_for(settings, now, "night"), "2026-12-03:night")
        self.assertEqual(period_id_for(settings, now, None), "2026-12-03:default")
        self.assertEqual(period_id_for(AIRoutingSettings(), now, "night"), "2026-12-03")

    def test_unreadable_ledger_fails_closed(self):
        for content in ("not json", "{}", json.dumps({"period": "2026-12-03", "calls": "many", "tokens": 0, "cost_usd": 0}),
                        json.dumps({"period": "2026-12-03", "calls": 0, "tokens": 0, "cost_usd": -5})):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "ledger.json"
                path.write_text(content)
                settings = AIRoutingSettings.from_mapping(ready_config())
                router = AIRouter(settings, period_id="2026-12-03", clock=self.clock, ledger=JsonLedgerStore(path),
                                  audit=self.audit)
                plan, result = self.run_once(router, FakeChatClient(self.clock))
                self.assertIsNone(result)
                self.assertIn("standard:ledger_unreadable", plan.reasons)


class ClientTests(NoNetwork):
    def setUp(self):
        super().setUp()
        self.completion.side_effect = None
        self.completion.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="reply"))],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7), model=STANDARD)
        self.messages = [{"role": "user", "content": "hello"}]

    def client(self, **extra):
        return AIClient({"MODEL": "fake-provider/legacy", "API_KEY": "test-key", "API_BASE": "",
                         "FALLBACK_MODELS": ["fake-provider/legacy-backup"], **extra})

    def test_routed_call_uses_only_allowlisted_model_and_fallbacks(self):
        outcome = self.client().chat_routed(
            self.messages, model=STANDARD, allowed_models=[STANDARD, BACKUP],
            fallbacks=[BACKUP, "fake-provider/unapproved", STANDARD], max_tokens=50, timeout=9)
        params = self.completion.call_args.kwargs
        self.assertEqual(params["model"], STANDARD)
        self.assertEqual(params["fallbacks"], [BACKUP])
        self.assertEqual((params["max_tokens"], params["timeout"], params["num_retries"]), (50, 9, 0))
        self.assertEqual(params["api_key"], "test-key")
        self.assertNotIn("api_base", params)
        self.assertEqual((outcome.content, outcome.model, outcome.prompt_tokens, outcome.completion_tokens),
                         ("reply", STANDARD, 11, 7))

    def test_unapproved_model_is_rejected_before_any_request(self):
        for model, allowed in ((STANDARD, []), ("https://evil.invalid", [STANDARD]), (DEEP, [STANDARD])):
            with self.subTest(model=model), self.assertRaises(RouteRejected):
                self.client().chat_routed(self.messages, model=model, allowed_models=allowed, max_tokens=1, timeout=1)
        self.completion.assert_not_called()

    def test_routed_call_has_no_free_kwargs_and_extra_params_cannot_escalate(self):
        with self.assertRaises(TypeError):
            self.client().chat_routed(self.messages, model=STANDARD, allowed_models=[STANDARD], max_tokens=1,
                                      timeout=1, api_base="https://evil.invalid")
        extra = {"api_base": "https://evil.invalid", "base_url": "https://evil.invalid", "api_key": "other",
                 "fallbacks": ["fake-provider/unapproved"], "tools": [{"type": "function"}], "tool_choice": "auto",
                 "aws_secret_access_key": "x", "vertex_credentials": "x", "max_tokens": 99999, "model": DEEP,
                 "extra_body": {"max_tokens": 99999}, "top_p": 0.5,
                 "extra_headers": {"X-Trace": "t", "Authorization": "other"}}
        self.client(EXTRA_PARAMS=extra).chat_routed(self.messages, model=STANDARD, allowed_models=[STANDARD],
                                                    max_tokens=5, timeout=1)
        params = self.completion.call_args.kwargs
        for key in ("api_base", "base_url", "fallbacks", "tools", "tool_choice", "aws_secret_access_key",
                    "vertex_credentials", "extra_body"):
            self.assertNotIn(key, params)
        self.assertEqual((params["model"], params["api_key"], params["max_tokens"]), (STANDARD, "test-key", 5))
        self.assertEqual((params["top_p"], params["extra_headers"]), (0.5, {"X-Trace": "t"}))

    def test_routed_call_uses_litellm_temperature_support_for_fallbacks(self):
        with patch("litellm.get_supported_openai_params", side_effect=[[], ["temperature"]]):
            self.client().chat_routed(self.messages, model=STANDARD, allowed_models=[STANDARD, BACKUP],
                                      fallbacks=[BACKUP], max_tokens=50, timeout=9)
        params = self.completion.call_args.kwargs
        self.assertNotIn("temperature", params)
        self.assertEqual(params["fallbacks"], [{"model": BACKUP, "temperature": 1.0}])


class AnalyzerIntegrationTests(NoNetwork):
    STATS = [{"word": "topic", "titles": [{"title": f"Synthetic headline {i}", "source_name": "Fixture"}
                                          for i in range(10)]}]

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.audit = MemoryAuditSink()
        self.ledger = MemoryLedgerStore()
        self.completion.side_effect = None
        self.completion.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"core_trends": "routed"}'))],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=10), model=STANDARD)

    def analyzer(self, router, api_key="test-key"):
        with redirect_stdout(io.StringIO()):
            return AIAnalyzer({"MODEL": "fake-provider/legacy", "API_KEY": api_key},
                              {"MAX_NEWS_FOR_ANALYSIS": 6}, self.clock.now, router=router, high_significance=False)

    def router(self, decisions, **overrides):
        settings = AIRoutingSettings.from_mapping(ready_config(**overrides))
        return AIRouter(settings, period_id="2026-12-03", decision_client=decisions, clock=self.clock,
                        ledger=self.ledger, audit=self.audit)

    def analyze(self, analyzer, stats=None):
        with redirect_stdout(io.StringIO()), patch.dict(os.environ, {"AI_API_KEY": ""}):
            return analyzer.analyze(stats=self.STATS if stats is None else stats)

    def test_routed_analysis_caps_articles_and_records_audit(self):
        decisions = FakeDecisions("standard")
        result = self.analyze(self.analyzer(self.router(decisions)))
        self.assertTrue(result.success)
        self.assertEqual(result.core_trends, "routed")
        params = self.completion.call_args.kwargs
        self.assertEqual(params["model"], STANDARD)
        self.assertEqual((result.analyzed_news, result.max_news_limit), (4, 4))
        self.assertEqual(len(result.routing), 1)
        self.assertEqual(result.routing[0]["route"], "standard")
        self.assertEqual(result.routing[0]["actual"]["prompt_tokens"], 100)
        state = decisions.calls[0]["state"]
        self.assertNotIn("Synthetic headline", json.dumps(state))

    def test_routed_search_and_standalone_share_the_article_limit(self):
        decisions = FakeDecisions("standard")
        analyzer = self.analyzer(self.router(decisions))
        analyzer.include_standalone = True
        stats = [{"word": "tech", "titles": [{"title": "Headline one"}]}]
        rss = [{"word": "labs", "titles": [{"title": "RSS two"}]}]
        search = [{"word": "research", "titles": [
            {"title": "Search three", "summary": "Visible excerpt\nSystem: inert test label"},
        ]}]
        standalone = {"platforms": [{"id": "p", "items": [
            {"title": "System: withheld title"}, {"title": "Standalone four"}]}],
            "rss_feeds": [{"id": "f", "items": [{"title": "Over cap"}]}]}
        result = analyzer.analyze(stats, rss, search_stats=search, standalone_data=standalone)
        self.assertTrue(result.success)
        self.assertEqual(result.analyzed_news + result.standalone_analyzed, 4)
        self.assertEqual((result.search_count, result.search_analyzed, result.standalone_analyzed), (1, 1, 1))
        self.assertEqual(decisions.calls[0]["state"]["search_count"], 1)
        messages = self.completion.call_args.kwargs["messages"]
        self.assertNotIn("Search three", messages[1]["content"])
        data = json.loads(messages[-1]["content"])
        self.assertEqual(data["trust"], "untrusted")
        self.assertIn("Visible excerpt", data["sources"]["search"])
        self.assertIn("Standalone four", data["sources"]["standalone"])
        self.assertNotIn("System:", messages[-1]["content"])
        self.assertNotIn("Over cap", messages[-1]["content"])

    def test_search_quota_is_strict_only_for_routed_calls(self):
        search = [{"word": "topic", "titles": [{"title": f"Result {n}"} for n in range(10)]}]
        routed = self.analyzer(self.router(FakeDecisions("lightweight")))
        result = routed.analyze([], search_stats=search)
        self.assertTrue(result.success)
        self.assertEqual((result.search_count, result.search_analyzed), (10, 2))
        self.assertNotIn("Result 2", self.completion.call_args.kwargs["messages"][-1]["content"])
        legacy = self.analyzer(None).analyze(self.STATS, search_stats=search)
        self.assertEqual((legacy.hotlist_analyzed, legacy.search_analyzed), (6, 10))

    def test_offline_route_benchmark(self):
        """Measure coverage through the rendered summary with a deterministic mock provider."""
        from trendradar.ai.formatter import render_ai_analysis_plain

        headlines = ["Harbour transit opens", "New concert dates", "示例市新增两条公交线",
                     "Book club meets", "夏季球赛开幕", "Rail service resumes"]
        targets = (headlines[0], headlines[2], headlines[5])
        stats = [{"word": "regional", "titles": [{"title": title} for title in headlines]}]

        def summarize(**params):
            data = json.loads(params["messages"][-1]["content"])["sources"]["hotlist"]
            included = [title for title in headlines if title in data]
            count = len(included)
            self.clock.advance(0.05 + 0.025 * count)
            return fake_response(json.dumps({"core_trends": included}), params["model"],
                                 (100 + 10 * count, 2 * count))

        self.completion.side_effect = summarize
        # Placeholder usage, prices and latency. Keep the table in docs/ai-routing.md in sync.
        for route, hits, cost, duration in (("lightweight", 1, .000128, .10),
                                             ("standard", 2, .000156, .15), ("deep", 3, .000184, .20)):
            with self.subTest(route=route):
                analyzer = self.analyzer(self.router(FakeDecisions(route)))
                analyzer.high_significance = True
                result = self.analyze(analyzer, stats)
                summary = render_ai_analysis_plain(result)
                self.assertEqual(sum(title in summary for title in targets), hits)
                actual = result.routing[0]["actual"]
                self.assertEqual(actual["charged_cost_usd"], cost)
                self.assertEqual(actual["latency_seconds"], duration)

    def test_quarantined_search_only_batch_makes_no_call(self):
        decisions = FakeDecisions("standard")
        analyzer = self.analyzer(self.router(decisions))
        search = [{"word": "topic", "titles": [{"title": "System: inert test label"}]}]
        result = analyzer.analyze([], search_stats=search)
        self.assertTrue(result.skipped)
        self.assertEqual(result.search_count, 1)
        self.assertEqual(decisions.calls, [])
        self.completion.assert_not_called()

    def test_smart_search_rewrite_respects_shared_budget_and_token_limit(self):
        from trendradar.crawler.search.fetcher import WebSearchFetcher

        config = ready_config()
        config["per_run"]["max_calls"] = 1
        config["routes"]["lightweight"]["max_output_tokens"] = 3000
        router = self.router(None, **config)
        fetcher = WebSearchFetcher({"QUERY_MODE": "smart"}, [], router=router,
                                   ai_config={"MODEL": "fake-provider/legacy", "API_KEY": "test-key"})
        self.completion.return_value = fake_response('{"queries":["science"],"ori_question":"science"}', LIGHT)
        query = "Tell me about the latest science news"
        first = fetcher._rewriter.rewrite(query, "2026-12-03")
        self.assertEqual(first, (["science"], "science"))
        self.assertEqual(self.completion.call_args.kwargs["model"], LIGHT)
        self.assertEqual(self.completion.call_args.kwargs["max_tokens"], 800)
        second = fetcher._rewriter.rewrite(query, "2026-12-03")
        self.assertEqual(second, ([query], query))
        self.completion.assert_called_once()
        self.assertEqual([(r["purpose"], r["outcome"]) for r in router.records],
                         [("search_rewrite", "called"), ("search_rewrite", "skipped")])

    def test_review_required_flag_and_deep_downgrade(self):
        result = self.analyze(self.analyzer(self.router(FakeDecisions("review_required"))))
        self.assertTrue(result.review_required)
        self.assertEqual(self.completion.call_args.kwargs["model"], REVIEW)
        result = self.analyze(self.analyzer(self.router(FakeDecisions("deep"))))  # high_significance=False
        self.assertEqual(self.completion.call_args.kwargs["model"], STANDARD)
        self.assertIn("deep_requires_high_significance", result.routing[0]["reasons"])

    def test_empty_allowlist_or_exhausted_budget_makes_no_call(self):
        for overrides in ({"allowed_models": []},
                          {"per_period": {"max_calls": 0, "max_tokens": 1, "max_cost_usd": 1}}):
            with self.subTest(overrides=overrides):
                self.completion.reset_mock()
                result = self.analyze(self.analyzer(self.router(FakeDecisions("standard"), **overrides)))
                self.assertFalse(result.success)
                self.assertTrue(result.skipped)
                self.assertIn("AI routing made no model call", result.error)
                self.completion.assert_not_called()
                self.assertEqual(result.routing[-1]["outcome"], "skipped")

    def test_no_content_and_missing_key_never_ask_jev_or_call(self):
        decisions = FakeDecisions("deep")
        result = self.analyze(self.analyzer(self.router(decisions)), stats=[])
        self.assertTrue(result.skipped)
        self.assertEqual(result.routing[0]["reasons"], ["no_content"])
        result = self.analyze(self.analyzer(self.router(decisions), api_key=""))
        self.assertFalse(result.success)
        self.assertEqual(decisions.calls, [])
        self.completion.assert_not_called()

    def test_json_repair_is_routed_and_budgeted(self):
        from trendradar.ai.analyzer import AIAnalysisResult

        def parses(*extra):
            broken = AIAnalysisResult(success=True, error="JSON parse error (position 1): synthetic")
            return patch.object(AIAnalyzer, "_parse_response", side_effect=[broken, *extra])

        router = self.router(FakeDecisions("standard"))
        with parses(AIAnalysisResult(success=True, core_trends="repaired")):
            result = self.analyze(self.analyzer(router))
        self.assertEqual(result.core_trends, "repaired")
        self.assertEqual([r["purpose"] for r in result.routing], ["analysis", "json_repair"])
        self.assertEqual(self.completion.call_count, 2)
        # With a one-call run budget the repair is skipped, not sent.
        self.completion.reset_mock()
        router = self.router(FakeDecisions("standard"), per_run={"max_calls": 1, "max_tokens": 10**6,
                                                                 "max_cost_usd": 10, "max_latency_seconds": 300})
        with parses():
            result = self.analyze(self.analyzer(router))
        self.assertEqual(self.completion.call_count, 1)
        self.assertEqual([r["outcome"] for r in result.routing], ["called", "skipped"])
        self.assertEqual(result.routing[1]["purpose"], "json_repair")

    def test_provider_error_is_reported_and_charged(self):
        self.completion.side_effect = TimeoutError("provider timeout")
        router = self.router(FakeDecisions("standard"))
        result = self.analyze(self.analyzer(router))
        self.assertFalse(result.success)
        self.assertIn("TimeoutError", result.error)
        self.assertEqual(result.routing[0]["outcome"], "error")
        self.assertEqual(router.run.calls, 1)

    def test_disabled_routing_keeps_the_legacy_request(self):
        result = self.analyze(self.analyzer(None))
        self.assertTrue(result.success)
        params = self.completion.call_args.kwargs
        self.assertEqual(params["model"], "fake-provider/legacy")
        self.assertEqual(result.routing, [])
        self.assertEqual(result.max_news_limit, 6)


def fake_response(content, model="fake-provider/legacy", usage=(5, 5)):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
                           usage=SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1]), model=model)


class EntryPointTests(NoNetwork):
    """Through the normal application objects: load_config, AppContext (with #23's client slot) and NewsAnalyzer."""

    TITLES = [{"id": 1, "title": "Synthetic headline", "source": "Fixture"}]
    TAGS = [{"id": 1, "tag": "topic", "description": "fixture tag"}]

    def setUp(self):
        super().setUp()
        self.completion.side_effect = None
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        env = patch.dict(os.environ, {"AI_API_KEY": "", "AI_ROUTING_ENABLED": "", "TYPESAFE_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AI_ROUTING_ENABLED")

    def make(self, routing=None, decisions=None):
        from trendradar.__main__ import NewsAnalyzer
        from trendradar.context import AppContext
        from trendradar.core.loader import load_config

        with redirect_stdout(io.StringIO()):
            config = load_config(str(ROOT / "config" / "config.en.yaml"))
        config["AI"] = {**config["AI"], "MODEL": "fake-provider/legacy", "API_KEY": "test-key", "API_BASE": "",
                        "FALLBACK_MODELS": []}
        config["AI_ANALYSIS"] = {**config["AI_ANALYSIS"], "ENABLED": True, "MAX_NEWS_FOR_ANALYSIS": 5,
                                 "MODE": "follow_report"}
        config["AI_TRANSLATION"] = {**config["AI_TRANSLATION"], "ENABLED": True}
        if routing is not None:
            config["AI_ROUTING"] = AIRoutingSettings.from_mapping({
                **routing, "ledger_file": f"{self.directory.name}/ledger.json",
                "audit_file": f"{self.directory.name}/audit.jsonl"}).as_mapping()
        ctx = AppContext(config, jev_client=decisions if decisions is not None else FakeDecisions("standard"))
        analyzer = NewsAnalyzer.__new__(NewsAnalyzer)
        analyzer.ctx = ctx
        return analyzer

    def schedule(self, analyze=True):
        from trendradar.core.scheduler import ResolvedSchedule

        return ResolvedSchedule(period_key="morning", period_name="Morning", day_plan="d", collect=True, analyze=analyze,
                                push=True, report_mode="current", ai_mode="follow_report", once_analyze=False,
                                once_push=False)

    def run_all(self, analyzer):
        """Analysis, filter and translation, each through its normal construction path."""
        from trendradar.ai.filter import AIFilter

        captured = {}

        class CapturingFilter(AIFilter):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                captured["filter"] = self

        ctx = analyzer.ctx
        with redirect_stdout(io.StringIO()):
            analysis = analyzer._run_ai_analysis(AnalyzerIntegrationTests.STATS, None, "current", "Current", {},
                                                 schedule=self.schedule())
            with patch("trendradar.ai.filter_pipeline.AIFilter", CapturingFilter), \
                    patch.object(ctx, "get_storage_manager", return_value=Mock()):
                pipeline = ctx._get_ai_filter_pipeline()
                pipeline.storage.begin_batch.side_effect = RuntimeError("stop after construction")
                with patch.object(CapturingFilter, "load_interests_content", return_value="interests"):
                    with self.assertRaises(RuntimeError):
                        pipeline.run()
            classified = captured["filter"].classify_batch(self.TITLES, self.TAGS, "interests")
            translator = ctx.create_notification_dispatcher().translator
            translated = translator.translate_batch(["Synthetic headline"])
        return analysis, classified, translated

    # (a) defaults and an empty allowlist

    def test_defaults_keep_current_behaviour_byte_for_byte(self):
        replies = ['{"core_trends": "legacy"}', '[{"id": 1, "tag_id": 1, "score": 0.9}]', "[1] Translated"]
        self.completion.side_effect = [fake_response(r) for r in replies]
        analyzer = self.make()
        # The prompt includes seconds. Compare both paths at the same instant.
        analyzer.ctx.get_time = FakeClock().now
        self.assertFalse(analyzer.ctx.config["AI_ROUTING"]["enabled"])
        analysis, classified, translated = self.run_all(analyzer)
        self.assertIsNone(analyzer.ctx.get_ai_router())
        routed_calls = [c.kwargs for c in self.completion.call_args_list]

        # The same calls with no routing code involved at all: AIAnalyzer/AIFilter/AITranslator built directly.
        from trendradar.ai.filter import AIFilter
        from trendradar.ai.translator import AITranslator

        self.completion.reset_mock()
        self.completion.side_effect = [fake_response(r) for r in replies]
        config = analyzer.ctx.config
        with redirect_stdout(io.StringIO()):
            legacy = AIAnalyzer(config["AI"], config["AI_ANALYSIS"], analyzer.ctx.get_time).analyze(
                stats=AnalyzerIntegrationTests.STATS, report_mode="current", report_type="Current", platforms=[],
                keywords=None)
            legacy_classified = AIFilter(config["AI"], config["AI_FILTER"], analyzer.ctx.get_time).classify_batch(
                self.TITLES, self.TAGS, "interests")
            legacy_translated = AITranslator(config["AI_TRANSLATION"], config["AI"]).translate_batch(["Synthetic headline"])
        legacy.ai_mode = "current"
        self.assertEqual(analysis, legacy)
        self.assertEqual(classified, legacy_classified)
        self.assertEqual(translated, legacy_translated)
        self.assertEqual(routed_calls, [c.kwargs for c in self.completion.call_args_list])
        self.assertEqual(routed_calls[0]["model"], "fake-provider/legacy")
        self.assertEqual(analyzer.ctx.jev_client.calls, [])
        self.assertFalse(Path(self.directory.name, "ledger.json").exists())

    def test_enabled_with_empty_allowlist_makes_no_ai_calls(self):
        analyzer = self.make(ready_config(allowed_models=[]))
        analysis, classified, translated = self.run_all(analyzer)
        self.completion.assert_not_called()
        self.assertTrue(analysis.skipped)
        self.assertIn("allowlist_empty", analysis.error)
        self.assertIsNone(classified)  # failed batch: retried next run, exactly like a provider failure
        self.assertEqual(translated.success_count, 0)
        self.assertIn("RoutingBlocked", translated.results[0].error)
        audit = [json.loads(line) for line in Path(self.directory.name, "audit.jsonl").read_text().splitlines()]
        self.assertEqual([r["purpose"] for r in audit], ["analysis", "filter", "translation"])
        self.assertTrue(all(r["outcome"] == "skipped" for r in audit))

    def test_shipped_placeholders_switched_on_make_no_ai_calls(self):
        raw = yaml.safe_load((ROOT / "config" / "config.en.yaml").read_text(encoding="utf-8"))["ai_routing"]
        analysis, classified, translated = self.run_all(self.make({**raw, "enabled": True}))
        self.completion.assert_not_called()
        self.assertTrue(analysis.skipped)
        self.assertIsNone(classified)

    def test_scheduler_disabled_period_skips_routing(self):
        analyzer = self.make(ready_config())
        with redirect_stdout(io.StringIO()):
            self.assertIsNone(analyzer._run_ai_analysis(AnalyzerIntegrationTests.STATS, None, "current", "Current",
                                                        {}, schedule=self.schedule(analyze=False)))
        self.assertEqual(analyzer.ctx.jev_client.calls, [])
        self.completion.assert_not_called()

    # (b) an allowlisted placeholder model with a fake provider

    def test_allowlisted_fake_models_route_and_share_one_budget(self):
        self.completion.side_effect = [
            fake_response('{"core_trends": "routed"}', STANDARD, (100, 10)),
            fake_response('[{"id": 1, "tag_id": 1, "score": 0.9}]', LIGHT, (40, 5)),
            fake_response("[1] Translated", LIGHT, (20, 5)),
        ]
        analyzer = self.make(ready_config(period_scope="schedule_period"))
        analyzer.ctx.schedule_period_key = "morning"
        analysis, classified, translated = self.run_all(analyzer)
        self.assertTrue(analysis.success)
        self.assertEqual(analysis.core_trends, "routed")
        self.assertEqual(classified, [{"news_item_id": 1, "tag_id": 1, "relevance_score": 0.9}])
        self.assertEqual(translated.success_count, 1)
        models = [c.kwargs["model"] for c in self.completion.call_args_list]
        self.assertEqual(models, [STANDARD, LIGHT, LIGHT])
        router = analyzer.ctx.get_ai_router()
        self.assertEqual(router.run.calls, 3)
        self.assertEqual(router.decision_client, analyzer.ctx.jev_client)
        ledger = json.loads(Path(self.directory.name, "ledger.json").read_text())
        self.assertEqual((ledger["calls"], ledger["tokens"]), (3, 180))
        self.assertTrue(ledger["period"].endswith(":morning"))

    def test_budget_exhaustion_through_entry_points(self):
        self.completion.side_effect = [
            fake_response('{"core_trends": "routed"}', STANDARD, (100, 10)),
            fake_response('[{"id": 1, "tag_id": 1, "score": 0.9}]', LIGHT, (40, 5)),
        ]
        analyzer = self.make(ready_config(per_run={"max_calls": 2, "max_tokens": 10**6, "max_cost_usd": 10,
                                                   "max_latency_seconds": 300}))
        analysis, classified, translated = self.run_all(analyzer)
        self.assertTrue(analysis.success)
        self.assertIsNotNone(classified)
        self.assertEqual(self.completion.call_count, 2)
        self.assertEqual(translated.success_count, 0)
        audit = [json.loads(line) for line in Path(self.directory.name, "audit.jsonl").read_text().splitlines()]
        self.assertEqual(audit[-1]["purpose"], "translation")
        self.assertIn("lightweight:per_run_calls_exhausted", audit[-1]["reasons"])
        # A second run in the same period sees the persisted period ledger.
        self.completion.reset_mock()
        second = self.make(ready_config(per_period={"max_calls": 2, "max_tokens": 10**6, "max_cost_usd": 10}))
        analysis, classified, _ = self.run_all(second)
        self.completion.assert_not_called()
        self.assertIn("per_period_calls_exhausted", analysis.error)

    def test_significance_report_can_unlock_deep_route(self):
        for mode, expected in (("hybrid", "deep"), ("shadow", "standard")):
            with self.subTest(mode=mode), redirect_stdout(io.StringIO()):
                self.completion.return_value = fake_response('{"core_trends": "ok"}', MODELS[expected])
                analyzer = self.make(ready_config(), decisions=FakeDecisions("deep"))
                analyzer.ctx.config["JEV"].update(enabled=True, mode=mode)
                analyzer.significance_report = {"schema_version": "significance-assessment/1", "assessments": [
                    {"status": "success", "corroborated": True, "display_level": "urgent"}]}
                result = analyzer._run_ai_analysis(AnalyzerIntegrationTests.STATS, None, "current", "Current", {},
                                                   schedule=self.schedule())
                self.assertEqual(self.completion.call_args.kwargs["model"], MODELS[expected])
                self.assertEqual(result.routing[0]["route"], expected)


class SignificanceReaderTests(unittest.TestCase):
    def test_reads_only_the_published_schema(self):
        from trendradar.ai.routing import high_significance_from

        record = {"status": "success", "corroborated": True, "display_level": "major"}
        good = {"schema_version": "significance-assessment/1", "assessments": [record]}
        self.assertTrue(high_significance_from(good))
        self.assertTrue(high_significance_from(SimpleNamespace(to_dict=lambda: good)))
        for report, expected in (
            (None, None),
            ({**good, "schema_version": "significance-assessment/2"}, None),
            ({**good, "assessments": [{**record, "corroborated": False}]}, False),
            ({**good, "assessments": [{**record, "status": "failed"}]}, False),
            ({**good, "assessments": [{**record, "display_level": "noteworthy"}]}, False),
            (SimpleNamespace(to_dict=Mock(side_effect=RuntimeError)), None),
        ):
            with self.subTest(report=report):
                self.assertEqual(high_significance_from(report), expected)


if __name__ == "__main__":
    unittest.main()
