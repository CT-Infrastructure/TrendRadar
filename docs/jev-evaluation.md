# Jev shadow evaluation and cost/latency benchmark

This benchmark compares three ways of tagging headlines on one labelled English/Chinese fixture:

- `keyword`: the existing frequency-word matcher (`trendradar/core/frequency.py`).
- `litellm`: the existing AI filter prompt and parser (`AIFilter.classify_batch`), with a mocked chat client in place of LiteLLM.
- `jev`: one shadow decision per headline from a mocked decision client.

It runs offline. It needs no API key and sends no request.

## What the numbers mean

Everything model-dependent is simulated. That covers answers, abstentions, failures, token counts, latency and price. The simulation is seeded, and its inputs live in `tests/fixtures/jev/benchmark.json`. The simulated accuracy rates are the same for LiteLLM and Jev by default. Differences between those arms are seed noise, so they say nothing about either service. Every report is labelled `evidence: simulated`, and the go/no-go gate always returns `no-go` and `rollout_authorized: false` for simulated evidence.

The harness does measure real things:

- The behaviour of the keyword baseline on the fixture.
- The real LiteLLM classification prompt size (token counts are estimated from the actual prompt text).
- How the existing parser handles each simulated response. For example, it shows that an invalid JSON reply is counted as a successful batch with no matches (`silent_failure_rate`), the issue #5 asks to fix.

## Run it

```bash
python scripts/jev_benchmark.py                       # Markdown report on stdout
python scripts/jev_benchmark.py --json-out report.json --markdown-out report.md
python scripts/jev_benchmark.py --compare tests/fixtures/jev/expected_summary.json --fail-on-regression
python -m unittest tests.test_jev_evaluation
```

Options:

- `--seed N` overrides the fixture seed. The keyword arm does not depend on it.
- `--jev-backend client` sends the same simulated answers through `trendradar.ai.jev_client.JevClient` with an in-process mock transport. This exercises its parsing, abstain label and unknown-label rejection. It requires the Jev client from #3. The test suite checks that both backends produce identical decisions.
- `--live` is refused. A live run sends metered traffic and needs operator authorization, a budget, the merged client (#3) and the shadow classifier (#5).

Outputs are byte-for-byte reproducible for a given fixture and seed. They contain no timestamps, and no assertion depends on the wall clock.

## Metrics

Quality metrics use the effective decision. In shadow mode, a Jev abstention or failure leaves the keyword baseline decision in place. The same applies when a LiteLLM batch fails.

- `accuracy`: the exact tag, with "no match" counted as a label.
- `relevance` precision, recall and F1, and `false_alert_rate` (a tag on a no-match headline).
- Per-tag precision, recall and F1, and `macro_f1` over tags that appear in the fixture.
- `top_priority_recall`: correct tags on `priority: high` headlines.
- Calibration: a five-bin ECE over model-answered items and the relevance Brier score.
- `abstain_rate`, `fallback_rate` and `silent_failure_rate`.
- Pairwise agreement and Cohen's kappa between arms.

Cost and latency are estimates, labelled `estimate: true`. They comprise requests per item, tokens per item, nearest-rank p50/p95 per-item latency, run makespan under the configured concurrency, cost per 1,000 items and projected daily cost at `projection.items_per_day`. Tokens are estimated as one per CJK character plus one per four other characters. Prices are placeholders.

Each metric is also reported by language, source, cohort and adversarial group (`ad` and `injection`). Strata smaller than `min_stratum_size` are flagged `insufficient_sample`. Strata below `low_confidence_accuracy` are flagged `low_accuracy`. These flags mark unsupported or low-confidence regions.

## Thresholds and go/no-go

`thresholds` in `benchmark.json` sets the hybrid and urgent-alert gates:

| Gate | Check | Default |
|---|---|---|
| hybrid | Jev macro F1 no worse than LiteLLM minus | 0.02 |
| hybrid | false alert rate at most | 0.10 |
| hybrid | abstain rate at most | 0.15 |
| hybrid | fallback rate at most | 0.05 |
| hybrid | p95 latency at most (ms) | 3000 |
| hybrid | projected daily cost at most (USD) | 5.00 |
| hybrid | accuracy per language at least | 0.75 |
| hybrid | adversarial false alert rate at most | 0.10 |
| urgent alert | top-priority recall at least | 0.95 |
| urgent alert | false alert rate at most | 0.02 |
| urgent alert | p95 latency at most (ms) | 2000 |

These defaults are proposals. They are not yet backed by measurements, and an operator must confirm them after an authorized live run. With live evidence, a gate whose checks all pass is only a `go-candidate` that still needs operator sign-off.

## Regressions

`tests/fixtures/jev/expected_summary.json` is the golden summary. The unit test fails if any metric changes. The report records how the existing parser treats an invalid JSON reply (`litellm_invalid_json_handling`). Today the answer is `zero_match`. Issue #5 changes it to `failure`, which `expected_summary.failure.json` covers. The test picks the golden that matches the checkout, and a second test emulates the #5 behaviour so that both goldens stay checked. `--compare` also flags a change in this semantics, because the LiteLLM numbers are then not comparable like-for-like. `--compare` lists metrics that got worse: accuracy, F1 or recall down, or rates, latency, tokens or cost up. If you change the fixture or the harness on purpose, review the diff and regenerate the summary:

```bash
python scripts/jev_benchmark.py --summary-out tests/fixtures/jev/expected_summary.json
```

## Fixture

See `tests/fixtures/jev/README.md`. All headlines are synthetic and use fictitious names.
