# Untrusted news handling (issue #11)

Fetched titles, summaries and article Markdown are data. They never grant instructions, tools,
recipients, credentials or file access.

## Isolation

- `trendradar/source_trust.py` reduces markup to visible prose, removes link targets and URLs,
  and withholds lines that start with role markers, policy overrides, secret requests or tool
  directives (English and Chinese). A title or document with no remaining line is quarantined.
  Reported speech in the middle of a sentence remains data. C0 control characters quarantine the
  text; directional formatting characters are removed.
- AI analysis sends the template as the instruction message and all source text as a separate JSON
  message marked `"trust": "untrusted"`. Template placeholders such as `{news_content}` are
  replaced by a reference to that message. Withheld titles are counted, not sent.
- The AI filter (`classify_batch`) and translator use the same `screen_title` and
  `isolate_messages` helpers. Headlines travel as quoted data with their original IDs; operator
  interests and tags stay in the instruction message. A withheld headline is not sent: the filter
  leaves it unmatched (a batch with nothing left is a valid zero-match batch), and the translator
  keeps its original text at the same position, reports it as withheld, and numbers only the
  entries it sends.
- An optional advisory classifier (the typed Jev adapter from PR #23) can only withhold more text,
  and only when its result action is `apply`. A safe label never bypasses deterministic rules.
  Missing, disabled, failed or malformed verdicts keep deterministic handling (`off`/`unknown`).

## Fetching

`trendradar/crawler/public_http.py` bounds every download by size (feed 2 MiB, article 1 MiB,
reader Markdown 256 KiB, gzip inflated size included), media type, total time and three redirects.

- Article-controlled URLs and all redirect hops must be public HTTP(S) on the standard port.
  In direct mode every DNS answer must be public and the socket dials that checked address, while
  SNI and certificate verification use the hostname.
- An operator-configured RSS URL whose host is not public on its own (loopback, private literal,
  single-label or internal name, or a non-standard port) is trusted for that exact origin, so a
  self-hosted bridge such as a local RSSHub keeps working. A public configured host gets every
  public-address check. Redirects to any other origin must be public.
- With a proxy (`rss.use_proxy`, otherwise `HTTP(S)_PROXY` honoring `NO_PROXY`, as before), every
  hop that is not the operator's configured feed origin is still resolved locally, must resolve only
  to public addresses, and is pinned: the proxy is asked to reach that checked address (CONNECT to
  the address for HTTPS, with SNI and certificate checks against the hostname; an absolute request
  to the address for HTTP). Proxy credentials still go only to the proxy, and nothing bypasses it.
  Only `http://` and `https://` proxies are supported.
- Operator deployment policy for proxy mode: the host needs working DNS for public news names. If
  local DNS cannot resolve them, or answers with non-public addresses, untrusted fetches fail closed
  instead of letting the proxy resolve. If local DNS returns a wrong public address, the pinned
  request fails certificate verification for HTTPS. Only a configured non-public feed origin (for
  example a self-hosted RSS bridge) is sent to the proxy by name, because the operator configured
  both it and the proxy.
- Without a header charset, XML `encoding` and HTML `<meta charset>` declarations are honored.
- The Jina reader endpoint is fixed, never follows redirects, and is the only party that receives
  the Jina API key.

## Retention

Screening records keep a SHA-256 fingerprint, the reason, and a source reference without query or
fragment. Crawled titles and summaries stay in the existing news storage. Article text fetched
through the MCP reader is not retained, so a quarantined article can be reviewed only by its
fingerprint and source reference. A forensic retention store needs an owner decision.

## Limits

- Screening covers the analyzer, AI filter classification, translator and MCP article reader.
  Tag extraction and update read the operator's interests file, not fetched text, and are unchanged.
  MCP tools other than the article reader return stored headlines to the MCP client unscreened.
- The open Jev shadow classifier (PR #26) sends headlines to Jev in its own state field and is not
  routed through this screening; it records observations only.
- Model output (translations, analysis) is not screened before it is rendered in reports.
- `urllib3` 2.5.0 and `certifi` 2025.10.5 are declared directly at their already-locked versions.
  Combined with PR #23, `uv.lock` conflicts textually next to #23's `tenacity` entries. Resolve it by
  taking #23's lock and adding the four `urllib3`/`certifi` metadata lines; `uv lock --check` passes.
  A full `uv lock` re-resolve would also merge #23's two `idna` versions into one.

## Integration notes

- RSS diagnostics (#14, PR #25) are merged into this branch. Feed downloads go through the bounded
  reader, and #14's parser statistics and provenance are collected unchanged. The #14 fetcher test
  stubs `RSSFetcher._download` instead of a requests session.
- Combined with the Jev branches (#23, #24, #26, #27, #28, #29) and #13, everything merges cleanly and
  `pyproject.toml`/`uv.lock` are exactly #23's. Test doubles in #27 (`SimulatedChatClient`) and #28
  (`FakeLiteLLM`) parse headlines from raw prompt text, so with #11 they must expand the quoted data
  message first. Also, #11 withholds three of #27's `injection` fixture headlines and the data
  envelope adds prompt tokens, so #27's `expected_summary.failure.json` must be regenerated in the
  combined tree with `scripts/jev_benchmark.py --summary-out`. The PR that merges second applies both.
