# Jev decision client and SDK transport

TrendRadar uses one decision client per run. The installation and the top-level `jev` settings are independent of LiteLLM. With the shipped configuration, TrendRadar makes no Jev requests. Enabling the adapter makes it available to features that explicitly call it.

## Install and configure

- For a local deployment, run `uv sync --locked --no-dev --extra jev --no-group legacy-retries`. Start with `uv run --no-sync python -m trendradar --doctor` to check SDK compatibility and key presence.
- For Docker, set `INSTALL_JEV=true` when building with `docker/docker-compose-build.yml` and supply `TYPESAFE_API_KEY` in the crawler's runtime environment.
- For GitHub Actions, set the repository variable `INSTALL_JEV` to `true` and store `TYPESAFE_API_KEY` as an Actions secret. The crawler workflow exposes it only to the run step.

Set `jev.enabled: true` and choose `shadow` to inspect results or `hybrid` to allow a feature to apply them. The key belongs in the server environment. The default uv installation keeps the existing tenacity 8.5 dependency. The optional SDK 0.7.6 requires tenacity 9 and uses a separate lockfile resolution.

## Feature interface

```python
from trendradar.ai.jev_client import ChoiceQuestion, ScoreQuestion

result = ctx.jev_client.decide(
    state={"title": title, "source": source_name},
    questions={
        "feed_type": ChoiceQuestion("Classify the source", {"reporting": None, "opinion": None, "unknown": None}),
        "priority": ScoreQuestion("Rate editorial review priority", ("low", "medium", "high")),
    },
)
if result.action == "apply":
    feed_type = result.answers["feed_type"].value
```

Inject a `DecisionClient` with `AppContext(config, jev_client=fake)`. A choice must match a submitted label. Configure `abstain_label` when a particular label means the feature should abstain. Scores can be fractional and run from zero to the last rubric index. A noul is a probability from zero to one. Choice and score answers retain their reported confidence and per-label probabilities.

Each result has a status and an action. In shadow mode the action is always `fallback`. In hybrid mode the caller may use a successful decision, abstain on its declared abstention label, or use its configured failure policy. A feature can override that policy with `failure_policy="fallback"` or `"abstain"`. A disabled adapter, missing key or unavailable SDK always returns the existing baseline.

The run shares a concurrency cap, a circuit breaker and a budget that counts every outbound attempt. Each decision has one hard deadline across attempts and backoff. Excess concurrent callers get `backpressure` immediately. `ctx.jev_client.metrics()` on the production client returns only request counts, remaining budget and outcome counts. Doctor and status report settings, SDK compatibility and key presence without sending a request. [Official Python SDK](https://github.com/typesafe-ai/typesafe-sdk-python/tree/v0.7.6)

## Headline shadow classification

`ai_filter.jev_shadow: true` asks Jev about pending headlines after the AI filter runs. It requires `jev.enabled: true` and `jev.mode` set to `shadow` or `hybrid`. It is off by default. Both shadow and hybrid classification apply the [source policy](untrusted-news.md) before sending a request. A withheld headline records an `invalid_request` failure without consuming the request budget. Source names pass through the same screen.

Each eligible headline gets one `system_one` call. Jev estimates relevance (Noul), chooses an existing active tag or `other` (Choice), and optionally scores newsworthiness (`ai_filter.jev_shadow_importance`). The choice labels are existing tag IDs (`tag_<id>`). An unknown label records `invalid_response`. The earlier-priority tag wins only when probabilities tie.

Shadow results are observed and recorded. They never change the LiteLLM results, analyzed-news IDs, reports or notifications, whatever the adapter action is (`apply`, `fallback` or `abstain`). Errors, timeouts, budget exhaustion and recorder failures are recorded or logged as counts only. Calls run with `jev.max_concurrency` workers, and every attempt counts against `jev.request_budget`. Headlines beyond the budget are recorded as `budget_exhausted`.

The [decision ledger](jev-decisions.md) stores observations under `headline_classification_shadow` with a zero-second TTL so each evaluation gets fresh observations. Storage backends without ledger support use an in-memory recorder. With [local metrics](jev-operations.md) enabled, both shadow paths compare Jev and LiteLLM decisions for the same source type and article ID. Incomplete decisions and failed batches are excluded from agreement counts.

## Hybrid filtering (off by default)

`ai_filter.jev_hybrid` lets the AI filter (`filter.method: ai`) use a confident Jev decision in place of LiteLLM. Keyword mode and schedule `filter_method` overrides are unchanged. Applying a decision requires all of the following conditions.

- `rollback` is false and `TRENDRADAR_JEV_HYBRID_ROLLBACK` is not set to `1`, `true`, `yes` or `on`.
- `rollout` is `canary` or `active`.
- `jev.enabled` is true and `jev.mode` is `hybrid`.
- `relevance_threshold` and `tag_confidence_threshold` are both set.

A rollback disables hybrid filtering. The independent `ai_filter.jev_shadow` switch can still enable observation. With Jev active, `rollout: shadow`, missing thresholds or a shadow-mode client select observation only. Successful shadow answers produce projected threshold counts even though the client returns `fallback`. LiteLLM supplies all production results. Both rollout modes share a single headline classification pass with `ai_filter.jev_shadow`.

Supply thresholds from approved [benchmark results](jev-evaluation.md). Defaults are unset pending calibration. Equality passes every threshold.

| Setting | Meaning |
| --- | --- |
| `relevance_threshold` | Minimum Jev relevance probability to accept a topic match. |
| `tag_confidence_threshold` | Minimum Jev topic confidence to accept a match. |
| `rejection_threshold` | Maximum relevance probability to accept Jev's explicit `other` as no match. Must be below `relevance_threshold`. When it is null, every Jev no-match is re-checked by LiteLLM. |
| `canary_percent` | In `canary`, the share of headlines eligible for Jev, chosen by a stable hash of source type, ID and title. Other headlines are not sent to Jev. |

For an accepted Jev match, the existing `ai_filter_results.relevance_score` field receives the binary match grade `1.0`. This gives all accepted Jev matches the same grade for sorting and minimum-score filters. The measured probability stays in `jev_decisions.relevance_probability`. LiteLLM keeps its own graded scores.

Every other headline goes to the existing LiteLLM classifier unchanged. That includes low relevance or confidence, abstention, the adapter not returning `apply`, unknown topics, every error status (timeout, quota, backpressure, missing key, budget exhausted, circuit open, invalid response), exceptions and internal errors. A Jev failure is never treated as no match. If LiteLLM then fails as well, the headline is not marked analyzed and is retried on the next run.

Each run logs a `[Jev Hybrid]` line with the mode, reason, accepted and rejected counts, fallbacks, abstentions, and fallback reasons. When the step is off because of a rollback or invalid settings, the log says so. The same counts are available as `AIFilterPipeline.last_jev_hybrid_telemetry`.
