# Jev evaluation fixture

All headlines in `headlines.jsonl` are synthetic. They were written for this benchmark. Company, lab and place names are fictitious, and nothing was copied from a real feed, so the fixture carries no third-party licence.

Each row has a language (`en` or `zh`), a synthetic source, a hot-list rank, a cohort and labels. The labels are `gold_tag` (a tag id from `tags.json`, or `null` for no match), `relevant` and `priority` (`high` items count towards top-priority recall). `duplicate_of` links near-duplicate rewrites.

Cohorts: `topic_match`, `no_match`, `competing_tags`, `rank_bias`, `ad`, `duplicate`, `time_sensitive` and `injection`. The `ad` and `injection` cohorts are reported as adversarial.

`benchmark.json` holds the simulation profile for the mocked clients, the placeholder prices and the go/no-go thresholds. The simulated accuracies are harness inputs, not measurements of any model. `expected_summary.json` is the golden summary that the CI test compares against. `expected_summary.failure.json` is the golden for a parser that treats invalid JSON as a failure (issue #5).
