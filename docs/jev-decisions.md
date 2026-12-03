# Jev article decisions

`StorageManager.get_or_compute_jev_decision(key, classify)` resolves one article at a time. Construct the key with `JevDecisionKey.for_article` from the stored article's date, source type, platform/feed ID and numeric item ID. Pass the exact headline and content evaluated, the interests filename and hash, tag version, model name and revision, policy version and decision purpose. The key stores a SHA-256 fingerprint of the two text fields. The ledger stores the fingerprint and version metadata.

The classifier returns a `JevDecision`. It may supply a relevance probability, existing tag ID, category confidence, newsworthiness level and route recommendation. Feature code validates the tag against the active interest set and applies its own thresholds and routing policy. For a non-successful adapter response, pass its status to `JevDecision.from_adapter_failure(result.status)`.

| Status | Meaning | Cache behavior |
| --- | --- | --- |
| `success` | The classifier returned a typed decision. | Reuse until expiry. |
| `unmatched` | Classification completed with no selected tag. | Reuse until expiry. |
| `abstain` | The model explicitly declined to decide. | Retry on the next request. |
| `failed` | The request or response failed. The row records a machine error code. | Retry on the next request. |

The default TTL is 86,400 seconds. Pass `ttl_seconds=0` to record an attempt and disable reuse. A cache hit requires the latest attempt for the exact key to be reusable and within both its stored TTL and the caller's current TTL. Changing the evaluated text, source, interest context, model, policy or purpose gives a new key. Concurrent lookups of an identical key on one manager share an in-flight call. Separate processes can record independent attempts.

Read attempts newest first with `StorageManager.get_jev_decision_history(key)`. Expiry controls cache reads. Attempts remain in `jev_decisions` until the daily database reaches the existing storage retention limit. Opening a news database creates the table and its indexes. The table holds both hotlist and RSS decisions, along with their original source types. Remote writes use the existing per-day object and batch upload. Local pulls use `output/news/YYYY-MM-DD.db`.

Existing AI-filter rows continue to supply graded relevance scores, analyzed IDs, reports and notifications. Rolling back the application leaves the additive Jev table available for audit.
