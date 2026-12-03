# Jev operations: configuration, metrics and rollback

This page is for people who run TrendRadar. It lists every Jev-related switch, shows how to read local metrics, and gives a rollback runbook that works without credentials. It does not repeat the feature guides:

- [jev-decision-client.md](jev-decision-client.md): client interface, installation and shadow classification (pending #23 and #26 merge).
- [jev-decisions.md](jev-decisions.md): per-article decision ledger and cache rules (pending #24 merge).
- [jev-evaluation.md](jev-evaluation.md): offline benchmark and go/no-go gates (pending #27 merge).

## Merge status

`master` has no Jev code or configuration yet. Most switches below come from open pull requests and are marked **pending #N merge**. A pending switch does nothing on a build that lacks it. The loader ignores the unknown keys, or the section is absent.

| Area | Source | Status |
| --- | --- | --- |
| Local metrics (`trendradar/ai/jev_metrics.py`) | this change (#15) | ships with this change |
| `jev.*` section, `TYPESAFE_API_KEY`, `INSTALL_JEV`, `typesafe-sdk` extra, doctor and status line | #23 | pending #23 merge |
| `jev_decisions` table and decision ledger | #24 | pending #24 merge |
| `rss.quality.*`, including `editorial_classification` | #25 | pending #25 merge |
| `ai_filter.jev_shadow`, `ai_filter.jev_shadow_importance` | #26 (stacked on #23) | pending #26 merge |
| Offline benchmark `scripts/jev_benchmark.py` | #27 | pending #27 merge |

Hybrid filtering and an explicit rollback switch (#7), routing and budgets (#9) and notifications (#10) are still in progress. This page does not document their flags yet. Add them here when those changes merge.

## Configuration reference

### `jev` section (pending #23 merge)

These settings are in `config/config.yaml` and `config/config.en.yaml`. The loader validates them and rejects unknown keys, so credentials cannot be put here by mistake.

| Key | Default | Allowed | Effect |
| --- | --- | --- | --- |
| `jev.enabled` | `false` | boolean | Master switch. With `false`, every decision returns `disabled` and the existing baseline is used. |
| `jev.mode` | `"off"` | `off`, `shadow`, `hybrid` | `shadow`: decisions are recorded and the action is always `fallback`. `hybrid`: a caller may apply a successful decision. `off` works like `enabled: false`. |
| `jev.model` | `"jev-latest"` | non-empty string, up to 128 characters | Model identifier sent to the SDK. It is independent of `ai.model` (LiteLLM). |
| `jev.timeout_seconds` | `10` | above 0, at most 120 | Hard wall-clock deadline per decision, including retries and backoff. |
| `jev.max_concurrency` | `2` | 1 to 32 | Concurrent decisions per run. Callers above the limit get `backpressure` straight away. |
| `jev.request_budget` | `25` | 0 to 10000 | Billed attempts per run, retries included. When it runs out, decisions return `budget_exhausted`. This is the per-run cost cap. |
| `jev.max_retries` | `1` | 0 to 3 | Retries for retryable failures (`quota`, `timeout`, retryable `api_error`). |
| `jev.circuit_failures` | `3` | 1 to 100 | Consecutive failures before the circuit opens. |
| `jev.circuit_cooldown_seconds` | `30` | above 0, at most 3600 | How long the circuit stays open before a single probe is allowed. |
| `jev.failure_policy` | `"fallback"` | `fallback`, `abstain` | In hybrid mode, what a caller does when a decision fails. Setup failures (`disabled`, `missing_key`, `sdk_unavailable`) always fall back. |

Jev runs only when `jev.enabled: true`, `jev.mode` is not `off`, `TYPESAFE_API_KEY` is set and SDK 0.7.6 is installed. If any of these is missing, the existing behaviour is used.

### Feature switches

| Key | Default | Requires | Effect |
| --- | --- | --- | --- |
| `ai_filter.jev_shadow` (pending #26 merge) | `false` | `jev.enabled: true`, mode `shadow` or `hybrid` | One observe-only decision for each headline the AI filter classifies. It never changes filter results, reports or notifications. |
| `ai_filter.jev_shadow_importance` (pending #26 merge) | `true` | `ai_filter.jev_shadow` | Adds a newsworthiness score question to the same request. It costs no extra request. |
| `rss.quality.enabled` (pending #25 merge) | `false` | none | Feed health diagnostics only. Sends no Jev request. |
| `rss.quality.editorial_classification.enabled` (pending #25 merge) | `false` | `rss.quality.enabled` and an active Jev client | Advisory feed-type and review-priority labels in the feed health report. They are never used to filter or reorder. |

### Environment variables and build arguments

| Name | Where | Default | Effect |
| --- | --- | --- | --- |
| `TYPESAFE_API_KEY` (pending #23 merge) | Runtime environment. GitHub Actions secret. Docker `environment`. | unset | Jev credential. Without it, every decision returns `missing_key` and the baseline is used. Never put it in `config.yaml`. |
| `INSTALL_JEV` (pending #23 merge) | Docker build argument. GitHub Actions repository variable. | `false` | Installs the optional `typesafe-sdk==0.7.6` extra. Without it, decisions return `sdk_unavailable`. |
| `TRENDRADAR_JEV_METRICS` | Runtime environment | unset (off) | `1`, `true`, `yes` or `on` turns on local metrics. |
| `TRENDRADAR_JEV_METRICS_FILE` | Runtime environment | unset | Local path for the JSON metrics snapshot, for example `output/jev/metrics.json`. Used only when metrics are on. |

### Deployment modes

- **Local:** `uv sync --locked --no-dev --extra jev --no-group legacy-retries`, then `uv run --no-sync python -m trendradar --doctor`. The SDK extra needs tenacity 9, which conflicts with the default `legacy-retries` group (tenacity 8.5). Pending #23 merge.
- **Docker:** build with `INSTALL_JEV=true docker compose -f docker/docker-compose-build.yml build` and pass `TYPESAFE_API_KEY` in the container environment. The prebuilt image in `docker/docker-compose.yml` only gets the SDK once the published image is built with it. Pending #23 merge.
- **GitHub Actions:** set the repository variable `INSTALL_JEV=true` and the secret `TYPESAFE_API_KEY`. The crawler workflow passes the key only to the run step. Pending #23 merge.
- **MCP server:** `mcp_server` does not call Jev. It reads stored results only. After #24 merges, the `jev_decisions` table sits in the same daily database as the news data but MCP tools do not read it.

### LiteLLM independence

The `ai` section (`ai.model`, `AI_API_KEY`, `AI_API_BASE`) drives LiteLLM analysis, translation and the AI filter. The `jev` section and `TYPESAFE_API_KEY` drive Jev. They share no keys, models, budgets or retry settings. Turning off one leaves the other as it is.

### Cost and rate controls

- `jev.request_budget` caps billed attempts per run, retries included. Daily cost is at most the budget multiplied by the number of runs per day multiplied by the price per request.
- `jev.max_concurrency` and `jev.timeout_seconds` limit load and wall-clock time.
- The circuit breaker stops requests after `jev.circuit_failures` consecutive failures. The SDK's own retries are disabled, so retries count against the budget.
- On a provider rate limit (`quota`), TrendRadar retries no sooner than the provider's `retry_after`, within the deadline and budget.
- Use the offline benchmark (pending #27 merge) to estimate cost and latency before enabling anything. Its prices are placeholders.

## Operational metrics

`trendradar/ai/jev_metrics.py` records counters and timers in process memory. They are off by default. With metrics off, `instrument(client, from_env())` returns the client unchanged, so nothing is wrapped and nothing is recorded. There is no exporter, and nothing is sent over the network. The snapshot holds counts, status labels and timings only. It contains no headlines, prompts, answers or credentials.

```python
from trendradar.ai import jev_metrics

metrics = jev_metrics.from_env()                      # NULL_METRICS unless TRENDRADAR_JEV_METRICS is on
client = jev_metrics.instrument(ctx.jev_client, metrics)
# ... features call client.decide(...) ...
metrics.record_cache(hit=True)                        # ledger lookups (#24)
metrics.record_agreement(shadow_tag == baseline_tag)  # shadow vs baseline drift
jev_metrics.flush(metrics)                            # writes TRENDRADAR_JEV_METRICS_FILE if set
```

Wiring this into `AppContext` and the run loop needs `ctx.jev_client`, which arrives with #23. Until then the module can be used and tested, but a normal crawl does not call it.

Snapshot fields (schema version 1):

| Field | Meaning |
| --- | --- |
| `availability` | `idle`: no decisions requested. `unavailable`: decisions were requested and none was answered. `degraded`: some were answered. `ok`: all were answered. |
| `decisions.calls`, `successes`, `abstentions`, `parse_errors`, `unavailable`, `by_status` | Counts by adapter status. `parse_errors` is `invalid_response`. `unavailable` covers `disabled`, `missing_key`, `sdk_unavailable`, `quota`, `timeout`, `api_error`, `budget_exhausted`, `backpressure`, `circuit_open` and `exception`. |
| `actions.apply`, `fallback`, `abstain` | What callers were told to do. In shadow mode every action is `fallback`. |
| `cache.hits`, `misses`, `hit_rate` | Recorded by callers of the decision ledger. |
| `budget.used`, `limit`, `remaining` | Billed attempts from the client's own counter against `jev.request_budget`. |
| `latency_ms.p50`, `p95`, `max`, `mean`, `count` | Wall-clock time per `decide` call. Percentiles use nearest rank over the latest 1,024 calls. `count`, `max` and `mean` cover the whole run. |
| `drift.agree`, `disagree`, `agreement_rate` | Shadow-versus-baseline agreement recorded by callers. A falling rate over runs indicates quality drift. |

**Unavailable versus no relevant news.** `availability: unavailable` means Jev could not answer, and the baseline decided everything. `availability: ok` with no relevant items means Jev answered and found nothing relevant. Doctor (pending #23 merge) separately reports `Off`, a missing key or a missing SDK without sending a request.

## Rollback runbook

None of these steps needs a Jev credential or a request to the provider. They keep existing news data, AI-filter results, reports and notification settings.

### Disable Jev (one change)

Make one of these changes:

1. **Config:** set `jev.enabled: false` in the deployed `config/config.yaml`. In Docker the config is mounted read-only from `../config`, so edit it on the host. In GitHub Actions, commit the change. The next run uses the baseline.
2. **Environment:** remove `TYPESAFE_API_KEY` from the runtime environment: unset it locally, remove it from the compose `environment`, or delete the Actions secret. Every decision then returns `missing_key` and falls back. This is the fastest option when you cannot edit config, and it also stops any traffic that could be billed.

Verify the change offline:

```bash
uv run --no-sync python -m trendradar --doctor      # "Jev decisions: Off" or "TYPESAFE_API_KEY missing" (pending #23 merge)
TRENDRADAR_JEV_METRICS=1 TRENDRADAR_JEV_METRICS_FILE=output/jev/metrics.json uv run --no-sync python -m trendradar
# After metrics are wired in (#23): availability is idle or unavailable, budget.used is 0.
```

Shadow features need no separate step. With Jev disabled they make no requests, and their output never affected results.

### Jev outage

Signs: `availability: unavailable` or `degraded`, with `timeout`, `api_error` or `circuit_open` dominating `by_status`. In hybrid mode every failure falls back or abstains according to `jev.failure_policy`, so news collection and notifications continue. Leave it running if the circuit breaker and budget keep cost bounded. Otherwise disable Jev as above until the provider recovers.

### Permission or credential failure

Signs: `missing_key` (no key in the environment) or repeated non-retryable `api_error` (key rejected). The adapter never logs or stores the key, and the SDK subprocess's stderr is discarded. Remove or rotate the key in the secret store. Do not paste it into config, issues or logs. While the key is missing or invalid, the baseline is used.

### SDK or dependency problem

Signs: `sdk_unavailable`. The installed SDK is missing or not version 0.7.6. Rebuild without `INSTALL_JEV`, or reinstall with the documented `uv sync` line. The default install keeps tenacity 8.5 for LiteLLM.

### Schema migration (pending #24 merge)

Opening a daily news database creates the additive `jev_decisions` table and its indexes. No existing table changes. Rolling back the application leaves the table in place. Older builds ignore it, and it is removed with the daily database under the existing retention rules. Do not drop it during an incident. It is the audit trail. To remove it on purpose, make a backup first, then run `DROP TABLE jev_decisions;` per database while no crawl is running.

### Shadow versus active differences

- In shadow mode (`jev.mode: shadow` or `ai_filter.jev_shadow`), decisions are recorded with purpose `headline_classification_shadow` and are never applied. Reports and notifications are identical to a run without Jev.
- In hybrid mode, callers may apply successful decisions. Differences in reports are expected only from features that explicitly apply them (#7 and later).
- Before you move from shadow to hybrid, compare `drift.agreement_rate` over several runs, check the go/no-go gates in [jev-evaluation.md](jev-evaluation.md), and get operator sign-off.

### Re-enable

1. Run doctor and confirm the key is set and SDK 0.7.6 is installed (pending #23 merge).
2. Set `jev.enabled: true` and `jev.mode: shadow` first, with a small `jev.request_budget`.
3. Turn on metrics with `TRENDRADAR_JEV_METRICS=1` and run once. Confirm `availability: ok`, low `parse_errors` and `budget.used` at or below the limit.
4. Move to `hybrid` only after the shadow comparison and operator sign-off.

## Tests

`python -m unittest tests.test_jev_metrics` runs offline, with no credentials and no network. When the build includes the decision client (#23), the same test file also checks the wrapper against the real `JevClient` with a mock transport. On a build without it, those tests are skipped.
