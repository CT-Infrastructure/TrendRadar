# Editorial evidence checks

This optional check compares sentences in a successful AI analysis with headlines, RSS summaries and web search excerpts retrieved in the same run. It is off by default. When it is off, reports and notifications stay the same and `AIAnalysisResult.editorial_review` remains `None`.

```yaml
editorial_evidence:
  enabled: true
  jev_advisory: false   # true also asks ctx.jev_client for source-quality flags
  min_support: 0.6      # share of a claim's terms found in one source
  corroboration: 2      # distinct sources required for a high-consequence claim
```

The check reports wording overlap with retrieved text. It does not verify facts. Every result carries `fact_verification: "not_performed"` and a notice that says so. It makes no network requests. Only `jev_advisory` sends source text to the decision client.

## What each claim gets

| Field | Meaning |
| --- | --- |
| `status` | `supported`: at least one source contains `min_support` of the claim's terms, and its numbers, quotes and cited links agree. `unsupported`: no source matches, or the claim adds a number that no source contains. `discrepancy`: a matching source has different numbers, a quoted phrase is missing, or a cited link was not retrieved. `no_sources`: the run retrieved nothing to compare with. |
| `disposition` | `publish`, `revise` or `human_review`. Any claim that is not `supported` needs revision. It needs human review when it is high-consequence. |
| `high_consequence` | Set by a fixed English and Chinese term list (deaths, arrests, bankruptcy, recalls, acquisitions, disasters and similar), a successful significance level of `major` or `urgent` or a significance review request (#8), or an applied advisory flag. A supported high-consequence claim still needs `corroboration` distinct source names. Otherwise it goes to human review. |
| `reasons` | Machine codes such as `quote_not_in_source`, `number_differs_from_source`, `drops_source_hedge` (the source says "reportedly" or 据传 and the summary does not), `only_flagged_sources` and `high_consequence_needs_corroboration`. |
| `sources` | Up to three matching sources with the run reference, source name, safe http(s) URL and coverage. |

The review takes the most severe claim disposition. Sentences exceeding `max_claim_chars` and claims beyond `max_claims` are counted in `truncated_claims` and labelled as unverified. A review with unchecked claims is never `publish`. If the check raises an error, the review is `human_review` with error `evidence_check_error`.

Words are matched case-insensitively without stop words. Chinese text uses character bigrams. Paraphrase, negation and claims synthesized across many headlines can appear unsupported. A trend summary often has `revise` claims, which show where a reader should look. Outlook and recommendation sentences are checked like any other sentence.

Short claims containing numbers or high-consequence terms also receive a check. For example, “10 dead” and “死亡10人” both require corroboration. Each supporting source must contain all the claim's figures and quotations. A citation must point to a supporting source. An unrelated article retrieved in the same run cannot support a citation. The corroboration count excludes unnamed sources, search provider names used as placeholders, duplicate publisher names and repeat links to one article.

## Public summary

When the check is on, it rewrites the AI analysis sections before anything renders them. The HTML report and every notification channel render the same result, so each one shows the same public text.

| `public` | When | What readers see |
| --- | --- | --- |
| `show` | `disposition` is `publish` | The sentence, byte for byte |
| `withhold` | A deterministic evidence failure: status `unsupported`, `discrepancy` or `no_sources`, a dropped source hedge, or a term-list high-consequence claim without enough corroboration | `[Withheld pending editorial review]` |
| `label` | Review is required only because of a probabilistic signal (a #8 significance level or review request, or an applied Jev flag) | `[Unverified, under review] ` followed by the sentence |

A probabilistic classification alone never withholds a sentence, so a legitimate but unpopular or controversial story stays visible with a label. Sentences beyond `max_claims`, and every sentence when the check fails, are labelled as unverified. When `ai_analysis.language` is Chinese, the placeholders are `［待编辑复核，暂不发布］` and `［未经核实，复核中］`. List markers, separators and supported sentences are unchanged. When the feature is off, nothing is rewritten.

No public output contains the wording of a withheld claim: the summary, the review block, the embedded JSON and notifications all omit it. The public review block still shows each withheld claim's section, status, reasons and source links. The original wording stays only in the in-memory `result.editorial_review` object. A local reviewer can read it explicitly with `review.to_dict(include_withheld_text=True)` or `render_editorial_review_html(review, reviewer_view=True)`. Nothing in the normal pipeline requests either.

## Advisory source flags

With `jev_advisory: true`, only the sources that some claim relies on are sent, up to `max_jev_sources`. The client's shared run budget also applies. Each request asks three fixed questions. Source text appears only in the state under `untrusted_news_item`, never in the instructions.

- `quality`: reporting, advertorial, clickbait or unclear (abstains)
- `sourcing`: attributed, weak, none or unclear (abstains)
- `unverified_high_impact`: a probability

In `hybrid` mode a successful answer above `flag_confidence` (or `high_impact_probability`) adds a flag. A flag can only escalate a claim. A claim whose every matching source is flagged as advertorial, clickbait or weakly sourced needs revision. An unverified high-impact flag makes the claim high-consequence. In `shadow` mode the flags appear with `applied: false` and change nothing. Failures and abstentions add no flags. No flag removes a source, changes ranking or relevance, or adds support.

## Reports

The HTML report adds an "Editorial evidence check" block inside the AI analysis section. It lists every claim that needs revision or review, how the summary shows it, its reasons and links to its matching sources. A labelled claim is quoted, since its text is already in the summary. A withheld claim shows `(wording withheld; section …)` instead. The public review, from `to_dict()` with withheld claims as `text: null, text_withheld: true`, is embedded as JSON in `<script type="application/json" class="editorial-review-metadata">`. Notification channels send the gated summary without the review block.

## Integration points

- `sources_from_report(stats, rss_stats, settings, isolate=..., significance=..., search_stats=...)` accepts a callable that returns isolated text, or `None` to quarantine a source. The callable receives the original title and summary lines. Web search results use the snippet if the summary is empty. Quarantined sources are counted and excluded. The application passes `source_trust_isolation(settings)`, which uses `screen_source` without making additional decision requests.
- Only when Jev is enabled in `hybrid` mode, `significance_index(report)` reads `NewsAnalyzer.significance_report` (schema `significance-assessment/1`) and matches each assessment by source type, source name and original title. Only successful assessments count. A `major` or `urgent` level, or `needs_review`, makes a matching claim high-consequence. When no matching record is `corroborated`, the claim also gets `significance_uncorroborated`. Failed, abstained or skipped scores, a missing report and malformed records have no effect. The corroboration rule above still applies.
