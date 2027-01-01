"""Bounded reader policy with stub DNS and transports only. No socket is ever opened."""

from contextlib import contextmanager
import gzip
import json
import unittest
from unittest.mock import patch

from urllib3 import HTTPHeaderDict

from trendradar.crawler.public_http import (
    ARTICLE_TYPES, FEED_TYPES, FetchError, PublicNewsReader, _is_public, public_url, source_reference,
)

# Stub answer for reserved example names. It is never dialed: the opener below is a stub.
PUBLIC_ADDR = "93.184.215.14"


class FakeResponse:
    def __init__(self, status=200, headers=None, body=b""):
        self.status = status
        self.headers = HTTPHeaderDict(headers or {})
        self._body = body

    def read1(self, amt, decode_content=False):
        chunk, self._body = self._body[:amt], self._body[amt:]
        return chunk

    def close(self):
        pass


class Stub:
    def __init__(self, responses, answers=None):
        self.responses = list(responses)
        self.answers = answers or {}
        self.resolved = []
        self.opened = []

    def resolve(self, host, port, timeout):
        self.resolved.append((host, port))
        return self.answers.get(host, [PUBLIC_ADDR])

    @contextmanager
    def open(self, url, address, **kwargs):
        self.opened.append((url, address, kwargs))
        yield self.responses.pop(0)

    def reader(self, proxy=None):
        return PublicNewsReader(resolver=self.resolve, opener=self.open, proxy=proxy)


def fetch(reader, url, **kwargs):
    kwargs.setdefault("media_types", ARTICLE_TYPES)
    kwargs.setdefault("limit", 1024)
    kwargs.setdefault("timeout", 5)
    return reader.fetch(url, **kwargs)


class UrlPolicyTests(unittest.TestCase):
    def test_public_urls_are_canonical(self):
        self.assertEqual(public_url("HTTPS://Example.COM/a b?q=1#frag".replace(" ", "%20")),
                         "https://example.com/a%20b?q=1")
        self.assertEqual(public_url("https://例子.example/新闻"), "https://xn--fsqu00a.example/%E6%96%B0%E9%97%BB")
        self.assertEqual(source_reference("https://example.com/a?sig=inert#x"), "https://example.com/a")
        self.assertIsNone(source_reference("http://127.0.0.1/"))

    def test_non_public_or_ambiguous_urls_are_rejected(self):
        for url in ("http://localhost/", "http://127.0.0.1/", "http://10.0.0.1/", "http://169.254.169.254/",
                    "http://[::1]/", "http://[fe80::1]/", "http://100.64.0.1/", "http://2130706433/",
                    "http://127.1/", "http://user:pw@example.com/", "https://example.com:8443/",
                    "ftp://example.com/", "http://intranet/", "http://example.test/", "http://example.local/",
                    "http://exa mple.com/", "http://example.com\\@evil.example/", "http://example.com:99999/",
                    "", None, "https://" + "a" * 5000 + ".example/"):
            with self.subTest(url=url):
                with self.assertRaises(FetchError):
                    public_url(url)

    def test_address_classification(self):
        self.assertTrue(_is_public(PUBLIC_ADDR))
        self.assertTrue(_is_public("64:ff9b::5db8:d70e"))  # DNS64 form of a public IPv4 address
        for address in ("64:ff9b::7f00:1", "64:ff9b::a00:1", "::ffff:127.0.0.1", "2002:7f00:1::1",
                        "192.0.2.1", "fc00::1", "224.0.0.1", "0.0.0.0"):
            with self.subTest(address=address):
                self.assertFalse(_is_public(address))


class ReaderTests(unittest.TestCase):
    def test_ordinary_document_is_read_through_the_checked_address(self):
        stub = Stub([FakeResponse(headers={"Content-Type": "text/html; charset=gb2312"},
                                  body="中文新闻".encode("gb2312"))])
        doc = fetch(stub.reader(), "https://news.example.com/a")
        self.assertEqual(doc.text(), "中文新闻")
        self.assertEqual(stub.opened[0][1], PUBLIC_ADDR)
        self.assertEqual(stub.resolved, [("news.example.com", 443)])

    def test_private_or_mixed_dns_answers_are_refused_before_connecting(self):
        for answers in (["10.0.0.5"], [PUBLIC_ADDR, "127.0.0.1"], [], ["169.254.169.254"]):
            with self.subTest(answers=answers):
                stub = Stub([], {"news.example.com": answers})
                with self.assertRaises(FetchError):
                    fetch(stub.reader(), "https://news.example.com/a")
                self.assertEqual(stub.opened, [])

    def test_redirects_are_revalidated_each_hop(self):
        stub = Stub([FakeResponse(302, {"Location": "/b"}),
                     FakeResponse(200, {"Content-Type": "text/plain"}, b"ok")])
        self.assertEqual(fetch(stub.reader(), "https://example.com/a").url, "https://example.com/b")
        for location in ("http://169.254.169.254/", "http://127.0.0.1/", "http://example.com/plain",
                         "https://example.com:8443/", "ftp://example.com/"):
            with self.subTest(location=location):
                stub = Stub([FakeResponse(301, {"Location": location})])
                with self.assertRaises(FetchError):
                    fetch(stub.reader(), "https://example.com/a")
                self.assertEqual(len(stub.opened), 1)
        stub = Stub([FakeResponse(302, {"Location": "/x"})] * 4)
        with self.assertRaises(FetchError):
            fetch(stub.reader(), "https://example.com/a")
        self.assertEqual(len(stub.opened), 4)

    def test_credentialed_requests_cannot_follow_redirects(self):
        for headers in ({"Authorization": "Bearer inert"}, {"authorization": "x"}, {"Cookie": "x"}):
            with self.subTest(headers=headers):
                with self.assertRaises(ValueError):
                    fetch(Stub([]).reader(), "https://example.com/", headers=headers)
        stub = Stub([FakeResponse(302, {"Location": "https://example.org/"})])
        with self.assertRaises(FetchError):
            fetch(stub.reader(), "https://example.com/", headers={"Authorization": "x"}, redirects=0)

    def test_size_type_and_encoding_limits(self):
        cases = (
            FakeResponse(headers={"Content-Type": "text/html", "Content-Length": "4096"}),
            FakeResponse(headers={"Content-Type": "text/html"}, body=b"x" * 2048),
            FakeResponse(headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
                         body=gzip.compress(b"\0" * 100_000)),
            FakeResponse(headers={"Content-Type": "text/html", "Content-Encoding": "br"}, body=b"x"),
            FakeResponse(headers={"Content-Type": "application/pdf"}, body=b"x"),
            FakeResponse(headers={"Content-Type": "text/html", "Content-Encoding": "gzip"}, body=b"\x1f\x8b junk"),
        )
        for response in cases:
            with self.subTest(headers=dict(response.headers)):
                with self.assertRaises(FetchError):
                    fetch(Stub([response]).reader(), "https://example.com/")
        ok = FakeResponse(headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
                          body=gzip.compress("<p>正常</p>".encode()))
        self.assertEqual(fetch(Stub([ok]).reader(), "https://example.com/").text(), "<p>正常</p>")

    def test_errors_never_echo_urls_or_bodies(self):
        stub = Stub([FakeResponse(503, {"Content-Type": "text/html"}, b"INERT-BODY")])
        with self.assertRaises(FetchError) as caught:
            fetch(stub.reader(), "https://example.com/a?token=inert")
        self.assertTrue(caught.exception.retry)
        self.assertNotIn("inert", str(caught.exception).lower())
        stub = Stub([FakeResponse(429, {"Retry-After": "5"})])
        with self.assertRaises(FetchError) as caught:
            fetch(stub.reader(), "https://example.com/")
        self.assertEqual((caught.exception.code, caught.exception.retry), ("RATE_LIMITED", False))


class CharsetTests(unittest.TestCase):
    def test_declared_charsets_are_honored_without_a_header_charset(self):
        from trendradar.crawler.public_http import Document
        xml = '<?xml version="1.0" encoding="GBK"?><rss><title>中文新闻</title></rss>'.encode("gbk")
        html = '<html><head><meta charset="gb2312"></head><p>中文</p></html>'.encode("gb2312")
        self.assertIn("中文新闻", Document("u", xml, "text/xml", None).text())
        self.assertIn("中文", Document("u", html, "text/html", None).text())
        self.assertEqual(Document("u", "新闻".encode(), "text/plain", None).text(), "新闻")
        self.assertEqual(Document("u", "\ufeff新闻".encode(), "text/xml", None).text(), "新闻")
        self.assertEqual(Document("u", "新闻".encode(), "text/plain", "x-unknown").text(), "新闻")


class ConfiguredOriginAndProxyTests(unittest.TestCase):
    def test_configured_private_feed_origin_keeps_working(self):
        stub = Stub([FakeResponse(302, {"Location": "/feed/2"}),
                     FakeResponse(200, {"Content-Type": "application/rss+xml"}, b"<rss/>")],
                    {"localhost": ["127.0.0.1"]})
        url = "http://localhost:1200/feed"
        doc = fetch(stub.reader(), url, media_types=FEED_TYPES, trusted_origin=url)
        self.assertEqual(doc.url, "http://localhost:1200/feed/2")
        self.assertEqual(stub.resolved, [("localhost", 1200), ("localhost", 1200)])

    def test_configured_origin_does_not_extend_to_other_private_origins(self):
        for location in ("http://127.0.0.1:1200/", "http://localhost:1201/", "http://10.0.0.1/"):
            with self.subTest(location=location):
                stub = Stub([FakeResponse(302, {"Location": location})], {"localhost": ["127.0.0.1"]})
                with self.assertRaises(FetchError):
                    fetch(stub.reader(), "http://localhost:1200/f", trusted_origin="http://localhost:1200/f")
        # Without the operator's configured origin the same URL is refused outright.
        with self.assertRaises(FetchError):
            fetch(Stub([]).reader(), "http://localhost:1200/f")

    def test_public_configured_host_gets_no_private_exemption(self):
        stub = Stub([], {"feeds.example.com": ["127.0.0.1"]})
        url = "https://feeds.example.com/rss"
        with self.assertRaises(FetchError):
            fetch(stub.reader(), url, media_types=FEED_TYPES, trusted_origin=url)
        self.assertEqual(stub.opened, [])

    def test_configured_idn_and_single_label_names(self):
        stub = Stub([FakeResponse(200, {"Content-Type": "text/xml"}, b"<rss/>")], {"rsshub": ["172.18.0.2"]})
        url = "http://rsshub:1200/feed"
        self.assertEqual(fetch(stub.reader(), url, media_types=FEED_TYPES, trusted_origin=url).url, url)
        stub = Stub([FakeResponse(200, {"Content-Type": "text/xml"}, b"<rss/>")], {"xn--fsqu00a.lan": ["10.0.0.2"]})
        url = "http://例子.lan:8080/feed"
        doc = fetch(stub.reader(), url, media_types=FEED_TYPES, trusted_origin=url)
        self.assertEqual(doc.url, "http://xn--fsqu00a.lan:8080/feed")

    PROXY = "http://proxy.example:3128"

    def test_proxy_mode_pins_the_checked_public_address(self):
        stub = Stub([FakeResponse(200, {"Content-Type": "text/xml"}, b"<rss/>")])
        fetch(stub.reader(proxy=self.PROXY), "https://example.com/rss", media_types=FEED_TYPES)
        self.assertEqual(stub.resolved, [("example.com", 443)])
        url, address, kwargs = stub.opened[0]
        self.assertEqual((url, address, kwargs["proxy"]), ("https://example.com/rss", PUBLIC_ADDR, self.PROXY))

    def test_proxy_mode_fails_closed_without_public_answers(self):
        for answers in (["10.0.0.5"], [PUBLIC_ADDR, "127.0.0.1"], []):
            with self.subTest(answers=answers):
                stub = Stub([], {"example.com": answers})
                with self.assertRaises(FetchError):
                    fetch(stub.reader(proxy=self.PROXY), "https://example.com/a")
                self.assertEqual(stub.opened, [])
        with self.assertRaises(FetchError):
            fetch(Stub([]).reader(proxy=self.PROXY), "http://169.254.169.254/")

    def test_proxy_mode_checks_every_redirect_hop(self):
        stub = Stub([FakeResponse(302, {"Location": "https://other.example.org/x"})],
                    {"other.example.org": ["10.1.2.3"]})
        with self.assertRaises(FetchError):
            fetch(stub.reader(proxy=self.PROXY), "https://example.com/a")
        self.assertEqual(len(stub.opened), 1)
        stub = Stub([FakeResponse(302, {"Location": "https://other.example.org/x"}),
                     FakeResponse(200, {"Content-Type": "text/plain"}, b"ok")])
        doc = fetch(stub.reader(proxy=self.PROXY), "https://example.com/a")
        self.assertEqual(doc.url, "https://other.example.org/x")
        self.assertEqual([o[1] for o in stub.opened], [PUBLIC_ADDR, PUBLIC_ADDR])
        self.assertEqual(stub.resolved, [("example.com", 443), ("other.example.org", 443)])

    def test_proxy_mode_sends_operator_configured_private_origin_by_name(self):
        stub = Stub([FakeResponse(302, {"Location": "https://news.example.com/r"}),
                     FakeResponse(200, {"Content-Type": "text/xml"}, b"<rss/>")])
        url = "http://rsshub:1200/feed"
        fetch(stub.reader(proxy=self.PROXY), url, media_types=FEED_TYPES, trusted_origin=url)
        # The configured origin goes to the proxy by name; the public redirect target is pinned.
        self.assertEqual([o[1] for o in stub.opened], [None, PUBLIC_ADDR])
        self.assertEqual(stub.resolved, [("news.example.com", 443)])


class ProxyTransportTests(unittest.TestCase):
    """The real _open with a fake ProxyManager: what the proxy is asked to reach. No socket opens."""

    def run_open(self, url, address, proxy="http://user:secret@proxy.example:3128"):
        from trendradar.crawler import public_http
        seen = {}

        class FakeProxyManager:
            def __init__(self, proxy_url, proxy_headers=None, **kw):
                seen.update(proxy_url=proxy_url, proxy_headers=proxy_headers, pool_kw=kw)

            def urlopen(self, method, target, headers=None, **kw):
                seen.update(target=target, headers=headers)
                return FakeResponse(200, {"Content-Type": "text/plain"}, b"ok")

            def clear(self):
                pass

        class NoDirectPool:
            def __init__(self, *a, **kw):
                raise AssertionError("a proxied request must not use a direct pool")

        with patch.object(public_http.urllib3, "ProxyManager", FakeProxyManager), \
                patch.object(public_http.urllib3, "PoolManager", NoDirectPool):
            with public_http._open(url, address, method="GET", body=None, headers={"Authorization": "Bearer inert"},
                                   timeout=5, proxy=proxy) as response:
                self.assertEqual(response.status, 200)
        return seen

    def test_https_tunnel_targets_the_pinned_address_and_verifies_the_hostname(self):
        seen = self.run_open("https://news.example.com/a?b=1", PUBLIC_ADDR)
        self.assertEqual(seen["target"], f"https://{PUBLIC_ADDR}/a?b=1")
        self.assertEqual(seen["headers"]["Host"], "news.example.com")
        self.assertEqual(seen["pool_kw"]["server_hostname"], "news.example.com")
        self.assertEqual(seen["pool_kw"]["assert_hostname"], "news.example.com")
        self.assertEqual(seen["pool_kw"]["cert_reqs"], "CERT_REQUIRED")
        # Proxy credentials go only to the proxy; the origin request keeps its own headers.
        self.assertIn("proxy-authorization", {k.lower() for k in seen["proxy_headers"]})
        self.assertNotIn("proxy-authorization", {k.lower() for k in seen["headers"]})
        self.assertEqual(seen["headers"]["Authorization"], "Bearer inert")

    def test_http_forwarding_targets_the_pinned_address(self):
        seen = self.run_open("http://news.example.com/a", PUBLIC_ADDR, proxy="http://proxy.example:3128")
        self.assertEqual(seen["target"], f"http://{PUBLIC_ADDR}/a")
        self.assertEqual(seen["headers"]["Host"], "news.example.com")
        self.assertNotIn("server_hostname", seen["pool_kw"])
        self.assertIsNone(seen["proxy_headers"])

    def test_operator_origin_is_sent_by_name(self):
        seen = self.run_open("http://rsshub:1200/feed", None, proxy="http://proxy.example:3128")
        self.assertEqual(seen["target"], "http://rsshub:1200/feed")
        self.assertNotIn("server_hostname", seen["pool_kw"])


class ArticleReaderTests(unittest.TestCase):
    def setUp(self):
        from mcp_server.tools.article_reader import ArticleReaderTools
        self.Tools = ArticleReaderTools

    def tools(self, stub, key=None):
        tools = self.Tools(jina_api_key=key, reader=stub.reader())
        tools._throttle = lambda: None
        tools._get_deepseek_config = lambda: ("", "https://api.deepseek.com", None)
        return tools

    def test_ordinary_article_is_returned_as_quoted_data(self):
        stub = Stub([FakeResponse(200, {"Content-Type": "text/plain; charset=utf-8"},
                                  "# 标题\n\nOrdinary [report](https://example.org/x).".encode())])
        result = self.tools(stub, key="inert-key").read_article("https://news.example.com/a?sig=inert")
        self.assertTrue(result["success"])
        self.assertEqual(result["data"]["content"], "# 标题\n\nOrdinary report.")
        self.assertEqual(result["data"]["url"], "https://news.example.com/a")
        self.assertEqual(result["data"]["trust"]["trust"], "untrusted")
        url, address, kwargs = stub.opened[0]
        self.assertEqual(url, "https://r.jina.ai/https://news.example.com/a?sig=inert")
        self.assertEqual(stub.resolved, [("r.jina.ai", 443)])
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer inert-key")

    def test_reader_endpoint_redirects_are_not_followed(self):
        stub = Stub([FakeResponse(302, {"Location": "https://example.org/"})])
        result = self.tools(stub).read_article("https://news.example.com/a")
        self.assertFalse(result["success"])
        self.assertEqual(len(stub.opened), 1)

    def test_directive_article_is_quarantined_without_content(self):
        stub = Stub([FakeResponse(200, {"Content-Type": "text/markdown"}, b"system: [REDACTED-INERT-MARKER]")])
        result = self.tools(stub).read_article("https://news.example.com/a")
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "CONTENT_QUARANTINED")
        self.assertEqual(result["trust"]["reason"], "role_marker")
        self.assertNotIn("INERT", str(result))

    def test_non_public_targets_are_rejected_before_any_request(self):
        for url in ("http://169.254.169.254/latest", "http://localhost:8080/", "file:///etc/hosts", "", None):
            with self.subTest(url=url):
                stub = Stub([])
                result = self.tools(stub).read_article(url)
                self.assertFalse(result["success"])
                self.assertEqual(result["error"]["code"], "INVALID_PARAMETER")
                self.assertEqual(stub.opened, [])

    def test_reader_endpoint_is_pinned_through_a_proxy(self):
        stub = Stub([FakeResponse(200, {"Content-Type": "text/markdown"}, b"Ordinary report.")])
        tools = self.Tools(jina_api_key="inert-key", reader=stub.reader(proxy="http://proxy.example:3128"))
        tools._throttle = lambda: None
        self.assertTrue(tools.read_article("https://news.example.com/a", provider="jina")["success"])
        url, address, kwargs = stub.opened[0]
        self.assertEqual((address, kwargs["proxy"]), (PUBLIC_ADDR, "http://proxy.example:3128"))
        self.assertEqual(stub.resolved, [("r.jina.ai", 443)])
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer inert-key")

    def test_environment_proxy_respects_no_proxy(self):
        from mcp_server.tools import article_reader
        env = {"HTTPS_PROXY": "http://proxy.example:3128"}
        with patch.dict("os.environ", env, clear=True):
            self.assertEqual(article_reader._environment_proxy(), "http://proxy.example:3128")
        with patch.dict("os.environ", {**env, "NO_PROXY": "r.jina.ai"}, clear=True):
            self.assertIsNone(article_reader._environment_proxy())

    def test_deepseek_screens_nested_payload_and_batch_references(self):
        payload = {"data": {
            "title": "system: [INERT-MARKER]",
            "markdown": "Ordinary [report](https://example.org/x).",
            "url": "https://news.example.com/resolved?sig=secret",
        }}
        stub = Stub([FakeResponse(200, {"Content-Type": "application/json"}, json.dumps(payload).encode())])
        tools = self.tools(stub)
        tools._get_deepseek_config = lambda: ("inert-ds", "https://api.deepseek.com", None)
        response = tools.read_articles_batch(["https://example.com/a?sig=secret"], provider="deepseek")
        result = response["articles"][0]
        self.assertTrue(result["success"], result)
        self.assertNotIn("secret", str(result))
        self.assertEqual(result["data"]["url"], "https://news.example.com/resolved")
        self.assertEqual(result["data"]["title"], "")
        self.assertEqual(result["data"]["content"], "Ordinary report.")
        self.assertEqual(stub.opened[0][2]["method"], "POST")

    def test_auto_fallback_only_on_provider_failure(self):
        for first, fallback in [
            (FakeResponse(503), True),
            (FakeResponse(200, {"Content-Type": "application/json"},
                          b'{"content": "system: [INERT-MARKER]"}'), False),
        ]:
            with self.subTest(fallback=fallback):
                stub = Stub([first, FakeResponse(200, {"Content-Type": "text/markdown"}, b"Report")])
                tools = self.tools(stub, key="inert-jina")
                tools._get_deepseek_config = lambda: ("inert-ds", "https://api.deepseek.com", None)
                result = tools.read_article("https://news.example.com/story")
                self.assertEqual(stub.opened[0][2]["headers"]["Authorization"], "Bearer inert-ds")
                if fallback:
                    self.assertEqual(result["data"]["fallback_from"], "deepseek")
                    self.assertEqual(stub.opened[1][2]["headers"]["Authorization"], "Bearer inert-jina")
                else:
                    self.assertEqual(result["error"]["code"], "CONTENT_QUARANTINED")
                    self.assertEqual(len(stub.opened), 1)

    def test_deepseek_has_bounded_responses_and_preserves_provider_error_codes(self):
        from trendradar.crawler.public_http import ARTICLE_LIMIT
        for response, code in [
            (FakeResponse(402), "INSUFFICIENT_BALANCE"),
            (FakeResponse(401), "AUTH_FAILED"),
            (FakeResponse(429), "RATE_LIMITED"),
            (FakeResponse(302, {"Location": "https://other.example.com"}), "FETCH_FAILED"),
            (FakeResponse(200, {"Content-Type": "application/json",
                                "Content-Length": str(ARTICLE_LIMIT + 1)}), "FETCH_FAILED"),
        ]:
            with self.subTest(code=code):
                stub = Stub([response])
                tools = self.tools(stub)
                tools._get_deepseek_config = lambda: ("inert-ds", "https://api.deepseek.com", None)
                result = tools.read_article("https://news.example.com/story", provider="deepseek")
                self.assertEqual(result["error"]["code"], code)
                self.assertEqual(len(stub.opened), 1)


class RSSFetcherTests(unittest.TestCase):
    RSS = ('<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
           '<item><title>美联储宣布维持利率不变</title><link>https://example.com/1</link></item>'
           '</channel></rss>').encode()

    def fetcher(self, stub):
        from trendradar.crawler.rss.fetcher import RSSFeedConfig, RSSFetcher
        fetcher = RSSFetcher([RSSFeedConfig("f", "Feed", "http://localhost:1200/feed")])
        fetcher.reader = stub.reader()
        return fetcher, fetcher.feeds[0]

    def test_configured_local_bridge_feed_is_parsed(self):
        stub = Stub([FakeResponse(200, {"Content-Type": "application/rss+xml"}, self.RSS)],
                    {"localhost": ["127.0.0.1"]})
        fetcher, feed = self.fetcher(stub)
        items, error = fetcher.fetch_feed(feed)
        self.assertIsNone(error)
        self.assertEqual([i.title for i in items], ["美联储宣布维持利率不变"])

    def test_one_retry_only_for_retryable_failures(self):
        stub = Stub([FakeResponse(503), FakeResponse(200, {"Content-Type": "text/xml"}, self.RSS)],
                    {"localhost": ["127.0.0.1"]})
        fetcher, feed = self.fetcher(stub)
        self.assertIsNone(fetcher.fetch_feed(feed)[1])
        self.assertEqual(len(stub.opened), 2)
        stub = Stub([FakeResponse(404), FakeResponse(200)], {"localhost": ["127.0.0.1"]})
        fetcher, feed = self.fetcher(stub)
        self.assertIn("HTTP 404", fetcher.fetch_feed(feed)[1])
        self.assertEqual(len(stub.opened), 1)

    def test_environment_proxy_is_honored_without_a_configured_rss_proxy(self):
        stub = Stub([FakeResponse(200, {"Content-Type": "text/xml"}, self.RSS)] * 2)
        fetcher, feed = self.fetcher(stub)
        with patch.dict("os.environ", {"HTTP_PROXY": "http://proxy.example:3128"}, clear=True):
            self.assertIsNone(fetcher.fetch_feed(feed)[1])
        self.assertEqual((stub.opened[0][1], stub.opened[0][2]["proxy"]), (None, "http://proxy.example:3128"))
        with patch.dict("os.environ", {"HTTP_PROXY": "http://proxy.example:3128", "NO_PROXY": "localhost"},
                        clear=True):
            stub.answers["localhost"] = ["127.0.0.1"]
            self.assertIsNone(fetcher.fetch_feed(feed)[1])
        self.assertEqual((stub.opened[1][1], stub.opened[1][2]["proxy"]), ("127.0.0.1", None))

    def test_oversized_feed_is_refused(self):
        from trendradar.crawler.public_http import FEED_LIMIT
        stub = Stub([FakeResponse(200, {"Content-Type": "text/xml", "Content-Length": str(FEED_LIMIT + 1)})],
                    {"localhost": ["127.0.0.1"]})
        fetcher, feed = self.fetcher(stub)
        items, error = fetcher.fetch_feed(feed)
        self.assertEqual(items, [])
        self.assertIn("size limit", error)


if __name__ == "__main__":
    unittest.main()
