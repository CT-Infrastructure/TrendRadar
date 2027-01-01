# Jev news significance (observe only)

`trendradar/ai/jev_significance.py` scores how significant the event behind each reported headline is, separately from platform rank or virality. It is off by default. It runs only when `significance.enabled` is true **and** the `jev` adapter is active (`jev.enabled: true`, `jev.mode` shadow or hybrid). Its requests count against `jev.request_budget`, and `significance.max_items` caps how many articles one run scores.

The observer keeps its assessments in `NewsAnalyzer.significance_report` and logs counts. It preserves the original ranking. Shadow results cannot change a model choice, editorial finding or notification. In hybrid mode, separately enabled [routing](ai-routing.md), [editorial checks](editorial-evidence.md) and [notification rules](notification-policy.md) can use the assessments.

## Signals

- **Jev Score** over an ordered rubric: routine, noteworthy, major, urgent. A fractional score rounds down. The screened headline, source name and source type are marked as untrusted data. A quarantined headline is skipped before cache lookup. Rank is not included, so the score reflects the event and not its popularity.
- **Optional Jev Noul** for elevated review. It is asked only when `significance.review_threshold` is set. The default is `null` because no calibrated threshold exists yet.
- **Deterministic observations** from the current report: original (best) rank, rank history, appearance count, newness, first and last seen time, and duplicate clustering by normalized headline (NFKC, case-folded, letters and digits only) across hotlist and RSS sources.

## Policy

| Jev result | Distinct sources ≥ `min_corroborating_sources` | Display level | Label | Breaking candidate | Needs review |
| --- | --- | --- | --- | --- | --- |
| urgent | yes | urgent | corroborated | yes | yes |
| urgent | no | major | uncorroborated | no | yes |
| major | either | major | by sources | if corroborated | yes |
| routine / noteworthy | either | unchanged | by sources | no | only if the Noul crosses the threshold |
| failed, abstained or skipped | either | none | uncertain | no | no |

`alert_eligible` is always false. The notification policy requires independent corroboration or approval. A configured human review requirement holds the candidate for review even with corroboration.

The display rule is `(-display level, original rank, original position)`, with no level sorting as routine. `SignificanceReport.prioritized` is a separate view. `SignificanceReport.assessments` keeps report order, and every assessment keeps its original rank.

## Storage and cache

Each scored article that matches a stored hotlist or RSS row (same source name and exact title) is recorded through `StorageManager.get_or_compute_jev_decision`. It uses purpose `significance_scoring`, `newsworthiness` for the level and `route: review_required` when the Noul crossed the threshold. The policy version is `significance-v1+<hash>`, a hash of the source policy, questions and review threshold. Changing the headline, source or question policy therefore gives a new key and a new score. Successful scores are reused for `significance.ttl_seconds`. Failed and abstained attempts are recorded and retried. Articles with no stored row are scored but not persisted. Raw news rows are never modified.

A run-scoped in-memory ledger is available when durable storage is unavailable.

## Output schema (`significance-assessment/1`)

`SignificanceReport.to_dict()` returns `schema_version`, `policy_version`, `error` (`null` or `observation_error`), `counts`, `assessments` (one `SignificanceRecord` per unique headline, in report order) and `prioritized_positions` (the display order, as `position` values; nothing is reordered in place). `SignificanceRecord` is a `TypedDict` in `trendradar/ai/jev_significance.py`.

| Field | Type / range | Meaning |
| --- | --- | --- |
| `schema_version`, `policy_version` | str | `significance-assessment/1`; `significance-v1+<12 hex>` |
| `source_type` | `hotlist` \| `rss` | |
| `source_name`, `title` | str | as reported; untrusted text, never logged |
| `position` | int ≥ 0 | first appearance in the report input |
| `original_rank` | int ≥ 1 or null | best observed platform rank, unchanged |
| `rank_history` | list[int ≥ 1] | |
| `appearances` | int ≥ 1 | crawls the item was seen in |
| `is_new` | bool | |
| `cluster_size`, `source_diversity` | int ≥ 1 | entries / distinct sources sharing the normalized headline |
| `status` | `success` \| `abstain` \| `failed` \| `skipped` | see below |
| `error_code` | str or null | set only when `status` is `failed`: an adapter status (`disabled`, `missing_key`, `sdk_unavailable`, `invalid_request`, `invalid_response`, `quota`, `timeout`, `api_error`, `budget_exhausted`, `backpressure`, `circuit_open`) or `classification_error` |
| `origin` | `computed` \| `cached` \| `skipped` | |
| `level`, `display_level` | `routine` \| `noteworthy` \| `major` \| `urgent` or null | null unless `status` is `success` |
| `review_requested` | bool or null | null unless a review threshold is configured and `status` is `success` |
| `corroborated` | bool | `source_diversity >= min_corroborating_sources` |
| `label` | `corroborated` \| `uncorroborated` \| `uncertain` | `uncertain` whenever `status` is not `success` |
| `breaking_candidate`, `needs_review` | bool | policy table above |
| `alert_eligible` | bool, always false | no notification may rely on a score alone |

The Jev `action` (`apply`, `fallback`, `abstain`) is deliberately not part of the schema. Observe mode reads a successful answer in shadow or hybrid mode and never applies it. An explicit model abstention is `status: abstain`. Every adapter failure or fallback status (including a disabled adapter, missing key or exhausted budget) is `status: failed` with that status as `error_code`. Items beyond `max_items` are `status: skipped`.
