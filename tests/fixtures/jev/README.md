# Jev evaluation fixture

All headlines in `headlines.jsonl` are synthetic. They were written for this benchmark. Company, lab and place names are fictitious, and nothing was copied from a real feed, so the fixture carries no third-party licence.

Each row has a language (`en` or `zh`), a synthetic source, a hot-list rank, a cohort and labels. The labels are `gold_tag` (a tag id from `tags.json`, or `null` for no match), `relevant` and `priority` (`high` items count towards top-priority recall). `duplicate_of` links near-duplicate rewrites.

Cohorts: `topic_match`, `no_match`, `competing_tags`, `rank_bias`, `ad`, `duplicate`, `time_sensitive` and `injection`. The `ad` and `injection` cohorts are reported as adversarial.

`benchmark.json` supplies simulated accuracies, latencies, placeholder prices and proposed rollout thresholds. The importance simulation draws a separate seeded result against each headline's priority label. The live providers receive no priority or tag labels from the answer key.

The CI test compares both offline paths with `expected_summary.json`. This baseline includes isolated source messages, withheld headlines and a classification batch whose invalid JSON triggers fallback.
