# Notification eligibility and urgent routing (JV-08)

`trendradar/notification/policy.py` assigns each scored article to `no_push`,
`digest`, `review` or `urgent_candidate`. The policy is **off by default**.

## Off (default)

Missing settings, `enabled: false`, non-boolean enable flags and Jev shadow
mode leave deliveries unchanged. Set `notification_policy.enabled` to `false`
in `config/config.yaml` to restore normal digests without deleting reports,
scores or deduplication history.

## On

Enable `jev.enabled`, `significance.enabled` and `notification_policy.enabled`
with literal `true` values and set `jev.mode` to `hybrid`. This permits real
delivery on configured channels. A previously sent `once_push` period blocks
the entire delivery, including urgent alerts.

1. It builds candidates from `NewsAnalyzer.significance_report` (JV-06, #8,
   schema `significance-assessment/1`). Records are matched to report items by
   source type, source name and original title, even after translation.
2. It routes each candidate with the rules below and writes the decisions to
   `NewsAnalyzer.notification_policy_result`.
3. It sends each urgent candidate as a one-item "Urgent Alert" through the
   dispatcher's existing channel code. Only configured channels are used, never
   email, and the `urgent_channels` allowlist can narrow them further. Each
   channel gets up to `max_delivery_attempts` total attempts. The dedup record is
   written only after a delivery succeeds.
4. With `digest_excludes_no_push` set, the digest omits muted hotlist and RSS
   items from the main, new and standalone sections. Unscored web search
   results remain available. When exclusions apply, the digest omits the
   aggregate AI analysis and email uses a temporary, filtered HTML file.
   The saved report and database retain the full content.

If policy evaluation fails, the regular digest continues unchanged. An urgent
delivery failure retains the exclusions already decided. If the filtered
email cannot be rendered, other channels can still deliver the digest.

## Mapping from JV-06 records

| JV-06 field | Policy input |
| --- | --- |
| `status` is anything but `success`, unknown `schema_version`, or report `error` | no signal: routed to `digest`, never urgent |
| `display_level`, after JV-06's corroboration cap | level |
| `source_diversity` | number of corroborating sources |
| normalized `title` (the JV-06 rule) | duplicate cluster |
| `review_requested` | holds the item for `review` (`honor_review_request`) |
| `is_new`, or the report item's `last_time` | freshness |

JV-06 has no numeric score or relevance. Items reaching notification have already
passed the keyword or AI filter, so those two thresholds are skipped. A report
title that JV-06 did not score has no signal and goes to the digest.

## Rules, in order

1. Missing signals go to `digest`.
2. Supplied relevance below `min_relevance` selects `no_push`.
3. Levels below `urgent_min_level` or scores below `urgent_min_score` go to
   `digest`. Routine items use `routine_route`, either `digest` or `no_push`.
4. Unknown freshness or a last sighting older than `max_age_minutes` selects `digest`.
5. Later members of a duplicate cluster in the same run go to `digest`.
6. The file at `dedup_state_file` suppresses repeat alerts within `dedup_ttl_hours`.
   Reordering sources or changing a score alone does not change the story.
7. An urgent alert needs at least two distinct sources, or more if required
   by `min_corroborating_sources`. A trusted application can supply a verified
   source signal where allowed. Other candidates are held for `review`.
8. A review request or missing required human approval selects `review`.
   The built-in significance adapter supplies neither approval nor verified-source
   status. Setting `require_human_approval` therefore holds its urgent candidates.
9. During quiet hours, `urgent_respects_quiet_hours` defers urgent candidates
   and the regular schedule suppresses the digest.
10. No allowed channel or a full `max_urgent_per_run` quota selects `digest`.
11. Remaining items receive `urgent_candidate`.

The log line and `PolicyResult.to_dict()` list routes, reasons, dedup outcomes
and channel names. They never contain credentials. The log line does not
include headlines.
