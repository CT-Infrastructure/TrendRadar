"""Deterministic MCP tool policy: effect classes, operator policy and side-effect gates.

Authority comes only from the operator: the policy file and the local approval
directory. Tool arguments, article text, model output and Jev answers are data.
Nothing in this module consults a model.

With no policy file the guard is disabled and every tool keeps its baseline
behaviour. A configured but unreadable or invalid policy fails closed for the
guarded tools.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any

import yaml


POLICY_ENV = "TRENDRADAR_MCP_POLICY_FILE"
DEFAULT_POLICY_PATH = Path("config") / "mcp_policy.yaml"
APPROVAL_VERSION = 1
HARD_MAX_TTL_SECONDS = 24 * 3600
HARD_MAX_SYNC_DAYS = 30
HARD_MAX_MESSAGE_CHARS = 20000
MAX_TITLE_CHARS = 200
_MAX_APPROVAL_BYTES = 4096
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_APPROVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")


class Effect(StrEnum):
    READ_ONLY = "read_only"
    DATA_MUTATING = "data_mutating"
    EXTERNAL_SIDE_EFFECT = "external_side_effect"


class Category(StrEnum):
    SEARCH = "search"
    TREND_ANALYSIS = "trend_analysis"
    ARTICLE_READ = "article_read"
    REPORT_GENERATION = "report_generation"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    effect: Effect
    category: Category | None = None
    network: bool = False  # Contacts an external service even when read-only.

    @property
    def recommendable(self) -> bool:
        return self.effect is Effect.READ_ONLY and self.category is not None


def _spec(name, effect=Effect.READ_ONLY, category=None, network=False):
    return name, ToolSpec(name, effect, category, network)


# Every tool the server registers. A test keeps this aligned with server.py.
TOOL_CATALOG: Mapping[str, ToolSpec] = dict((
    _spec("resolve_date_range"),
    _spec("get_latest_news", category=Category.SEARCH),
    _spec("get_trending_topics", category=Category.TREND_ANALYSIS),
    _spec("get_latest_rss", category=Category.SEARCH),
    _spec("search_rss", category=Category.SEARCH),
    _spec("get_rss_feeds_status"),
    _spec("get_latest_web_search", category=Category.SEARCH),
    _spec("search_web_history", category=Category.SEARCH),
    _spec("get_web_search_status"),
    _spec("live_web_search", network=True),  # Requires a provider call. Never recommend it.
    _spec("get_news_by_date", category=Category.SEARCH),
    _spec("analyze_topic_trend", category=Category.TREND_ANALYSIS),
    _spec("analyze_data_insights", category=Category.TREND_ANALYSIS),
    _spec("analyze_sentiment", category=Category.TREND_ANALYSIS),
    _spec("find_related_news", category=Category.SEARCH),
    _spec("generate_summary_report", category=Category.REPORT_GENERATION),
    _spec("aggregate_news", category=Category.REPORT_GENERATION),
    _spec("compare_periods", category=Category.TREND_ANALYSIS),
    _spec("search_news", category=Category.SEARCH),
    _spec("get_current_config"),
    _spec("get_system_status"),
    _spec("check_version", network=True),
    _spec("trigger_crawl", Effect.DATA_MUTATING, network=True),
    _spec("sync_from_remote", Effect.DATA_MUTATING, network=True),
    _spec("get_storage_status"),
    _spec("list_available_dates", network=True),
    _spec("read_article", category=Category.ARTICLE_READ, network=True),
    _spec("read_articles_batch", category=Category.ARTICLE_READ, network=True),
    _spec("get_channel_format_guide"),
    _spec("get_notification_channels"),
    _spec("send_notification", Effect.EXTERNAL_SIDE_EFFECT, network=True),
    _spec("recommend_news_tool"),  # Registered only when the policy enables it.
))

GUARDED_TOOLS = frozenset(n for n, s in TOOL_CATALOG.items() if s.effect is not Effect.READ_ONLY)
OPTIONAL_TOOLS = frozenset({"recommend_news_tool"})
# Same IDs as mcp_server.tools.notification._CHANNEL_REQUIREMENTS (checked by a test).
KNOWN_CHANNELS = frozenset({
    "feishu", "dingtalk", "wework", "telegram", "email", "ntfy", "bark", "slack", "generic_webhook",
})
TRANSPORTS = frozenset({"stdio", "http"})


class PolicyError(ValueError):
    """The operator policy file is missing, unreadable or invalid."""


class Denied(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ToolRule:
    allowed: bool = False
    require_approval: bool = True
    transports: frozenset[str] = frozenset({"stdio"})
    channels: frozenset[str] = frozenset()  # send_notification destination allowlist
    max_message_chars: int = 4000
    platforms: frozenset[str] | None = None  # trigger_crawl; None means any configured platform
    allow_save_to_local: bool = False
    max_days: int = 7

    @classmethod
    def parse(cls, tool: str, raw: Any) -> "ToolRule":
        allowed_keys = {"allowed", "require_approval", "transports"} | {
            "send_notification": {"channels", "max_message_chars"},
            "trigger_crawl": {"platforms", "allow_save_to_local"},
            "sync_from_remote": {"max_days"},
        }[tool]
        if not isinstance(raw, Mapping) or set(raw) - allowed_keys:
            raise PolicyError(f"tools.{tool} accepts only: {', '.join(sorted(allowed_keys))}")
        values: dict[str, Any] = {}
        for key in ("allowed", "require_approval", "allow_save_to_local"):
            if key in raw:
                if type(raw[key]) is not bool:
                    raise PolicyError(f"tools.{tool}.{key} must be a boolean")
                values[key] = raw[key]
        if "transports" in raw:
            values["transports"] = _string_set(raw["transports"], f"tools.{tool}.transports", TRANSPORTS)
        if "channels" in raw:
            values["channels"] = _string_set(raw["channels"], f"tools.{tool}.channels", KNOWN_CHANNELS)
        if "platforms" in raw and raw["platforms"] is not None:
            values["platforms"] = _string_set(raw["platforms"], f"tools.{tool}.platforms")
        for key, high in (("max_message_chars", HARD_MAX_MESSAGE_CHARS), ("max_days", HARD_MAX_SYNC_DAYS)):
            if key in raw:
                if type(raw[key]) is not int or not 1 <= raw[key] <= high:
                    raise PolicyError(f"tools.{tool}.{key} must be an integer in [1, {high}]")
                values[key] = raw[key]
        return cls(**values)


def _string_set(raw: Any, name: str, allowed: frozenset[str] | None = None) -> frozenset[str]:
    if not isinstance(raw, list) or not all(isinstance(v, str) and _IDENTIFIER.match(v) for v in raw):
        raise PolicyError(f"{name} must be a list of lowercase identifiers")
    if allowed is not None and set(raw) - allowed:
        raise PolicyError(f"{name} contains unknown values: {', '.join(sorted(set(raw) - allowed))}")
    return frozenset(raw)


@dataclass(frozen=True)
class ToolPolicy:
    """Operator policy. The default instance is the disabled baseline."""

    guardrails: bool = False
    recommendation: bool = False
    jev_review: bool = False  # Opt in to the bounded Jev review signal for recommendations.
    source: str | None = None
    error: str | None = None  # Set when the policy failed closed.
    approvers: frozenset[str] = frozenset()
    approval_directory: Path | None = None
    approval_max_ttl_seconds: int = 900
    review_abstain_threshold: float = 0.5
    min_confidence: float = 0.5
    audit_log: Path | None = None
    tools: Mapping[str, ToolRule] = field(default_factory=dict)

    @property
    def failed_closed(self) -> bool:
        return self.error is not None

    @classmethod
    def fail_closed(cls, source: str | None, error: str) -> "ToolPolicy":
        return cls(guardrails=True, recommendation=False, source=source, error=error)

    @classmethod
    def parse(cls, raw: Any, *, base: Path, source: str | None = None,
              state_directory: Path | None = None) -> "ToolPolicy":
        keys = {"version", "guardrails", "recommendation", "jev_review", "approvers", "approval_directory",
                "approval_max_ttl_seconds", "review_abstain_threshold", "min_confidence", "audit_log", "tools"}
        if not isinstance(raw, Mapping):
            raise PolicyError("policy must be a mapping")
        if set(raw) - keys:
            raise PolicyError(f"unknown policy keys: {', '.join(sorted(map(str, set(raw) - keys)))}")
        if type(raw.get("version")) is not int or raw["version"] != 1:
            raise PolicyError("policy version must be 1")
        values: dict[str, Any] = {"source": source}
        for key in ("guardrails", "recommendation", "jev_review"):
            if type(raw.get(key, False)) is not bool:
                raise PolicyError(f"{key} must be a boolean")
            values[key] = raw.get(key, False)
        approvers = raw.get("approvers", [])
        if not isinstance(approvers, list) or not all(isinstance(a, str) and _APPROVER.match(a) for a in approvers):
            raise PolicyError("approvers must be a list of operator identifiers")
        values["approvers"] = frozenset(approvers)
        for key in ("approval_directory", "audit_log"):
            if raw.get(key) is not None:
                if not isinstance(raw[key], str) or not raw[key].strip():
                    raise PolicyError(f"{key} must be a path")
                values[key] = (base / Path(raw[key]).expanduser()).resolve()
        if "approval_directory" not in values and state_directory is not None:
            # Pending records hold agent-supplied message text: keep them out of the source tree.
            values["approval_directory"] = state_directory / "mcp-approvals"
        ttl = raw.get("approval_max_ttl_seconds", 900)
        if type(ttl) is not int or not 1 <= ttl <= HARD_MAX_TTL_SECONDS:
            raise PolicyError(f"approval_max_ttl_seconds must be an integer in [1, {HARD_MAX_TTL_SECONDS}]")
        values["approval_max_ttl_seconds"] = ttl
        for key, default in (("review_abstain_threshold", 0.5), ("min_confidence", 0.5)):
            value = raw.get(key, default)
            if type(value) not in (int, float) or not 0 <= value <= 1:
                raise PolicyError(f"{key} must be a number in [0, 1]")
            values[key] = float(value)
        tools = raw.get("tools", {})
        if not isinstance(tools, Mapping):
            raise PolicyError("tools must be a mapping")
        unknown = set(tools) - GUARDED_TOOLS
        if unknown:
            raise PolicyError(f"tools may only configure guarded tools; unknown or unguarded: "
                              f"{', '.join(sorted(map(str, unknown)))}")
        values["tools"] = {name: ToolRule.parse(name, rule) for name, rule in tools.items()}
        needs_approval = [n for n, r in values["tools"].items() if r.allowed and r.require_approval]
        if values["guardrails"] and needs_approval and (not values["approvers"] or "approval_directory" not in values):
            raise PolicyError("approvers and an approval directory (explicit, or a resolvable "
                              "per-user state directory) are required when an allowed tool requires approval")
        return cls(**values)


def state_directory(environ: Mapping[str, str]) -> Path | None:
    """Per-user TrendRadar state directory outside any checkout, or None if undeterminable."""
    for key, suffix in (("XDG_STATE_HOME", ()), ("LOCALAPPDATA", ()), ("HOME", (".local", "state"))):
        value = environ.get(key, "").strip()
        if value and Path(value).is_absolute():
            return Path(value, *suffix, "trendradar")
    return None


def load_policy(project_root: str | os.PathLike | None = None,
                environ: Mapping[str, str] | None = None) -> ToolPolicy:
    """Load the operator policy. Absent default file: disabled. Anything else wrong: fail closed."""
    environ = os.environ if environ is None else environ
    root = Path(project_root).absolute() if project_root else Path.cwd()
    explicit = environ.get(POLICY_ENV, "").strip()
    path = Path(explicit) if explicit else root / DEFAULT_POLICY_PATH
    if not path.is_absolute():
        path = root / path
    try:
        if not explicit:
            try:
                path.lstat()
            except FileNotFoundError:
                return ToolPolicy()
        if not path.is_file():
            raise PolicyError("policy file not found")
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        return ToolPolicy.parse(raw, base=root, source=str(path), state_directory=state_directory(environ))
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as error:
        # Parser diagnostics may contain configuration values. Never return them to a caller.
        return ToolPolicy.fail_closed(str(path), f"{type(error).__name__}: check the MCP policy file")


def request_digest(tool: str, arguments: Mapping[str, Any]) -> str:
    canonical = json.dumps({"tool": tool, "arguments": arguments}, sort_keys=True,
                           ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- argument validation

_SIGNATURES = {
    "send_notification": {"message", "title", "channels"},
    "trigger_crawl": {"platforms", "save_to_local", "include_url"},
    "sync_from_remote": {"days"},
}


def _bool(arguments, key, default=False):
    value = arguments.get(key, default)
    if type(value) is not bool:
        raise Denied("INVALID_ARGUMENTS", f"{key} must be a boolean")
    return value


def _identifiers(value, key):
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and _IDENTIFIER.fullmatch(v) for v in value):
        raise Denied("INVALID_ARGUMENTS", f"{key} must be a nonempty list of lowercase identifiers")
    if len(value) != len(set(value)):
        raise Denied("INVALID_ARGUMENTS", f"{key} must not contain duplicates")
    return sorted(value)


def canonical_arguments(tool: str, arguments: Mapping[str, Any], rule: ToolRule) -> dict:
    """Validate arguments against type rules and per-tool operator scopes; return a canonical copy."""
    if not isinstance(arguments, Mapping) or set(arguments) - _SIGNATURES[tool]:
        raise Denied("INVALID_ARGUMENTS", f"{tool} accepts only: {', '.join(sorted(_SIGNATURES[tool]))}")
    if tool == "send_notification":
        message = arguments.get("message")
        title = arguments.get("title", "TrendRadar Notification")
        if not isinstance(message, str) or not message.strip():
            raise Denied("INVALID_ARGUMENTS", "message must be a nonempty string")
        if len(message) > rule.max_message_chars:
            raise Denied("SCOPE_EXCEEDED", f"message exceeds the {rule.max_message_chars}-character policy limit")
        if not isinstance(title, str) or len(title) > MAX_TITLE_CHARS:
            raise Denied("INVALID_ARGUMENTS", f"title must be a string of at most {MAX_TITLE_CHARS} characters")
        if arguments.get("channels") is None:
            raise Denied("DESTINATION_NOT_ALLOWED", "guardrails require an explicit channels list")
        channels = _identifiers(arguments["channels"], "channels")
        unknown = set(channels) - KNOWN_CHANNELS
        if unknown:
            raise Denied("INVALID_ARGUMENTS", f"unknown channels: {', '.join(sorted(unknown))}")
        blocked = set(channels) - rule.channels
        if blocked:
            raise Denied("DESTINATION_NOT_ALLOWED", f"channels not in the operator allowlist: {', '.join(sorted(blocked))}")
        return {"message": message, "title": title, "channels": channels}
    if tool == "trigger_crawl":
        platforms = arguments.get("platforms")
        if platforms is None:
            if rule.platforms is not None:
                raise Denied("SCOPE_EXCEEDED", "the policy restricts platforms; list them explicitly")
        else:
            platforms = _identifiers(platforms, "platforms")
            if rule.platforms is not None and set(platforms) - rule.platforms:
                raise Denied("SCOPE_EXCEEDED", "platforms outside the operator allowlist: "
                             + ", ".join(sorted(set(platforms) - rule.platforms)))
        save = _bool(arguments, "save_to_local")
        if save and not rule.allow_save_to_local:
            raise Denied("SCOPE_EXCEEDED", "the policy does not allow save_to_local")
        return {"platforms": platforms, "save_to_local": save, "include_url": _bool(arguments, "include_url")}
    days = arguments.get("days", 7)
    if type(days) is not int or days < 0:
        raise Denied("INVALID_ARGUMENTS", "days must be a non-negative integer")
    if days > rule.max_days:
        raise Denied("SCOPE_EXCEEDED", f"days exceeds the policy limit of {rule.max_days}")
    return {"days": days}


# ---------------------------------------------------------------- approvals

def _utc(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError
    return parsed.astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _private_dir(path: Path, *, ignored: bool = False) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if ignored:
        # Narrow self-ignore so an in-tree explicit path never stages request records.
        marker = path / ".gitignore"
        if not marker.exists():
            try:
                fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write("# Written by TrendRadar MCP approvals; request records are local state.\n*\n")
            except FileExistsError:
                pass


def _unsafe_mode(st: os.stat_result) -> bool:
    return os.name == "posix" and bool(st.st_mode & 0o022)


class ApprovalStore:
    """Single-use human approvals in an operator-controlled directory.

    An approval file is ``<request_digest>.json`` written by the operator CLI. It is
    bound to one tool and the digest of its exact canonical arguments, names an
    approver from the policy and expires. Consumption is an atomic rename, so a
    replayed or concurrent call cannot reuse it. Text inside tool arguments can
    never create or satisfy an approval.
    """

    def __init__(self, directory: Path, approvers: frozenset[str], max_ttl_seconds: int,
                 clock: Callable[[], datetime] | None = None):
        self.directory = Path(directory)
        self.approvers = approvers
        self.max_ttl_seconds = max_ttl_seconds
        self.clock = clock or (lambda: _now())

    def _check_directory(self) -> None:
        st = os.lstat(self.directory)
        if not stat.S_ISDIR(st.st_mode) or _unsafe_mode(st):
            raise Denied("APPROVAL_STORE_UNSAFE", "approval directory must be a real directory that only its owner can write")

    def record_pending(self, tool: str, digest: str, arguments: Mapping[str, Any]) -> None:
        """Best-effort note of a blocked request so a human can inspect it before approving."""
        try:
            pending = self.directory / "pending"
            _private_dir(pending, ignored=True)
            body = json.dumps({"version": APPROVAL_VERSION, "tool": tool, "request_digest": digest,
                               "arguments": arguments, "requested_at": self.clock().isoformat(),
                               "note": "Arguments are untrusted agent input. Review them before approving."},
                              ensure_ascii=False, indent=2)
            target = pending / f"{digest}.json"
            temporary = pending / f".{digest}.{os.getpid()}.tmp"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(body)
            os.replace(temporary, target)
        except OSError:
            pass

    def consume(self, tool: str, digest: str) -> dict:
        if not _DIGEST.match(digest):
            raise Denied("APPROVAL_INVALID", "malformed request digest")
        try:
            self._check_directory()
        except FileNotFoundError:
            raise Denied("APPROVAL_REQUIRED", "no approval exists for this exact request") from None
        source = self.directory / f"{digest}.json"
        try:
            st = os.lstat(source)
        except FileNotFoundError:
            raise Denied("APPROVAL_REQUIRED", "no approval exists for this exact request") from None
        if not stat.S_ISREG(st.st_mode) or _unsafe_mode(st):
            raise Denied("APPROVAL_INVALID", "approval must be a regular file that only its owner can write")
        consumed = self.directory / "consumed"
        _private_dir(consumed, ignored=True)
        claimed = consumed / f"{digest}.{self.clock().strftime('%Y%m%dT%H%M%S%fZ')}.{os.getpid()}.json"
        try:
            os.rename(source, claimed)  # Atomic claim: exactly one caller wins.
        except FileNotFoundError:
            raise Denied("APPROVAL_REQUIRED", "the approval was already used") from None
        # Validate the claimed file; an invalid approval is burned, not retried.
        try:
            fd = os.open(claimed, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as handle:
                data = handle.read(_MAX_APPROVAL_BYTES + 1)
            if len(data) > _MAX_APPROVAL_BYTES:
                raise ValueError
            record = json.loads(data)
            if not isinstance(record, dict) or set(record) != {
                    "version", "tool", "request_digest", "approver", "approved_at", "expires_at"}:
                raise ValueError
            approved_at, expires_at = _utc(record["approved_at"]), _utc(record["expires_at"])
        except (OSError, ValueError, UnicodeDecodeError):
            raise Denied("APPROVAL_INVALID", "approval record is malformed") from None
        now = self.clock()
        if record["version"] != APPROVAL_VERSION or record["tool"] != tool or record["request_digest"] != digest:
            raise Denied("APPROVAL_INVALID", "approval does not match this tool and request")
        if record["approver"] not in self.approvers:
            raise Denied("APPROVAL_INVALID", "approver is not listed in the operator policy")
        if (expires_at - approved_at).total_seconds() > self.max_ttl_seconds or approved_at > now:
            raise Denied("APPROVAL_INVALID", "approval lifetime violates the operator policy")
        if now >= expires_at:
            raise Denied("APPROVAL_EXPIRED", "approval has expired")
        return {"approver": record["approver"], "approved_at": record["approved_at"],
                "expires_at": record["expires_at"]}

    def approve(self, digest: str, approver: str, ttl_seconds: int) -> Path:
        """Operator action: approve a pending request by digest. Never called by the server."""
        if not _DIGEST.match(digest):
            raise ValueError("digest must be 64 lowercase hex characters")
        if approver not in self.approvers:
            raise ValueError("approver is not listed in the operator policy")
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= self.max_ttl_seconds:
            raise ValueError(f"ttl must be between 1 and {self.max_ttl_seconds} seconds")
        pending = json.loads((self.directory / "pending" / f"{digest}.json").read_text(encoding="utf-8"))
        if pending.get("request_digest") != digest or pending.get("tool") not in GUARDED_TOOLS:
            raise ValueError("pending request is inconsistent")
        if request_digest(pending["tool"], pending["arguments"]) != digest:
            raise ValueError("pending arguments do not match the digest")
        now = self.clock()
        record = {"version": APPROVAL_VERSION, "tool": pending["tool"], "request_digest": digest,
                  "approver": approver, "approved_at": now.isoformat(),
                  "expires_at": datetime.fromtimestamp(now.timestamp() + ttl_seconds, timezone.utc).isoformat()}
        _private_dir(self.directory)
        target = self.directory / f"{digest}.json"
        temporary = self.directory / f".{digest}.{os.getpid()}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(temporary, target)
        return target


# ---------------------------------------------------------------- guard

@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    code: str
    tool: str
    effect: str | None = None
    message: str = ""
    request_digest: str | None = None
    arguments: Mapping[str, Any] | None = None
    approval: Mapping[str, Any] | None = None

    def to_error(self) -> dict:
        error = {"code": self.code, "message": self.message, "tool": self.tool, "effect": self.effect}
        if self.code == "APPROVAL_REQUIRED":
            error["request_digest"] = self.request_digest
            error["approval_hint"] = ("A human operator must review and approve this exact request "
                                      "(python -m mcp_server.utils.approvals show/approve <digest>); "
                                      "then repeat the identical call.")
        return {"success": False, "error": error}


class SideEffectGuard:
    """Deterministic gate in front of data-mutating and external tools."""

    def __init__(self, policy: ToolPolicy, *, transport: str = "stdio", authenticated_http: bool = False,
                 clock: Callable[[], datetime] | None = None):
        self.policy = policy
        self.transport = transport
        self.authenticated_http = authenticated_http
        self.clock = clock or (lambda: _now())
        self.approvals = (ApprovalStore(policy.approval_directory, policy.approvers,
                                        policy.approval_max_ttl_seconds, clock)
                          if policy.approval_directory else None)

    def check(self, tool: str, arguments: Mapping[str, Any]) -> GuardDecision:
        spec = TOOL_CATALOG.get(tool) if isinstance(tool, str) else None
        if spec is None:
            return self._audit(GuardDecision(False, "UNKNOWN_TOOL", str(tool)[:64], message="tool is not in the catalog"))
        if not self.policy.guardrails:
            return GuardDecision(True, "GUARDRAILS_DISABLED", tool, spec.effect.value)
        if spec.effect is Effect.READ_ONLY:
            return GuardDecision(True, "READ_ONLY", tool, spec.effect.value)
        decision = self._check_guarded(tool, spec, arguments)
        return self._audit(decision)

    def _check_guarded(self, tool, spec, arguments) -> GuardDecision:
        effect = spec.effect.value
        if self.policy.failed_closed:
            return GuardDecision(False, "POLICY_INVALID", tool, effect, f"operator policy failed closed ({self.policy.error})")
        rule = self.policy.tools.get(tool)
        if rule is None or not rule.allowed:
            return GuardDecision(False, "TOOL_NOT_PERMITTED", tool, effect, "the operator policy does not allow this tool")
        if self.transport not in rule.transports:
            return GuardDecision(False, "CONTEXT_NOT_AUTHORIZED", tool, effect,
                                 f"the policy does not allow this tool over {self.transport}")
        if self.transport == "http" and not self.authenticated_http:
            return GuardDecision(False, "CONTEXT_NOT_AUTHORIZED", tool, effect,
                                 "guarded HTTP calls require MCP_HTTP_TOKEN authentication")
        try:
            canonical = canonical_arguments(tool, arguments, rule)
        except Denied as denied:
            return GuardDecision(False, denied.code, tool, effect, denied.message)
        digest = request_digest(tool, canonical)
        if not rule.require_approval:
            return GuardDecision(True, "POLICY_ALLOWED", tool, effect, request_digest=digest, arguments=canonical)
        if self.approvals is None:
            return GuardDecision(False, "APPROVAL_REQUIRED", tool, effect, "no approval store is configured", digest)
        try:
            approval = self.approvals.consume(tool, digest)
        except Denied as denied:
            if denied.code == "APPROVAL_REQUIRED":
                self.approvals.record_pending(tool, digest, canonical)
            return GuardDecision(False, denied.code, tool, effect, denied.message, digest)
        return GuardDecision(True, "APPROVED", tool, effect, request_digest=digest,
                             arguments=canonical, approval=approval)

    def _audit(self, decision: GuardDecision) -> GuardDecision:
        audit(self.policy, {"event": "guard", "tool": decision.tool, "allowed": decision.allowed,
                            "code": decision.code, "effect": decision.effect,
                            "request_digest": decision.request_digest,
                            "approver": (decision.approval or {}).get("approver"),
                            "transport": self.transport}, self.clock)
        return decision


def audit(policy: ToolPolicy, event: Mapping[str, Any], clock: Callable[[], datetime] | None = None) -> None:
    """Append a metadata-only JSON line (no message bodies) when the operator configured audit_log."""
    if policy.audit_log is None:
        return
    try:
        line = json.dumps({"at": (clock or _now)().isoformat(), **event}, ensure_ascii=False, sort_keys=True)
        policy.audit_log.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(policy.audit_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except (OSError, TypeError, ValueError) as error:
        print(f"[mcp-policy] audit log write failed: {type(error).__name__}", file=sys.stderr)
