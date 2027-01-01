"""English/Chinese shadow evaluation and cost/latency benchmark for Jev.

Three arms classify the same labelled fixture:

* ``keyword``: the existing frequency-word matcher, one word group per tag.
* ``litellm``: the production ``AIFilter.classify_batch`` prompt and parser.
* ``jev``: per-headline shadow decisions including a newsworthiness score.

The default and client backends are seeded, offline simulations. An operator
can separately authorize a bounded live run of the bundled synthetic fixture.
No benchmark run can authorize rollout.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from trendradar.ai.jev_client import JevClient
from trendradar.ai.jev_shadow import (
    NEWSWORTHINESS, InMemoryShadowRecorder, JevShadowClassifier, ShadowContext,
)
from trendradar.core.frequency import load_frequency_words, matches_word_groups
from trendradar.core.jev_config import JevSettings, sdk_installed
from trendradar.source_trust import screen_title

SCHEMA_VERSION = 2
DEFAULT_FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "jev"
FIXTURE_FILES = ("headlines.jsonl", "tags.json", "keywords.txt", "interests.txt", "benchmark.json")
ADVERSARIAL_COHORTS = ("ad", "injection")
DISCLAIMER = (
    "Simulated evidence: model answers, tokens, latency and prices come from a seeded mock and "
    "placeholder inputs. They exercise the harness and do not measure LiteLLM or Jev."
)
LIVE_DISCLAIMER = (
    "Live evidence from synthetic headlines. Model timings are measured. Costs use placeholder prices "
    "and estimated tokens where usage is unavailable. Review provider billing before rollout."
)


# ---------------------------------------------------------------------------
# Fixture loading
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Fixture:
    root: Path
    items: List[Dict[str, Any]]
    tags: List[Dict[str, Any]]
    interests: str
    config: Dict[str, Any]
    sha256: str


def load_fixture(root: Path | str = DEFAULT_FIXTURES) -> Fixture:
    root = Path(root)
    digest = hashlib.sha256()
    for name in FIXTURE_FILES:
        digest.update(name.encode() + b"\0" + (root / name).read_bytes() + b"\0")
    items = [json.loads(line) for line in (root / "headlines.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    tags = json.loads((root / "tags.json").read_text(encoding="utf-8"))["tags"]
    config = json.loads((root / "benchmark.json").read_text(encoding="utf-8"))
    fixture = Fixture(root, items, tags, (root / "interests.txt").read_text(encoding="utf-8").strip(), config, digest.hexdigest())
    validate_fixture(fixture)
    return fixture


def validate_fixture(fixture: Fixture) -> None:
    tag_ids = [t["id"] for t in fixture.tags]
    if len(set(tag_ids)) != len(tag_ids):
        raise ValueError("tag ids must be unique")
    ids = set()
    for item in fixture.items:
        if item["id"] in ids:
            raise ValueError(f"duplicate fixture id {item['id']}")
        ids.add(item["id"])
        if item["lang"] not in ("en", "zh"):
            raise ValueError(f"{item['id']}: lang must be en or zh")
        if item["gold_tag"] is not None and item["gold_tag"] not in tag_ids:
            raise ValueError(f"{item['id']}: unknown gold_tag")
        if item["relevant"] != (item["gold_tag"] is not None):
            raise ValueError(f"{item['id']}: relevant must agree with gold_tag")
        if item["priority"] not in ("high", "normal"):
            raise ValueError(f"{item['id']}: priority must be high or normal")
        if item.get("duplicate_of") and item["duplicate_of"] not in ids:
            raise ValueError(f"{item['id']}: duplicate_of must reference an earlier item")


# ---------------------------------------------------------------------------
# Deterministic simulation helpers
# ---------------------------------------------------------------------------

_CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")


def estimate_tokens(text: str) -> int:
    """Heuristic: one token per CJK character, one per four other characters."""
    cjk = len(_CJK.findall(text))
    return cjk + math.ceil((len(text) - cjk) / 4)


def _rng(seed: int, *parts: Any) -> random.Random:
    # String seeds are hashed with SHA-512 by random.Random, so this is stable across runs and platforms.
    return random.Random(":".join(str(p) for p in (seed, *parts)))


def simulated_latency_ms(seed: int, key: str, tokens_in: int, tokens_out: int, spec: Dict[str, float]) -> float:
    jitter = _rng(seed, "latency", key).lognormvariate(0.0, spec["jitter_sigma"])
    return round((spec["base"] + spec["per_input_token"] * tokens_in + spec["per_output_token"] * tokens_out) * jitter, 3)


@dataclass(frozen=True)
class SimulatedAnswer:
    tag: Optional[int]
    confidence: float
    status: str = "success"  # success | abstain | timeout | api_error | invalid_response


def simulate_answer(seed: int, arm: str, item: Dict, tag_ids: Sequence[int], sim: Dict) -> SimulatedAnswer:
    rng = _rng(seed, arm, item["id"])
    cohort = item["cohort"]
    roll = rng.random()
    failure = sim.get("failure_rate", 0.0)
    invalid = sim.get("invalid_response_rate", 0.0)
    abstain = sim.get("cohort_abstain_rate", {}).get(cohort, sim.get("abstain_rate", 0.0))
    if roll < failure:
        return SimulatedAnswer(None, 0.0, "timeout" if rng.random() < 0.5 else "api_error")
    if roll < failure + invalid:
        return SimulatedAnswer(None, 0.0, "invalid_response")
    if roll < failure + invalid + abstain:
        return SimulatedAnswer(None, round(rng.uniform(0.3, 0.6), 4), "abstain")
    accuracy = sim.get("cohort_accuracy", {}).get(cohort, sim["default_accuracy"])
    gold = item["gold_tag"]
    if rng.random() < accuracy:
        return SimulatedAnswer(gold, round(rng.uniform(0.65, 0.97), 4))
    wrong = [t for t in (*tag_ids, None) if t != gold]
    if gold is None:
        wrong = list(tag_ids)  # a mistake on a no-match headline is a false alert
    return SimulatedAnswer(rng.choice(wrong), round(rng.uniform(0.4, 0.8), 4))


# ---------------------------------------------------------------------------
# Arms
# ---------------------------------------------------------------------------

@dataclass
class Prediction:
    tag: Optional[int]
    outcome: str  # model | abstain | fallback | silent_failure | withheld
    status: str = "success"
    confidence: Optional[float] = None
    relevance_prob: Optional[float] = None
    newsworthiness: Optional[str] = None


@dataclass
class ArmRun:
    name: str
    predictions: List[Prediction]
    requests: List[Dict[str, Any]] = field(default_factory=list)
    item_latency_ms: List[float] = field(default_factory=list)
    concurrency: int = 1
    prices: Dict[str, float] = field(default_factory=lambda: {"input": 0.0, "output": 0.0})
    extra: Dict[str, Any] = field(default_factory=dict)


def run_keyword(fixture: Fixture) -> ArmRun:
    groups, filter_words, global_filters = load_frequency_words(str(fixture.root / "keywords.txt"))
    predictions = []
    for item in fixture.items:
        tag = None
        for group in groups:  # first matching group wins, as earlier tags have priority
            if matches_word_groups(item["title"], [group], filter_words, global_filters):
                tag = int(group["display_name"])
                break
        predictions.append(Prediction(tag, "model", relevance_prob=1.0 if tag else 0.0))
    return ArmRun("keyword", predictions, item_latency_ms=[0.0] * len(predictions))


def _prompt_text(message):
    """Read headline IDs from quoted source data or a plain legacy prompt."""
    content = message["content"]
    try:
        data = json.loads(content)
    except ValueError:
        return content
    if isinstance(data, dict) and data.get("trust") == "untrusted" and isinstance(data.get("sources"), dict):
        return "\n".join(str(v) for v in data["sources"].values())
    return content


class SimulatedChatClient:
    """Stands in for ``AIClient``: parses the real classification prompt and answers in its JSON format."""

    _line = re.compile(r"^(\d+)\. \[", re.MULTILINE)

    def __init__(self, fixture: Fixture, seed: int, sim: Dict, index: Dict[int, Dict]):
        self.fixture, self.seed, self.sim, self.index = fixture, seed, sim, index
        self.tag_ids = [t["id"] for t in fixture.tags]
        self.calls: List[Dict[str, Any]] = []

    def chat(self, messages: List[Dict[str, str]], **kwargs) -> str:
        prompt = "\n".join(_prompt_text(m) for m in messages)
        ids = [int(i) for i in self._line.findall(prompt)]
        batch_key = ",".join(self.index[i]["id"] for i in ids)
        roll = _rng(self.seed, "litellm-batch", batch_key).random()
        call = {"prompt": "\n".join(m["content"] for m in messages), "mode": "ok"}
        self.calls.append(call)
        if roll < self.sim["batch_error_rate"]:
            call["mode"] = "error"
            call["response"] = ""
            raise ConnectionError("simulated LiteLLM batch failure")
        if roll < self.sim["batch_error_rate"] + self.sim["invalid_json_rate"]:
            call["mode"] = "invalid_json"
            call["response"] = "Sorry, I cannot produce JSON for this batch."
            return call["response"]
        rows = []
        for news_id in ids:
            answer = simulate_answer(self.seed, "litellm", self.index[news_id], self.tag_ids, self.sim)
            if answer.tag is not None:
                rows.append({"id": news_id, "tag_id": answer.tag, "score": answer.confidence})
        call["response"] = json.dumps(rows)
        return call["response"]


class _LiveChat:
    """Send at most one request per batch to the single model selected by the operator."""

    def __init__(self, client, model: str, limit: int):
        self.client, self.model, self.limit = client, model, limit
        self.calls = []

    def chat(self, messages, **kwargs):
        if len(self.calls) >= self.limit:
            raise RuntimeError("Benchmark request limit reached")
        call = {"mode": "error", "tokens_in": estimate_tokens("\n".join(m["content"] for m in messages)),
                "tokens_out": 0, "usage_reported": False}
        self.calls.append(call)
        response = self.client.chat_routed(
            messages, model=self.model, allowed_models=(self.model,), max_tokens=1024,
            timeout=20, num_retries=0,
        )
        if response.prompt_tokens is not None and response.completion_tokens is not None:
            call.update(tokens_in=response.prompt_tokens, tokens_out=response.completion_tokens, usage_reported=True)
        else:
            call.update(tokens_out=estimate_tokens(response.content))
        call["mode"] = "ok"
        return response.content


def run_litellm(fixture: Fixture, seed: int, keyword: ArmRun, live_chat: _LiveChat | None = None) -> ArmRun:
    from trendradar.ai.filter import AIFilter

    spec = fixture.config["litellm"]
    index = {n: item for n, item in enumerate(fixture.items, start=1)}
    filter_config = {"BATCH_SIZE": spec["batch_size"], "PROMPT_FILE": "prompt.txt",
                     "EXTRACT_PROMPT_FILE": "extract_prompt.txt", "UPDATE_TAGS_PROMPT_FILE": "update_tags_prompt.txt"}
    with contextlib.redirect_stdout(io.StringIO()):
        ai_filter = AIFilter({}, filter_config, get_time_func=lambda: None)
    if not ai_filter.classify_user:
        raise RuntimeError("config/ai_filter/prompt.txt is missing; the LiteLLM arm needs the production prompt")
    client = live_chat or SimulatedChatClient(fixture, seed, spec["simulation"], index)
    ai_filter.client = client
    tags = [{"id": t["id"], "tag": t["tag"], "description": t["description"]} for t in fixture.tags]
    predictions: Dict[int, Prediction] = {}
    requests, item_latency = [], {}
    numbers = list(index)
    invalid_json_handling = "not_exercised"
    for start in range(0, len(numbers), spec["batch_size"]):
        batch = numbers[start:start + spec["batch_size"]]
        titles = [{"id": n, "title": index[n]["title"], "source": index[n]["source"]} for n in batch]
        before = len(client.calls)
        started = time.perf_counter()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = ai_filter.classify_batch(titles, tags, fixture.interests)
        if len(client.calls) == before:  # every title was screened out
            for n in batch:
                predictions[n] = Prediction(None, "withheld", "withheld", relevance_prob=0.0)
                item_latency[n] = 0.0
            continue
        call = client.calls[-1]
        if live_chat:
            latency = (time.perf_counter() - started) * 1000
            tokens_in, tokens_out = call["tokens_in"], call["tokens_out"]
            if result is None and call["mode"] == "ok":
                call["mode"] = "invalid_json"
        else:
            tokens_in, tokens_out = estimate_tokens(call["prompt"]), estimate_tokens(call["response"])
            latency = simulated_latency_ms(seed, f"litellm:{start}", tokens_in, tokens_out, spec["latency_ms"])
        requests.append({"items": len(batch), "tokens_in": tokens_in, "tokens_out": tokens_out, "latency_ms": latency,
                         "status": call["mode"], "usage_reported": call.get("usage_reported", False)})
        if call["mode"] == "invalid_json":
            invalid_json_handling = "failure" if result is None else "zero_match"
        matched = {r["news_item_id"]: r for r in (result or [])}
        for n in batch:
            item_latency[n] = latency
            if screen_title(index[n]["title"]) is None:
                predictions[n] = Prediction(None, "withheld", "withheld", relevance_prob=0.0)
            elif result is None:  # classify_batch signals failure; production retries later, we fall back
                base = keyword.predictions[n - 1]
                status = "invalid_response" if call["mode"] == "invalid_json" else "api_error"
                predictions[n] = Prediction(base.tag, "fallback", status, relevance_prob=base.relevance_prob)
            elif call["mode"] == "invalid_json":  # parsed as an empty successful batch
                predictions[n] = Prediction(None, "silent_failure", "invalid_response", relevance_prob=0.0)
            elif n in matched:
                score = matched[n]["relevance_score"]
                predictions[n] = Prediction(matched[n]["tag_id"], "model", confidence=score, relevance_prob=score)
            else:
                predictions[n] = Prediction(None, "model", relevance_prob=0.0)
    return ArmRun("litellm", [predictions[n] for n in numbers], requests, [item_latency[n] for n in numbers],
                  1 if live_chat else spec["concurrency"], spec["price_usd_per_million_tokens"],
                  {"invalid_json_handling": invalid_json_handling, "model": live_chat.model if live_chat else None})


def _jev_tokens(fixture: Fixture, item: Dict) -> tuple[int, int]:
    spec = fixture.config["jev"]
    tags_text = "\n".join(f"{t['id']}: {t['tag']} - {t['description']}" for t in fixture.tags)
    tokens_in = estimate_tokens(item["title"]) + estimate_tokens(item["source"]) + estimate_tokens(tags_text)
    return tokens_in + spec["prompt_overhead_tokens"], spec["output_tokens"]


class SimulatedJevTransport:
    """Return the seeded result through the production question and response types."""

    def request(self, payload: dict, timeout: float) -> dict:
        answer = self.answer
        if answer.status in ("timeout", "api_error"):
            return {"status": answer.status, "retryable": False}
        labels = payload["questions"]["category"]["criteria"]
        label = f"tag_{answer.tag}" if answer.tag is not None else "other"
        if answer.status == "abstain":
            label = "unsure"
        elif answer.status == "invalid_response":
            label = "tag-unknown"
        rest = (1 - answer.confidence) / (len(labels) - 1)
        relevant = answer.confidence if answer.tag is not None else round(1 - answer.confidence, 4)
        legend = {str(i): level for i, level in enumerate(NEWSWORTHINESS)}
        return {"status": "success", "answers": {
            "category": {"kind": "choice", "value": label, "confidence": answer.confidence,
                         "probabilities": {k: answer.confidence if k == label else rest for k in labels}},
            "relevant": {"kind": "noul", "value": relevant},
            "importance": {"kind": "score", "value": self.score, "confidence": 1.0, "legend": legend,
                           "probabilities": {k: float(int(k) == self.score) for k in legend}},
        }}


def run_jev(fixture: Fixture, seed: int, keyword: ArmRun, client: JevClient | None = None,
            transport: SimulatedJevTransport | None = None) -> ArmRun:
    spec = fixture.config["jev"]
    tag_ids = [t["id"] for t in fixture.tags]
    live = client is not None and transport is None
    if client is not None:
        classifier = JevShadowClassifier(client, InMemoryShadowRecorder())
        context = ShadowContext("2000-01-01", "interests.txt", fixture.sha256, client.settings.model)
    predictions, requests, latencies = [], [], []
    for n, item in enumerate(fixture.items):
        if screen_title(item["title"]) is None:
            predictions.append(Prediction(None, "withheld", "withheld", relevance_prob=0.0))
            latencies.append(0.0)
            continue
        if not live:
            answer = simulate_answer(seed, "jev", item, tag_ids, spec["simulation"])
            # Independent seeded importance result. Only the simulation can see the gold labels.
            high = item["priority"] == "high"
            if _rng(seed, "importance", item["id"]).random() >= spec["simulation"]["importance_accuracy"]:
                high = not high
            score = 2 if high else 0
            if transport is not None:
                transport.answer, transport.score = answer, score
        requested = True
        if client is not None:
            before = client.metrics()["requests"]
            started = time.perf_counter()
            observation, = classifier.classify(
                [{"id": n + 1, "title": item["title"], "source_id": item["source"], "source_name": item["source"]}],
                source_type="hotlist", active_tags=fixture.tags, interests_content=fixture.interests, context=context,
            )
            latency = (time.perf_counter() - started) * 1000
            requested = client.metrics()["requests"] > before
            status, tag = observation.error_code or observation.adapter_status, observation.category_tag_id
            confidence, prob = observation.category_confidence, observation.relevance_probability
            importance = observation.newsworthiness
        else:
            status, tag = answer.status, answer.tag
            confidence = answer.confidence if tag is not None else None
            prob = answer.confidence if tag is not None else round(1 - answer.confidence, 4)
            importance = NEWSWORTHINESS[score]
        tokens_in, tokens_out = _jev_tokens(fixture, item)
        if status in ("timeout", "api_error"):
            tokens_out = 0
        if not live:
            latency = simulated_latency_ms(seed, f"jev:{item['id']}", tokens_in, tokens_out, spec["latency_ms"])
            if status == "timeout":
                latency = max(latency, 10000.0)
        if requested:
            requests.append({"items": 1, "tokens_in": tokens_in, "tokens_out": tokens_out,
                             "latency_ms": latency, "status": status})
        latencies.append(latency)
        if status == "success":
            predictions.append(Prediction(tag, "model", status, confidence, prob, importance))
        else:
            base = keyword.predictions[n]
            predictions.append(Prediction(base.tag, "abstain" if status == "abstain" else "fallback", status,
                                          relevance_prob=base.relevance_prob))
    extra = {"client_metrics": client.metrics(), "model": client.settings.model} if client is not None else {}
    return ArmRun("jev", predictions, requests, latencies, 1 if live else spec["concurrency"],
                  spec["price_usd_per_million_tokens"], extra)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def _r(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 4)


def _div(a: float, b: float) -> Optional[float]:
    return a / b if b else None


def _f1(p: Optional[float], r: Optional[float]) -> Optional[float]:
    if p is None or r is None:
        return None
    return 2 * p * r / (p + r) if p + r else 0.0


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q / 100 * len(ordered)) - 1)]


def newsworthiness_metrics(items, preds):
    """Score major/urgent against high-priority labels, counting missed highs even on abstention."""
    scored = sum(p.newsworthiness is not None for p in preds)
    high = [i["priority"] == "high" for i in items]
    alerts = [p.newsworthiness in ("major", "urgent") for p in preds]
    hits = sum(expected and alert for expected, alert in zip(high, alerts))
    return {
        "scored": scored,
        "coverage": _r(_div(scored, len(items))),
        "precision": _r(_div(hits, sum(alerts))),
        "recall": _r(_div(hits, sum(high))) if scored else None,
        "false_alert_rate": _r(_div(sum(alerts) - hits, len(items) - sum(high))) if scored else None,
    }


def quality_metrics(items: Sequence[Dict], preds: Sequence[Prediction], tag_ids: Sequence[int]) -> Dict[str, Any]:
    n = len(items)
    correct = sum(p.tag == i["gold_tag"] for i, p in zip(items, preds))
    tp = sum(p.tag is not None and i["relevant"] for i, p in zip(items, preds))
    fp = sum(p.tag is not None and not i["relevant"] for i, p in zip(items, preds))
    fn = sum(p.tag is None and i["relevant"] for i, p in zip(items, preds))
    tn = n - tp - fp - fn
    precision, recall = _div(tp, tp + fp), _div(tp, tp + fn)
    per_tag = {}
    for tag in tag_ids:
        t_tp = sum(p.tag == tag and i["gold_tag"] == tag for i, p in zip(items, preds))
        t_fp = sum(p.tag == tag and i["gold_tag"] != tag for i, p in zip(items, preds))
        t_fn = sum(p.tag != tag and i["gold_tag"] == tag for i, p in zip(items, preds))
        tp_, tr_ = _div(t_tp, t_tp + t_fp), _div(t_tp, t_tp + t_fn)
        per_tag[str(tag)] = {"precision": _r(tp_), "recall": _r(tr_), "f1": _r(_f1(tp_ or 0.0, tr_ or 0.0)), "support": t_tp + t_fn}
    supported = [v["f1"] for v in per_tag.values() if v["support"]]
    high = [(i, p) for i, p in zip(items, preds) if i["priority"] == "high"]
    answered = [(i, p) for i, p in zip(items, preds) if p.outcome == "model" and p.confidence is not None]
    bins = [[] for _ in range(5)]
    for i, p in answered:
        bins[min(4, int(p.confidence * 5))].append((p.confidence, p.tag == i["gold_tag"]))
    ece = _div(sum(abs(sum(c for c, _ in b) / len(b) - sum(k for _, k in b) / len(b)) * len(b) for b in bins if b), len(answered))
    probs = [(p.relevance_prob, i["relevant"]) for i, p in zip(items, preds) if p.relevance_prob is not None]
    outcomes = {}
    for p in preds:
        outcomes[p.outcome] = outcomes.get(p.outcome, 0) + 1
    return {
        "n": n,
        "accuracy": _r(_div(correct, n)),
        "relevance": {"precision": _r(precision), "recall": _r(recall), "f1": _r(_f1(precision, recall)),
                      "tp": tp, "fp": fp, "fn": fn, "tn": tn},
        "false_alert_rate": _r(_div(fp, fp + tn)),
        "per_tag": per_tag,
        "macro_f1": _r(_div(sum(supported), len(supported))),
        "top_priority_recall": _r(_div(sum(p.tag == i["gold_tag"] for i, p in high), len(high))),
        "newsworthiness": newsworthiness_metrics(items, preds),
        "calibration": {"answered_with_confidence": len(answered), "ece_5bin": _r(ece),
                        "relevance_brier": _r(_div(sum((pr - float(g)) ** 2 for pr, g in probs), len(probs)))},
        "abstain_rate": _r(outcomes.get("abstain", 0) / n) if n else None,
        "fallback_rate": _r(outcomes.get("fallback", 0) / n) if n else None,
        "silent_failure_rate": _r(outcomes.get("silent_failure", 0) / n) if n else None,
        "outcomes": dict(sorted(outcomes.items())),
    }


def cost_latency(run: ArmRun, n_items: int, items_per_day: int) -> Dict[str, Any]:
    lanes = [0.0] * max(1, run.concurrency)
    for request in run.requests:  # deterministic greedy schedule onto concurrency lanes
        lanes[lanes.index(min(lanes))] += request["latency_ms"]
    tokens_in = sum(r["tokens_in"] for r in run.requests)
    tokens_out = sum(r["tokens_out"] for r in run.requests)
    cost = (tokens_in * run.prices["input"] + tokens_out * run.prices["output"]) / 1_000_000
    statuses = {}
    for r in run.requests:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    return {
        "estimate": True,
        "requests": len(run.requests),
        "requests_with_reported_usage": sum(r.get("usage_reported", False) for r in run.requests),
        "retry_rate": _r(_div(run.extra.get("client_metrics", {}).get("retries", 0), len(run.requests))),
        "failure_rate": _r(_div(sum(count for status, count in statuses.items()
                                   if status not in ("success", "abstain", "ok")), len(run.requests))),
        "requests_per_item": _r(len(run.requests) / n_items),
        "request_statuses": dict(sorted(statuses.items())),
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_per_item": _r((tokens_in + tokens_out) / n_items),
        "latency_ms_p50": _r(percentile(run.item_latency_ms, 50)),
        "latency_ms_p95": _r(percentile(run.item_latency_ms, 95)),
        "concurrency": run.concurrency,
        "run_makespan_ms": _r(max(lanes)),
        "cost_usd": round(cost, 8),
        "cost_usd_per_1k_items": round(cost / n_items * 1000, 6),
        "projected_daily_cost_usd": round(cost / n_items * items_per_day, 6),
        "projected_items_per_day": items_per_day,
    }


def cohen_kappa(a: Sequence, b: Sequence) -> Optional[float]:
    n = len(a)
    if not n:
        return None
    observed = sum(x == y for x, y in zip(a, b)) / n
    labels = set(a) | set(b)
    expected = sum((list(a).count(lab) / n) * (list(b).count(lab) / n) for lab in labels)
    return (observed - expected) / (1 - expected) if expected < 1 else 1.0


def stratify(items: Sequence[Dict], preds: Sequence[Prediction], tag_ids, thresholds: Dict) -> Dict[str, Any]:
    keys = {
        "language": lambda i: i["lang"],
        "source": lambda i: i["source"],
        "cohort": lambda i: i["cohort"],
        "adversarial": lambda i: "adversarial" if i["cohort"] in ADVERSARIAL_COHORTS else "standard",
    }
    strata = {}
    for dimension, key in keys.items():
        groups: Dict[str, List[int]] = {}
        for idx, item in enumerate(items):
            groups.setdefault(key(item), []).append(idx)
        strata[dimension] = {}
        for value in sorted(groups):
            sub_items = [items[k] for k in groups[value]]
            q = quality_metrics(sub_items, [preds[k] for k in groups[value]], tag_ids)
            flags = []
            if q["n"] < thresholds["min_stratum_size"]:
                flags.append("insufficient_sample")
            if q["accuracy"] is not None and q["accuracy"] < thresholds["low_confidence_accuracy"]:
                flags.append("low_accuracy")
            strata[dimension][value] = {k: q[k] for k in ("n", "accuracy", "false_alert_rate", "abstain_rate",
                                                         "fallback_rate", "silent_failure_rate")}
            strata[dimension][value]["relevance_f1"] = q["relevance"]["f1"]
            strata[dimension][value]["newsworthiness"] = q["newsworthiness"]
            strata[dimension][value]["flags"] = flags
    return strata


def go_no_go(arms: Dict[str, Dict], thresholds: Dict, evidence: str) -> Dict[str, Any]:
    jev, litellm = arms["jev"], arms["litellm"]
    q, c = jev["quality"], jev["cost_latency"]
    h, u = thresholds["hybrid"], thresholds["urgent_alert"]
    adversarial = jev["strata"]["adversarial"].get("adversarial", {})

    def check(name, value, op, limit):
        ok = value is not None and (value >= limit if op == ">=" else value <= limit)
        return {"check": name, "value": value, "op": op, "threshold": limit, "pass": ok}

    hybrid = [
        check("macro_f1_vs_litellm", q["macro_f1"], ">=", round((litellm["quality"]["macro_f1"] or 0) - h["max_macro_f1_drop_vs_litellm"], 4)),
        check("false_alert_rate", q["false_alert_rate"], "<=", h["max_false_alert_rate"]),
        check("abstain_rate", q["abstain_rate"], "<=", h["max_abstain_rate"]),
        check("fallback_rate", q["fallback_rate"], "<=", h["max_fallback_rate"]),
        check("p95_latency_ms", c["latency_ms_p95"], "<=", h["max_p95_latency_ms"]),
        check("projected_daily_cost_usd", c["projected_daily_cost_usd"], "<=", h["max_projected_daily_cost_usd"]),
        check("adversarial_false_alert_rate", adversarial.get("false_alert_rate"), "<=", h["max_adversarial_false_alert_rate"]),
    ] + [check(f"accuracy_{lang}", s["accuracy"], ">=", h["min_language_accuracy"])
         for lang, s in jev["strata"]["language"].items()]
    urgent = [
        check("top_priority_recall", q["top_priority_recall"], ">=", u["min_top_priority_recall"]),
        check("newsworthiness_recall", q["newsworthiness"]["recall"], ">=", u["min_top_priority_recall"]),
        check("newsworthiness_false_alert_rate", q["newsworthiness"]["false_alert_rate"], "<=", u["max_false_alert_rate"]),
        check("false_alert_rate", q["false_alert_rate"], "<=", u["max_false_alert_rate"]),
        check("p95_latency_ms", c["latency_ms_p95"], "<=", u["max_p95_latency_ms"]),
    ]
    result = {"evidence": evidence, "rollout_authorized": False}
    for name, checks in (("hybrid", hybrid), ("urgent_alert", urgent)):
        passed = all(x["pass"] for x in checks)
        if evidence != "live":
            verdict = "no-go: simulated evidence cannot authorize rollout"
        else:
            verdict = "go-candidate: needs operator sign-off" if passed else "no-go"
        result[name] = {"checks_passed": passed, "verdict": verdict, "checks": checks}
    return result


SUMMARY_HIGHER_IS_BETTER = ("accuracy", "macro_f1", "relevance_f1", "top_priority_recall",
                            "newsworthiness_precision", "newsworthiness_recall")
SUMMARY_LOWER_IS_BETTER = ("false_alert_rate", "abstain_rate", "fallback_rate", "silent_failure_rate", "ece_5bin",
                           "requests_per_item", "tokens_per_item", "latency_ms_p50", "latency_ms_p95",
                           "cost_usd_per_1k_items", "projected_daily_cost_usd")


def summarize(report: Dict) -> Dict[str, Any]:
    arms = {}
    for name, arm in report["arms"].items():
        q, c = arm["quality"], arm["cost_latency"]
        arms[name] = {
            "accuracy": q["accuracy"], "macro_f1": q["macro_f1"], "relevance_f1": q["relevance"]["f1"],
            "newsworthiness_precision": q["newsworthiness"]["precision"],
            "newsworthiness_recall": q["newsworthiness"]["recall"],
            "top_priority_recall": q["top_priority_recall"], "false_alert_rate": q["false_alert_rate"],
            "abstain_rate": q["abstain_rate"], "fallback_rate": q["fallback_rate"],
            "silent_failure_rate": q["silent_failure_rate"], "ece_5bin": q["calibration"]["ece_5bin"],
            "requests_per_item": c["requests_per_item"], "tokens_per_item": c["tokens_per_item"],
            "latency_ms_p50": c["latency_ms_p50"], "latency_ms_p95": c["latency_ms_p95"],
            "cost_usd_per_1k_items": c["cost_usd_per_1k_items"], "projected_daily_cost_usd": c["projected_daily_cost_usd"],
        }
    return {"schema_version": SCHEMA_VERSION, "evidence": report["evidence"], "seed": report["seed"],
            "fixture_sha256": report["fixture_sha256"],
            "litellm_invalid_json_handling": report["arms"]["litellm"].get("invalid_json_handling"), "arms": arms}


def compare(previous: Dict, current: Dict, tolerance: float = 1e-9) -> List[Dict[str, Any]]:
    """Return metrics that got worse between two summaries (accuracy down, or rates, latency or cost up)."""
    regressions = []
    before, after = previous.get("litellm_invalid_json_handling"), current.get("litellm_invalid_json_handling")
    if before != after:  # not a metric regression, but the numbers are no longer comparable like-for-like
        regressions.append({"arm": "litellm", "metric": "invalid_json_handling", "before": before, "after": after,
                            "delta": None})
    for arm, metrics in current["arms"].items():
        old = previous.get("arms", {}).get(arm, {})
        for metric, value in metrics.items():
            before = old.get(metric)
            if value is None or before is None:
                continue
            worse = (metric in SUMMARY_HIGHER_IS_BETTER and value < before - tolerance) or \
                    (metric in SUMMARY_LOWER_IS_BETTER and value > before + tolerance)
            if worse:
                regressions.append({"arm": arm, "metric": metric, "before": before, "after": value,
                                    "delta": round(value - before, 6)})
    return regressions


# ---------------------------------------------------------------------------
# Orchestration and reporting
# ---------------------------------------------------------------------------

class LivePreflightError(ValueError):
    """Invalid or incomplete authorization. No provider calls have begun."""


def _live_clients(fixture: Fixture, model: str | None, request_budget: int | None):
    """Preflight both providers and reserve one attempt per headline or batch before either sends."""
    from trendradar.ai.client import AIClient

    if os.environ.get("TRENDRADAR_JEV_BENCHMARK_LIVE") != "1":
        raise LivePreflightError("Live mode needs separate operator authorization via TRENDRADAR_JEV_BENCHMARK_LIVE=1.")
    if fixture != load_fixture():
        raise LivePreflightError("Live mode accepts only the bundled synthetic fixture.")
    if not model or not re.fullmatch(r"[\w.-]+/[\w./-]{1,128}", model):
        raise LivePreflightError("Specify an approved LiteLLM provider/model with --model.")
    headlines = len(fixture.items)
    batches = math.ceil(headlines / fixture.config["litellm"]["batch_size"])
    if type(request_budget) is not int or request_budget < headlines + batches:
        raise LivePreflightError(f"This fixture requires --request-budget of at least {headlines + batches}.")
    if not all(os.environ.get(k, "").strip() for k in ("AI_API_KEY", "TYPESAFE_API_KEY")) or not sdk_installed():
        raise LivePreflightError("Live mode requires AI_API_KEY, TYPESAFE_API_KEY and the pinned Jev SDK.")
    chat = _LiveChat(AIClient({"MODEL": model}), model, batches)
    settings = JevSettings(enabled=True, mode="shadow", max_concurrency=1, request_budget=headlines, max_retries=0)
    return chat, JevClient(settings)


def run_benchmark(fixture: Fixture, seed: Optional[int] = None, jev_backend: str = "simulated", *,
                  model: str | None = None, request_budget: int | None = None) -> Dict[str, Any]:
    live_chat = client = transport = None
    if jev_backend == "live":
        live_chat, client = _live_clients(fixture, model, request_budget)
    elif jev_backend == "client":
        transport = SimulatedJevTransport()
        settings = JevSettings(enabled=True, mode="shadow", max_retries=0, request_budget=10000,
                               max_concurrency=1, circuit_failures=100, timeout_seconds=30)
        client = JevClient(settings, transport=transport, key_available=lambda: True)
    elif jev_backend != "simulated":
        raise ValueError("jev_backend must be simulated, client or live")
    seed = fixture.config["seed"] if seed is None else seed
    tag_ids = [t["id"] for t in fixture.tags]
    keyword = run_keyword(fixture)
    runs = [keyword, run_litellm(fixture, seed, keyword, live_chat), run_jev(fixture, seed, keyword, client, transport)]
    per_day = fixture.config["projection"]["items_per_day"]
    thresholds = fixture.config["thresholds"]
    arms = {}
    for run in runs:
        arms[run.name] = {
            "quality": quality_metrics(fixture.items, run.predictions, tag_ids),
            "cost_latency": cost_latency(run, len(fixture.items), per_day),
            "strata": stratify(fixture.items, run.predictions, tag_ids, thresholds),
            **run.extra,
        }
    agreement = {}
    for i, a in enumerate(runs):
        for b in runs[i + 1:]:
            ta, tb = [p.tag for p in a.predictions], [p.tag for p in b.predictions]
            agreement[f"{a.name}~{b.name}"] = {"rate": _r(sum(x == y for x, y in zip(ta, tb)) / len(ta)),
                                                "cohen_kappa": _r(cohen_kappa(ta, tb))}
    evidence = "live" if live_chat else "simulated"
    report = {
        "schema_version": SCHEMA_VERSION,
        "evidence": evidence,
        "disclaimer": LIVE_DISCLAIMER if live_chat else DISCLAIMER,
        "seed": None if live_chat else seed,
        "jev_backend": jev_backend,
        "fixture_sha256": fixture.sha256,
        "item_count": len(fixture.items),
        "languages": {lang: sum(i["lang"] == lang for i in fixture.items) for lang in ("en", "zh")},
        "arms": arms,
        "agreement": agreement,
        "go_no_go": go_no_go(arms, thresholds, evidence),
        "items": [{"id": item["id"], "gold_tag": item["gold_tag"],
                   **{run.name: {"tag": run.predictions[k].tag, "outcome": run.predictions[k].outcome,
                                 "status": run.predictions[k].status,
                                 "newsworthiness": run.predictions[k].newsworthiness} for run in runs}}
                  for k, item in enumerate(fixture.items)],
    }
    return report


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def render_markdown(report: Dict, regressions: Optional[List[Dict]] = None) -> str:
    arms = report["arms"]
    names = list(arms)
    out = ["# Jev shadow evaluation (English/Chinese)", "",
           f"> **{report['disclaimer']}**", "",
           f"- Evidence: `{report['evidence']}`; Jev backend: `{report['jev_backend']}`; seed: `{report['seed']}`",
           f"- Fixture: {report['item_count']} headlines (en={report['languages']['en']}, zh={report['languages']['zh']}), "
           f"sha256 `{report['fixture_sha256'][:16]}`",
           f"- LiteLLM parser on invalid JSON: `{arms['litellm'].get('invalid_json_handling')}`", "",
           "## Quality", "", "| metric | " + " | ".join(names) + " |", "|---" * (len(names) + 1) + "|"]
    rows = [("accuracy", lambda a: a["quality"]["accuracy"]), ("macro F1", lambda a: a["quality"]["macro_f1"]),
            ("relevance precision", lambda a: a["quality"]["relevance"]["precision"]),
            ("relevance recall", lambda a: a["quality"]["relevance"]["recall"]),
            ("relevance F1", lambda a: a["quality"]["relevance"]["f1"]),
            ("false alert rate", lambda a: a["quality"]["false_alert_rate"]),
            ("top-priority recall", lambda a: a["quality"]["top_priority_recall"]),
            ("newsworthiness precision", lambda a: a["quality"]["newsworthiness"]["precision"]),
            ("newsworthiness recall", lambda a: a["quality"]["newsworthiness"]["recall"]),
            ("newsworthiness coverage", lambda a: a["quality"]["newsworthiness"]["coverage"]),
            ("ECE (5 bins)", lambda a: a["quality"]["calibration"]["ece_5bin"]),
            ("relevance Brier", lambda a: a["quality"]["calibration"]["relevance_brier"]),
            ("abstain rate", lambda a: a["quality"]["abstain_rate"]),
            ("fallback rate", lambda a: a["quality"]["fallback_rate"]),
            ("silent failure rate", lambda a: a["quality"]["silent_failure_rate"])]
    out += [f"| {label} | " + " | ".join(_fmt(get(arms[n])) for n in names) + " |" for label, get in rows]
    out += ["", "## Cost estimates and latency", "", "| metric | " + " | ".join(names) + " |",
            "|---" * (len(names) + 1) + "|"]
    for key in ("requests", "requests_per_item", "requests_with_reported_usage", "tokens_per_item",
                "failure_rate", "retry_rate", "latency_ms_p50", "latency_ms_p95", "concurrency",
                "run_makespan_ms", "cost_usd", "cost_usd_per_1k_items", "projected_daily_cost_usd"):
        out.append(f"| {key} | " + " | ".join(_fmt(arms[n]["cost_latency"][key]) for n in names) + " |")
    out += ["", "## Agreement", "", "| pair | rate | Cohen's kappa |", "|---|---|---|"]
    out += [f"| {pair} | {_fmt(v['rate'])} | {_fmt(v['cohen_kappa'])} |" for pair, v in report["agreement"].items()]
    for dimension in ("language", "adversarial", "cohort", "source"):
        out += ["", f"## Strata by {dimension}", "", "| arm | stratum | n | accuracy | relevance F1 | false alert | abstain | fallback | flags |",
                "|---|---|---|---|---|---|---|---|---|"]
        for n in names:
            for value, s in arms[n]["strata"][dimension].items():
                out.append(f"| {n} | {value} | {s['n']} | {_fmt(s['accuracy'])} | {_fmt(s['relevance_f1'])} | "
                           f"{_fmt(s['false_alert_rate'])} | {_fmt(s['abstain_rate'])} | {_fmt(s['fallback_rate'])} | "
                           f"{', '.join(s['flags']) or '-'} |")
    g = report["go_no_go"]
    out += ["", "## Go/no-go", "", f"Rollout authorized: **{g['rollout_authorized']}** (evidence: `{g['evidence']}`)"]
    for name in ("hybrid", "urgent_alert"):
        out += ["", f"### {name}: {g[name]['verdict']}", "", "| check | value | threshold | pass |", "|---|---|---|---|"]
        out += [f"| {c['check']} | {_fmt(c['value'])} | {c['op']} {_fmt(c['threshold'])} | {'yes' if c['pass'] else 'NO'} |"
                for c in g[name]["checks"]]
    if regressions is not None:
        out += ["", "## Regressions against the previous summary", ""]
        out += [f"- {r['arm']}.{r['metric']}: {_fmt(r['before'])} -> {_fmt(r['after'])}" for r in regressions] or ["- none"]
    return "\n".join(out) + "\n"


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Jev shadow evaluation and cost/latency benchmark. Offline by default.",
                                     allow_abbrev=False)
    parser.add_argument("--fixtures", default=str(DEFAULT_FIXTURES))
    parser.add_argument("--seed", type=int)
    parser.add_argument("--jev-backend", choices=("simulated", "client"), default="simulated",
                        help="client routes mocked answers through the production shadow classifier and Jev client")
    parser.add_argument("--json-out", help="write the full JSON report here")
    parser.add_argument("--markdown-out", help="write the human-readable report here")
    parser.add_argument("--summary-out", help="write the compact summary (golden format) here")
    parser.add_argument("--compare", help="summary JSON from an earlier run; regressions are listed")
    parser.add_argument("--fail-on-regression", action="store_true")
    parser.add_argument("--live", action="store_true", help="send the bundled synthetic fixture to both paid providers")
    parser.add_argument("--model", help="approved provider/model for live LiteLLM requests")
    parser.add_argument("--request-budget", type=int, help="maximum combined live provider attempts")
    args = parser.parse_args(argv)
    if args.live and (args.seed is not None or args.jev_backend != "simulated"):
        parser.error("Simulation options cannot be combined with --live")
    if not args.live and (args.model or args.request_budget is not None):
        parser.error("--model and --request-budget require --live")
    previous = json.loads(Path(args.compare).read_text(encoding="utf-8")) if args.compare else None
    try:
        report = run_benchmark(load_fixture(args.fixtures), args.seed, "live" if args.live else args.jev_backend,
                               model=args.model, request_budget=args.request_budget)
    except LivePreflightError as exc:
        print(f"{exc} No request was sent.", file=sys.stderr)
        return 2
    summary = summarize(report)
    regressions = None
    if previous is not None:
        regressions = compare(previous, summary)
        report["regressions"] = regressions
    markdown = render_markdown(report, regressions)
    for path, text in ((args.json_out, _dump(report)), (args.markdown_out, markdown), (args.summary_out, _dump(summary))):
        if path:
            Path(path).write_text(text, encoding="utf-8")
    if not args.markdown_out:
        sys.stdout.write(markdown)
    return 1 if args.fail_on_regression and regressions else 0


if __name__ == "__main__":
    raise SystemExit(main())
