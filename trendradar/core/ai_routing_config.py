"""Validated, key-free settings for routing AI analysis to operator-approved LiteLLM models.

Everything is inert by default. Routing is off, the allowlist is empty, routes name
no model, no model has a price and every budget is zero. Any one of those gaps
means no routed AI request is made. The operator must supply all of them.
"""

from dataclasses import dataclass, field
import math
import re
from typing import Any, Literal, Mapping

ROUTES = ("skip", "lightweight", "standard", "deep", "review_required")
MODEL_ROUTES = ROUTES[1:]
PeriodScope = Literal["day", "schedule_period"]

# provider/model[/more], no whitespace, no empty segment, so no URL such as https://host can pass.
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+-]*(/[A-Za-z0-9._:@+-]+)+")


def valid_model_id(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 128 and bool(_MODEL_ID.fullmatch(value))


def _only(raw: Any, allowed: set, where: str) -> Mapping:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where} must be a mapping")
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"{where} has unsupported settings: {', '.join(sorted(map(str, unknown)))}")
    return raw


def _int(value: Any, where: str, high: int) -> int:
    if type(value) is not int or not 0 <= value <= high:
        raise ValueError(f"{where} must be an integer in [0, {high}]")
    return value


def _float(value: Any, where: str, high: float) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= high:
        raise ValueError(f"{where} must be a number in [0, {high}]")
    return float(value)


def _models(value: Any, where: str, *, allow_empty_string: bool = False) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{where} must be a list of provider/model identifiers")
    for item in value:
        if not valid_model_id(item):
            raise ValueError(f"{where} contains an invalid model identifier: {item!r}")
    return tuple(dict.fromkeys(value))


@dataclass(frozen=True)
class RouteLimits:
    """One route's operator-defined model and limits. Zero or empty means the route makes no call."""

    model: str = ""
    fallback_models: tuple[str, ...] = ()
    max_news: int = 0
    max_output_tokens: int = 0
    timeout_seconds: float = 0.0
    num_retries: int = 0

    @classmethod
    def from_mapping(cls, raw: Any, route: str) -> "RouteLimits":
        where = f"ai_routing.routes.{route}"
        raw = _only(raw, {"model", "fallback_models", "max_news", "max_output_tokens", "timeout_seconds", "num_retries"}, where)
        model = raw.get("model", "") or ""
        if model and not valid_model_id(model):
            raise ValueError(f"{where}.model must be a provider/model identifier or empty")
        return cls(
            model=model,
            fallback_models=_models(raw.get("fallback_models"), f"{where}.fallback_models"),
            max_news=_int(raw.get("max_news", 0), f"{where}.max_news", 1000),
            max_output_tokens=_int(raw.get("max_output_tokens", 0), f"{where}.max_output_tokens", 1_000_000),
            timeout_seconds=_float(raw.get("timeout_seconds", 0), f"{where}.timeout_seconds", 3600),
            num_retries=_int(raw.get("num_retries", 0), f"{where}.num_retries", 3),
        )

    def as_mapping(self) -> dict:
        return {"model": self.model, "fallback_models": list(self.fallback_models), "max_news": self.max_news,
                "max_output_tokens": self.max_output_tokens, "timeout_seconds": self.timeout_seconds,
                "num_retries": self.num_retries}


@dataclass(frozen=True)
class ModelPrice:
    input_per_million_usd: float
    output_per_million_usd: float

    @classmethod
    def from_mapping(cls, raw: Any, model: str) -> "ModelPrice":
        where = f"ai_routing.prices.{model}"
        raw = _only(raw, {"input_per_million_usd", "output_per_million_usd"}, where)
        if set(raw) != {"input_per_million_usd", "output_per_million_usd"}:
            raise ValueError(f"{where} needs input_per_million_usd and output_per_million_usd")
        return cls(_float(raw["input_per_million_usd"], f"{where}.input_per_million_usd", 1e6),
                   _float(raw["output_per_million_usd"], f"{where}.output_per_million_usd", 1e6))

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input_per_million_usd + output_tokens * self.output_per_million_usd) / 1_000_000


@dataclass(frozen=True)
class BudgetLimits:
    """Zero means nothing is allowed. Every limit must be positive for a call to proceed."""

    max_calls: int = 0
    max_tokens: int = 0
    max_cost_usd: float = 0.0
    max_latency_seconds: float = 0.0

    @classmethod
    def from_mapping(cls, raw: Any, where: str, *, latency: bool) -> "BudgetLimits":
        keys = {"max_calls", "max_tokens", "max_cost_usd"} | ({"max_latency_seconds"} if latency else set())
        raw = _only(raw, keys, where)
        return cls(
            max_calls=_int(raw.get("max_calls", 0), f"{where}.max_calls", 1_000_000),
            max_tokens=_int(raw.get("max_tokens", 0), f"{where}.max_tokens", 10_000_000_000),
            max_cost_usd=_float(raw.get("max_cost_usd", 0), f"{where}.max_cost_usd", 1e6),
            max_latency_seconds=_float(raw.get("max_latency_seconds", 0), f"{where}.max_latency_seconds", 86400),
        )

    def as_mapping(self, *, latency: bool) -> dict:
        data = {"max_calls": self.max_calls, "max_tokens": self.max_tokens, "max_cost_usd": self.max_cost_usd}
        if latency:
            data["max_latency_seconds"] = self.max_latency_seconds
        return data


_TOP_KEYS = {
    "enabled", "use_jev", "allowed_models", "fallback_route", "deep_requires_high_significance",
    "allow_jev_skip", "chars_per_token", "routes", "prices", "per_run", "per_period", "period_scope",
    "ledger_file", "audit_file", "filter_route", "translation_route",
}


@dataclass(frozen=True)
class AIRoutingSettings:
    enabled: bool = False
    use_jev: bool = True
    allowed_models: tuple[str, ...] = ()
    fallback_route: str = "skip"
    deep_requires_high_significance: bool = True
    allow_jev_skip: bool = False
    chars_per_token: float = 1.0
    routes: Mapping[str, RouteLimits] = field(default_factory=lambda: {r: RouteLimits() for r in MODEL_ROUTES})
    prices: Mapping[str, ModelPrice] = field(default_factory=dict)
    per_run: BudgetLimits = BudgetLimits()
    per_period: BudgetLimits = BudgetLimits()
    period_scope: PeriodScope = "day"
    ledger_file: str = "output/ai_routing/budget_ledger.json"
    audit_file: str = "output/ai_routing/audit.jsonl"
    # Fixed routes for the other LiteLLM call sites. Jev is not asked; budgets still apply.
    filter_route: str = "lightweight"
    translation_route: str = "lightweight"

    @classmethod
    def from_mapping(cls, raw: Mapping | None, *, enabled_override: bool | None = None) -> "AIRoutingSettings":
        raw = _only(raw, _TOP_KEYS, "ai_routing")
        enabled = raw.get("enabled", False) if enabled_override is None else enabled_override
        for name, value in (("enabled", enabled), ("use_jev", raw.get("use_jev", True)),
                            ("deep_requires_high_significance", raw.get("deep_requires_high_significance", True)),
                            ("allow_jev_skip", raw.get("allow_jev_skip", False))):
            if type(value) is not bool:
                raise ValueError(f"ai_routing.{name} must be a boolean")
        fallback_route = raw.get("fallback_route", "skip")
        if fallback_route not in ROUTES:
            raise ValueError(f"ai_routing.fallback_route must be one of {', '.join(ROUTES)}")
        for name in ("filter_route", "translation_route"):
            if raw.get(name, "lightweight") not in ROUTES:
                raise ValueError(f"ai_routing.{name} must be one of {', '.join(ROUTES)}")
        if raw.get("deep_requires_high_significance", True):
            for name in ("fallback_route", "filter_route", "translation_route"):
                if raw.get(name) == "deep":
                    raise ValueError(f"ai_routing.{name} cannot be deep when high significance is required")
        period_scope = raw.get("period_scope", "day")
        if period_scope not in ("day", "schedule_period"):
            raise ValueError("ai_routing.period_scope must be day or schedule_period")
        chars_per_token = _float(raw.get("chars_per_token", 1.0), "ai_routing.chars_per_token", 16)
        if chars_per_token <= 0:
            raise ValueError("ai_routing.chars_per_token must be greater than zero")
        routes_raw = _only(raw.get("routes"), set(MODEL_ROUTES), "ai_routing.routes")
        prices_raw = raw.get("prices") or {}
        if not isinstance(prices_raw, Mapping):
            raise ValueError("ai_routing.prices must be a mapping")
        prices = {}
        for model, price in prices_raw.items():
            if not valid_model_id(model):
                raise ValueError(f"ai_routing.prices has an invalid model identifier: {model!r}")
            prices[model] = ModelPrice.from_mapping(price, model)
        for name in ("ledger_file", "audit_file"):
            value = raw.get(name, getattr(cls, name))
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"ai_routing.{name} must be a nonempty path")
        return cls(
            enabled=enabled,
            use_jev=raw.get("use_jev", True),
            allowed_models=_models(raw.get("allowed_models"), "ai_routing.allowed_models"),
            fallback_route=fallback_route,
            deep_requires_high_significance=raw.get("deep_requires_high_significance", True),
            allow_jev_skip=raw.get("allow_jev_skip", False),
            chars_per_token=chars_per_token,
            routes={r: RouteLimits.from_mapping(routes_raw.get(r), r) for r in MODEL_ROUTES},
            prices=prices,
            per_run=BudgetLimits.from_mapping(raw.get("per_run"), "ai_routing.per_run", latency=True),
            per_period=BudgetLimits.from_mapping(raw.get("per_period"), "ai_routing.per_period", latency=False),
            period_scope=period_scope,
            ledger_file=raw.get("ledger_file", cls.ledger_file),
            audit_file=raw.get("audit_file", cls.audit_file),
            filter_route=raw.get("filter_route", "lightweight"),
            translation_route=raw.get("translation_route", "lightweight"),
        )

    def as_mapping(self) -> dict:
        """Plain data that round-trips through from_mapping and serializes as JSON."""
        return {
            "enabled": self.enabled, "use_jev": self.use_jev, "allowed_models": list(self.allowed_models),
            "fallback_route": self.fallback_route,
            "deep_requires_high_significance": self.deep_requires_high_significance,
            "allow_jev_skip": self.allow_jev_skip, "chars_per_token": self.chars_per_token,
            "routes": {r: limits.as_mapping() for r, limits in self.routes.items()},
            "prices": {m: {"input_per_million_usd": p.input_per_million_usd,
                           "output_per_million_usd": p.output_per_million_usd} for m, p in self.prices.items()},
            "per_run": self.per_run.as_mapping(latency=True),
            "per_period": self.per_period.as_mapping(latency=False),
            "period_scope": self.period_scope, "ledger_file": self.ledger_file, "audit_file": self.audit_file,
            "filter_route": self.filter_route, "translation_route": self.translation_route,
        }

    def route_gaps(self, route: str) -> list[str]:
        """Reasons a route cannot make a call, from configuration alone. Empty means it is ready."""
        if route == "skip":
            return ["skip_route"]
        limits = self.routes.get(route)
        if limits is None:
            return ["unknown_route"]
        gaps = []
        if not self.allowed_models:
            gaps.append("allowlist_empty")
        if not limits.model:
            gaps.append("route_model_unset")
        elif limits.model not in self.allowed_models:
            gaps.append("model_not_allowlisted")
        for name in ("max_news", "max_output_tokens", "timeout_seconds"):
            if not getattr(limits, name):
                gaps.append(f"route_{name}_unset")
        models = (limits.model, *self.approved_fallbacks(route)) if limits.model else ()
        if any(m not in self.prices for m in models):
            gaps.append("price_unknown")
        for scope, budget, latency in (("per_run", self.per_run, True), ("per_period", self.per_period, False)):
            for name in ("max_calls", "max_tokens", "max_cost_usd") + (("max_latency_seconds",) if latency else ()):
                if not getattr(budget, name):
                    gaps.append(f"{scope}_{name}_unset")
        return gaps

    def approved_fallbacks(self, route: str) -> tuple[str, ...]:
        limits = self.routes[route]
        return tuple(m for m in limits.fallback_models if m in self.allowed_models and m != limits.model)


def diagnosis(settings: AIRoutingSettings) -> tuple[str, str]:
    if not settings.enabled:
        return "pass", "Off. AI analysis uses the existing single-model path."
    ready = [r for r in MODEL_ROUTES if not settings.route_gaps(r)]
    if not ready:
        gaps = sorted({g for r in MODEL_ROUTES for g in settings.route_gaps(r)})
        return "warn", f"On, but no route can call a model, so no routed AI request will be made. Gaps: {', '.join(gaps)}."
    return "pass", (f"On. Ready routes: {', '.join(ready)}. Allowlisted models: {len(settings.allowed_models)}. "
                    f"Fallback route: {settings.fallback_route}. Period scope: {settings.period_scope}.")
