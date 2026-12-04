"""Run-scoped, injectable decisions. Features apply results only when action is 'apply'."""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Literal, Protocol

from trendradar.core.jev_config import FailurePolicy, JevSettings, SDK_VERSION, sdk_installed


class DecisionStatus(StrEnum):
    SUCCESS = "success"
    ABSTAIN = "abstain"
    DISABLED = "disabled"
    MISSING_KEY = "missing_key"
    SDK_UNAVAILABLE = "sdk_unavailable"
    INVALID_REQUEST = "invalid_request"
    INVALID_RESPONSE = "invalid_response"
    QUOTA = "quota"
    TIMEOUT = "timeout"
    API_ERROR = "api_error"
    BUDGET_EXHAUSTED = "budget_exhausted"
    BACKPRESSURE = "backpressure"
    CIRCUIT_OPEN = "circuit_open"


@dataclass(frozen=True)
class ChoiceQuestion:
    instructions: str
    criteria: Mapping[str, str | None]
    abstain_label: str | None = None


@dataclass(frozen=True)
class ScoreQuestion:
    instructions: str
    criteria: Sequence[str]


@dataclass(frozen=True)
class NoulQuestion:
    instructions: str


Question = ChoiceQuestion | ScoreQuestion | NoulQuestion


@dataclass(frozen=True)
class DecisionAnswer:
    kind: Literal["choice", "score", "noul"]
    value: str | float
    confidence: float | None = None
    probabilities: Mapping[str, float] = field(default_factory=dict)
    legend: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DecisionResult:
    status: DecisionStatus
    action: Literal["apply", "fallback", "abstain"]
    answers: Mapping[str, DecisionAnswer] = field(default_factory=dict)


class DecisionClient(Protocol):
    def decide(self, *, state: Mapping[str, Any], questions: Mapping[str, Question],
               failure_policy: FailurePolicy | None = None) -> DecisionResult: ...


class SDKTransport(Protocol):
    def request(self, payload: dict, timeout: float) -> dict: ...


class ProcessTransport:
    """Kill and reap the SDK process at the deadline, including a stalled response stream."""

    def __init__(self, worker: Path | None = None):
        self.worker = worker or Path(__file__).with_name("_jev_sdk.py")

    def request(self, payload: dict, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        body = json.dumps(payload, allow_nan=False).encode()
        env = {key: os.environ[key] for key in (
            "TYPESAFE_API_KEY", "PATH", "SYSTEMROOT", "WINDIR", "LANG", "SSL_CERT_FILE",
            "SSL_CERT_DIR", "HTTPS_PROXY", "NO_PROXY",
        ) if key in os.environ}
        with subprocess.Popen([sys.executable, "-I", str(self.worker)], env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                output, _ = child.communicate(body, timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                return {"status": "timeout"}
        if child.returncode or not output:
            return {"status": "api_error"}
        try:
            return json.loads(output)
        except (ValueError, UnicodeDecodeError):
            return {"status": "invalid_response"}


def _question(spec: Question) -> dict:
    if not isinstance(spec.instructions, str) or not spec.instructions.strip():
        raise ValueError
    if isinstance(spec, ChoiceQuestion):
        criteria = dict(spec.criteria)
        if (not criteria or any(not isinstance(k, str) or not k or v is not None and not isinstance(v, str)
                                for k, v in criteria.items())
                or spec.abstain_label is not None and spec.abstain_label not in criteria):
            raise ValueError
        return {"kind": "choice", "instructions": spec.instructions, "criteria": criteria}
    if isinstance(spec, ScoreQuestion):
        if isinstance(spec.criteria, str) or not spec.criteria or not all(isinstance(c, str) and c for c in spec.criteria):
            raise ValueError
        return {"kind": "score", "instructions": spec.instructions, "criteria": list(spec.criteria)}
    if isinstance(spec, NoulQuestion):
        return {"kind": "noul", "instructions": spec.instructions}
    raise ValueError


def _number(value: Any, high: float = 1.) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= high:
        raise ValueError
    return float(value)


def _answers(raw: Mapping, specs: Mapping, abstentions: Mapping) -> tuple[DecisionStatus, dict]:
    if not isinstance(raw, Mapping) or set(raw) != set(specs):
        raise ValueError
    parsed = {}
    abstained = False
    for name, spec in specs.items():
        answer = raw[name]
        kind = spec["kind"]
        if not isinstance(answer, Mapping) or answer["kind"] != kind:
            raise ValueError
        value = answer["value"]
        if kind == "noul":
            parsed[name] = DecisionAnswer(kind, _number(value))
            continue
        legend = {}
        if kind == "choice":
            labels = set(spec["criteria"])
            if not isinstance(value, str) or value not in labels:
                raise ValueError
            abstained |= value == abstentions.get(name)
        else:
            legend = {str(i): description for i, description in enumerate(spec["criteria"])}
            if answer["legend"] != legend:
                raise ValueError
            labels = set(legend)
            value = _number(value, len(labels) - 1)
        probabilities = answer["probabilities"]
        if not isinstance(probabilities, Mapping) or set(probabilities) != labels:
            raise ValueError
        parsed[name] = DecisionAnswer(kind, value, _number(answer["confidence"]),
                                      {label: _number(p) for label, p in probabilities.items()}, legend)
    return (DecisionStatus.ABSTAIN if abstained else DecisionStatus.SUCCESS), parsed


class JevClient:
    def __init__(self, settings: JevSettings, *, transport: SDKTransport | None = None,
                 key_available: Callable[[], bool] | None = None, metrics: Any = None):
        self.settings = settings
        # Local collector (trendradar.ai.jev_metrics). By default it comes from TRENDRADAR_JEV_METRICS,
        # which is unset, so nothing is recorded. A disabled collector is dropped entirely.
        if metrics is None:
            from trendradar.ai.jev_metrics import from_env
            metrics = from_env()
        self._metrics = metrics if getattr(metrics, "enabled", False) else None
        self._transport = transport if transport is not None else ProcessTransport()
        self._injected = transport is not None
        self._key_available = key_available or (lambda: bool(os.environ.get("TYPESAFE_API_KEY", "").strip()))
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(settings.max_concurrency)
        self._counts = Counter()
        self._attempts = 0
        self._retries = 0
        self._failures = 0
        self._open_until = 0.0
        self._probing = False

    @property
    def metrics_collector(self):
        """The enabled local collector, or the shared no-op collector."""
        if self._metrics is not None:
            return self._metrics
        from trendradar.ai.jev_metrics import NULL_METRICS
        return NULL_METRICS

    def metrics(self) -> dict:
        with self._lock:
            return {"requests": self._attempts, "retries": self._retries, "remaining": self.settings.request_budget - self._attempts,
                    "outcomes": dict(self._counts)}

    def _result(self, status, policy, answers=None, *, completed=False, probe=False) -> DecisionResult:
        with self._lock:
            self._counts[status.value] += 1
            if completed and (not self._open_until or probe):
                if status in (DecisionStatus.QUOTA, DecisionStatus.TIMEOUT, DecisionStatus.API_ERROR, DecisionStatus.INVALID_RESPONSE):
                    self._failures += 1
                    if self._failures >= self.settings.circuit_failures:
                        self._open_until = time.monotonic() + self.settings.circuit_cooldown_seconds
                elif status in (DecisionStatus.SUCCESS, DecisionStatus.ABSTAIN):
                    self._failures = 0
                    self._open_until = 0.0
                if probe:
                    self._probing = False
        action = "fallback"
        if self.settings.mode == "hybrid":
            if status == DecisionStatus.SUCCESS:
                action = "apply"
            elif status == DecisionStatus.ABSTAIN or (policy == "abstain" and status not in (
                    DecisionStatus.DISABLED, DecisionStatus.MISSING_KEY, DecisionStatus.SDK_UNAVAILABLE)):
                action = "abstain"
        return DecisionResult(status, action, answers or {})

    def decide(self, *, state: Mapping[str, Any], questions: Mapping[str, Question],
               failure_policy: FailurePolicy | None = None) -> DecisionResult:
        if self._metrics is None:
            return self._decide(state, questions, failure_policy)
        start = time.perf_counter()
        try:
            result = self._decide(state, questions, failure_policy)
        except Exception:
            self._metrics.record_decision("exception", None, time.perf_counter() - start)
            raise
        self._metrics.record_decision(result.status, result.action, time.perf_counter() - start)
        with self._lock:
            used = self._attempts
        self._metrics.record_budget(used, self.settings.request_budget)
        return result

    def _decide(self, state: Mapping[str, Any], questions: Mapping[str, Question],
                failure_policy: FailurePolicy | None) -> DecisionResult:
        policy = self.settings.failure_policy if failure_policy is None else failure_policy
        if policy not in ("fallback", "abstain"):
            raise ValueError("failure_policy must be fallback or abstain")
        if not self.settings.active:
            return self._result(DecisionStatus.DISABLED, policy)
        if not self._key_available():
            return self._result(DecisionStatus.MISSING_KEY, policy)
        if not self._injected and not sdk_installed():
            return self._result(DecisionStatus.SDK_UNAVAILABLE, policy)
        try:
            if not isinstance(state, Mapping) or not isinstance(questions, Mapping) or not 1 <= len(questions) <= 32:
                raise ValueError
            if any(not isinstance(name, str) or not name or len(name) > 128 for name in questions):
                raise ValueError
            specs = {name: _question(q) for name, q in questions.items()}
            abstentions = {name: q.abstain_label for name, q in questions.items() if isinstance(q, ChoiceQuestion)}
            payload = {"state": dict(state), "questions": specs, "model": self.settings.model, "sdk_version": SDK_VERSION}
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
            if len(encoded) > 65536:
                raise ValueError
            payload = json.loads(encoded)  # Snapshot mutable caller input before handing it to the worker.
        except (AttributeError, KeyError, ValueError, TypeError, RecursionError, OverflowError):
            return self._result(DecisionStatus.INVALID_REQUEST, policy)

        with self._lock:
            now = time.monotonic()
            probe = bool(self._open_until)
            if self._open_until > now or self._probing:
                rejected = DecisionStatus.CIRCUIT_OPEN
            elif self._attempts >= self.settings.request_budget:
                rejected = DecisionStatus.BUDGET_EXHAUSTED
            elif not self._slots.acquire(blocking=False):
                rejected = DecisionStatus.BACKPRESSURE
            else:
                rejected = None
                self._probing = probe
        if rejected:
            return self._result(rejected, policy)

        deadline = now + self.settings.timeout_seconds
        done = threading.Event()
        outcome = []

        def perform():
            try:
                outcome.append(self._request(payload, abstentions, deadline))
            except Exception:
                outcome.append((DecisionStatus.API_ERROR, {}))
            finally:
                self._slots.release()
                done.set()

        try:
            threading.Thread(target=perform, name="jev-request", daemon=True).start()
        except RuntimeError:
            self._slots.release()
            return self._result(DecisionStatus.API_ERROR, policy, completed=True, probe=probe)
        if done.wait(max(0, deadline - time.monotonic())):
            status, answers = outcome[0]
        else:
            # A hung injected transport keeps its slot. A real SDK process is killed and reaped.
            status, answers = DecisionStatus.TIMEOUT, {}
        return self._result(status, policy, answers, completed=True, probe=probe)

    def _request(self, payload: dict, abstentions: dict, deadline: float) -> tuple[DecisionStatus, dict]:
        last = DecisionStatus.BUDGET_EXHAUSTED
        for retry in range(self.settings.max_retries + 1):
            left = deadline - time.monotonic()
            if left <= 0:
                return DecisionStatus.TIMEOUT, {}
            with self._lock:
                if self._attempts >= self.settings.request_budget:
                    return last, {}
                self._attempts += 1
                if retry:
                    self._retries += 1
            payload["timeout"] = left
            try:
                reply = self._transport.request(payload, left)
            except TimeoutError:
                reply = {"status": "timeout", "retryable": True}
            except ConnectionError:
                reply = {"status": "api_error", "retryable": True}
            if time.monotonic() >= deadline:
                return DecisionStatus.TIMEOUT, {}
            try:
                status = DecisionStatus(reply["status"])
                if status == DecisionStatus.SUCCESS:
                    return _answers(reply["answers"], payload["questions"], abstentions)
                if status not in (DecisionStatus.TIMEOUT, DecisionStatus.QUOTA, DecisionStatus.API_ERROR,
                                  DecisionStatus.INVALID_RESPONSE, DecisionStatus.SDK_UNAVAILABLE):
                    raise ValueError
                delay = max(0.2 * 2 ** retry, float(reply.get("retry_after", 0)))
            except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
                return DecisionStatus.INVALID_RESPONSE, {}
            last = status
            if retry == self.settings.max_retries or not reply.get("retryable") or delay >= deadline - time.monotonic():
                break
            with self._lock:
                if self._attempts >= self.settings.request_budget:
                    break
            time.sleep(delay)
        return last, {}
