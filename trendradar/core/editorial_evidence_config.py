"""Validated configuration for optional editorial evidence checks."""

from dataclasses import dataclass, fields
import math
from typing import Mapping


@dataclass(frozen=True)
class EditorialEvidenceSettings:
    enabled: bool = False
    jev_advisory: bool = False
    min_support: float = 0.6            # share of a claim's terms found in one source
    corroboration: int = 2              # distinct sources for a high-consequence claim
    max_sources: int = 200
    max_source_chars: int = 2000
    max_claims: int = 60
    max_claim_chars: int = 600
    max_jev_sources: int = 10
    flag_confidence: float = 0.6        # minimum Jev choice confidence for a flag
    high_impact_probability: float = 0.7

    def __post_init__(self):
        for name in ("enabled", "jev_advisory"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"editorial_evidence.{name} must be a boolean")
        for name, low, high in (("corroboration", 1, 10), ("max_sources", 1, 2000),
                                ("max_source_chars", 64, 20000), ("max_claims", 1, 500),
                                ("max_claim_chars", 64, 4000), ("max_jev_sources", 0, 100)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"editorial_evidence.{name} must be an integer in [{low}, {high}]")
        for name in ("min_support", "flag_confidence", "high_impact_probability"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 1:
                raise ValueError(f"editorial_evidence.{name} must be in (0, 1]")

    @classmethod
    def from_mapping(cls, raw: Mapping | None) -> "EditorialEvidenceSettings":
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping) or set(raw) - {f.name for f in fields(cls)}:
            raise ValueError("editorial_evidence contains an unknown setting")
        return cls(**raw)
