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

    def __post_init__(self):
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
