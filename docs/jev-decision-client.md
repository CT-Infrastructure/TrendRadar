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

`ai_filter.jev_shadow: true` asks Jev about each headline the AI filter is about to classify. It requires `jev.enabled: true` and `jev.mode` set to `shadow` or `hybrid`. It is off by default. Each request is one `system_one` call per headline with three questions: a relevance probability (Noul), one existing active tag or `other` (Choice), and an optional newsworthiness Score (`ai_filter.jev_shadow_importance`). The choice labels are the existing tag IDs (`tag_<id>`). A label outside the active tag set is recorded as `invalid_response`. The earlier-priority tag wins only when Jev's probabilities tie exactly.

Shadow results are observed and recorded. They never change the LiteLLM results, analyzed-news IDs, reports or notifications, whatever the adapter action is (`apply`, `fallback` or `abstain`). Errors, timeouts, budget exhaustion and recorder failures are recorded or logged as counts only. Calls run with `jev.max_concurrency` workers, and every attempt counts against `jev.request_budget`. Headlines beyond the budget are recorded as `budget_exhausted`.

When the build includes the decision ledger (`trendradar.ai.jev_decisions`), observations are stored with `StorageManager.save_jev_decision` under purpose `headline_classification_shadow`, with no cache reuse. Otherwise they are kept in memory for the run (`AppContext.jev_shadow_recorder`).
