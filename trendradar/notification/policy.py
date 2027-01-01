# coding=utf-8
"""
Notification eligibility, urgent-vs-digest routing and deduplication.

The policy is a pure, deterministic layer that consumes a per-article
significance signal and decides one route per article:

    no_push           -- kept in the report/database, never pushed
    digest            -- included in the regular scheduled report
    review            -- urgent-looking, but held for corroboration/approval
    urgent_candidate  -- eligible for an immediate alert

It is disabled by default. While disabled, ``dispatch_with_policy`` calls
``NotificationDispatcher.dispatch_all`` with exactly the arguments it was
given and does nothing else, so existing notification behaviour is unchanged.

Design rules:
- The significance signal is a local typed input (``SignificanceSignal``). It
  is shaped after the routine/noteworthy/major/urgent rubric of JV-06 but does
  not import it; an adapter maps the real scorer onto it once that lands.
- A high score alone never produces an urgent alert: corroboration (verified
  source or enough independent sources) and/or human approval are required.
- Decisions name channels only by configured channel name. Model output can
  never supply a webhook URL or recipient; unknown channel names are dropped.
- Decisions, reasons and dedup outcomes are plain data (``to_dict``) and never
  contain credentials.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unicodedata
from contextlib import ExitStack
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)


POLICY_VERSION = "notification-policy/1"


class SignificanceLevel(str, Enum):
    ROUTINE = "routine"
    NOTEWORTHY = "noteworthy"
    MAJOR = "major"
    URGENT = "urgent"

    @property
    def rank(self) -> int:
        return _LEVEL_RANK[self]


_LEVEL_RANK = {
    SignificanceLevel.ROUTINE: 0,
    SignificanceLevel.NOTEWORTHY: 1,
    SignificanceLevel.MAJOR: 2,
    SignificanceLevel.URGENT: 3,
}


class Route(str, Enum):
    NO_PUSH = "no_push"
    DIGEST = "digest"
    REVIEW = "review"
    URGENT_CANDIDATE = "urgent_candidate"


@dataclass(frozen=True)
class SignificanceSignal:
    """
    Per-article input to the policy.

    ``score`` and ``relevance`` are optional values in [0, 1]. ``None`` means
    the signal source does not provide them; the matching threshold is then
    skipped. JV-06 (#8) provides neither: articles reaching the notification
    step already passed the keyword/AI filter, and its significance is the
    ordered level. ``review_requested`` mirrors the JV-06 Noul review flag.
    """

    level: SignificanceLevel
    score: Optional[float] = None
    relevance: Optional[float] = None
    observed_at: Optional[datetime] = None
    verified_source: bool = False
    corroborating_sources: int = 0
    cluster_id: Optional[str] = None
    human_approved: bool = False
    review_requested: bool = False
    signal_version: str = ""


@dataclass(frozen=True)
class ArticleCandidate:
    """One article considered for notification."""

    article_key: str
    title: str
    source_id: str = ""
    content: str = ""
    signal: Optional[SignificanceSignal] = None

    def fingerprint(self) -> str:
        """Content fingerprint; a change means the item is no longer 'unchanged'."""
        # A new display rank, source order or model level is not a content change.
        raw = "\x1f".join((normalize_headline(self.title) or self.title.strip(), self.content.strip()))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def dedup_key(self) -> str:
        if self.signal and self.signal.cluster_id:
            return "cluster:" + self.signal.cluster_id
        return "article:" + self.article_key


@dataclass(frozen=True)
class NotificationPolicyConfig:
    """Policy settings. ``enabled`` is False unless explicitly configured."""

    enabled: bool = False
    min_relevance: float = 0.5
    routine_route: Route = Route.DIGEST
    urgent_min_level: SignificanceLevel = SignificanceLevel.MAJOR
    urgent_min_score: float = 0.8
    max_age_minutes: int = 180
    min_corroborating_sources: int = 2
    accept_verified_source: bool = True
    require_human_approval: bool = False
    urgent_respects_quiet_hours: bool = True
    max_urgent_per_run: int = 3
    urgent_channels: Tuple[str, ...] = ()
    max_delivery_attempts: int = 3
    dedup_ttl_hours: int = 48
    honor_review_request: bool = True
    digest_excludes_no_push: bool = True
    dedup_state_file: str = "output/notification_policy/dedup.json"


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def load_policy_config(raw: Optional[Mapping[str, Any]]) -> NotificationPolicyConfig:
    """
    Build a policy config from a ``notification_policy`` mapping.

    Keys may be upper or lower case. A missing or empty mapping returns the
    disabled default. Unknown keys are ignored.
    """
    if not isinstance(raw, Mapping) or not raw:
        return NotificationPolicyConfig()
    data = {str(k).lower(): v for k, v in raw.items()}
    d = NotificationPolicyConfig()
    if data.get("enabled") is not True:
        return d

    def route(value: Any, default: Route) -> Route:
        try:
            r = Route(str(value).lower())
        except ValueError:
            return default
        return r if r in (Route.NO_PUSH, Route.DIGEST) else default

    def level(value: Any, default: SignificanceLevel) -> SignificanceLevel:
        try:
            return SignificanceLevel(str(value).lower())
        except ValueError:
            return default

    channels = data.get("urgent_channels") or ()
    if isinstance(channels, str):
        channels = [c for c in channels.replace(";", ",").split(",")]
    if not isinstance(channels, (tuple, list)):
        return d
    return NotificationPolicyConfig(
        enabled=data.get("enabled") is True,
        min_relevance=_as_float(data.get("min_relevance"), d.min_relevance),
        routine_route=route(data.get("routine_route"), d.routine_route),
        urgent_min_level=level(data.get("urgent_min_level"), d.urgent_min_level),
        urgent_min_score=_as_float(data.get("urgent_min_score"), d.urgent_min_score),
        max_age_minutes=_as_int(data.get("max_age_minutes"), d.max_age_minutes),
        min_corroborating_sources=max(
            2, _as_int(data.get("min_corroborating_sources"), d.min_corroborating_sources)
        ),
        accept_verified_source=bool(data.get("accept_verified_source", d.accept_verified_source)),
        require_human_approval=bool(data.get("require_human_approval", d.require_human_approval)),
        urgent_respects_quiet_hours=bool(
            data.get("urgent_respects_quiet_hours", d.urgent_respects_quiet_hours)
        ),
        max_urgent_per_run=max(0, _as_int(data.get("max_urgent_per_run"), d.max_urgent_per_run)),
        urgent_channels=tuple(str(c).strip().lower() for c in channels if str(c).strip()),
        max_delivery_attempts=max(
            1, _as_int(data.get("max_delivery_attempts"), d.max_delivery_attempts)
        ),
        dedup_ttl_hours=max(0, _as_int(data.get("dedup_ttl_hours"), d.dedup_ttl_hours)),
        honor_review_request=bool(data.get("honor_review_request", d.honor_review_request)),
        digest_excludes_no_push=bool(
            data.get("digest_excludes_no_push", d.digest_excludes_no_push)
        ),
        dedup_state_file=str(data.get("dedup_state_file") or d.dedup_state_file),
    )


def configured_channel_names(config: Mapping[str, Any]) -> Tuple[str, ...]:
    """
    Channel names that ``NotificationDispatcher.dispatch_all`` would send to.

    Mirrors the dispatcher's own presence checks. Returns names only; no
    credential or URL ever leaves this function.
    """
    names: List[str] = []
    if config.get("FEISHU_WEBHOOK_URL"):
        names.append("feishu")
    if config.get("DINGTALK_WEBHOOK_URL"):
        names.append("dingtalk")
    if config.get("WEWORK_WEBHOOK_URL"):
        names.append("wework")
    if config.get("TELEGRAM_BOT_TOKEN") and config.get("TELEGRAM_CHAT_ID"):
        names.append("telegram")
    if config.get("NTFY_SERVER_URL") and config.get("NTFY_TOPIC"):
        names.append("ntfy")
    if config.get("BARK_URL"):
        names.append("bark")
    if config.get("SLACK_WEBHOOK_URL"):
        names.append("slack")
    if config.get("GENERIC_WEBHOOK_URL"):
        names.append("generic_webhook")
    if config.get("EMAIL_FROM") and config.get("EMAIL_PASSWORD") and config.get("EMAIL_TO"):
        names.append("email")
    return tuple(names)


# --------------------------------------------------------------------------
# Deduplication state
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DedupRecord:
    fingerprint: str
    route: str
    alerted_at: str  # ISO-8601


class DedupStore(Protocol):
    def get(self, key: str) -> Optional[DedupRecord]: ...

    def put(self, key: str, record: DedupRecord) -> None: ...


class InMemoryDedupStore:
    def __init__(self) -> None:
        self._records: Dict[str, DedupRecord] = {}

    def get(self, key: str) -> Optional[DedupRecord]:
        return self._records.get(key)

    def put(self, key: str, record: DedupRecord) -> None:
        self._records[key] = record


class JsonFileDedupStore:
    """Small JSON file store so unchanged urgent items are not re-alerted across runs."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._records: Dict[str, DedupRecord] = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                for key, value in raw.items():
                    self._records[key] = DedupRecord(**value)
            except (OSError, ValueError, TypeError):
                self._records = {}

    def get(self, key: str) -> Optional[DedupRecord]:
        return self._records.get(key)

    def put(self, key: str, record: DedupRecord) -> None:
        self._records[key] = record
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".dedup-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({k: vars(v) for k, v in self._records.items()}, fh, sort_keys=True)
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------
# Decisions
# --------------------------------------------------------------------------


@dataclass
class Decision:
    article_key: str
    title: str
    route: Route
    reasons: List[str] = field(default_factory=list)
    dedup: Optional[str] = None
    dedup_key: str = ""
    fingerprint: str = ""
    channels: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "article_key": self.article_key,
            "title": self.title,
            "route": self.route.value,
            "reasons": list(self.reasons),
            "dedup": self.dedup,
            "dedup_key": self.dedup_key,
            "channels": list(self.channels),
        }


@dataclass
class PolicyResult:
    enabled: bool
    policy_version: str = POLICY_VERSION
    decisions: List[Decision] = field(default_factory=list)

    def by_route(self, route: Route) -> List[Decision]:
        return [d for d in self.decisions if d.route is route]

    def to_dict(self) -> Dict[str, Any]:
        counts = {r.value: 0 for r in Route}
        for d in self.decisions:
            counts[d.route.value] += 1
        return {
            "enabled": self.enabled,
            "policy_version": self.policy_version,
            "counts": counts,
            "decisions": [d.to_dict() for d in self.decisions],
        }


class NotificationPolicy:
    """Deterministic eligibility and routing rules."""

    def __init__(self, config: Optional[NotificationPolicyConfig] = None) -> None:
        self.config = config or NotificationPolicyConfig()

    @classmethod
    def for_config(cls, config: Mapping[str, Any]) -> NotificationPolicy:
        """Shadow decisions may be inspected but must never alter a delivery."""
        jev = config.get("JEV") or {}
        if jev.get("enabled") is not True or jev.get("mode") != "hybrid":
            return cls()
        return cls(load_policy_config(config.get("NOTIFICATION_POLICY")))

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def allowed_urgent_channels(self, configured: Iterable[str]) -> Tuple[str, ...]:
        """Configured channels, narrowed to the urgent allowlist when one is set."""
        configured_t = tuple(configured)
        if not self.config.urgent_channels:
            return configured_t
        allow = set(self.config.urgent_channels)
        return tuple(c for c in configured_t if c in allow)

    def evaluate(
        self,
        candidates: Sequence[ArticleCandidate],
        *,
        now: datetime,
        push_allowed: bool = True,
        configured_channels: Iterable[str] = (),
        dedup_store: Optional[DedupStore] = None,
    ) -> PolicyResult:
        if not self.enabled:
            return PolicyResult(enabled=False)

        cfg = self.config
        channels = self.allowed_urgent_channels(configured_channels)
        result = PolicyResult(enabled=True)
        seen_clusters: Dict[str, str] = {}
        urgent_count = 0

        for cand in candidates:
            decision = Decision(
                article_key=cand.article_key,
                title=cand.title,
                route=Route.DIGEST,
                dedup_key=cand.dedup_key(),
                fingerprint=cand.fingerprint(),
            )
            result.decisions.append(decision)
            sig = cand.signal

            if sig is None:
                decision.reasons.append("no_signal")
                continue

            if sig.relevance is not None and sig.relevance < cfg.min_relevance:
                decision.route = Route.NO_PUSH
                decision.reasons.append("below_min_relevance")
                continue

            below_score = sig.score is not None and sig.score < cfg.urgent_min_score
            if sig.level.rank < cfg.urgent_min_level.rank or below_score:
                if sig.level is SignificanceLevel.ROUTINE:
                    decision.route = cfg.routine_route
                    decision.reasons.append("routine")
                else:
                    decision.reasons.append("below_urgent_threshold")
                continue

            if sig.observed_at is None:
                decision.reasons.append("freshness_unknown")
                continue
            if now - sig.observed_at > timedelta(minutes=cfg.max_age_minutes):
                decision.reasons.append("stale")
                continue

            # In-run duplicate cluster: only the first member may alert.
            first = seen_clusters.get(decision.dedup_key)
            if first is not None:
                decision.dedup = "duplicate_in_run"
                decision.reasons.append("duplicate_cluster_member:" + first)
                continue
            seen_clusters[decision.dedup_key] = cand.article_key

            # Cross-run duplicate: unchanged items already alerted are not re-alerted.
            if dedup_store is not None:
                prior = dedup_store.get(decision.dedup_key)
                if prior is not None and self._prior_is_live(prior, now):
                    if prior.fingerprint == decision.fingerprint:
                        decision.dedup = "unchanged_since_last_alert"
                        decision.reasons.append("already_alerted")
                        continue
                    decision.dedup = "changed_since_last_alert"

            corroborated = (
                sig.corroborating_sources >= max(2, cfg.min_corroborating_sources)
                or (cfg.accept_verified_source and sig.verified_source)
            )
            if not corroborated:
                decision.route = Route.REVIEW
                decision.reasons.append("needs_corroboration")
                continue
            if cfg.honor_review_request and sig.review_requested and not sig.human_approved:
                decision.route = Route.REVIEW
                decision.reasons.append("review_requested")
                continue
            if cfg.require_human_approval and not sig.human_approved:
                decision.route = Route.REVIEW
                decision.reasons.append("needs_human_approval")
                continue

            if not push_allowed and cfg.urgent_respects_quiet_hours:
                decision.reasons.append("quiet_period_deferred")
                continue
            if not channels:
                decision.reasons.append("no_urgent_channel")
                continue
            if urgent_count >= cfg.max_urgent_per_run:
                decision.reasons.append("urgent_cap_reached")
                continue

            urgent_count += 1
            decision.route = Route.URGENT_CANDIDATE
            decision.channels = channels
            decision.reasons.append("urgent_eligible")

        return result

    def _prior_is_live(self, prior: DedupRecord, now: datetime) -> bool:
        if self.config.dedup_ttl_hours <= 0:
            return True
        try:
            at = datetime.fromisoformat(prior.alerted_at)
        except ValueError:
            return True
        if (at.tzinfo is None) != (now.tzinfo is None):
            return True
        return now - at <= timedelta(hours=self.config.dedup_ttl_hours)


# --------------------------------------------------------------------------
# Urgent delivery and the dispatcher seam
# --------------------------------------------------------------------------

UrgentSender = Callable[[Decision], bool]


@dataclass
class DeliveryAttempt:
    article_key: str
    channel: str
    attempts: int
    success: bool
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return vars(self).copy()


def deliver_urgent(
    result: PolicyResult,
    senders: Mapping[str, UrgentSender],
    *,
    now: datetime,
    max_attempts: int = 3,
    dedup_store: Optional[DedupStore] = None,
) -> List[DeliveryAttempt]:
    """
    Send urgent candidates through injected senders, with bounded retries.

    Only channels already on the decision (i.e. configured and allowlisted)
    are used, and only if a sender is registered under that exact name. The
    dedup record is written only after at least one channel succeeds, so a
    failed alert can be retried on the next run.
    """
    log: List[DeliveryAttempt] = []
    for decision in result.by_route(Route.URGENT_CANDIDATE):
        delivered = False
        for channel in decision.channels:
            sender = senders.get(channel)
            if sender is None:
                log.append(DeliveryAttempt(decision.article_key, channel, 0, False, "no_sender"))
                continue
            error: Optional[str] = None
            ok = False
            attempts = 0
            for attempts in range(1, max(1, max_attempts) + 1):
                try:
                    ok = bool(sender(decision))
                    error = None if ok else "sender_returned_false"
                except Exception as exc:  # sender failures must not abort the run
                    ok = False
                    error = type(exc).__name__
                if ok:
                    break
            log.append(DeliveryAttempt(decision.article_key, channel, attempts, ok, error))
            delivered = delivered or ok
        if delivered and dedup_store is not None:
            dedup_store.put(
                decision.dedup_key,
                DedupRecord(decision.fingerprint, decision.route.value, now.isoformat()),
            )
    return log


def dispatch_with_policy(
    dispatcher: Any,
    policy: NotificationPolicy,
    dispatch_kwargs: Dict[str, Any],
    *,
    candidates: Sequence[ArticleCandidate] = (),
    now: Optional[datetime] = None,
    push_allowed: bool = True,
    urgent_senders: Optional[Mapping[str, UrgentSender]] = None,
    dedup_store: Optional[DedupStore] = None,
) -> Tuple[Dict[str, bool], Optional[PolicyResult], List[DeliveryAttempt]]:
    """
    Seam between the existing dispatcher and the policy.

    Disabled: returns ``dispatcher.dispatch_all(**dispatch_kwargs)`` untouched,
    with no policy result. Enabled: the regular report is still dispatched
    unchanged (muted items stay in the report), and urgent candidates are
    additionally sent through ``urgent_senders``.
    """
    if not policy.enabled:
        return dispatcher.dispatch_all(**dispatch_kwargs), None, []

    now = now or datetime.now()
    configured = configured_channel_names(getattr(dispatcher, "config", {}) or {})
    result = policy.evaluate(
        candidates,
        now=now,
        push_allowed=push_allowed,
        configured_channels=configured,
        dedup_store=dedup_store,
    )
    digest_results = dispatcher.dispatch_all(**dispatch_kwargs) if push_allowed else {}
    attempts = deliver_urgent(
        result,
        urgent_senders or {},
        now=now,
        max_attempts=policy.config.max_delivery_attempts,
        dedup_store=dedup_store,
    )
    return digest_results, result, attempts


# --------------------------------------------------------------------------
# Report integration: keys, JV-06 adapter, digest pruning, urgent senders
# --------------------------------------------------------------------------


def article_key(source_type: str, source_name: str, title: str) -> str:
    """Stable per-article key, matching JV-06's (source type, source name, title) identity."""
    return "\x1f".join((source_type, source_name or "", title or ""))


def translated_title_index(original: tuple, translated: tuple) -> Dict[int, str]:
    """Keep original identities for translated copies without adding fields to reports.

    The dispatcher translates in place on a deep copy, preserving order. This
    index lives only for the current pipeline and points at those exact copies.
    """
    def titles(groups):
        rss, new_rss, standalone = groups
        for section in (rss, new_rss):
            for group in section or ():
                yield from group.get("titles") or ()
        for section in ("platforms", "rss_feeds"):
            for group in (standalone or {}).get(section) or ():
                yield from group.get("items") or ()

    return {
        id(after): before["title"]
        for before, after in zip(titles(original), titles(translated), strict=True)
        if before.get("title") and before["title"] != after.get("title")
    }


def _original_title(item: Mapping, original_titles: Optional[Mapping[int, str]]) -> str:
    return (original_titles or {}).get(id(item), item.get("title") or "")


def index_report_titles(
    stats: Optional[Sequence[Mapping[str, Any]]],
    rss_items: Optional[Sequence[Mapping[str, Any]]] = None,
    original_titles: Optional[Mapping[int, str]] = None,
) -> Dict[str, Tuple[str, Mapping[str, Any]]]:
    """Map article keys to (source_type, title_data) for every title in the report."""
    index: Dict[str, Tuple[str, Mapping[str, Any]]] = {}
    for source_type, groups in (("hotlist", stats), ("rss", rss_items)):
        for group in groups or ():
            for item in group.get("titles") or ():
                title = _original_title(item, original_titles)
                if isinstance(title, str) and title.strip():
                    key = article_key(source_type, str(item.get("source_name") or ""), title)
                    index.setdefault(key, (source_type, item))
    return index


def _parse_clock(value: str, now: datetime) -> Optional[datetime]:
    text = (value or "").strip().replace("-", ":")
    if not text:
        return None
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            t = datetime.strptime(text, fmt).time()
        except ValueError:
            continue
        at = now.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
        return at - timedelta(days=1) if at > now else at
    return None


SIGNIFICANCE_SCHEMA = "significance-assessment/1"


def normalize_headline(title: str) -> str:
    """Duplicate-cluster key, same rule as JV-06: NFKC, casefold, letters and digits only."""
    text = unicodedata.normalize("NFKC", title or "").casefold()
    return re.sub(r"[\W_]+", "", text)


def signal_from_record(
    record: Mapping[str, Any],
    now: datetime,
    title_data: Optional[Mapping[str, Any]] = None,
    signal_version: str = "",
) -> Optional[SignificanceSignal]:
    """
    Map one JV-06 ``SignificanceRecord`` (schema ``significance-assessment/1``, #8).

    Anything but ``status == "success"`` with a known level is "no signal" and
    routes to the digest, never to urgent. The post-corroboration
    ``display_level`` is used, so an uncorroborated urgent story arrives as
    major. Freshness: a new item counts as seen now; otherwise the report
    item's ``last_time`` (HH:MM) is used when present.
    """
    if record.get("status") != "success":
        return None
    try:
        level = SignificanceLevel(record.get("display_level") or record.get("level"))
    except ValueError:
        return None
    observed: Optional[datetime] = None
    if record.get("is_new") is True:
        observed = now
    elif title_data is not None:
        observed = _parse_clock(str(title_data.get("last_time") or ""), now)
    diversity = record.get("source_diversity")
    return SignificanceSignal(
        level=level,
        observed_at=observed,
        corroborating_sources=diversity if type(diversity) is int and diversity > 0 else 0,
        cluster_id=normalize_headline(str(record.get("title") or "")) or None,
        review_requested=record.get("review_requested") is True,
        signal_version=signal_version,
    )


def candidates_from_significance_report(
    report: Any,
    now: datetime,
    title_index: Optional[Mapping[str, Tuple[str, Mapping[str, Any]]]] = None,
) -> List[ArticleCandidate]:
    """
    Build policy candidates from ``NewsAnalyzer.significance_report`` (#8).

    Accepts the report object (via ``to_dict()``) or its dict form. An unknown
    schema version, an observation error or a missing report gives no
    signals. Report titles the scorer did not cover are appended without a
    signal so they still route to the digest.
    """
    data: Mapping[str, Any] = {}
    if report is not None:
        data = report.to_dict() if hasattr(report, "to_dict") else report
        if not isinstance(data, Mapping):
            data = {}
    usable = (
        data.get("schema_version") == SIGNIFICANCE_SCHEMA
        and not data.get("error")
    )
    version = str(data.get("policy_version") or "")
    index = title_index or {}
    out: List[ArticleCandidate] = []
    seen = set()
    for record in (data.get("assessments") or ()) if usable else ():
        if not isinstance(record, Mapping) or record.get("schema_version", SIGNIFICANCE_SCHEMA) != SIGNIFICANCE_SCHEMA:
            continue
        key = article_key(
            str(record.get("source_type") or ""),
            str(record.get("source_name") or ""),
            str(record.get("title") or ""),
        )
        if key in seen or (title_index is not None and key not in index):
            continue
        seen.add(key)
        entry = index.get(key)
        out.append(
            ArticleCandidate(
                article_key=key,
                title=str(record.get("title") or ""),
                source_id=str(record.get("source_name") or ""),
                signal=signal_from_record(record, now, entry[1] if entry else None, version),
            )
        )
    for key, (_source_type, item) in index.items():
        if key not in seen:
            seen.add(key)
            out.append(ArticleCandidate(article_key=key, title=str(item.get("title")), signal=None))
    return out


def prune_report_groups(
    groups: Optional[List[Dict[str, Any]]],
    source_type: str,
    excluded_keys: Iterable[str],
    original_titles: Optional[Mapping[int, str]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """
    Return a copy of stats-shaped groups without excluded titles.

    Groups left empty are dropped and counts are updated. The input is not
    modified; the HTML report and storage keep every item.
    """
    if groups is None:
        return None
    excluded = set(excluded_keys)
    if not excluded:
        return groups
    pruned: List[Dict[str, Any]] = []
    for group in groups:
        titles = [
            t for t in group.get("titles") or ()
            if article_key(source_type, str(t.get("source_name") or ""), _original_title(t, original_titles))
            not in excluded
        ]
        if not titles:
            continue
        new_group = dict(group)
        new_group["titles"] = titles
        if "count" in new_group:
            new_group["count"] = len(titles)
        pruned.append(new_group)
    return pruned


def prune_new_titles(
    new_titles: Optional[Dict[str, Dict[str, Any]]],
    id_to_name: Optional[Mapping[str, str]],
    excluded_keys: Iterable[str],
) -> Optional[Dict[str, Dict[str, Any]]]:
    """
    Copy of the hotlist "new titles" mapping ({source_id: {title: data}}) without excluded items.

    Matched by (source name, title), so a muted story is dropped even when the
    same headline from another source stays in the report.
    """
    excluded = set(excluded_keys)
    if not new_titles or not excluded:
        return new_titles
    names = id_to_name or {}
    pruned: Dict[str, Dict[str, Any]] = {}
    for source_id, titles in new_titles.items():
        name = str(names.get(source_id, source_id))
        kept = {
            title: data for title, data in (titles or {}).items()
            if article_key("hotlist", name, str(title)) not in excluded
        }
        if kept:
            pruned[source_id] = kept
    return pruned


def prune_standalone(
    standalone_data: Optional[Dict[str, Any]],
    excluded_keys: Iterable[str],
    original_titles: Optional[Mapping[int, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Copy of the standalone display data without excluded items (platforms and RSS feeds)."""
    excluded = set(excluded_keys)
    if not standalone_data or not excluded:
        return standalone_data
    out = dict(standalone_data)
    for section, source_type in (("platforms", "hotlist"), ("rss_feeds", "rss")):
        groups = []
        for group in standalone_data.get(section) or ():
            name = str(group.get("name") or group.get("id") or "")
            items = [
                it for it in group.get("items") or ()
                if article_key(source_type, name, _original_title(it, original_titles)) not in excluded
            ]
            if items:
                groups.append(dict(group, items=items))
        out[section] = groups
    if not out.get("platforms") and not out.get("rss_feeds"):
        return None
    return out


def dispatch_filtered_digest(ctx: Any, dispatcher: Any, digest: dict) -> Dict[str, bool]:
    """Never send the full archive by email when the digest excludes stories."""
    if not digest.get("html_file_path") or "email" not in configured_channel_names(ctx.config):
        return dispatcher.dispatch_all(**digest)

    regions = ctx.config.get("DISPLAY", {}).get("REGIONS", {})
    data = digest["report_data"]
    if dispatcher.translator:
        # Translate the pruned hotlist once and share it with every channel.
        data, _, _, _ = dispatcher.translate_content(
            data, display_regions=regions, skip_rss=True, skip_standalone=True,
        )
        digest = dict(digest, report_data=data)
        dispatcher = copy(dispatcher)
        dispatcher.translator = None
    with ExitStack() as stack:
        try:
            email_data, rss, rss_new, _, standalone = dispatcher._apply_display_regions(
                data, regions, digest["rss_items"], digest["rss_new_items"], None, digest["standalone_data"],
            )
            search, search_new = dispatcher._filter_search_for_regions(
                regions, digest["search_items"], digest["search_new_items"],
            )
            html = ctx.render_html(
                email_data, data["hotlist_total"], mode=digest["mode"], update_info=digest["update_info"],
                rss_items=rss, rss_new_items=rss_new, search_items=search, search_new_items=search_new,
                standalone_data=standalone,
            )
            report = stack.enter_context(tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", suffix=".html", delete_on_close=False,
            ))
            report.write(html)
            report.close()
            path = report.name
        except Exception as exc:
            print(f"[NotificationPolicy] Filtered email rendering failed ({type(exc).__name__})")
            path = None
        return dispatcher.dispatch_all(**dict(digest, html_file_path=path))


URGENT_REPORT_TYPE = "Urgent Alert"
_URGENT_CHANNEL_METHODS = {
    "feishu": "_send_feishu",
    "dingtalk": "_send_dingtalk",
    "wework": "_send_wework",
    "telegram": "_send_telegram",
    "ntfy": "_send_ntfy",
    "bark": "_send_bark",
    "slack": "_send_slack",
    "generic_webhook": "_send_generic_webhook",
}


def build_dispatcher_urgent_senders(
    dispatcher: Any,
    title_index: Mapping[str, Tuple[str, Mapping[str, Any]]],
    *,
    proxy_url: Optional[str] = None,
    mode: str = "current",
) -> Dict[str, UrgentSender]:
    """
    Urgent senders that reuse the dispatcher's own channel code and credentials.

    Each alert is a one-item report rendered by the existing formatter, sent
    only to channels the dispatcher already has configured. Email is not used
    for urgent alerts because it renders from the HTML report file.
    """
    configured = set(configured_channel_names(getattr(dispatcher, "config", {}) or {}))
    senders: Dict[str, UrgentSender] = {}
    for channel, method_name in _URGENT_CHANNEL_METHODS.items():
        method = getattr(dispatcher, method_name, None)
        if channel not in configured or method is None:
            continue

        def send(decision: Decision, _method=method) -> bool:
            entry = title_index.get(decision.article_key)
            if entry is None:
                return False
            source_type, item = entry
            group = [{"word": URGENT_REPORT_TYPE, "count": 1, "position": 0, "titles": [dict(item)]}]
            empty_report = {"stats": [], "failed_ids": [], "new_titles": [], "id_to_name": {}}
            if source_type == "rss":
                report_data, rss_items = empty_report, group
            else:
                report_data, rss_items = dict(empty_report, stats=group), None
            return bool(
                _method(
                    report_data, URGENT_REPORT_TYPE, None, proxy_url, mode,
                    rss_items, None, None,
                    {"HOTLIST": True, "RSS": True, "NEW_ITEMS": False,
                     "AI_ANALYSIS": False, "STANDALONE": False},
                    None,
                )
            )

        senders[channel] = send
    return senders


def summarize_for_log(result: PolicyResult, attempts: Sequence[DeliveryAttempt]) -> str:
    """One credential-free and headline-free log line."""
    counts = result.to_dict()["counts"]
    reasons: Dict[str, int] = {}
    for d in result.decisions:
        for r in d.reasons:
            name = r.split(":", 1)[0]
            reasons[name] = reasons.get(name, 0) + 1
    sent = sum(1 for a in attempts if a.success)
    failed = sum(1 for a in attempts if not a.success)
    return (
        f"{result.policy_version}: "
        + ", ".join(f"{k}={v}" for k, v in counts.items())
        + f"; urgent deliveries ok={sent} failed={failed}; reasons: "
        + (", ".join(f"{k}={v}" for k, v in sorted(reasons.items())) or "none")
    )
