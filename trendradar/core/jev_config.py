"""Configuration for the Jev adapter."""

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Literal, Self

JevMode = Literal["off", "shadow", "hybrid"]


@dataclass(frozen=True)
class JevConfig:
    """Validated settings with the adapter disabled by default."""

    enabled: bool = False
    mode: JevMode = "off"
    model: str = ""
    timeout_seconds: float = 10.0
    max_concurrency: int = 1
    max_requests_per_run: int = 20
    failure_policy: Literal["fallback"] = "fallback"

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("jev.enabled must be a boolean")
        if not isinstance(self.mode, str) or self.mode not in ("off", "shadow", "hybrid"):
            raise ValueError("jev.mode must be off, shadow, or hybrid")
        if not isinstance(self.model, str):
            raise ValueError("jev.model must be a string")
        if self.effective_mode != "off" and not self.model.strip():
            raise ValueError("jev.model must be nonblank when the effective mode is shadow or hybrid")
        if type(self.timeout_seconds) not in (int, float) or not 0 < self.timeout_seconds <= 60:
            raise ValueError("jev.timeout_seconds must be a number greater than 0 and at most 60")
        if type(self.max_concurrency) is not int or not 1 <= self.max_concurrency <= 8:
            raise ValueError("jev.max_concurrency must be an integer from 1 to 8")
        if type(self.max_requests_per_run) is not int or not 1 <= self.max_requests_per_run <= 100:
            raise ValueError("jev.max_requests_per_run must be an integer from 1 to 100")
        if not isinstance(self.failure_policy, str) or self.failure_policy != "fallback":
            raise ValueError("jev.failure_policy must be fallback")

        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds))

    @property
    def effective_mode(self) -> JevMode:
        return self.mode if self.enabled else "off"

    @classmethod
    def from_mapping(cls, raw: object) -> Self:
        """Read the Jev settings from their YAML section."""
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise ValueError("jev must be a mapping")
        if raw.keys() - {field.name for field in fields(cls)}:
            raise ValueError("jev contains unknown fields")
        return cls(**raw)
