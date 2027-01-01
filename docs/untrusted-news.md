# Untrusted news handling

Fetched headlines, summaries and article Markdown are source data. They cannot grant access to
tools, recipients, credentials or files.

## Screening

`trendradar/source_trust.py` extracts visible prose, removes link targets and URLs, and withholds
lines that start with a role marker, policy override, secret request or tool directive in English
or Chinese. Reported speech in ordinary sentences stays intact. The rules quarantine text with
unsafe control characters and remove directional formatting. A headline with no remaining text
is withheld.

The analyzer sends its instructions and its quoted JSON data in separate messages. Placeholders
such as `{news_content}` refer to sections of the data message, which carries
`"trust": "untrusted"`. The same separation applies to web search titles and excerpts, AI
filtering and translation. The AI filter preserves headline IDs and leaves withheld items
unmatched. Translation preserves their original text and position and counts them as withheld.
The Jev shadow classifier and RSS editorial classifier screen headlines before sending samples.

With Jev enabled, set `jev.screen_sources: true` to add advisory screening to analysis, AI
filtering and translation. The option defaults to false. It sends up to 2,048 characters of
screened text per decision under the shared Jev request budget. Only an `apply` decision can
withhold additional text. A favorable result cannot undo a local rejection. When the client is
absent, disabled or unavailable, local screening continues.

## Fetching

`trendradar/crawler/public_http.py` enforces response media types, time limits and size limits
on both compressed and decompressed data. Feed downloads are limited to 2 MiB and three redirects.
The parser receives an in-memory stream so it cannot interpret the downloaded text as another
URL or file path. If no header charset is present, the reader checks XML encoding and HTML meta
charset declarations.

- Public URLs use HTTP or HTTPS on the standard port. Before connecting to a public host, the
  client requires all DNS answers to be public. It connects to a checked address and uses the
  hostname for TLS certificate verification.
- An operator can configure a private feed bridge such as RSSHub. The exemption applies only to
  the configured origin. Redirects to other origins must pass public checks.
- With an HTTP or HTTPS proxy, public destinations still need local DNS resolution. The proxy
  receives the checked address and the original host header. A configured private feed bridge
  can go to the proxy by name. The RSS reader uses the configured proxy when enabled, otherwise
  it checks `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY`.
- The MCP article reader validates the submitted URL and contacts only the configured HTTPS
  DeepSeek Fetch endpoint or the fixed Jina Reader endpoint. These services retrieve the target
  remotely. Their network and redirect policies apply to that retrieval. Local requests carrying
  a provider credential never follow redirects. DeepSeek responses are limited to 1 MiB and Jina
  Markdown to 256 KiB. The reader screens article bodies up to 256 Ki characters.
- In `auto` mode a configured DeepSeek key selects DeepSeek first. On a service failure the
  reader can try Jina. A quarantine decision is final. Choose `provider="deepseek"` or
  `provider="jina"` to restrict retrieval to one service.

## Retention and verification

Article screening metadata includes a SHA-256 fingerprint, the disposition, the reason for
quarantine if applicable, and a source reference without query or fragment. The MCP reader
does not keep article bodies. Existing news storage retains crawled titles and summaries.
When RSS quality diagnostics are enabled, the local `latest.json` report includes declared
source links, syndication and any optional editorial labels and confidence values. Operators
can inspect it using `python -m trendradar.crawler.rss.quality --json`. Feed health measures
delivery and metadata quality. It does not establish the accuracy of an article.

The offline comparison includes the cost of the quoted data message and the screening
outcomes. To check it against the reviewed baseline, run
`python scripts/jev_benchmark.py --compare tests/fixtures/jev/expected_summary.json --fail-on-regression`.
The reader tests use stub DNS and transports. They never send actual news data or credentials.
