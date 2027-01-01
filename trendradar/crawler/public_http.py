"""Bounded public news downloads.

Every hop that is not the operator's own configured feed origin is resolved once, every answer
must be public, and the request is pinned to that checked address while the hostname is kept for
SNI and certificate checks. With a configured proxy the same pinned address is what the proxy is
asked to reach (CONNECT to the address for HTTPS, an absolute request to it for HTTP), so the
proxy cannot be steered to a different destination by its own resolution. Only an operator
configured, non-public feed origin is sent to the proxy by name. A hop that cannot be resolved
to public addresses fails closed; nothing is ever sent around the configured proxy.
"""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import contextmanager
from dataclasses import dataclass
from email.message import Message
import ipaddress
import re
import socket
import threading
import time
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import getproxies_environment, proxy_bypass_environment
import zlib

import certifi
import urllib3


# Feeds are parsed, never rendered. Some legitimate publishers mislabel them as HTML or octet streams.
FEED_TYPES = frozenset({"application/rss+xml", "application/atom+xml", "application/rdf+xml", "application/x-rss+xml",
                        "application/xml", "text/xml", "application/feed+json", "application/json", "text/plain",
                        "text/html", "application/octet-stream"})
ARTICLE_TYPES = frozenset({"text/html", "application/xhtml+xml", "text/plain", "text/markdown"})
MARKDOWN_TYPES = frozenset({"text/plain", "text/markdown", "text/x-markdown"})
FEED_LIMIT = 2 * 1024 * 1024
ARTICLE_LIMIT = 1024 * 1024
MARKDOWN_LIMIT = 256 * 1024
MAX_REDIRECTS = 3
_REDIRECTS = {301, 302, 303, 307, 308}
_RETRY_STATUS = {408, 500, 502, 503, 504}
_DNS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="news-dns")
_DNS_SLOTS = threading.BoundedSemaphore(4)


class FetchError(ValueError):
    """Safe to log. Messages never include remote bodies, headers, credentials or URLs."""

    def __init__(self, message, *, code="REQUEST_ERROR", retry=False, http_status=None):
        super().__init__(message)
        self.code = code
        self.retry = retry
        self.http_status = http_status


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_public(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64:
            # DNS64 answers for IPv4-only sites are acceptable only if the embedded address is.
            return _is_public(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.is_site_local:
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


def _origin(url):
    parts = urlsplit(url)
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port or (443 if parts.scheme.lower() == "https" else 80)


def _same_origin(url, origin):
    if origin is None:
        return False
    try:
        return _origin(_configured_url(url)) == origin
    except ValueError:  # Includes FetchError for a malformed URL.
        return False


def public_url(value):
    """Canonical HTTP(S) link. Validate DNS separately before opening a socket."""
    if not isinstance(value, str) or not value or len(value) > 4096 or re.search(r"[\s\x00-\x1f\x7f\\]", value):
        raise FetchError("Invalid public news URL", code="INVALID_PARAMETER")
    try:
        parts = urlsplit(value)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        if scheme not in {"http", "https"} or parts.username is not None or parts.password is not None or not host:
            raise ValueError
        default_port = 443 if scheme == "https" else 80
        if parts.port is not None and parts.port != default_port:
            raise ValueError
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            labels = host.split(".")
            if (len(host) > 253 or len(labels) < 2 or labels[-1].isdigit()
                    or labels[-1] in {"localhost", "local", "internal", "lan", "home", "onion", "invalid", "test"}
                    or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)):
                raise ValueError
        else:
            if "%" in host or not _is_public(ip):
                raise ValueError
            host = f"[{ip}]" if ip.version == 6 else str(ip)
        return urlunsplit((scheme, host, quote(parts.path or "/", safe="/:@!$&'()*+,;=-._~%"),
                           quote(parts.query, safe="!$&'()*+,-./:;=?@_~%"), ""))
    except (UnicodeError, ValueError):
        raise FetchError("URL must identify a public HTTP or HTTPS origin on its standard port",
                         code="INVALID_PARAMETER") from None


def source_reference(url):
    """Reference for a result or audit. Drop query and fragment, including signed URLs."""
    try:
        parts = urlsplit(public_url(url))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except FetchError:
        return None


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchError("News request timed out", code="TIMEOUT", retry=True)
    return remaining


def _resolve(host, port, timeout):
    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    if not _DNS_SLOTS.acquire(blocking=False):
        raise FetchError("Public DNS lookup is busy", retry=True)
    try:
        # A dotted name is queried as absolute; a single-label configured name keeps search domains.
        query = host if host.endswith(".") or "." not in host else host + "."
        future = _DNS.submit(socket.getaddrinfo, query, port, socket.AF_UNSPEC,
                             socket.SOCK_STREAM, socket.IPPROTO_TCP)
    except RuntimeError:
        _DNS_SLOTS.release()
        raise FetchError("Public DNS lookup is unavailable", retry=True) from None
    future.add_done_callback(lambda _: _DNS_SLOTS.release())
    try:
        return [row[4][0] for row in future.result(timeout=timeout)]
    except FutureTimeout:
        raise FetchError("Public DNS lookup timed out", code="TIMEOUT", retry=True) from None
    except OSError:
        raise FetchError("Public DNS lookup failed", retry=True) from None


@contextmanager
def _open(url, address, *, method, body, headers, timeout, proxy):
    origin = urlsplit(url)
    credentials = {"cert_reqs": "CERT_REQUIRED", "ca_certs": certifi.where()}
    if origin.scheme == "https" and address is not None:
        # Preserve SNI and certificate identity when dialing the approved numeric address.
        credentials.update(server_hostname=origin.hostname, assert_hostname=origin.hostname)
    if proxy:
        configured = urlsplit(proxy)
        if configured.scheme not in {"http", "https"} or not configured.hostname:
            raise FetchError("Unsupported configured proxy; use an http:// or https:// proxy")
        proxy_headers = None
        if configured.username is not None:
            auth = f"{unquote(configured.username)}:{unquote(configured.password or '')}"
            proxy_headers = urllib3.make_headers(proxy_basic_auth=auth)
        manager = urllib3.ProxyManager(proxy, proxy_headers=proxy_headers, **credentials)
    else:
        manager = urllib3.PoolManager(**credentials)
    if address is None:
        target = urlunsplit((origin.scheme, origin.netloc, origin.path, origin.query, ""))
    else:
        numeric_host = f"[{address}]" if ":" in address else address
        if origin.port:
            numeric_host += f":{origin.port}"
        target = urlunsplit((origin.scheme, numeric_host, origin.path, origin.query, ""))
    response = None
    try:
        response = manager.urlopen(method, target, headers={**headers, "Host": origin.netloc,
                                   "Accept-Encoding": "gzip, identity"}, body=body,
                                   preload_content=False, decode_content=False, redirect=False, retries=False,
                                   timeout=urllib3.Timeout(total=timeout, connect=min(timeout, 5), read=min(timeout, 5)))
        yield response
    finally:
        if response is not None:
            response.close()
        manager.clear()


@dataclass(frozen=True)
class Document:
    url: str
    body: bytes
    media_type: str
    charset: str | None

    def text(self):
        """Decode with the header charset, else an XML or HTML declaration, else UTF-8."""
        charset = self.charset
        if not charset:
            head = self.body[:1024]
            if head.startswith(b"\xef\xbb\xbf"):
                charset = "utf-8-sig"
            else:
                found = (re.match(rb"\s*<\?xml[^>]{0,200}?encoding\s*=\s*[\"']([A-Za-z0-9._-]{1,40})[\"']", head)
                         or re.search(rb"<meta[^>]{0,200}?charset\s*=\s*[\"']?([A-Za-z0-9._-]{1,40})", head, re.I))
                charset = found.group(1).decode("ascii") if found else "utf-8"
        try:
            return self.body.decode(charset, errors="replace")
        except (LookupError, UnicodeError):
            return self.body.decode("utf-8", errors="replace")


def _read_body(response, limit, deadline):
    declared = response.headers.get("Content-Length")
    if declared is not None and (not re.fullmatch(r"[0-9]{1,12}", declared.strip()) or int(declared) > limit):
        raise FetchError("News response exceeds its size limit")
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in {"identity", "", "gzip"}:
        raise FetchError("Unsupported news content encoding")
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    data = bytearray()
    wire_size = 0
    while True:
        _remaining(deadline)
        chunk = response.read1(min(16384, limit - wire_size + 1), decode_content=False)
        _remaining(deadline)
        if not chunk:
            break
        wire_size += len(chunk)
        if wire_size > limit:
            raise FetchError("News response exceeds its size limit")
        data.extend(inflater.decompress(chunk, limit - len(data) + 1) if inflater else chunk)
        if len(data) > limit or (inflater and (inflater.unconsumed_tail or inflater.unused_data)):
            raise FetchError("News response exceeds its size limit or has trailing compressed data")
    if inflater and not inflater.eof:
        raise FetchError("Incomplete compressed news response")
    return bytes(data)


def _configured_url(value):
    """An operator-configured feed URL. Its exact origin may be private, e.g. a local RSS bridge."""
    if not isinstance(value, str) or not value or len(value) > 4096 or re.search(r"[\s\x00-\x1f\x7f\\]", value):
        raise FetchError("Invalid configured feed URL", code="INVALID_PARAMETER")
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname or parts.username is not None \
                or parts.password is not None:
            raise ValueError
        port = parts.port  # Raises ValueError for an invalid port.
        host = parts.hostname.rstrip(".") if ":" not in parts.hostname else f"[{parts.hostname}]"
        host = host.encode("idna").decode("ascii").lower() if ":" not in host else host
    except (UnicodeError, ValueError):
        raise FetchError("Invalid configured feed URL", code="INVALID_PARAMETER") from None
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "/", parts.query, ""))


def environment_proxy(url):
    """HTTP(S)_PROXY for this URL unless NO_PROXY bypasses it, matching the previous requests client."""
    try:
        parts = urlsplit(url)
        if not parts.hostname or proxy_bypass_environment(parts.hostname):
            return None
    except ValueError:
        return None
    return getproxies_environment().get(parts.scheme.lower()) or None


def _private_configured(url):
    """The configured-origin exemption applies only to names that are not public on their own."""
    try:
        public_url(url)
        return False
    except FetchError:
        return True


class PublicNewsReader:
    """Fetch one document. Article-controlled URLs and every redirect hop must be public.

    ``trusted_origin`` is an operator-configured URL. Hops on exactly its origin skip the public
    address rule, so a self-hosted feed bridge keeps working; any other origin must be public.
    """

    def __init__(self, *, resolver=_resolve, opener=_open, proxy=None):
        self.resolve = resolver
        self.open = opener
        self.proxy = proxy or None

    def _address(self, url, trusted, deadline, proxy):
        if proxy and trusted:
            # The operator configured both this feed origin and the proxy; the proxy resolves it.
            return None
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        addresses = self.resolve(parts.hostname, port, _remaining(deadline))
        try:
            if not addresses or len(addresses) > 32 or not trusted and not all(_is_public(ip) for ip in addresses):
                raise ValueError
            return str(min(addresses, key=lambda ip: ipaddress.ip_address(ip).version))
        except ValueError:
            raise FetchError("News origin did not resolve exclusively to public addresses") from None

    def fetch(self, url, *, media_types, limit, timeout, headers=None, body=None, redirects=MAX_REDIRECTS,
              trusted_origin=None, proxy=None):
        """``proxy`` overrides the reader's proxy for this request, e.g. an environment proxy."""
        proxy = proxy or self.proxy
        # A public configured host gets every public-address check; DNS changes cannot exempt it.
        trusted_origin = (_origin(_configured_url(trusted_origin))
                          if trusted_origin and _private_configured(trusted_origin) else None)
        url = _configured_url(url) if _same_origin(url, trusted_origin) else public_url(url)
        deadline = time.monotonic() + min(60, max(0, timeout))
        # Only an application-owned fixed endpoint may accept a POST or credentials.
        if (body is not None or any(k.lower() in {"authorization", "cookie"} for k in headers or {})) and redirects != 0:
            raise ValueError("Credentialed requests and POSTs cannot follow redirects")
        for hop in range(redirects + 1):
            parts = urlsplit(url)
            address = self._address(url, _same_origin(url, trusted_origin), deadline, proxy)
            try:
                with self.open(url, address, method="POST" if body is not None else "GET", body=body,
                               headers=headers or {}, timeout=_remaining(deadline), proxy=proxy) as response:
                    if response.status in _REDIRECTS:
                        location = response.headers.get("Location")
                        if hop == redirects or not location:
                            raise FetchError("News redirect limit or policy blocked this response")
                        joined = urljoin(url, location.strip())
                        next_url = _configured_url(joined) if _same_origin(joined, trusted_origin) else public_url(joined)
                        if parts.scheme == "https" and urlsplit(next_url).scheme != "https":
                            raise FetchError("News redirect weakened transport security")
                        url = next_url
                        continue
                    if response.status != 200:
                        raise FetchError(f"News service returned HTTP {response.status}",
                                         code="RATE_LIMITED" if response.status == 429 else "HTTP_ERROR",
                                         http_status=response.status,
                                         retry=response.status in _RETRY_STATUS and "Retry-After" not in response.headers)
                    content_type = Message()
                    content_type["Content-Type"] = response.headers.get("Content-Type", "")
                    media = content_type.get("Content-Type").split(";", 1)[0].strip().lower()
                    if media not in media_types:
                        raise FetchError("Unsupported news response type")
                    return Document(url, _read_body(response, limit, deadline), media,
                                    content_type.get_content_charset())
            except urllib3.exceptions.TimeoutError:
                raise FetchError("News request timed out", code="TIMEOUT", retry=True) from None
            except urllib3.exceptions.SSLError:
                raise FetchError("News origin failed TLS verification") from None
            except (urllib3.exceptions.HTTPError, OSError):
                raise FetchError("News connection failed", retry=True) from None
            except zlib.error:
                raise FetchError("Invalid compressed news response") from None
        raise FetchError("News redirect limit exceeded")
