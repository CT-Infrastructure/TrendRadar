# Notification eligibility and urgent routing (JV-08)

`trendradar/notification/policy.py` gives each reported article one route:
`no_push`, `digest`, `review` or `urgent_candidate`. It is configured in the
`notification_policy` section of `config/config.yaml` and is **off by default**.

## Off (default)

`NewsAnalyzer._send_notification_if_needed` only reads the policy config. Report data,
the schedule checks and the `dispatch_all` call are exactly as before. The tests
compare what every channel receives, byte for byte, with the policy key missing,
set to `enabled: false` or set to a non-boolean value. Only a literal `true`
enables the policy.

## On

When content is ready to push, `_apply_notification_policy` runs before the
schedule checks:

1. It builds candidates from `NewsAnalyzer.significance_report` (JV-06, #8,
   schema `significance-assessment/1`). Records are matched to report items by
   source type, source name and title.
2. It routes each candidate with the rules below and writes the decisions to
   `NewsAnalyzer.notification_policy_result`.
3. It sends each urgent candidate as a one-item "Urgent Alert" through the
   dispatcher's existing channel code. Only configured channels are used, never
   email, and the `urgent_channels` allowlist can narrow them further. Each
   channel is retried up to `max_delivery_attempts` times. The dedup record is
   written only after a delivery succeeds.
4. With `digest_excludes_no_push` set, `no_push` items are removed from every pushed
   digest section: hotlist stats, hotlist new titles (matched by source and title),
   RSS stats, RSS new items and the standalone region. The HTML report and storage
   are produced from the unpruned data and keep every item. The email channel sends
   the HTML report file, so muted items still appear in email. The regular digest then
   continues through the unchanged schedule checks and `dispatch_all`.

If the policy itself fails, the digest is sent unchanged and no urgent alert is
sent.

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

1. No signal: `digest`.
2. Relevance given and below `min_relevance`: `no_push`.
3. Below `urgent_min_level` (or below `urgent_min_score`, if a score is given):
   `digest`. Routine items go to `routine_route`, which is `digest` or `no_push`.
4. Freshness unknown, or last seen more than `max_age_minutes` ago: `digest`.
5. A later member of a duplicate cluster in the same run: `digest`.
6. Already alerted and unchanged within `dedup_ttl_hours`: `digest`. The state is
   kept in `dedup_state_file`.
7. Fewer than `min_corroborating_sources` sources, with no accepted verified
   source: `review`.
8. Review requested, or `require_human_approval` set without approval: `review`.
9. Quiet period (`schedule.push` is false) and `urgent_respects_quiet_hours`:
   `digest`.
10. No allowed channel, or `max_urgent_per_run` reached: `digest`.
11. Otherwise: `urgent_candidate`.

The log line and `PolicyResult.to_dict()` list routes, reasons, dedup outcomes
and channel names. They never contain credentials. The log line does not
include headlines.
