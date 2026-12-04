# Jev operations: configuration, metrics and rollback

This page is for people who run TrendRadar. It lists every Jev-related switch, explains the local metrics, and gives a rollback runbook. The runbook needs no credentials and sends no notifications. It does not repeat the feature guides:

- [jev-decision-client.md](jev-decision-client.md): client interface, installation and shadow classification (#23, #26).
- [jev-decisions.md](https://github.com/CT-Infrastructure/TrendRadar/blob/1f4c0833192f1488db37859e941a52881a05ac18/docs/jev-decisions.md): per-article decision ledger and cache rules (#4, [PR #24](https://github.com/CT-Infrastructure/TrendRadar/pull/24), pending merge).
- [jev-evaluation.md](https://github.com/CT-Infrastructure/TrendRadar/blob/4ca5bbe6009d33fab95cda841f6a5307a842758a/docs/jev-evaluation.md): offline benchmark and go/no-go gates (#6, [PR #27](https://github.com/CT-Infrastructure/TrendRadar/pull/27), pending merge).

Sibling guides that are not in this branch. Each link points to the guide at the PR head that was checked for this page. For current status, open the PR.

- [jev-significance.md](https://github.com/CT-Infrastructure/TrendRadar/blob/f2c256bf6c723da149cef3f5c7ca783af1d38f7b/docs/jev-significance.md): observe-only significance scoring (#8, [PR #29](https://github.com/CT-Infrastructure/TrendRadar/pull/29)).
- [ai-routing.md](https://github.com/CT-Infrastructure/TrendRadar/blob/8a98aaa086936bb6eab806b493f1f809efde43e9/docs/ai-routing.md): LiteLLM routing and budgets (#9, [PR #34](https://github.com/CT-Infrastructure/TrendRadar/pull/34)).
- [notification-policy.md](https://github.com/CT-Infrastructure/TrendRadar/blob/395ecff4cbe6160d3cd9461734dd61a1cc7ec244/docs/notification-policy.md): push routing (#10, [PR #31](https://github.com/CT-Infrastructure/TrendRadar/pull/31)).
- [untrusted-news.md](https://github.com/CT-Infrastructure/TrendRadar/blob/3abd8e91fea05396fb75dc264717226055cb0da6/docs/untrusted-news.md): source screening and bounded fetching (#11, [PR #32](https://github.com/CT-Infrastructure/TrendRadar/pull/32)).
- [mcp-tool-policy.md](https://github.com/CT-Infrastructure/TrendRadar/blob/1ed3445ea12435e9f48708de04afdb18d3dea379/docs/mcp-tool-policy.md): MCP tool recommendation and side-effect approval (#12, [PR #30](https://github.com/CT-Infrastructure/TrendRadar/pull/30)).
- [editorial-evidence.md](https://github.com/CT-Infrastructure/TrendRadar/blob/83c5e3ae8f6961bc4b89110b320b50b2388923d5/docs/editorial-evidence.md): editorial evidence check for AI analysis (#13, [PR #33](https://github.com/CT-Infrastructure/TrendRadar/pull/33)).

## Merge status

This page ships in draft [PR #35](https://github.com/CT-Infrastructure/TrendRadar/pull/35) (issue #15), on top of #26, which is itself stacked on #23. None of these has merged into `master` yet. Flags from other branches are marked **pending #N** and do nothing on a build that lacks them. Every key below was compared with the source at the commit given. These are the PR heads checked on 2026-12-03, not live status. All of these PRs are open: #23 and #24 are ready for review, and the others are drafts.

| Area | Issue, PR and head | Status |
| --- | --- | --- |
| `jev.*`, `TYPESAFE_API_KEY`, `INSTALL_JEV`, doctor `Jev decisions` line | #3, PR #23 (`8fe7ab9`) | in this branch's base at `b8b8783`. `8fe7ab9` changes only a test. Pending #23 merge. |
| `ai_filter.jev_shadow`, `ai_filter.jev_shadow_importance` | #5, PR #26 (`764d8b4`) | in this branch's base. Pending #26 merge. |
| Local metrics, doctor `Jev metrics` line, end-of-run summary, credential-free CI | #15, PR #35 (this change) | ships with this change |
| `jev_decisions` table and decision ledger | #4, PR #24 (`1f4c083`) | pending #24 |
| `rss.quality.*`, including `editorial_classification` | #14, PR #25 (`ebe05a5`) | pending #25 |
| Offline benchmark `scripts/jev_benchmark.py` | #6, PR #27 (`4ca5bbe`) | pending #27 |
| `ai_filter.jev_hybrid.*`, `TRENDRADAR_JEV_HYBRID_ROLLBACK` | #7, PR #28 (`b5f51ef`, on #26) | pending #7 |
| `significance.*` | #8, PR #29 (`f2c256b`, on #23) | pending #8 |
| `ai_routing.*`, `AI_ROUTING_ENABLED` | #9, PR #34 (`8a98aaa`, on #28) | pending #9 |
| `notification_policy.*` | #10, PR #31 (`395ecff`, on #29) | pending #10 |
| Untrusted-news screening and bounded public fetching. No new switch. | #11, PR #32 (`3abd8e9`, on #25) | pending #11 |
| MCP policy file, `TRENDRADAR_MCP_POLICY_FILE`, `recommend_news_tool`, Jev review signal | #12, PR #30 (`1ed3445`, on #23) | pending #12 |
| `editorial_evidence.*` | #13, PR #33 (`83c5e3a`, on #23) | pending #13 |

## Configuration reference

### `jev` section (#23)

The loader validates these keys and rejects unknown ones, so credentials cannot be put here by mistake.

| Key | Default | Allowed | Effect |
| --- | --- | --- | --- |
| `jev.enabled` | `false` | boolean | Master switch. With `false`, every decision returns `disabled` and the existing baseline is used. |
| `jev.mode` | `"off"` | `off`, `shadow`, `hybrid` | `shadow`: the action is always `fallback`. `hybrid`: a caller may apply a successful decision. `off` works like `enabled: false`. |
| `jev.model` | `"jev-latest"` | non-empty string, up to 128 characters | SDK model identifier. It is independent of `ai.model` (LiteLLM). |
| `jev.timeout_seconds` | `10` | above 0, at most 120 | Hard wall-clock deadline per decision, including retries and backoff. |
| `jev.max_concurrency` | `2` | 1 to 32 | Concurrent decisions per run. Callers above the limit get `backpressure`. |
| `jev.request_budget` | `25` | 0 to 10000 | Billed attempts per run, retries included. When it runs out, decisions return `budget_exhausted`. All features share this budget. |
| `jev.max_retries` | `1` | 0 to 3 | Retries for retryable failures. |
| `jev.circuit_failures` | `3` | 1 to 100 | Consecutive failures before the circuit opens. |
| `jev.circuit_cooldown_seconds` | `30` | above 0, at most 3600 | How long the circuit stays open before a single probe. |
| `jev.failure_policy` | `"fallback"` | `fallback`, `abstain` | In hybrid mode, the outcome when a decision fails. Setup failures always fall back. |

Jev sends requests only when `jev.enabled: true`, `jev.mode` is not `off`, `TYPESAFE_API_KEY` is set, SDK 0.7.6 is installed and at least one feature below asks for a decision. The features that can ask are the #26 shadow, #7 hybrid, #8 significance, #9 routing (`ai_routing.use_jev`), #25 editorial classification, #13 advisory flags and the #12 MCP review signal.

### Feature switches

| Key | Default | Requires | Effect |
| --- | --- | --- | --- |
| `ai_filter.jev_shadow` (#26) | `false` | active `jev` | One observe-only decision per headline in the AI filter. It never changes results, reports or notifications. |
| `ai_filter.jev_shadow_importance` (#26) | `true` | `jev_shadow` | Adds a newsworthiness score question to the same request. |
| `ai_filter.jev_hybrid.rollout` (pending #7) | `"off"` | see below | `off`, `shadow`, `canary` or `active`. |
| `ai_filter.jev_hybrid.canary_percent` (pending #7) | `0` | `rollout: canary` | Integer from 0 to 100. Share of headlines eligible, using a stable per-headline bucket. |
| `ai_filter.jev_hybrid.rollback` (pending #7) | `false` | none | `true` restores the existing classifier, whatever else is set. |
| `ai_filter.jev_hybrid.relevance_threshold` (pending #7) | `null` | none | Minimum Jev relevance to accept a match. With `null`, Jev decisions are never applied. |
| `ai_filter.jev_hybrid.tag_confidence_threshold` (pending #7) | `null` | none | Minimum Jev topic confidence to accept a match. With `null`, Jev decisions are never applied. |
| `ai_filter.jev_hybrid.rejection_threshold` (pending #7) | `null` | none | Maximum relevance to accept "no match". With `null`, every Jev no-match is re-checked by LiteLLM. |
| `significance.enabled` (pending #8) | `false` | active `jev` | Observe-only significance scoring. Never changes ranking, reports or notifications. |
| `significance.mode` (pending #8) | `"observe"` | none | `observe` is the only value. |
| `significance.max_items` (pending #8) | `10` | none | Articles scored per run. Each costs at least one attempt from `jev.request_budget`. |
| `significance.min_corroborating_sources` (pending #8) | `2` | none | Distinct sources before a major or urgent score counts as corroborated. |
| `significance.review_threshold` (pending #8) | `null` | none | Threshold for the elevated-review question. With `null`, the question is not asked. |
| `significance.ttl_seconds` (pending #8) | `86400` | none | Ledger reuse of successful scores. |
| `notification_policy.enabled` (pending #10) | `false` | `significance` scores (#8) | Routes each scored article to `no_push`, `digest`, `review` or `urgent_candidate` before the push. It makes no Jev calls. While `false`, notifications are sent exactly as before. |
| `notification_policy.routine_route`, `urgent_min_level`, `max_age_minutes`, `min_corroborating_sources`, `require_human_approval`, `urgent_respects_quiet_hours`, `max_urgent_per_run`, `urgent_channels`, `max_delivery_attempts`, `dedup_ttl_hours`, `digest_excludes_no_push`, `dedup_state_file` (pending #10) | see [notification-policy.md](https://github.com/CT-Infrastructure/TrendRadar/blob/395ecff4cbe6160d3cd9461734dd61a1cc7ec244/docs/notification-policy.md) | `notification_policy.enabled` | Urgent alerts go only to configured channels, never to email. With `digest_excludes_no_push: true` (the default), `no_push` stories are left out of every pushed section but stay in the HTML report and storage. Dedup state is kept in `output/notification_policy/dedup.json`. |
| `ai_routing.enabled` (pending #9) | `false` | none | Routes LiteLLM analysis, filter and translation calls to models on the operator's allowlist, within budgets. |
| `ai_routing.use_jev` (pending #9) | `true` | `ai_routing.enabled`, `jev.mode: hybrid` to apply | Lets Jev choose a route label (`skip`, `lightweight`, `standard`, `deep`, `review_required`). It never chooses a model. |
| `ai_routing.allowed_models`, `routes.*`, `prices`, `per_run.*`, `per_period.*`, `fallback_route`, `deep_requires_high_significance`, `allow_jev_skip`, `filter_route`, `translation_route`, `chars_per_token`, `period_scope`, `ledger_file`, `audit_file` (pending #9) | placeholders: empty allowlist, empty prices, zero budgets | `ai_routing.enabled` | No routed AI call is made until the allowlist, models, limits, prices and every budget are filled in. On a Jev outage, an unknown label or an exhausted budget, `fallback_route` (default `skip`) is used. The ledger and audit files default to `output/ai_routing/budget_ledger.json` and `output/ai_routing/audit.jsonl`. |
| `rss.quality.enabled` (pending #25) | `false` | none | Feed health diagnostics. It makes no Jev calls. |
| `rss.quality.editorial_classification.enabled` (pending #25) | `false` | `rss.quality.enabled`, active `jev` | Advisory feed labels in the health report. |
| `editorial_evidence.enabled` (pending #13) | `false` | none | Compares each AI analysis sentence with the headline and RSS text retrieved in the same run, then gates the public summary before the HTML report and notifications render it (`show`, `label` or `withhold`). It is lexical overlap, not fact verification. It makes no network requests. While `false`, nothing is rewritten. |
| `editorial_evidence.jev_advisory` (pending #13) | `false` | `editorial_evidence.enabled`, active `jev` | Asks the run's Jev client for advisory source-quality flags. One decision per relied-on source, at most `max_jev_sources` (default `10`) per run, all from the shared `jev.request_budget`. Flags apply only in `hybrid` mode and can only escalate a claim. |
| `editorial_evidence.min_support`, `corroboration` (pending #13) | `0.6`, `2` | `editorial_evidence.enabled` | Share of a claim's terms found in one source, and distinct sources required for a high-consequence claim. Both are uncalibrated. |
| `editorial_evidence.max_sources`, `max_source_chars`, `max_claims`, `max_claim_chars`, `max_jev_sources`, `flag_confidence`, `high_impact_probability` (pending #13) | `200`, `2000`, `60`, `600`, `10`, `0.6`, `0.7` | `editorial_evidence.enabled` | Bounds and advisory thresholds. They are validated by `EditorialEvidenceSettings` and absent from the sample config. Unknown keys are rejected. |

#### Untrusted-news screening (pending #11)

#11 adds no switch. Once PR #32 merges, these always apply:

- Headlines, summaries and article text are screened before the AI analyzer, AI filter, translator and MCP article reader see them. Lines that look like instructions are withheld.
- Source text goes to the model as a separate quoted data message, never inside the instructions.
- Public fetches are bounded by size, media type, time and redirects. Every hop must reach a public address, including through `rss.use_proxy` / `rss.proxy_url` or `HTTP(S)_PROXY`.

An operator-configured feed whose host is not public, such as a local RSSHub, is trusted for that exact origin. Proxy mode needs working local DNS for public news names. Without it, untrusted fetches fail closed.

The code has a hook for an optional advisory classifier (`trust_client`), but no caller connects a Jev client to it. Screening therefore sends no Jev requests. The #26 shadow classifier still sends unscreened headlines to Jev. Rolling back #11 means reverting the code, not changing config.

#### MCP tool policy (pending #12)

The MCP server reads an operator policy file: `config/mcp_policy.yaml`, or the path in `TRENDRADAR_MCP_POLICY_FILE`. Start from `config/mcp_policy.example.yaml`. If there is no policy file, the server registers the same 27 tools as before and behaves as before.

These cases fail closed:

- `TRENDRADAR_MCP_POLICY_FILE` names a missing file.
- A policy file is unreadable or invalid.

When the server fails closed, `trigger_crawl`, `sync_from_remote` and `send_notification` return `POLICY_INVALID`, and `recommend_news_tool` is not registered. The policy is read once per server process, so restart the server after you edit it.

| Policy key | Default without the key | Example file | Effect |
| --- | --- | --- | --- |
| `guardrails` | `false` | `true` | Applies the guard to `trigger_crawl`, `sync_from_remote` and `send_notification`. The guard checks, in order: tool allowed (default deny), transport (`stdio` only by default), argument scope, channel allowlist, and a single-use human approval for the exact arguments. |
| `recommendation` | `false` | `true` | Registers the advisory `recommend_news_tool`. It never runs a tool and never recommends a side-effect tool. |
| `jev_review` | `false` | `false` | With `recommendation: true` and an active `jev` section in `config/config.yaml`, asks Jev one review question per recommendation. A high answer in an `apply` result (hybrid) can only turn a recommendation into an abstention. The guard never consults Jev. |
| `approvers`, `approval_directory`, `approval_max_ttl_seconds` | none, per-user state directory, `900` | `[operator]`, unset, `900` | Who may approve, and where. Unless set, approvals live in `$XDG_STATE_HOME/trendradar/mcp-approvals`, `%LOCALAPPDATA%\trendradar\mcp-approvals` or `~/.local/state/trendradar/mcp-approvals`. Approve with `python -m mcp_server.utils.approvals`. |
| `review_abstain_threshold`, `min_confidence`, `audit_log` | `0.5`, `0.5`, unset | `0.5`, `0.5`, `null` | Recommendation thresholds, and an optional metadata-only audit file. |
| `tools.<guarded tool>.*` | no rule, so denied | `allowed: false`, `require_approval: true`, `transports: [stdio]` | Per-tool allow, approval, transport and scope (`channels`, `max_message_chars`, `platforms`, `allow_save_to_local`, `max_days`). |

The MCP server builds its own `JevClient` the first time the review signal is needed. That client lives for the server process, so `jev.request_budget` caps billed attempts until the server restarts, not per crawl run.

Hybrid filtering (pending #7) applies Jev decisions only when every one of these holds:

- `rollback` is false and `TRENDRADAR_JEV_HYBRID_ROLLBACK` is not set.
- `rollout` is `canary` or `active`.
- `jev` is active with `jev.mode: hybrid`.
- Both acceptance thresholds are set.

Otherwise it runs in shadow or stays off.

### Environment variables and build arguments

| Name | Where | Default | Effect |
| --- | --- | --- | --- |
| `TYPESAFE_API_KEY` (#23) | Runtime environment, Actions secret or Docker `environment` | unset | Jev credential. Without it, decisions return `missing_key` and the baseline is used. Never put it in `config.yaml`. |
| `INSTALL_JEV` (#23) | Docker build argument or Actions repository variable | `false` | Installs `typesafe-sdk==0.7.6`. Without it, decisions return `sdk_unavailable`. |
| `AI_ROUTING_ENABLED` (pending #9) | Runtime environment | unset | `false` turns off `ai_routing` even when the section is invalid. |
| `TRENDRADAR_JEV_HYBRID_ROLLBACK` (pending #7) | Runtime environment | unset | `1`, `true`, `yes` or `on` forces hybrid filtering off without editing config. |
| `TRENDRADAR_MCP_POLICY_FILE` (pending #12) | MCP server environment | unset (`config/mcp_policy.yaml` if present) | Path of the MCP policy file. A missing file named here fails closed. |
| `TRENDRADAR_JEV_METRICS` (#15) | Runtime environment | unset (off) | `1`, `true`, `yes` or `on` turns on local metrics. |
| `TRENDRADAR_JEV_METRICS_FILE` (#15) | Runtime environment | unset | Local JSON snapshot path, for example `output/jev/metrics.json`. Used only when metrics are on. |

### Deployment modes

- **Local:** run `uv sync --locked --no-dev --extra jev --no-group legacy-retries`, then `uv run --no-sync python -m trendradar --doctor`. The SDK needs tenacity 9, which conflicts with the default `legacy-retries` group.
- **Docker:** build with `INSTALL_JEV=true docker compose -f docker/docker-compose-build.yml build`. Pass `TYPESAFE_API_KEY` (and the metrics variables, if wanted) in the container environment. `output/` is a mounted volume, so a metrics file under `output/` survives the container.
- **GitHub Actions:** set the variable `INSTALL_JEV=true` and the secret `TYPESAFE_API_KEY`. The workflow does not pass the metrics variables, so metrics stay off there unless they are added.
- **MCP server:** without #12, `mcp_server` does not call Jev. With #12, it calls Jev only when the MCP policy sets `recommendation: true` and `jev_review: true` and the `jev` section is active. It reads `TYPESAFE_API_KEY` from the MCP server's own environment. After #24 merges, the `jev_decisions` table sits in the daily database, but MCP tools do not read it.

### LiteLLM independence

The `ai` section (`ai.model`, `AI_API_KEY`, `AI_API_BASE`) drives LiteLLM. The `jev` section and `TYPESAFE_API_KEY` drive Jev. They share no keys, models, budgets or retry settings. Disabling one leaves the other as it is.

### Cost and rate controls

- `jev.request_budget` caps billed attempts per run for all features together. Daily cost is at most the budget multiplied by runs per day and by the price per request.
- `jev.max_concurrency`, `jev.timeout_seconds` and the circuit breaker bound load and wall-clock time. The SDK's own retries are disabled, so every retry counts against the budget.
- On a provider rate limit (`quota`), TrendRadar waits at least the provider's `retry_after`, within the deadline and budget.
- Per-feature limits (`significance.max_items`, `editorial_evidence.max_jev_sources`) sit on top of the shared Jev budget. The #12 MCP review signal uses a separate client in the MCP server process, so its budget is per server process, not per run. LiteLLM routing (pending #9) has its own per-run and per-period call, token and cost budgets in `ai_routing`.

## Operational metrics

Metrics are off by default. When `TRENDRADAR_JEV_METRICS` is not set, `AppContext` uses a no-op collector, `JevClient` records nothing, and the run output does not change. When it is set:

- `JevClient.decide` records the status, action and wall-clock latency of each decision, and the attempts used against `jev.request_budget`.
- In the AI filter's shadow step (#26), each headline that both Jev and the LiteLLM batch decided in this run counts as agree or disagree. Abstentions, failures and failed LiteLLM batches are not compared.
- At the end of the run (`AppContext.cleanup`, called by `NewsAnalyzer.run`), one `[Jev Metrics] ...` line is printed. If `TRENDRADAR_JEV_METRICS_FILE` is set, a JSON snapshot is written there atomically.
- `--doctor` shows a `Jev metrics` line saying whether metrics are on and where the snapshot goes.

Metrics cover every decision made through the crawler run's client (`ctx.jev_client`), including #13 advisory flags once #13 is merged. The #12 MCP server builds its own client. With `TRENDRADAR_JEV_METRICS` set in the MCP server's environment, that client counts decisions, but the MCP server has no run-end hook, so nothing is printed or written for it.

Nothing is exported or sent over the network. Snapshots and the summary line hold counts, status labels and timings only. They never contain headlines, prompts, answers or credentials.

Snapshot fields (schema version 1):

| Field | Meaning |
| --- | --- |
| `availability` | `idle`: no decisions were requested. `unavailable`: decisions were requested and none was answered. `degraded`: some were answered. `ok`: all were answered. |
| `decisions.calls`, `successes`, `abstentions`, `parse_errors`, `unavailable`, `by_status` | Counts by adapter status. `parse_errors` is `invalid_response`. `unavailable` covers `disabled`, `missing_key`, `sdk_unavailable`, `quota`, `timeout`, `api_error`, `budget_exhausted`, `backpressure`, `circuit_open` and `exception`. |
| `actions.apply`, `fallback`, `abstain` | What callers were told to do. In shadow mode every action is `fallback`. |
| `budget.used`, `limit`, `remaining` | Billed attempts against `jev.request_budget`. |
| `latency_ms.p50`, `p95`, `max`, `mean`, `count` | Per-decision wall-clock time. Percentiles use nearest rank over the latest 1,024 decisions. |
| `drift.agree`, `disagree`, `agreement_rate` | Agreement between shadow decisions and LiteLLM. A falling rate across runs indicates drift. |

There is no ledger cache-hit counter yet. The ledger (#24) is not in this branch's base. Add `record_cache` calls in `get_or_compute_jev_decision` when #24 is stacked here.

**Unavailable versus no relevant news.** `availability: unavailable` means Jev could not answer, so the baseline decided everything. `availability: ok` with no relevant items means Jev answered and found nothing. The doctor line `Jev decisions` separately reports `Off`, a missing key or a missing SDK without sending a request.

## Rollback runbook

Every step here works offline. It needs no Jev credential and sends nothing to the provider. Do not run a full crawl to verify a rollback: a normal run can send notifications. Use `--doctor` instead, which is offline and only writes its local report. Existing news data, AI-filter results, reports and notification settings are kept.

### Disable Jev (one change)

Make one of these changes:

1. **Config:** set `jev.enabled: false` in the deployed `config/config.yaml`. Docker mounts `../config` read-only, so edit it on the host. In GitHub Actions, commit the change.
2. **Environment:** remove `TYPESAFE_API_KEY` from the runtime environment: unset it, remove it from compose, or delete the Actions secret. Every decision returns `missing_key` and falls back, and nothing billable can be sent.

To disable only hybrid filtering (pending #7) and keep shadow observation, set `ai_filter.jev_hybrid.rollback: true` or `TRENDRADAR_JEV_HYBRID_ROLLBACK=1`.

Verify offline:

```bash
uv run --no-sync python -m trendradar --doctor
# Jev decisions: "Off. Existing decisions are used." or "... TYPESAFE_API_KEY missing."
```

After the next scheduled run with metrics on, `[Jev Metrics]` shows `availability=unavailable` (or no line at all if no feature asked for a decision) and `budget.used` is 0.

Shadow and observe-only features (#26, #8, #25) need no separate step. With Jev disabled they make no requests, and their output never affected results. `notification_policy` (pending #10) is separate from Jev, and turning Jev off does not change push routing. To restore the unchanged digest, set `notification_policy.enabled: false`. To stop routed LiteLLM calls (pending #9), set `ai_routing.enabled: false` or `AI_ROUTING_ENABLED=false`. Neither change needs a credential or sends anything.

The sibling features that can use Jev react to a Jev rollback like this:

- **#13 editorial evidence:** with Jev disabled, `jev_advisory` adds no flags, and the deterministic check keeps gating the summary. To stop the gate itself and publish the unchanged summary, set `editorial_evidence.enabled: false`. To stop only the Jev flags, set `editorial_evidence.jev_advisory: false`.
- **#12 MCP review signal:** the MCP server reads `config/config.yaml` when it builds its client, so restart it after you disable Jev. With Jev disabled or no key, recommendations stay deterministic. To stop only the review, set `jev_review: false` in the MCP policy and restart.
  - Keep the policy file in place. Removing it turns the side-effect guard off.
  - Pointing `TRENDRADAR_MCP_POLICY_FILE` at a missing file blocks the three side-effect tools.
- **#11 screening:** sends no Jev requests and has no switch, so Jev rollback does not affect it.

### Jev outage

Signs: `availability` is `unavailable` or `degraded`, and `timeout`, `api_error` or `circuit_open` dominate `by_status`. Failures fall back or abstain according to `jev.failure_policy`, so crawling and reporting continue. If the budget and circuit breaker keep the cost acceptable, leave Jev on. Otherwise disable it as above.

### Permission or credential failure

Signs: `missing_key` (no key set) or repeated non-retryable `api_error` (key rejected). The client never logs or stores the key, and the SDK subprocess's stderr is discarded. Rotate or remove the key in the secret store. Never paste it into config, issues or logs.

### SDK or dependency problem

Signs: `sdk_unavailable`. The SDK is missing or not version 0.7.6. Rebuild without `INSTALL_JEV`, or reinstall with the documented `uv sync` line.

### Schema migration (pending #24 merge)

The additive `jev_decisions` table and its indexes are created when a daily database is opened. No existing table changes. After an application rollback the table stays in place. Older builds ignore it, and normal retention removes it along with the daily database. Do not drop it during an incident, because it is the audit trail. To remove it on purpose, back up first and run `DROP TABLE jev_decisions;` per database while no crawl is running.

### Shadow versus active differences

- In shadow mode (`ai_filter.jev_shadow`, or `jev_hybrid.rollout: shadow`), decisions are recorded and never applied. Reports and notifications are identical to a run without Jev.
- In hybrid `canary` or `active` (pending #7), accepted Jev decisions replace the LiteLLM tag for those headlines only. Everything else falls back. Expect differences only there.
- Before moving from shadow to hybrid, check `drift.agreement_rate` over several runs and the go/no-go gates in [jev-evaluation.md](https://github.com/CT-Infrastructure/TrendRadar/blob/4ca5bbe6009d33fab95cda841f6a5307a842758a/docs/jev-evaluation.md), and get operator sign-off.

### Re-enable

1. Run `--doctor` and confirm the key is set and SDK 0.7.6 is installed.
2. Set `jev.enabled: true` and `jev.mode: shadow` with a small `jev.request_budget`. Turn on only the shadow feature you need.
3. Set `TRENDRADAR_JEV_METRICS=1` (and optionally `TRENDRADAR_JEV_METRICS_FILE`) for the next scheduled run. Confirm `availability=ok`, low `parse_errors` and `budget` at or below the limit.
4. Move to hybrid only after the shadow comparison and operator sign-off.

## Measured versus approved

Every result behind this page comes from offline tests: mocked transports and stub clients, with no credentials and no provider, news, notification or MCP side effects. **No live Jev or LiteLLM run has been measured, and none is approved.** The samples keep every switch on this page off.

| Area | Measured offline | Not measured or not approved |
| --- | --- | --- |
| #15 metrics and CI | Metrics tests through the real client, `AppContext` and filter pipeline. The CI commands pass locally under the network guard. | `tests.yml` has never run on GitHub. Pinning actions, a required check and moving pytest into `uv.lock` are open operator decisions. |
| #6 benchmark | Seeded mock providers on 56 English and Chinese items | Latency, cost and thresholds are simulated (`evidence: simulated`, gate always `no-go`). The labels have no editorial review. A live benchmark is not authorized. |
| #7 hybrid | Offline fallback and rollback end to end | The thresholds stay `null` until a live #6 run is approved and calibrated. Moving from shadow to canary to active needs operator sign-off. |
| #8, #10 | Default-off and opt-in flows with fake senders. Disabled sends are byte-identical. | Significance and urgent thresholds are uncalibrated. Enabling either feature, quiet-hours bypass, urgent channels and `review` approval are operator decisions. |
| #9 routing | Routing tests, plus composition with #11 and #13 | No allowed models, prices or budgets are approved, so routed calls stay impossible. There has been no spend, quality or latency run. |
| #11 screening | Stubbed DNS and transports, including proxy pinning | No real fetch or lookup has been made. The self-hosted feed allow-list, proxy DNS policy and a forensic retention store need an owner decision. |
| #12 MCP policy | Guard and approval tests. A real stdio server process ran with a stub client and network blocked. | Deployment and an operator-only policy file and approval directory are not set up. The approver name is a label, not authentication. No Jev review budget is approved. |
| #13 editorial evidence | Rendered HTML, embedded JSON and all channel renderers checked: no withheld wording appears. Feature-off output is byte-identical. | `min_support` and `corroboration` are uncalibrated, and no human editor has reviewed real output. Enabling the feature and the withheld-sentence policy are operator decisions. |

Jev key and SDK provisioning (#3) and every rollout above stay with their own issues and operator decisions. This page records the switches. It does not authorize turning any of them on.

## Tests

`python -m unittest tests.test_jev_metrics` runs offline with no credentials. It checks these paths:

- The production `JevClient` with a mock transport.
- `AppContext` construction and `cleanup()`, with metrics off (no output, no file) and on (summary line and snapshot).
- The doctor line.
- Agreement recorded through `AIFilterPipeline.run`, with outputs identical to a run without metrics.

## Credential-free CI

`.github/workflows/tests.yml` runs on every pull request and on manual dispatch. It does not touch the crawler, clean-crawler, docker or issue-guard workflows.

- **`offline-tests` (always runs):**
  - Sets up Python 3.12 and uv 0.13.10.
  - Installs with `uv sync --locked --no-dev`, then adds `pytest==8.3.5`, `pluggy==1.6.0` and `iniconfig==2.1.0` with `--no-deps`. Adding pytest to `uv.lock` would have changed the production `idna` pin, so it is pinned in the workflow instead.
  - Runs `python -m pytest tests -q`.
- **`offline-benchmark` (opt-in):** runs only on `workflow_dispatch` with `run_benchmark: true`.
  - Runs `scripts/jev_benchmark.py` from #27 with its seeded mock providers. The script refuses `--live`.
  - Uploads `jev-benchmark.json` and `jev-benchmark.md` as the `jev-benchmark-reports` artifact, kept for 14 days. The reports are labelled `evidence: simulated`, and the go/no-go gate is always `no-go`.
  - On a build without #27, the step writes `SKIPPED.txt` (pending #27) and exits successfully.

Safety settings:

- The workflow has `permissions: contents: read`, references no secrets, and sets no `TYPESAFE_API_KEY` or `AI_API_KEY`. Checkout does not keep the token.
- Network access is blocked in the test and benchmark steps:
  - `PYTHONPATH=.github/ci/offline` loads a `sitecustomize.py` that refuses every non-loopback socket connection, in the test process and in Python subprocesses.
  - The proxy variables point at a closed local port.
  - `UV_OFFLINE=1` stops uv from fetching anything.
  - DNS lookups are not blocked, but no connection can follow them.
- `LITELLM_LOCAL_MODEL_COST_MAP=True` stops LiteLLM from fetching its price map.

To run the same checks locally:

```bash
uv sync --locked --no-dev
uv pip install --python .venv/bin/python --no-deps pytest==8.3.5 pluggy==1.6.0 iniconfig==2.1.0
PYTHONPATH=.github/ci/offline LITELLM_LOCAL_MODEL_COST_MAP=True .venv/bin/python -m pytest tests -q
```

There is no live smoke test. A live run sends metered traffic, so it needs operator authorization, a budget and a separate workflow that uses a protected environment with the secret.
