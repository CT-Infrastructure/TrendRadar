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
- With a proxy (`rss.use_proxy`, otherwise `HTTP(S)_PROXY` honoring `NO_PROXY`, as before) the
  hostname is sent to the proxy, which then owns DNS resolution and egress policy. Only
  `http://` and `https://` proxies are supported.
- Without a header charset, XML `encoding` and HTML `<meta charset>` declarations are honored.
- The Jina reader endpoint is fixed, never follows redirects, and is the only party that receives
  the Jina API key.

## Retention

Screening records keep a SHA-256 fingerprint, the reason, and a source reference without query or
fragment. Crawled titles and summaries stay in the existing news storage. Article text fetched
through the MCP reader is not retained, so a quarantined article can be reviewed only by its
fingerprint and source reference. A forensic retention store needs an owner decision.
