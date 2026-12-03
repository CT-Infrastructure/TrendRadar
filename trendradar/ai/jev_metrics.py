"""Local, opt-in operational metrics for Jev decisions.

Nothing here sends data anywhere. Metrics are off by default: ``from_env`` returns
``NULL_METRICS`` unless ``TRENDRADAR_JEV_METRICS`` is truthy, and ``instrument``
returns the client unchanged when metrics are off, so the default path costs nothing.
When enabled, counters live in process memory and can be written to a local JSON
file (``TRENDRADAR_JEV_METRICS_FILE``). Snapshots hold counts, status labels and
timings only: no headlines, answers, prompts or credentials.

This module depends on nothing else in the Jev integration. ``MeteredDecisionClient``
wraps any object with the ``decide(*, state, questions, failure_policy=None)``
interface and reads ``status`` and ``action`` from its result.
"""

from collections import Counter, deque
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, Mapping

ENV_ENABLE = "TRENDRADAR_JEV_METRICS"
ENV_FILE = "TRENDRADAR_JEV_METRICS_FILE"
SCHEMA_VERSION = 1
LATENCY_SAMPLE_SIZE = 1024

# Mirrors trendradar.ai.jev_client.DecisionStatus. Unknown labels count as "other"
# so a misbehaving caller cannot grow the snapshot without bound.
KNOWN_STATUSES = frozenset({
    "success", "abstain", "disabled", "missing_key", "sdk_unavailable", "invalid_request",
    "invalid_response", "quota", "timeout", "api_error", "budget_exhausted", "backpressure",
    "circuit_open", "exception",
})
KNOWN_ACTIONS = frozenset({"apply", "fallback", "abstain"})
# The service answered with a usable decision.
ANSWERED_STATUSES = frozenset({"success", "abstain"})
# Jev was not reachable or not allowed to run. Each one falls back to the baseline.
UNAVAILABLE_STATUSES = frozenset({
    "disabled", "missing_key", "sdk_unavailable", "quota", "timeout", "api_error",
    "budget_exhausted", "backpressure", "circuit_open", "exception",
})
PARSE_ERROR_STATUSES = frozenset({"invalid_response"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _label(value: Any, known: frozenset) -> str:
    text = str(getattr(value, "value", value))
    return text if text in known else "other"


def _nearest_rank(sorted_values: list[float], fraction: float) -> float | None:
    if not sorted_values:
        return None
    rank = max(1, math.ceil(fraction * len(sorted_values)))
    return sorted_values[rank - 1]


class NullJevMetrics:
    """Disabled metrics. Every method is a no-op."""

    enabled = False

    def record_decision(self, status: Any, action: Any = None, latency_seconds: float | None = None) -> None:
        pass

    def record_cache(self, hit: bool) -> None:
        pass

    def record_budget(self, used: int, limit: int) -> None:
        pass

    def record_agreement(self, agrees: bool) -> None:
        pass

    @contextmanager
    def timer(self) -> Iterator[dict]:
        yield {}

    def snapshot(self) -> dict:
        return {"schema_version": SCHEMA_VERSION, "enabled": False}

    def write_json(self, path: str | os.PathLike) -> None:
        pass


NULL_METRICS = NullJevMetrics()


class JevMetrics:
    """Thread-safe counters and a bounded latency sample for one run."""

    enabled = True

    def __init__(self, *, sample_size: int = LATENCY_SAMPLE_SIZE):
        if type(sample_size) is not int or sample_size < 1:
            raise ValueError("sample_size must be a positive integer")
        self._lock = threading.Lock()
        self._statuses: Counter = Counter()
        self._actions: Counter = Counter()
        self._cache: Counter = Counter()
        self._agreement: Counter = Counter()
        self._latencies: deque = deque(maxlen=sample_size)
        self._latency_count = 0
        self._latency_total = 0.0
        self._latency_max = 0.0
        self._budget_used: int | None = None
        self._budget_limit: int | None = None

    def record_decision(self, status: Any, action: Any = None, latency_seconds: float | None = None) -> None:
        status_label = _label(status, KNOWN_STATUSES)
        action_label = None if action is None else _label(action, KNOWN_ACTIONS)
        latency = None
        if latency_seconds is not None and type(latency_seconds) in (int, float) \
                and math.isfinite(latency_seconds) and latency_seconds >= 0:
            latency = float(latency_seconds)
        with self._lock:
            self._statuses[status_label] += 1
            if action_label is not None:
                self._actions[action_label] += 1
            if latency is not None:
                self._latencies.append(latency)
                self._latency_count += 1
                self._latency_total += latency
                self._latency_max = max(self._latency_max, latency)

    def record_cache(self, hit: bool) -> None:
        with self._lock:
            self._cache["hits" if hit else "misses"] += 1

    def record_budget(self, used: int, limit: int) -> None:
        if type(used) is not int or type(limit) is not int or used < 0 or limit < 0:
            return
        with self._lock:
            self._budget_used, self._budget_limit = used, limit

    def record_agreement(self, agrees: bool) -> None:
        """Shadow-vs-baseline comparison for one item. A falling agreement rate is drift."""
        with self._lock:
            self._agreement["agree" if agrees else "disagree"] += 1

    @contextmanager
    def timer(self) -> Iterator[dict]:
        """Measure a block. The yielded dict receives ``seconds`` when the block exits."""
        box: dict = {}
        start = time.perf_counter()
        try:
            yield box
        finally:
            box["seconds"] = time.perf_counter() - start

    def snapshot(self) -> dict:
        with self._lock:
            statuses = dict(sorted(self._statuses.items()))
            actions = dict(sorted(self._actions.items()))
            cache = dict(self._cache)
            agreement = dict(self._agreement)
            sample = sorted(self._latencies)
            count, total, peak = self._latency_count, self._latency_total, self._latency_max
            used, limit = self._budget_used, self._budget_limit

        calls = sum(statuses.values())
        answered = sum(n for s, n in statuses.items() if s in ANSWERED_STATUSES)
        unavailable = sum(n for s, n in statuses.items() if s in UNAVAILABLE_STATUSES)
        parse_errors = sum(n for s, n in statuses.items() if s in PARSE_ERROR_STATUSES)
        if calls == 0:
            availability = "idle"
        elif answered == 0:
            availability = "unavailable"
        elif answered < calls:
            availability = "degraded"
        else:
            availability = "ok"
        lookups = cache.get("hits", 0) + cache.get("misses", 0)
        compared = agreement.get("agree", 0) + agreement.get("disagree", 0)

        def ms(seconds: float | None) -> float | None:
            return None if seconds is None else round(seconds * 1000, 3)

        return {
            "schema_version": SCHEMA_VERSION,
            "enabled": True,
            "availability": availability,
            "decisions": {
                "calls": calls,
                "successes": statuses.get("success", 0),
                "abstentions": statuses.get("abstain", 0),
                "parse_errors": parse_errors,
                "unavailable": unavailable,
                "by_status": statuses,
            },
            "actions": {
                "apply": actions.get("apply", 0),
                "fallback": actions.get("fallback", 0),
                "abstain": actions.get("abstain", 0),
                **({"other": actions["other"]} if "other" in actions else {}),
            },
            "cache": {
                "hits": cache.get("hits", 0),
                "misses": cache.get("misses", 0),
                "hit_rate": None if lookups == 0 else round(cache.get("hits", 0) / lookups, 6),
            },
            "budget": {
                "used": used,
                "limit": limit,
                "remaining": None if used is None else max(0, limit - used),
            },
            "latency_ms": {
                "count": count,
                "sampled": len(sample),
                "p50": ms(_nearest_rank(sample, 0.50)),
                "p95": ms(_nearest_rank(sample, 0.95)),
                "max": ms(peak) if count else None,
                "mean": ms(total / count) if count else None,
            },
            "drift": {
                "agree": agreement.get("agree", 0),
                "disagree": agreement.get("disagree", 0),
                "agreement_rate": None if compared == 0 else round(agreement.get("agree", 0) / compared, 6),
            },
        }

    def write_json(self, path: str | os.PathLike) -> None:
        """Atomically replace ``path`` with the current snapshot."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.snapshot(), handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise


class MeteredDecisionClient:
    """Record status, action, latency and budget for each ``decide`` call of a wrapped client."""

    def __init__(self, inner: Any, metrics: JevMetrics, *, clock: Callable[[], float] = time.perf_counter):
        self._inner = inner
        self._metrics = metrics
        self._clock = clock

    @property
    def inner(self) -> Any:
        return self._inner

    def decide(self, *, state: Mapping[str, Any], questions: Mapping[str, Any], failure_policy: Any = None):
        start = self._clock()
        try:
            result = self._inner.decide(state=state, questions=questions, failure_policy=failure_policy)
        except Exception:
            self._metrics.record_decision("exception", None, self._clock() - start)
            raise
        self._metrics.record_decision(getattr(result, "status", "other"), getattr(result, "action", None),
                                      self._clock() - start)
        self._record_budget()
        return result

    def metrics(self) -> dict:
        inner_metrics = getattr(self._inner, "metrics", None)
        return inner_metrics() if callable(inner_metrics) else {}

    def _record_budget(self) -> None:
        settings = getattr(self._inner, "settings", None)
        limit = getattr(settings, "request_budget", None)
        try:
            used = self.metrics().get("requests")
        except Exception:
            return
        if isinstance(used, int) and isinstance(limit, int):
            self._metrics.record_budget(used, limit)


def metrics_enabled(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get(ENV_ENABLE, "").strip().lower() in _TRUTHY


def from_env(environ: Mapping[str, str] | None = None) -> JevMetrics | NullJevMetrics:
    """Return live metrics only when ``TRENDRADAR_JEV_METRICS`` is truthy."""
    return JevMetrics() if metrics_enabled(environ) else NULL_METRICS


def instrument(client: Any, metrics: JevMetrics | NullJevMetrics) -> Any:
    """Wrap ``client`` when metrics are on. Otherwise return it unchanged."""
    if not metrics.enabled or client is None:
        return client
    return MeteredDecisionClient(client, metrics)


def flush(metrics: JevMetrics | NullJevMetrics, environ: Mapping[str, str] | None = None) -> Path | None:
    """Write the snapshot to ``TRENDRADAR_JEV_METRICS_FILE`` if metrics are on and a path is set."""
    env = os.environ if environ is None else environ
    path = env.get(ENV_FILE, "").strip()
    if not metrics.enabled or not path:
        return None
    metrics.write_json(path)
    return Path(path)
