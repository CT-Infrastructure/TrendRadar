# AI model routing and budgets (`ai_routing`)

`ai_routing` is off by default. When it is off, AI analysis, AI filtering and AI translation send exactly the same LiteLLM requests as before, using the single model in the `ai` section. Nothing is written to the ledger or the audit log.

When it is on, every LiteLLM call from those three features goes through one run-scoped router. `AppContext.get_ai_router()` builds it next to #23's `jev_client`. A call is made only if all of the following hold:

1. The route names a model, and that model is in `allowed_models`.
2. The route's `max_news`, `max_output_tokens` and `timeout_seconds` are positive.
3. The route model and every allowlisted fallback model have a price in `prices`.
4. Every `per_run` and `per_period` limit is positive, and the call's worst-case estimate fits within what is left.

If any of these fails, no call is made. The shipped configuration contains placeholders only: an empty allowlist, empty route models, no prices and zero budgets. Switching routing on without filling them in therefore makes no AI requests at all.

## Routes

The routes are `skip`, `lightweight`, `standard`, `deep` and `review_required`.

- For AI analysis, the route comes from the Jev decision client (#23) as a Choice question. This requires `use_jev: true`, `jev.enabled: true` and `jev.mode: hybrid`. Jev can only return one of the five labels. It cannot name a model, a provider URL, a key or a tool. Any other answer is treated as an unknown route.
- AI filtering uses `filter_route` and translation uses `translation_route`. Both default to `lightweight`. Jev is not asked for these, but their budgets still apply.
- `skip` is reserved for cases that are deterministic. These are: no content, a scheduler period where analysis is disabled, or a fallback route set to `skip`. If Jev returns `skip` for a batch that has content, it becomes `lightweight`, unless `allow_jev_skip: true` is set.
- `deep` needs `high_significance`. This comes from #8's `significance-assessment/1` report: at least one successful, corroborated assessment whose display level is `major` or `urgent`. Without that, `deep` becomes `standard`. If `deep` does not fit the budget, the router tries `standard` and then the fallback route.
- `review_required` calls its own route model and sets `AIAnalysisResult.review_required`.
- A Jev outage, shadow mode, abstention, a disabled client, a missing key, an exhausted Jev budget or an unknown label all fall back to `fallback_route`. Its default is `skip`.

## Budgets

The budget check runs before each call and uses a worst-case estimate:

- Attempts: `(1 + num_retries) × (1 + allowlisted fallbacks)`.
- Input tokens per attempt: characters / `chars_per_token`, plus 8 per message.
- Output tokens per attempt: the route's `max_output_tokens`.
- Price: the most expensive of the route model and its fallbacks.

After a call, the actual usage that LiteLLM reports is charged. If LiteLLM reports no usage, the estimate is charged. A failed call is charged its full reservation.

The per-call timeout is the smaller of the route timeout and the run's remaining latency budget.

The per-period totals are kept in `ledger_file`, which holds only the current period:

- `period_scope: day` uses the date as the period.
- `period_scope: schedule_period` uses the date plus the scheduler period key.

If the ledger cannot be read, the router treats the period budget as exhausted (it fails closed).

LiteLLM retries and fallback attempts that fail before the final answer may be billed, but LiteLLM does not report them. For the tightest accounting, keep `num_retries: 0`.

## Audit

Each routed decision appends one JSON line to `audit_file`. A line contains:

- The time and the period.
- The purpose: `analysis`, `json_repair`, `filter` or `translation`.
- The requested and final route, Jev's status and suggestion, and the review flag.
- The model, the model LiteLLM actually used, and the fallbacks.
- Every fallback reason.
- The estimated and actual tokens, cost and latency.
- A SHA-256 and character count of the output. The text itself is not logged.
- The run totals so far.

The same records are attached to `AIAnalysisResult.routing`.

## Rollback

Set `ai_routing.enabled: false`, or set `AI_ROUTING_ENABLED=false` in the environment. The environment switch works even when the rest of the `ai_routing` section is invalid. Neither needs credentials. The ledger and audit files can be deleted safely.

`--doctor` and `--status` report whether routing is on, which routes are ready, and the exact gaps that block the routes that are not.
