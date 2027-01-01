"""Local, opt-in operational metrics for Jev decisions.

Nothing here sends data anywhere. Metrics are off by default: ``from_env`` returns
``NULL_METRICS`` unless ``TRENDRADAR_JEV_METRICS`` is truthy, and ``JevClient`` skips
recording entirely when its collector is disabled. When enabled, counters live in
process memory. ``AppContext.cleanup`` prints one summary line at the end of a run and,
if ``TRENDRADAR_JEV_METRICS_FILE`` is set, writes a local JSON snapshot. Snapshots hold
counts, status labels and timings only: no headlines, answers, prompts or credentials.

Producers: ``JevClient.decide`` (status, action, latency, budget) and the AI filter's
shadow step (agreement between Jev and the LiteLLM baseline).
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
from typing import Any, Iterator, Mapping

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

    def record_budget(self, used: int, limit: int) -> None:
        pass

    def record_cache(self, hit: bool) -> None:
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

    def summary_line(self) -> str:
        return ""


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
        self._agreement: Counter = Counter()
        self._cache: Counter = Counter()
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

    def record_budget(self, used: int, limit: int) -> None:
        if type(used) is not int or type(limit) is not int or used < 0 or limit < 0:
            return
        with self._lock:
            self._budget_used, self._budget_limit = used, limit

    def record_cache(self, hit: bool) -> None:
        with self._lock:
            self._cache["hits" if hit else "misses"] += 1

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
            agreement = dict(self._agreement)
            cache = {"hits": self._cache["hits"], "misses": self._cache["misses"]}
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
        compared = agreement.get("agree", 0) + agreement.get("disagree", 0)

        def ms(seconds: float | None) -> float | None:
            return None if seconds is None else round(seconds * 1000, 3)

        return {
            "schema_version": SCHEMA_VERSION,
            "enabled": True,
            "availability": availability,
            "cache": cache,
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

    def summary_line(self) -> str:
        """One log line of counts and timings. Contains no request content."""
        snap = self.snapshot()
        d, a, lat, budget = snap["decisions"], snap["actions"], snap["latency_ms"], snap["budget"]
        parts = [
            f"availability={snap['availability']}",
            f"calls={d['calls']}", f"success={d['successes']}", f"abstain={d['abstentions']}",
            f"parse_errors={d['parse_errors']}", f"unavailable={d['unavailable']}",
            f"apply={a['apply']}", f"fallback={a['fallback']}",
        ]
        if snap["cache"]["hits"] or snap["cache"]["misses"]:
            parts.append(f"cache_hits={snap['cache']['hits']} cache_misses={snap['cache']['misses']}")
        if budget["used"] is not None:
            parts.append(f"budget={budget['used']}/{budget['limit']}")
        if lat["count"]:
            parts.append(f"p50={lat['p50']}ms p95={lat['p95']}ms")
        if snap["drift"]["agreement_rate"] is not None:
            parts.append(f"agreement={snap['drift']['agreement_rate']}")
        return "[Jev Metrics] " + " ".join(parts)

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


def metrics_enabled(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get(ENV_ENABLE, "").strip().lower() in _TRUTHY


def from_env(environ: Mapping[str, str] | None = None) -> JevMetrics | NullJevMetrics:
    """Return live metrics only when ``TRENDRADAR_JEV_METRICS`` is truthy."""
    return JevMetrics() if metrics_enabled(environ) else NULL_METRICS


def flush(metrics: JevMetrics | NullJevMetrics, environ: Mapping[str, str] | None = None) -> Path | None:
    """Write the snapshot to ``TRENDRADAR_JEV_METRICS_FILE`` if metrics are on and a path is set."""
    env = os.environ if environ is None else environ
    path = env.get(ENV_FILE, "").strip()
    if not metrics.enabled or not path:
        return None
    metrics.write_json(path)
    return Path(path)


def doctor_detail(environ: Mapping[str, str] | None = None) -> str:
    """Doctor line. Reads only the two metrics variables; sends nothing."""
    env = os.environ if environ is None else environ
    if not metrics_enabled(env):
        return f"Off ({ENV_ENABLE} unset). No metrics are recorded."
    path = env.get(ENV_FILE, "").strip()
    target = f"snapshot file {path}" if path else f"summary line only ({ENV_FILE} unset)"
    return f"On. Local only, no exporter; written at the end of each run: {target}."
