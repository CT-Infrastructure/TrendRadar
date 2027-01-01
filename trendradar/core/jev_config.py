"""Validated, key-free configuration for per-run Jev decisions."""

from dataclasses import dataclass, fields
from importlib import metadata
import math
import os
from typing import Literal, Mapping

SDK_VERSION = "0.7.6"
FailurePolicy = Literal["fallback", "abstain"]


@dataclass(frozen=True)
class JevSettings:
    enabled: bool = False
    mode: Literal["off", "shadow", "hybrid"] = "off"
    model: str = "jev-latest"
    timeout_seconds: float = 10.0
    max_concurrency: int = 2
    request_budget: int = 25
    max_retries: int = 1
    circuit_failures: int = 3
    circuit_cooldown_seconds: float = 30.0
    failure_policy: FailurePolicy = "fallback"
    screen_sources: bool = False

    def __post_init__(self):
        if type(self.screen_sources) is not bool:
            raise ValueError("jev.screen_sources must be a boolean")
        if type(self.enabled) is not bool:
            raise ValueError("jev.enabled must be a boolean")
        if self.mode not in ("off", "shadow", "hybrid"):
            raise ValueError("jev.mode must be off, shadow or hybrid")
        if self.failure_policy not in ("fallback", "abstain"):
            raise ValueError("jev.failure_policy must be fallback or abstain")
        if not isinstance(self.model, str) or not self.model.strip() or len(self.model) > 128:
            raise ValueError("jev.model must be a nonempty model identifier up to 128 characters")
        for name, low, high in (
            ("max_concurrency", 1, 32), ("request_budget", 0, 10000),
            ("max_retries", 0, 3), ("circuit_failures", 1, 100),
        ):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"jev.{name} must be an integer in [{low}, {high}]")
        for name, maximum in (("timeout_seconds", 120), ("circuit_cooldown_seconds", 3600)):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= maximum:
                raise ValueError(f"jev.{name} must be greater than zero and at most {maximum}")

    @property
    def active(self) -> bool:
        return self.enabled and self.mode != "off"

    @classmethod
    def from_mapping(cls, raw: Mapping | None) -> "JevSettings":
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping) or set(raw) - {f.name for f in fields(cls)}:
            raise ValueError("jev must contain only documented settings; credentials belong in TYPESAFE_API_KEY")
        return cls(**raw)


def sdk_installed() -> bool:
    try:
        return metadata.version("typesafe-sdk") == SDK_VERSION
    except metadata.PackageNotFoundError:
        return False


def diagnosis(settings: JevSettings) -> tuple[str, str]:
    if not settings.active:
        return "pass", "Off. Existing decisions are used."
    key_present = bool(os.environ.get("TYPESAFE_API_KEY", "").strip())
    installed = sdk_installed()
    detail = (
        f"mode={settings.mode}, budget={settings.request_budget}, concurrency={settings.max_concurrency}, "
        f"timeout={settings.timeout_seconds}s, failure_policy={settings.failure_policy}. "
        f"SDK {SDK_VERSION} {'installed' if installed else 'missing or incompatible'}. "
        f"TYPESAFE_API_KEY {'set' if key_present else 'missing'}."
    )
    return ("pass" if key_present and installed else "warn"), detail


HybridRollout = Literal["off", "shadow", "canary", "active"]
_HYBRID_THRESHOLDS = ("relevance_threshold", "tag_confidence_threshold", "rejection_threshold")


@dataclass(frozen=True)
class HybridSettings:
    """ai_filter.jev_hybrid: confidence-aware use of Jev decisions inside the AI filter.

    The defaults are inert. No threshold has a calibrated default: Jev decisions are
    applied only after an operator supplies measured thresholds, sets rollout to
    canary or active, and sets jev.enabled with jev.mode hybrid. rollback=true
    (or TRENDRADAR_JEV_HYBRID_ROLLBACK=1) restores the existing path in one setting.
    """
    rollout: HybridRollout = "off"
    canary_percent: int = 0
    rollback: bool = False
    # Minimum Jev relevance probability to accept a topic match (inclusive).
    relevance_threshold: float | None = None
    # Minimum Jev category confidence to accept a topic match (inclusive).
    tag_confidence_threshold: float | None = None
    # Maximum Jev relevance probability to accept an explicit "other" as no-match (inclusive).
    # Unset means every Jev no-match is re-checked by the existing LiteLLM classifier.
    rejection_threshold: float | None = None

    def __post_init__(self):
        if self.rollout not in ("off", "shadow", "canary", "active"):
            raise ValueError("ai_filter.jev_hybrid.rollout must be off, shadow, canary or active")
        if type(self.canary_percent) is not int or not 0 <= self.canary_percent <= 100:
            raise ValueError("ai_filter.jev_hybrid.canary_percent must be an integer in [0, 100]")
        if type(self.rollback) is not bool:
            raise ValueError("ai_filter.jev_hybrid.rollback must be a boolean")
        for name in _HYBRID_THRESHOLDS:
            value = getattr(self, name)
            if value is None:
                continue
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError(f"ai_filter.jev_hybrid.{name} must be null or a number in [0, 1]")
        if (self.rejection_threshold is not None and self.relevance_threshold is not None
                and self.rejection_threshold >= self.relevance_threshold):
            raise ValueError("ai_filter.jev_hybrid.rejection_threshold must be below relevance_threshold")

    @property
    def thresholds_set(self) -> bool:
        """Accepting a match needs both acceptance thresholds. Rejection stays optional."""
        return self.relevance_threshold is not None and self.tag_confidence_threshold is not None

    @classmethod
    def from_mapping(cls, raw: Mapping | None) -> "HybridSettings":
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping) or set(raw) - {f.name for f in fields(cls)}:
            raise ValueError("ai_filter.jev_hybrid must contain only documented settings")
        raw = dict(raw)
        if raw.get("rollout") is False:  # unquoted YAML off
            raw["rollout"] = "off"
        return cls(**raw)


ROLLBACK_ENV = "TRENDRADAR_JEV_HYBRID_ROLLBACK"


def rollback_requested(settings: HybridSettings, environ: Mapping[str, str] | None = None) -> str | None:
    """Return the rollback reason, or None. The environment switch works without a config edit."""
    if settings.rollback:
        return "config_rollback"
    env = os.environ if environ is None else environ
    if env.get(ROLLBACK_ENV, "").strip().lower() in ("1", "true", "yes", "on"):
        return "env_rollback"
    return None
