import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import yaml
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from importlib.util import find_spec
from unittest.mock import Mock, patch

from trendradar.ai import _jev_sdk
from trendradar.ai.jev_client import (
    ChoiceQuestion, DecisionStatus as Status, JevClient, NoulQuestion, ProcessTransport, ScoreQuestion,
)
from trendradar.context import AppContext
from trendradar.core.jev_config import JevSettings, diagnosis

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = JevSettings(enabled=True, mode="hybrid", max_retries=0)
QUESTIONS = {
    "category": ChoiceQuestion("Choose a source", {"news": None, "unknown": None}, abstain_label="unknown"),
    "priority": ScoreQuestion("Review priority", ("low", "high")),
    "original": NoulQuestion("Is this primary reporting?"),
}
ANSWERS = {
    "category": {"kind": "choice", "value": "news", "confidence": .8, "probabilities": {"news": .8, "unknown": .2}},
    "priority": {"kind": "score", "value": .75, "confidence": .9, "legend": {"0": "low", "1": "high"}, "probabilities": {"0": .25, "1": .75}},
    "original": {"kind": "noul", "value": .66},
}


def decide(client, **kwargs):
    return client.decide(state={"title": "private article body canary"}, questions=QUESTIONS, **kwargs)


def client_for(reply, **settings):
    transport = Mock()
    transport.request.return_value = reply
    return JevClient(replace(SETTINGS, **settings), transport=transport, key_available=lambda: True)


class JevTests(unittest.TestCase):
    def test_valid_answers_and_explicit_abstention(self):
        client = client_for({"status": "success", "answers": ANSWERS})
        result = decide(client)
        self.assertEqual((result.status, result.action), (Status.SUCCESS, "apply"))
        self.assertEqual(result.answers["priority"].value, .75)
        self.assertEqual(result.answers["priority"].legend, {"0": "low", "1": "high"})
        self.assertEqual(result.answers["category"].probabilities["news"], .8)
        self.assertEqual(result.answers["original"].value, .66)
        self.assertIsNone(result.answers["original"].confidence)
        answers = {**ANSWERS, "category": {**ANSWERS["category"], "value": "unknown"}}
        result = decide(client_for({"status": "success", "answers": answers}))
        self.assertEqual((result.status, result.action), (Status.ABSTAIN, "abstain"))
        shadow = decide(client_for({"status": "success", "answers": ANSWERS}, mode="shadow"))
        self.assertEqual((shadow.status, shadow.action), (Status.SUCCESS, "fallback"))
        self.assertEqual(shadow.answers, decide(client).answers)

    def test_unknown_labels_missing_answers_invalid_scores_and_probabilities(self):
        for changes in (
            {"category": {**ANSWERS["category"], "value": "untrusted label"}},
            {"priority": {**ANSWERS["priority"], "value": 1.1}},
            {"priority": {**ANSWERS["priority"], "confidence": float("nan")}},
            {"priority": {**ANSWERS["priority"], "probabilities": {"0": 1}}},
            {"original": {"kind": "noul", "value": True}},
            {"original": {"kind": "choice", "value": "news"}},
        ):
            with self.subTest(changes=changes):
                result = decide(client_for({"status": "success", "answers": {**ANSWERS, **changes}}))
                self.assertEqual((result.status, result.answers), (Status.INVALID_RESPONSE, {}))
        self.assertEqual(decide(client_for({"status": "success", "answers": {}})).status, Status.INVALID_RESPONSE)

    def test_disabled_missing_key_and_unavailable_sdk_always_preserve_baseline(self):
        transport = Mock()
        key = Mock(return_value=False)
        for settings in [JevSettings(), replace(SETTINGS, enabled=False), replace(SETTINGS, mode="off")]:
            client = JevClient(settings, transport=transport, key_available=key)
            self.assertEqual(decide(client, failure_policy="abstain").status, Status.DISABLED)
        key.assert_not_called()
        missing = decide(JevClient(SETTINGS, transport=transport, key_available=key), failure_policy="abstain")
        self.assertEqual((missing.status, missing.action), (Status.MISSING_KEY, "fallback"))
        transport.request.assert_not_called()
        with patch("trendradar.ai.jev_client.sdk_installed", return_value=False):
            unavailable = decide(JevClient(SETTINGS, key_available=lambda: True), failure_policy="abstain")
            self.assertEqual((unavailable.status, unavailable.action), (Status.SDK_UNAVAILABLE, "fallback"))

    def test_retry_budget_exhaustion_and_feature_failure_policy(self):
        client = client_for({"status": "quota", "retryable": True}, request_budget=2, max_retries=2)
        result = decide(client, failure_policy="abstain")
        self.assertEqual((result.status, result.action, client.metrics()["requests"]), (Status.QUOTA, "abstain", 2))
        self.assertEqual(decide(client).status, Status.BUDGET_EXHAUSTED)
        client = client_for({"status": "timeout", "retryable": True}, max_retries=1)
        self.assertEqual((decide(client).status, client.metrics()["requests"]), (Status.TIMEOUT, 2))
        client = client_for({"status": "api_error"}, max_retries=3)
        self.assertEqual((decide(client).status, client.metrics()["requests"]), (Status.API_ERROR, 1))
        transport = Mock()
        transport.request.side_effect = TimeoutError("untrusted response")
        interrupted = JevClient(SETTINGS, transport=transport, key_available=lambda: True)
        self.assertEqual(decide(interrupted).status, Status.TIMEOUT)

    def test_circuit_opens_then_recovers_and_bounds_concurrency(self):
        client = client_for({"status": "api_error"}, circuit_failures=1, circuit_cooldown_seconds=.04)
        self.assertEqual(decide(client).status, Status.API_ERROR)
        self.assertEqual(decide(client).status, Status.CIRCUIT_OPEN)
        time.sleep(.06)
        client._transport.request.return_value = {"status": "success", "answers": ANSWERS}
        self.assertEqual(decide(client).status, Status.SUCCESS)
        self.assertEqual(decide(client).status, Status.SUCCESS)
        hold, entered, released = threading.Event(), threading.Event(), threading.Event()
        def stuck(*_):
            entered.set()
            hold.wait(2)
            released.set()
            return {"status": "success", "answers": ANSWERS}
        transport = Mock()
        transport.request.side_effect = stuck
        client = JevClient(replace(SETTINGS, timeout_seconds=.1, max_concurrency=1), transport=transport, key_available=lambda: True)
        try:
            start = time.monotonic()
            self.assertEqual(decide(client).status, Status.TIMEOUT)
            self.assertLess(time.monotonic() - start, .8)
            self.assertTrue(entered.is_set())
            self.assertEqual(decide(client).status, Status.BACKPRESSURE)
        finally:
            hold.set()
            self.assertTrue(released.wait(1))

    def test_subprocess_with_stalled_stream_is_killed_at_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            script, pid = Path(tmp) / "worker.py", Path(tmp) / "pid"
            script.write_text("import os,time\nfrom pathlib import Path\n"
                              f"Path({str(pid)!r}).write_text(str(os.getpid()))\n"
                              "time.sleep(30)\n")
            status = ProcessTransport(script).request({}, .4)
            self.assertEqual(status, {"status": "timeout"})
            self.assertTrue(pid.exists())
            if os.name == "posix":
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid.read_text()), 0)

    def test_invalid_input_and_errors_never_return_or_log_payloads(self):
        fake = Mock()
        fake.request.side_effect = RuntimeError("private article body canary / secret-token-canary")
        client = JevClient(SETTINGS, transport=fake, key_available=lambda: True)
        stream = io.StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            result = decide(client)
        self.assertEqual(result.status, Status.API_ERROR)
        self.assertNotIn("canary", stream.getvalue() + repr(result) + repr(client.metrics()))
        invalid = client.decide(state={"a": float("inf")}, questions=QUESTIONS)
        self.assertEqual(invalid.status, Status.INVALID_REQUEST)
        self.assertEqual(client.metrics()["requests"], 1)
        with self.assertRaises(ValueError):
            JevSettings.from_mapping({"api_key": "secret-token-canary"})
        for settings in ({"enabled": 1}, {"mode": "on"}, {"max_concurrency": 0}, {"timeout_seconds": float("inf")},
                         {"request_budget": -1}, {"max_retries": 7}, {"failure_policy": "unknown"}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                JevSettings.from_mapping(settings)

    def test_context_injection_and_no_network_diagnostics(self):
        fake = Mock()
        ctx = AppContext({}, jev_client=fake)
        self.assertIs(ctx.jev_client, fake)
        ctx = AppContext({})
        self.assertIs(ctx.jev_client, ctx.jev_client)
        with patch.dict(os.environ, {"TYPESAFE_API_KEY": "secret-token-canary"}):
            self.assertEqual(diagnosis(JevSettings())[0], "pass")
            self.assertNotIn("canary", repr(diagnosis(SETTINGS)))

    def test_doctor_status_and_report_expose_presence_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = root / "config"
            cfg.mkdir()
            for name in ("timeline.yaml", "frequency_words.txt"):
                shutil.copyfile(ROOT / "config" / name, cfg / name)
            path = cfg / "config.yaml"
            path.write_text(yaml.safe_dump({
                "schedule": {"enabled": False}, "storage": {"backend": "local"},
                "ai_analysis": {"enabled": False}, "ai_translation": {"enabled": False},
                "jev": {"enabled": True, "mode": "shadow"},
            }))
            token = "test-only-settings-canary"
            env = {"PATH": os.defpath, "CONFIG_PATH": str(path), "PYTHONPATH": str(ROOT),
                   "LITELLM_LOCAL_MODEL_COST_MAP": "True", "PYTHONDONTWRITEBYTECODE": "1", "TYPESAFE_API_KEY": token}
            for command in ("--show-schedule", "--doctor"):
                result = subprocess.run([sys.executable, "-m", "trendradar", command], cwd=root, env=env,
                                        capture_output=True, text=True, timeout=30, check=True)
                self.assertIn("mode=shadow", result.stdout)
                self.assertIn("TYPESAFE_API_KEY set", result.stdout)
                self.assertNotIn(token, result.stdout + result.stderr)
            report = (root / "output/meta/doctor_report.json").read_text()
            self.assertIn("Jev decisions", report)
            self.assertNotIn(token, report)

    def test_worker_debug_output_and_provider_error_text_are_private(self):
        # Quota is the positive control: a crashed or unparsable worker yields api_error, never quota.
        for status in ("api_error", "quota"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temp:
                script, marker = Path(temp) / "fault.py", Path(temp) / "ran"
                script.write_text(
                    "import json,sys\n"
                    "payload = json.load(sys.stdin)\n"
                    "print('private-article-secret', file=sys.stderr)\n"
                    f"open({str(marker)!r}, 'w').write(payload['state']['title'])\n"
                    f"print(json.dumps({{'status': {status!r}, 'message': 'private-article-secret'}}))\n")
                compile(script.read_text(), str(script), "exec")
                client = JevClient(SETTINGS, transport=ProcessTransport(script), key_available=lambda: True)
                output = io.StringIO()
                # Capture file descriptors too, since the worker would write to inherited fds, not sys.stderr.
                with tempfile.TemporaryFile("w+") as sink:
                    saved = [os.dup(1), os.dup(2)]
                    try:
                        sys.stdout.flush(), sys.stderr.flush()
                        os.dup2(sink.fileno(), 1), os.dup2(sink.fileno(), 2)
                        with (self.assertNoLogs("trendradar.ai.jev_client", level="DEBUG"),
                              redirect_stdout(output), redirect_stderr(output)):
                            result = decide(client)
                    finally:
                        os.dup2(saved[0], 1), os.dup2(saved[1], 2)
                        os.close(saved[0]), os.close(saved[1])
                    sink.seek(0)
                    output.write(sink.read())
                self.assertEqual(marker.read_text(), "private article body canary")
                self.assertEqual(result.status, Status(status))
                self.assertNotIn("private-article-secret", output.getvalue() + repr(result) + repr(client.metrics()))

    @unittest.skipUnless(find_spec("typesafe_sdk"), "install the jev extra for the official SDK wire contract")
    def test_official_sdk_choice_score_noul_over_fake_http(self):
        import httpx2
        import typesafe_sdk as sdk
        captured = []
        raw_answers = {
            "category": {"type": "choice", "choice": "news", "confidence": .8, "probabilities": {"news": .8, "unknown": .2}},
            "priority": {"type": "score", "score": .75, "confidence": .9, "legend": {"0": "low", "1": "high"}, "probabilities": {"0": .25, "1": .75}},
            "original": {"type": "noul", "noul": .66},
        }
        def fake_http(request):
            captured.append(json.loads(request.content))
            return httpx2.Response(200, json={"model": "jev-latest", "answers": raw_answers,
                                              "usage": {"input_tokens": 3, "output_tokens": 1}})
        original = sdk.TypeSafeClient
        def create(**kwargs):
            self.assertEqual(kwargs["retry"].max_retries, 0)
            return original(api_key="test-token", transport=httpx2.MockTransport(fake_http), **kwargs)
        transport = Mock()
        transport.request.side_effect = lambda payload, timeout: _jev_sdk.system_one(sdk, payload)
        with patch.object(sdk, "TypeSafeClient", create):
            result = decide(JevClient(SETTINGS, transport=transport, key_available=lambda: True))
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(len(captured), 1)
        self.assertEqual({q["type"] for q in captured[0]["questions"].values()}, {"choice", "score", "noul"})
