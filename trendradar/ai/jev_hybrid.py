"""Confidence-aware hybrid filtering: use a Jev decision only when it clears measured thresholds.

Every headline that Jev does not decide with enough confidence goes to the existing
LiteLLM classifier unchanged. That covers low confidence, abstention, unknown topics,
errors, timeouts, rate limits, a missing key, budget exhaustion, the canary split and
any internal error. A Jev service failure is never treated as "no match".

The settings are inert by default (see ``HybridSettings``). Nothing here is applied
unless ``plan_mode`` returns ``"apply"``.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
from typing import Literal

from trendradar.ai.jev_shadow import ShadowObservation
from trendradar.core.jev_config import HybridSettings, JevSettings, rollback_requested

POLICY_VERSION = "headline-hybrid-1"
# Accepted topics are binary matches. Only the Jev ledger stores the Noul probability.
MATCH_GRADE = 1.0
Mode = Literal["off", "shadow", "apply"]


def plan_mode(hybrid: HybridSettings, jev: JevSettings, *, client_present: bool,
              environ: Mapping[str, str] | None = None) -> tuple[Mode, str]:
    """Decide what the hybrid step may do this run, with the reason.

    off: no Jev calls from this step. shadow: observe and count, apply nothing.
    apply: Jev decisions that clear the thresholds replace LiteLLM for those headlines.
    """
    reason = rollback_requested(hybrid, environ)
    if reason:
        return "off", reason
    if hybrid.rollout == "off":
        return "off", "rollout_off"
    if not client_present or not jev.active:
        return "off", "jev_inactive"
    if hybrid.rollout == "shadow":
        return "shadow", "rollout_shadow"
    if jev.mode != "hybrid":
        return "shadow", "jev_mode_not_hybrid"
    if not hybrid.thresholds_set:
        return "shadow", "thresholds_unset"
    return "apply", f"rollout_{hybrid.rollout}"


def in_canary(source_type: str, item: Mapping, percent: int) -> bool:
    """Stable per-headline bucket, so the same item stays in or out of the canary across runs."""
    if percent >= 100:
        return True
    if percent <= 0:
        return False
    key = f"{source_type}\x1f{item.get('id')}\x1f{item.get('title') or ''}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(key).digest()[:4], "big") % 100 < percent


@dataclass(frozen=True)
class Verdict:
    kind: Literal["accept", "reject", "fallback"]
    reason: str
    tag_id: int | None = None


def judge(observation: ShadowObservation | None, hybrid: HybridSettings,
          active_tag_ids: set[int], *, shadow: bool = False) -> Verdict:
    """Map one Jev observation to accept, reject or fallback. Threshold equality passes."""
    if observation is None:
        return Verdict("fallback", "no_decision")
    if observation.outcome == "abstain":
        return Verdict("fallback", "abstain")
    if observation.outcome == "failed":
        return Verdict("fallback", f"error:{observation.error_code or 'unknown'}")
    # A shadow-mode client always returns fallback, even with valid answers.
    # Simulate thresholds for those answers only in an observe-only plan.
    simulated = shadow and observation.adapter_status == "success" and observation.adapter_action == "fallback"
    if observation.adapter_action != "apply" and not simulated:
        return Verdict("fallback", "not_applied")
    relevance = observation.relevance_probability
    if observation.outcome == "unmatched":
        limit = hybrid.rejection_threshold
        if limit is None or relevance is None or relevance > limit:
            return Verdict("fallback", "uncertain_no_match")
        return Verdict("reject", "confident_no_match")
    if observation.outcome != "success" or observation.category_tag_id not in active_tag_ids:
        return Verdict("fallback", "unknown_category")
    if relevance is None or hybrid.relevance_threshold is None or relevance < hybrid.relevance_threshold:
        return Verdict("fallback", "low_relevance")
    confidence = observation.category_confidence
    if (confidence is None or hybrid.tag_confidence_threshold is None
            or confidence < hybrid.tag_confidence_threshold):
        return Verdict("fallback", "low_tag_confidence")
    return Verdict("accept", "confident_match", observation.category_tag_id)


@dataclass
class HybridTelemetry:
    """Counts only. Headlines, interests and error text never enter telemetry."""
    mode: Mode = "off"
    reason: str = "rollout_off"
    accepted: int = 0
    rejected: int = 0
    fallback: int = 0
    abstained: int = 0
    fallback_reasons: Counter = field(default_factory=Counter)

    def add(self, verdict: Verdict) -> None:
        if verdict.kind == "accept":
            self.accepted += 1
        elif verdict.kind == "reject":
            self.rejected += 1
        else:
            self.fallback += 1
            self.fallback_reasons[verdict.reason] += 1
            if verdict.reason == "abstain":
                self.abstained += 1

    def summary(self) -> str:
        line = (f"[Jev Hybrid] mode={self.mode} reason={self.reason} accepted={self.accepted} "
                f"rejected={self.rejected} fallback={self.fallback} abstained={self.abstained}")
        if self.fallback_reasons:
            line += " fallback_reasons=" + ",".join(
                f"{name}:{count}" for name, count in sorted(self.fallback_reasons.items()))
        return line


@dataclass
class HybridPlan:
    """What the pipeline should do with this run's pending headlines."""
    telemetry: HybridTelemetry
    results: list[dict] = field(default_factory=list)
    decided_ids: dict[str, list] = field(default_factory=lambda: {"hotlist": [], "rss": []})
    fallback_items: dict[str, list] = field(default_factory=lambda: {"hotlist": [], "rss": []})


def build_plan(mode: Mode, reason: str, hybrid: HybridSettings, pending: Mapping[str, Sequence[Mapping]],
               observations: Mapping[str, Mapping[int, ShadowObservation]],
               canary: Mapping[str, set], active_tags: Sequence[Mapping]) -> HybridPlan:
    """Split pending headlines into Jev-decided and LiteLLM fallback.

    ``observations`` maps source type to {news_item_id: observation} for the headlines
    Jev was asked about. In shadow mode nothing is decided, but would-be verdicts are counted.
    """
    plan = HybridPlan(HybridTelemetry(mode=mode, reason=reason))
    tag_ids = {t.get("id") for t in active_tags if type(t.get("id")) is int}
    for source_type, items in pending.items():
        seen = observations.get(source_type, {})
        for item in items:
            news_id = item.get("id")
            if news_id not in canary.get(source_type, set()):
                verdict = Verdict("fallback", "not_in_canary")
            else:
                verdict = judge(seen.get(news_id), hybrid, tag_ids, shadow=mode == "shadow")
            plan.telemetry.add(verdict)
            if mode != "apply" or verdict.kind == "fallback":
                plan.fallback_items[source_type].append(item)
                continue
            plan.decided_ids[source_type].append(news_id)
            if verdict.kind == "accept":
                plan.results.append({"news_item_id": news_id, "tag_id": verdict.tag_id,
                                     "relevance_score": MATCH_GRADE, "source_type": source_type})
    return plan


def fallback_plan(pending: Mapping[str, Sequence[Mapping]], mode: Mode, reason: str) -> HybridPlan:
    """Send every pending headline to the existing classifier."""
    plan = HybridPlan(HybridTelemetry(mode=mode, reason=reason))
    for source_type, items in pending.items():
        plan.fallback_items[source_type] = list(items)
        plan.telemetry.fallback += len(items)
        if items:
            plan.telemetry.fallback_reasons[reason] += len(items)
    return plan
