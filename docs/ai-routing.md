# AI model routing and budgets

The `ai_routing` section defaults to disabled. In that mode TrendRadar uses the existing `ai` settings for LiteLLM requests and writes no routing ledger or audit log.

When enabled, one router shares a budget across analysis, JSON repair, filtering, translation and smart web search query rewriting. The web search provider itself is configured and billed separately. Jev also has its own [request limits](jev-decision-client.md).

## Enable a route

1. Add approved `provider/model` identifiers to `allowed_models`. Set each route's `model` and any ordered `fallback_models` from this list.
2. Set `input_per_million_usd` and `output_per_million_usd` in `prices` for each selected model, including approved fallbacks.
3. Set positive `max_news`, `max_output_tokens` and `timeout_seconds` for the routes you want to use. Set positive call, token and cost limits in both `per_run` and `per_period`, plus `per_run.max_latency_seconds`.
4. Check the model, credentials and endpoint under `ai`. For routed calls, `ai.extra_params` accepts `top_p`, `presence_penalty`, `frequency_penalty`, `seed`, `stop`, and trace headers (`X-Trace`, `X-Request-ID`, `X-Correlation-ID`, `traceparent`, `tracestate`) in `extra_headers`. It ignores all other options.
5. Choose a `fallback_route` and set `ai_routing.enabled: true`. Run `--doctor` or `--status` to check readiness. The shipped placeholders leave every route blocked until configured.

## Route selection

TrendRadar skips analysis without consulting Jev when the scheduler disables it or no eligible articles remain. Otherwise, the router can ask Jev to choose one of five labels. Set `use_jev: true`, `jev.enabled: true` and `jev.mode: hybrid` for that choice to take effect. Jev sees the reporting mode, counts and keywords. TrendRadar retains control over model names, credentials, endpoints and tool permissions.

| Choice | Behavior |
| --- | --- |
| `skip` | For a batch with content, a Jev suggestion of `skip` becomes `lightweight` unless `allow_jev_skip: true`. An explicit fallback of `skip` always skips the call. |
| `lightweight` | Uses the configured short-summary model and limits. |
| `standard` | Uses the standard analysis model and limits. |
| `deep` | By default, requires a successful, corroborated `major` or `urgent` [significance assessment](jev-significance.md) in hybrid mode. Otherwise uses `standard`. If the deep model exceeds budget, tries `standard` first. |
| `review_required` | Calls the configured review model and sets `AIAnalysisResult.review_required`. |

The default `fallback_route` is `skip`. The router uses it when Jev is disabled or unavailable, runs in shadow mode, abstains, returns an unknown label or exhausts its budget. Every fallback must pass the same model and budget checks. If none fits, TrendRadar makes no LiteLLM call.

Filtering and smart query rewriting use `filter_route`. Translation uses `translation_route`. These default to `lightweight` and require no Jev route choice. A blocked rewrite uses the original query within the search engine's length limit. While `deep_requires_high_significance` is enabled, `deep` cannot be a fixed route or fallback because those paths lack a significance decision.

## Budget accounting

Routed analysis shares the lower of the route's `max_news` and the global analysis cap across trending stories, RSS, web search and standalone items, in that order. Without routing, web search retains its extra quota. Quarantined titles never consume an article slot.

Before a request, the router estimates input tokens as characters divided by `chars_per_token`, rounded up, plus eight tokens per message. It adds the output limit, then reserves tokens and cost for `(1 + num_retries) × (1 + approved fallbacks)` attempts at the highest applicable price. Smart rewrites also respect their existing 800-token ceiling. The timeout per attempt is capped at the remaining latency budget divided by the attempt count.

The ledger charges reported usage at the returned model's price. An unknown model alias uses the highest cost for the reported input and output mix. Missing usage or a failed call costs at least the reservation. Token estimates can differ from actual usage. Provider retries and fallbacks may incur charges absent from the final response. For the closest accounting, set `num_retries: 0` and omit fallback models.

The `ledger_file` stores totals for the current date when `period_scope: day`, or for the date and scheduler period key when `period_scope: schedule_period`. An unreadable ledger blocks calls. Keep one writer per ledger.

## Audit and offline comparison

Each decision appends a JSON line to `audit_file`. It records the time, period, purpose (`analysis`, `json_repair`, `filter`, `translation` or `search_rewrite`), route choice, review flag, models, fallbacks and reasons. It also records estimates, usage, cost, elapsed time and run totals. The output is represented by its length and SHA-256 digest. Analysis and repair records are available in `AIAnalysisResult.routing`.

Run `python -m pytest tests/test_ai_routing.py -k offline_route_benchmark` to reproduce this simulated comparison. A mock provider repeats the supplied headlines. The test counts how many of three transport headlines survive the article limit and reach the rendered summary. It uses six synthetic English and Chinese headlines, a fake clock and placeholder prices.

| Route | Articles | Transport headlines in summary | Simulated cost (USD) | Simulated provider latency |
| --- | ---: | ---: | ---: | ---: |
| Lightweight | 2 | 1 of 3 | 0.000128 | 100 ms |
| Standard | 4 | 2 of 3 | 0.000156 | 150 ms |
| Deep | 6 | 3 of 3 | 0.000184 | 200 ms |

These results exercise article selection, report rendering and accounting. Live summary quality, provider billing and end-to-end latency remain unmeasured. Before rollout, compare a fixed set of reviewed reports with routing disabled and enabled. Record missing or unsupported claims, provider charges and elapsed time including Jev decisions.

## Rollback

Set `ai_routing.enabled: false` or export `AI_ROUTING_ENABLED=false`. The environment switch works even with an invalid routing configuration. Keep the ledger when re-enabling within a period to preserve earlier spending.
