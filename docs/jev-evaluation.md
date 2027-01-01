# Jev headline evaluation

Compare keyword matching, LiteLLM classification and Jev shadow decisions on [56 labelled synthetic headlines](../tests/fixtures/jev/README.md), split evenly between English and Chinese. The default run is offline and needs no keys.

## Run offline

From the repository root in a TrendRadar Python environment, run any of these commands.

```bash
python scripts/jev_benchmark.py
python scripts/jev_benchmark.py --json-out report.json --markdown-out report.md
python scripts/jev_benchmark.py --jev-backend client --compare tests/fixtures/jev/expected_summary.json --fail-on-regression
python -m unittest tests.test_jev_evaluation
```

The keyword baseline uses the production frequency matcher. The LiteLLM arm builds the production classification prompt and passes mocked responses through its parser. Jev simulates one decision per eligible headline. With `--jev-backend client`, the same answers go through the production shadow classifier, question types, and Jev client with a mock transport. Both model paths screen source text. A withheld headline appears in the results without going to a provider.

The offline report labels the evidence as `simulated`. The fixture supplies the error rates, importance accuracy, latency profile and placeholder prices. Differences between models in these runs reflect the seeded simulation. They cannot establish performance gains or authorize rollout. To exercise different answers, use `--seed N`.

## Run a separately authorized live evaluation

A live run sends synthetic titles, sources, interests and the tag taxonomy to two metered services. It keeps the answer key local. Use the bundled fixture only. Install the [optional Jev SDK](jev-decision-client.md) and supply `AI_API_KEY` and `TYPESAFE_API_KEY` through your secret manager. Select a LiteLLM model approved for this benchmark and set `APPROVED_MODEL` to its provider/model ID.

Only after authorization, run the command with a one-time environment flag and an explicit combined request budget.

```bash
TRENDRADAR_JEV_BENCHMARK_LIVE=1 python scripts/jev_benchmark.py \
  --live --model "$APPROVED_MODEL" --request-budget 63 \
  --json-out live.json --markdown-out live.md
```

Both providers are checked before the first request. The current fixture requires a reservation for up to seven LiteLLM batches and 56 Jev requests. A smaller budget stops the run before sending anything. A larger budget leaves these limits unchanged. Each LiteLLM call uses only the selected model, with a 1,024-token output cap and a 20-second timeout. Jev uses `jev-latest` in shadow mode with a 10-second deadline. Calls run sequentially with retries disabled. Screening and the Jev circuit breaker may reduce the number of requests.

The request budget limits attempts. For a dollar limit, configure spending limits with the providers. The live report measures model latency and uses reported LiteLLM token counts when available. It tracks how many calls reported usage. Other token counts are estimates. All cost projections use the placeholder prices in `benchmark.json`. Compare the estimates with actual billing before making a decision.

## Read the reports

Quality metrics use the effective tag. For comparison the benchmark assigns the keyword baseline on model failure or abstention. The production classifier leaves failed batches eligible for a later retry.

- Accuracy includes the explicit no-match label. The report includes relevance precision, recall, F1, false alerts on no-match headlines, per-tag scores and macro F1.
- Top-priority recall measures correct tags among high-priority headlines. Jev newsworthiness is scored separately. A `major` or `urgent` assessment predicts high priority. The report gives precision, recall, false alert rate and coverage. An unscored high-priority item counts as a missed high. The keyword and LiteLLM baselines do not issue importance scores.
- Calibration includes five-bin expected calibration error for predictions with confidence and a relevance Brier score. Pairwise agreement includes Cohen's kappa.
- Request, failure and retry rates describe service attempts. Fallback and abstention rates describe headlines. Costs cover one run, 1,000 items and the daily volume in `projection.items_per_day`. Latency uses nearest-rank p50 and p95. Simulated runs also estimate elapsed time at the configured concurrency.
- The JSON report breaks quality down by language, source, cohort and adversarial group. The adversarial group includes ads and injection attempts. Strata below `min_stratum_size` or `low_confidence_accuracy` are flagged for review.

## Rollout criteria

The following proposed limits come from `thresholds` in [benchmark.json](../tests/fixtures/jev/benchmark.json). They still require calibration on authorized measurements. Even when all live checks pass, the result is only a candidate for operator review. The benchmark never changes production configuration or authorizes alerts.

| Gate | Check | Default |
|---|---|---|
| Hybrid | Maximum drop in macro F1 versus LiteLLM | 0.02 |
| Hybrid | Maximum false alert rate | 0.10 |
| Hybrid | Maximum abstention rate | 0.15 |
| Hybrid | Maximum fallback rate | 0.05 |
| Hybrid | Maximum p95 latency in milliseconds | 3000 |
| Hybrid | Maximum projected daily cost in USD | 5.00 |
| Hybrid | Minimum accuracy in each language | 0.75 |
| Hybrid | Maximum adversarial false alert rate | 0.10 |
| Urgent alert | Minimum top-priority tag recall and newsworthiness recall | 0.95 |
| Urgent alert | Maximum false alert rate for both relevance and newsworthiness | 0.02 |
| Urgent alert | Maximum p95 latency in milliseconds | 2000 |

## Check regressions

The offline tests compare both simulation paths against `tests/fixtures/jev/expected_summary.json`. The summary includes the production parser's handling of invalid JSON. A failed batch must remain distinguishable from a valid empty match. The `--compare` option reports changes in parser behavior, reductions in quality metrics and increases in error rates, latency or costs. Add `--fail-on-regression` for a nonzero exit status on regression.

When intentionally changing the simulation or production prompts, generate the summary again and review the diff before committing it.

```bash
python scripts/jev_benchmark.py --summary-out tests/fixtures/jev/expected_summary.json
```
