"""Validated configuration for observe-only news significance scoring."""

from dataclasses import dataclass, fields
import math
from typing import Literal, Mapping


@dataclass(frozen=True)
class SignificanceSettings:
    """Off by default. "observe" is the only mode: scores never change ranking, reports or notifications."""

    enabled: bool = False
    mode: Literal["observe"] = "observe"
    # Articles scored per run, in report order. Each one is at least one billed Jev attempt
    # that shares the run's jev.request_budget with every other feature.
    max_items: int = 10
    # Distinct sources reporting the same event before a major or urgent score
    # counts as corroborated. This is a structural rule, not a calibrated threshold.
    min_corroborating_sources: int = 2
    # Noul probability at or above which a story is flagged for elevated review.
    # None (default) means the Noul question is not asked. No calibrated value exists yet.
    review_threshold: float | None = None
    # Cache lifetime for successful scores in the #4 decision ledger.
    ttl_seconds: int = 24 * 60 * 60

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ValueError("significance.enabled must be a boolean")
        if self.mode != "observe":
            raise ValueError("significance.mode must be observe")
        for name, low, high in (("max_items", 0, 500), ("min_corroborating_sources", 1, 50),
                                ("ttl_seconds", 0, 7 * 24 * 60 * 60)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"significance.{name} must be an integer in [{low}, {high}]")
        threshold = self.review_threshold
        if threshold is not None and (type(threshold) not in (int, float) or not math.isfinite(threshold)
                                      or not 0 < threshold <= 1):
            raise ValueError("significance.review_threshold must be null or in (0, 1]")

    @classmethod
    def from_mapping(cls, raw: Mapping | None) -> "SignificanceSettings":
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping) or set(raw) - {f.name for f in fields(cls)}:
            raise ValueError("significance contains unknown settings")
        return cls(**raw)
