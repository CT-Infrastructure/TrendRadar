# Jev news significance (observe only)

`trendradar/ai/jev_significance.py` scores how significant the event behind each reported headline is, separately from platform rank or virality. It is off by default. It runs only when `significance.enabled` is true **and** the `jev` adapter is active (`jev.enabled: true`, `jev.mode` shadow or hybrid). Its requests count against `jev.request_budget`, and `significance.max_items` caps how many articles one run scores.

Observe is the only mode. The result is kept in `NewsAnalyzer.significance_report` and the run log prints counts only. Ranking, HTML, push content, AI analysis and notifications are unchanged, and no alert is ever sent from a score.

## Signals

- **Jev Score** over an ordered rubric: routine, noteworthy, major, urgent. A fractional score rounds down. The state sent is the headline, source name and source type only. Rank is not included, so the score reflects the event and not its popularity.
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

`alert_eligible` is always false. A breaking candidate still needs human review before any notification feature may use it.

The display rule is `(-display level, original rank, original position)`, with no level sorting as routine. `SignificanceReport.prioritized` is a separate view. `SignificanceReport.assessments` keeps report order, and every assessment keeps its original rank.

## Storage and cache

With PR #24's `trendradar.ai.jev_decisions`, each scored article that matches a stored hotlist or RSS row (same source name and exact title) is recorded through `StorageManager.get_or_compute_jev_decision`. It uses purpose `significance_scoring`, `newsworthiness` for the level and `route: review_required` when the Noul crossed the threshold. The policy version is `significance-v1+<hash>`, a hash of the questions and review threshold. Changing the headline, source or question policy therefore gives a new key and a new score. Successful scores are reused for `significance.ttl_seconds`. Failed and abstained attempts are recorded and retried. Articles with no stored row are scored but not persisted. Raw news rows are never modified.

Without #24, a run-scoped in-memory ledger gives the same reuse semantics within one process.
