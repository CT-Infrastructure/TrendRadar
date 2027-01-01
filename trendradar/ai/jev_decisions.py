"""Typed, per-article Jev outputs and their versioned cache identity.

Daily news and RSS databases allocate IDs independently. Supply the original date
and source, the exact text sent for evaluation, and the versions used for this
decision. Change the purpose or policy version when changing the question set.
"""

from dataclasses import astuple, dataclass
from datetime import date as CalendarDate
import hashlib
import json
import re
from typing import Literal, Self


Outcome = Literal["success", "unmatched", "abstain", "failed"]
Newsworthiness = Literal["routine", "noteworthy", "major", "urgent"]
Route = Literal["skip", "lightweight", "standard", "deep", "review_required"]

# Only machine statuses from the adapter (and a local classifier failure) may
# enter the ledger. Exception messages and provider payloads can contain secrets.
_ERROR_CODES = {
    "disabled", "missing_key", "sdk_unavailable", "invalid_request", "invalid_response",
    "quota", "timeout", "api_error", "budget_exhausted", "backpressure", "circuit_open",
    "classification_error",
}


def validate_ttl(seconds: int) -> None:
    if type(seconds) is not int or seconds < 0:
        raise ValueError("ttl_seconds must be a nonnegative integer")


def _digest(parts: tuple) -> str:
    data = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, kw_only=True)
class JevDecisionKey:
    date: str
    source_type: Literal["hotlist", "rss"]
    source_id: str
    news_item_id: int
    article_fingerprint: str
    interests_file: str
    interests_hash: str
    tag_version: int
    model: str
    model_version: str
    policy_version: str
    purpose: str = "headline_classification"

    def __post_init__(self) -> None:
        if CalendarDate.fromisoformat(self.date).isoformat() != self.date:
            raise ValueError("date must be YYYY-MM-DD")
        if self.source_type not in ("hotlist", "rss"):
            raise ValueError("unsupported source_type")
        if type(self.news_item_id) is not int or self.news_item_id < 1:
            raise ValueError("news_item_id must identify a stored article")
        if type(self.tag_version) is not int or self.tag_version < 0:
            raise ValueError("tag_version must be a nonnegative integer")
        if not re.fullmatch("[0-9a-f]{64}", self.article_fingerprint):
            raise ValueError("invalid article fingerprint")
        for value in (self.source_id, self.interests_file, self.interests_hash,
                      self.model, self.model_version, self.policy_version, self.purpose):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("source and versioned decision context must be nonempty")

    @classmethod
    def for_article(
        cls, *, date: str, source_type: Literal["hotlist", "rss"], source_id: str,
        news_item_id: int, title: str, content: str = "", interests_file: str,
        interests_hash: str, tag_version: int, model: str, model_version: str,
        policy_version: str, purpose: str = "headline_classification",
    ) -> Self:
        if not isinstance(title, str) or not isinstance(content, str):
            raise ValueError("article title and content must be strings")
        return cls(
            date=date, source_type=source_type, source_id=source_id, news_item_id=news_item_id,
            article_fingerprint=_digest((title, content)), interests_file=interests_file,
            interests_hash=interests_hash, tag_version=tag_version, model=model,
            model_version=model_version, policy_version=policy_version, purpose=purpose,
        )

    @property
    def cache_key(self) -> str:
        return _digest(astuple(self))


@dataclass(frozen=True, kw_only=True)
class JevDecision:
    status: Outcome
    relevance_probability: float | None = None
    category_tag_id: int | None = None
    category_confidence: float | None = None
    newsworthiness: Newsworthiness | None = None
    route: Route | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        if self.status not in ("success", "unmatched", "abstain", "failed"):
            raise ValueError("unknown Jev outcome")
        for value in (self.relevance_probability, self.category_confidence):
            if value is not None and (type(value) not in (float, int) or not 0 <= value <= 1):
                raise ValueError("probabilities and confidence must be finite and in [0, 1]")
        if self.category_tag_id is not None:
            if type(self.category_tag_id) is not int or self.category_tag_id < 1 or self.status != "success":
                raise ValueError("a selected tag must be a positive ID on a successful decision")
        if self.newsworthiness not in (None, "routine", "noteworthy", "major", "urgent"):
            raise ValueError("unknown newsworthiness level")
        if self.route not in (None, "skip", "lightweight", "standard", "deep", "review_required"):
            raise ValueError("unknown route recommendation")
        if self.status == "failed":
            if self.error_code not in _ERROR_CODES:
                raise ValueError("failed decisions require a recognized error code")
        elif self.error_code is not None:
            raise ValueError("only failed decisions carry an error code")
        has_output = any(v is not None for v in (self.relevance_probability, self.category_tag_id,
                                                 self.category_confidence, self.newsworthiness, self.route))
        if self.status == "success" and not has_output:
            raise ValueError("use unmatched for an explicitly empty classification")
        if self.status in ("failed", "abstain") and has_output:
            raise ValueError("failed or abstained decisions cannot supply policy inputs")

    @classmethod
    def from_adapter_failure(cls, status: str) -> Self:
        """Map DecisionResult.status after the adapter declined to apply an answer."""
        if status == "abstain":
            return cls(status="abstain")
        return cls(status="failed", error_code=status)


@dataclass(frozen=True)
class JevDecisionRecord:
    key: JevDecisionKey
    decision: JevDecision
    created_at: float  # UTC Unix seconds
    expires_at: float | None

    @classmethod
    def create(cls, key: JevDecisionKey, decision: JevDecision, now: float, ttl_seconds: int) -> Self:
        validate_ttl(ttl_seconds)
        expires = now + ttl_seconds if decision.status in ("success", "unmatched") else None
        return cls(key, decision, now, expires)

    def reusable_at(self, now: float, ttl_seconds: int) -> bool:
        # A shorter TTL supplied by today's caller also limits an older record.
        return (self.expires_at is not None
                and self.created_at <= now < min(self.expires_at, self.created_at + ttl_seconds))
