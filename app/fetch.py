"""Fetch product pages with a browser-like client.

curl_cffi impersonates Chrome's TLS fingerprint. Amazon.com.br answers
stock httpx with HTTP 503 from this kind of network and returns the real
product page to the impersonated client. httpx remains the fallback.

Every link comes from a user, so each request is checked before it is sent:
http(s) only, port 80 or 443, no user:password, and every address the host
resolves to must be public. Redirects are followed one hop at a time and each
destination goes through the same check. curl_cffi connects only to the
addresses that were checked (CURLOPT_RESOLVE), so a DNS answer that changes
between the check and the connection cannot reach an internal host. httpx has
no such pin; it checks the address it actually connected to before reading
the body. Bodies are read in chunks and cut at a byte limit.
"""

from __future__ import annotations

import gzip
import ipaddress
import logging
import os
import socket
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urljoin, urlparse

import httpx

if TYPE_CHECKING:
    from curl_cffi.requests import Session as CurlSession

logger = logging.getLogger("wishly.fetch")

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8"),
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}


def accept_encoding() -> str:
    """Advertise brotli only when the decoder is installed."""
    try:
        import brotli  # noqa: F401
    except ImportError:
        return "gzip, deflate"
    return "gzip, deflate, br"


BROWSER_HEADERS["Accept-Encoding"] = accept_encoding()

MAX_HTML_CHARS = 3_000_000
# Bytes read from a store page before the rest is dropped. Pichau product pages are about 2.2 MB.
MAX_HTML_BYTES = 6_000_000
MAX_IMAGE_BYTES = 5_000_000
MAX_REDIRECTS = 5
ALLOWED_PORTS = frozenset({80, 443})
TIMEOUT_ERROR = "A página demorou demais para responder."
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_INTERNAL_MESSAGE = "Esse endereço aponta para uma rede interna e não pode ser lido."
_PORT_MESSAGE = "Use um link de loja comum, sem porta especial."
_CREDENTIALS_MESSAGE = "Esse link tem usuário e senha embutidos e não pode ser lido."


class TooManyRedirects(RuntimeError):
    """The store kept redirecting past MAX_REDIRECTS."""


class UnverifiedPeer(RuntimeError):
    """httpx could not say which address it connected to, so the body is not read."""


@dataclass(frozen=True)
class FetchResult:
    ok: bool
    url: str
    final_url: str
    status: int | None
    html: str
    error: str | None
    via: str | None


@dataclass(frozen=True)
class PublicTarget:
    """A checked destination: the host, the port, and the public addresses it resolved to."""

    host: str
    port: int
    ips: tuple[str, ...]


@dataclass(frozen=True)
class _Hop:
    url: str
    status: int
    headers: Any
    body: bytes
    truncated: bool = False


def host_matches(host: str | None, domain: str) -> bool:
    """True for `domain` itself or one of its subdomains, never for `domain.evil.com`."""
    host = (host or "").strip().rstrip(".").lower()
    domain = (domain or "").strip().rstrip(".").lower()
    if not host or not domain:
        return False
    return host == domain or host.endswith("." + domain)


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address when `host` is written as an IP, otherwise None."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def is_public_ip(value: object) -> bool:
    ip = _ip_literal(str(value).strip("[]").split("%", 1)[0])
    if ip is None:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    blocked = (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified
    )
    return not blocked and ip.is_global


def resolve_public_target(url: str) -> PublicTarget:
    """Check a link and return where it may connect. Raises ValueError with a pt-BR message."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Informe um link de produto que comece com http:// ou https://.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(_CREDENTIALS_MESSAGE)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(_PORT_MESSAGE) from exc
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    elif port not in ALLOWED_PORTS:
        raise ValueError(_PORT_MESSAGE)
    host = parsed.hostname.strip("[]").rstrip(".").lower()
    if (
        host in {"localhost", "localhost.localdomain"}
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise ValueError(_INTERNAL_MESSAGE)
    literal = _ip_literal(host)
    if literal is not None:
        ips = {literal}
    else:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError) as exc:
            raise ValueError("Não encontramos esse endereço. Confira o link.") from exc
        ips = set()
        for info in infos:
            resolved = _ip_literal(str(info[4][0]).split("%", 1)[0])
            if resolved is not None:
                ips.add(resolved)
        if not ips:
            raise ValueError("Não encontramos esse endereço. Confira o link.")
    for ip in ips:
        if not is_public_ip(ip):
            logger.warning("blocked non-public host %s", host)
            raise ValueError(_INTERNAL_MESSAGE)
    return PublicTarget(host, port, tuple(sorted(str(ip) for ip in ips)))


def ensure_public_url(url: str) -> str:
    """Reject non-http URLs, odd ports, embedded credentials and hosts that resolve to a non-public address."""
    resolve_public_target(url)
    return url.strip()


def _header(headers: Any, name: str) -> str | None:
    getter = getattr(headers, "get", None)
    if getter is None:
        return None
    value = getter(name)
    if value is None and name != name.title():
        value = getter(name.title())
    return value


def follow_redirects(
    get_once: Callable[[str, PublicTarget], _Hop],
    url: str,
    max_hops: int = MAX_REDIRECTS,
) -> _Hop:
    """Fetch `url` one hop at a time. Each destination is checked before anything is sent to it."""
    current = (url or "").strip()
    for _ in range(max_hops + 1):
        target = resolve_public_target(current)
        hop = get_once(current, target)
        location = _header(hop.headers, "location") if hop.status in _REDIRECT_STATUSES else None
        if not location:
            return hop
        current = urljoin(current, location.strip())
    raise TooManyRedirects(f"more than {max_hops} redirects")


def _read_limited(chunks: Iterable[bytes], limit: int) -> tuple[bytes, bool]:
    """Join chunks up to `limit` bytes. The flag says the body was longer."""
    parts: list[bytes] = []
    total = 0
    for chunk in chunks:
        if not chunk:
            continue
        room = limit - total
        if len(chunk) > room:
            parts.append(chunk[:room])
            return b"".join(parts), True
        parts.append(chunk)
        total += len(chunk)
    return b"".join(parts), False


def _curl_pin(target: PublicTarget) -> str:
    addresses = ",".join(f"[{ip}]" if ":" in ip else ip for ip in target.ips)
    return f"{target.host}:{target.port}:{addresses}"


def _timeout_error(exc: Exception) -> bool:
    return "timeout" in type(exc).__name__.lower() or "timed out" in str(exc).lower()


def _curl_hop(
    session: CurlSession, profile: str, headers: dict[str, str], timeout: float, limit: int
) -> Callable[[str, PublicTarget], _Hop]:
    """One curl_cffi request, pinned to the checked addresses, without following redirects."""
    from curl_cffi import CurlOpt

    def get_once(url: str, target: PublicTarget) -> _Hop:
        # Session.curl_options is applied on every request, so each hop gets its own pin.
        # An IP written in the link needs no pin: curl connects to exactly that address.
        ip_in_link = _ip_literal(target.host) is not None
        session.curl_options = {} if ip_in_link else {CurlOpt.RESOLVE: [_curl_pin(target)]}
        try:
            response = session.get(
                url,
                impersonate=profile,
                timeout=timeout,
                allow_redirects=False,
                headers=headers,
                stream=True,
            )
        except Exception as exc:
            if _timeout_error(exc):
                raise TimeoutError(str(exc)) from exc
            raise
        try:
            connected = getattr(response, "primary_ip", "") or ""
            if connected and not is_public_ip(connected):
                logger.warning("curl connected to non-public address for host %s", target.host)
                raise ValueError(_INTERNAL_MESSAGE)
            status = response.status_code
            if status in _REDIRECT_STATUSES and _header(response.headers, "location"):
                return _Hop(url, status, response.headers, b"")
            try:
                body, truncated = _read_limited(response.iter_content(), limit)
            except Exception as exc:
                if _timeout_error(exc):
                    raise TimeoutError(str(exc)) from exc
                raise
            return _Hop(url, status, response.headers, body, truncated)
        finally:
            response.close()

    return get_once


def _peer_address(response: httpx.Response) -> str | None:
    """The IP httpx connected to, or None when the transport does not say."""
    stream = response.extensions.get("network_stream")
    if stream is None:
        return None
    try:
        address = stream.get_extra_info("server_addr")
    except (AttributeError, OSError, TypeError) as exc:
        logger.info("httpx could not read the server address err=%s", type(exc).__name__)
        return None
    if not address:
        return None
    return str(address[0])


def _check_httpx_peer(response: httpx.Response, host: str) -> None:
    """Fail closed: a body is read only after the connected address is known to be public."""
    address = _peer_address(response)
    if address is None:
        logger.warning("httpx did not report the connected address for host %s", host)
        raise UnverifiedPeer(host)
    if not is_public_ip(address):
        logger.warning("httpx connected to non-public address for host %s", host)
        raise ValueError(_INTERNAL_MESSAGE)


def _httpx_hop(client: httpx.Client, limit: int) -> Callable[[str, PublicTarget], _Hop]:
    """One httpx request without following redirects. The connected address is checked before the body is read."""

    def get_once(url: str, target: PublicTarget) -> _Hop:
        with client.stream("GET", url) as response:
            _check_httpx_peer(response, target.host)
            status = response.status_code
            if status in _REDIRECT_STATUSES and response.headers.get("location"):
                return _Hop(url, status, response.headers, b"")
            body, truncated = _read_limited(response.iter_bytes(), limit)
            return _Hop(url, status, response.headers, body, truncated)

    return get_once


def _worth_keeping(result: FetchResult | None) -> bool:
    return bool(result and result.status and result.status < 400 and len(result.html or "") > 800)


def _log_fetch(url: str, result: FetchResult) -> FetchResult:
    logger.info(
        "fetch status=%s via=%s final=%s len=%s url=%s",
        result.status,
        result.via,
        result.final_url,
        len(result.html or ""),
        url,
    )
    return result


AMAZON_DOMAINS = (
    "amazon.com.br",
    "amazon.com",
    "amazon.co.uk",
    "amazon.de",
    "amazon.es",
    "amazon.fr",
    "amazon.it",
    "amazon.ca",
    "amazon.com.mx",
    "amazon.co.jp",
    "amazon.in",
    "amazon.com.au",
)


def _amazon_host(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return any(host_matches(host, domain) for domain in AMAZON_DOMAINS)


def fetch_html(url: str, timeout: float = 10.0) -> FetchResult:
    ensure_public_url(url)
    primary: FetchResult | None = None
    try:
        primary = _amazon_curl(url, timeout) if _amazon_host(url) else _with_curl(url, timeout)
    except ValueError:
        raise
    except TimeoutError:
        primary = FetchResult(False, url, url, None, "", TIMEOUT_ERROR, "curl_cffi")
    except TooManyRedirects:
        logger.info("curl_cffi gave up after too many redirects for %s", url)
    except Exception as exc:
        logger.info("curl_cffi could not fetch %s err=%s", url, type(exc).__name__)
    if primary is not None and _worth_keeping(primary) and not _looks_like_amazon_wall(primary.html):
        return _log_fetch(url, primary)
    try:
        secondary = _with_httpx(url, timeout)
    except ValueError:
        raise
    except TimeoutError:
        if primary is not None:
            return _log_fetch(url, primary)
        return _log_fetch(url, FetchResult(False, url, url, None, "", TIMEOUT_ERROR, "httpx"))
    except TooManyRedirects:
        logger.info("httpx gave up after too many redirects for %s", url)
        secondary = None
    except Exception as exc:
        logger.info("httpx could not fetch %s err=%s", url, type(exc).__name__)
        secondary = None
    if secondary is not None and _worth_keeping(secondary):
        return _log_fetch(url, secondary)
    if primary is not None and (secondary is None or (primary.status or 999) <= (secondary.status or 999)):
        return _log_fetch(url, primary)
    if secondary is not None:
        return _log_fetch(url, secondary)
    return _log_fetch(url, FetchResult(False, url, url, None, "", "Não foi possível acessar a página da loja.", None))


def proxy_configured() -> bool:
    return bool(
        (os.environ.get("WISHLY_FETCH_PROXY_URL") or "").strip() or (os.environ.get("SCRAPER_API_KEY") or "").strip()
    )


SCRAPERAPI_ENDPOINT = "https://api.scraperapi.com/"
# ScraperAPI gives up on a hard page after about 70 s, so a shorter wait throws away
# answers that were still on their way (and, for failed pages, are not charged).
PROXY_TIMEOUT = 65.0
WORKER_TIMEOUT = 20.0
_SCRAPERAPI_FLAGS = ("premium", "ultra_premium", "render")


def _scraperapi_options() -> dict[str, str]:
    """Extra ScraperAPI parameters from SCRAPER_API_PARAMS, e.g. "premium=true&render=true".

    Only a short list is accepted, so the variable cannot override api_key or url.
    """
    raw = (os.environ.get("SCRAPER_API_PARAMS") or "").strip()
    options: dict[str, str] = {}
    for key, value in parse_qsl(raw, keep_blank_values=False):
        key, value = key.strip().lower(), value.strip().lower()
        if key in _SCRAPERAPI_FLAGS and value in {"true", "false"}:
            options[key] = value
        elif key == "country_code" and len(value) == 2 and value.isalpha():
            options[key] = value
        elif key == "device_type" and value in {"desktop", "mobile"}:
            options[key] = value
    if options.get("ultra_premium") == "true":
        options.pop("premium", None)
    return options


def _default_max_cost(options: dict[str, str]) -> int:
    """Credits one request may cost before ScraperAPI refuses it, from its published price table.

    A plain request costs 1 and an Akamai or Cloudflare bypass 10. premium or render cost 10,
    both 25, ultra_premium 30 and ultra_premium with render 75.
    """
    render = options.get("render") == "true"
    if options.get("ultra_premium") == "true":
        return 75 if render else 30
    if options.get("premium") == "true":
        return 25 if render else 10
    return 10


def scraperapi_max_cost(options: dict[str, str] | None = None) -> int | None:
    """SCRAPER_API_MAX_COST, or a default that matches SCRAPER_API_PARAMS. 0 sends no limit."""
    options = _scraperapi_options() if options is None else options
    raw = (os.environ.get("SCRAPER_API_MAX_COST") or "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            logger.warning("SCRAPER_API_MAX_COST is not a number; using the default")
        else:
            if value == 0:
                return None
            if 0 < value <= 1000:
                return value
            logger.warning("SCRAPER_API_MAX_COST is out of range; using the default")
    return _default_max_cost(options)


def scraperapi_timeout() -> float:
    raw = (os.environ.get("SCRAPER_API_TIMEOUT") or "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if 5 <= value <= 120:
            return value
        logger.warning("SCRAPER_API_TIMEOUT must be between 5 and 120 seconds; using the default")
    return PROXY_TIMEOUT


def proxy_targets(url: str) -> list[tuple[str, dict[str, str], dict[str, str]]]:
    """Request specs for the optional proxy. Empty unless an env var is set."""
    targets: list[tuple[str, dict[str, str], dict[str, str]]] = []
    worker = (os.environ.get("WISHLY_FETCH_PROXY_URL") or "").strip()
    if worker:
        secret = (os.environ.get("WISHLY_PROXY_SECRET") or "").strip()
        headers = {"WISHLY_PROXY_SECRET": secret} if secret else {}
        targets.append((worker, {"url": url}, headers))
    key = (os.environ.get("SCRAPER_API_KEY") or "").strip()
    if key:
        options = _scraperapi_options()
        params = {"api_key": key, "url": url, "country_code": "br", **options}
        max_cost = scraperapi_max_cost(options)
        if max_cost is not None:
            params["max_cost"] = str(max_cost)
        targets.append((SCRAPERAPI_ENDPOINT, params, {}))
    return targets


def fetch_via_proxy(url: str, timeout: float | None = None) -> FetchResult | None:
    """Fetch through a Worker or ScraperAPI. Does nothing when both env vars are unset.

    `timeout` overrides both waits; by default the Worker gets WORKER_TIMEOUT and
    ScraperAPI gets SCRAPER_API_TIMEOUT (PROXY_TIMEOUT when unset).
    """
    targets = proxy_targets(url)
    if not targets:
        return None
    last: FetchResult | None = None
    for endpoint, params, headers in targets:
        scraperapi = endpoint == SCRAPERAPI_ENDPOINT
        via = "scraperapi" if scraperapi else "proxy"
        # Only the host is logged: the ScraperAPI query string carries the API key.
        endpoint_host = urlparse(endpoint).hostname or "proxy"
        wait = timeout if timeout is not None else (scraperapi_timeout() if scraperapi else WORKER_TIMEOUT)
        try:
            with httpx.Client(follow_redirects=True, timeout=wait, headers=headers) as client:
                response = client.get(endpoint, params=params)
        except Exception as exc:
            # Only the exception type: httpx messages can carry the request URL, which holds the API key.
            logger.info("proxy failed endpoint=%s err=%s", endpoint_host, type(exc).__name__)
            continue
        if scraperapi and response.status_code in {401, 403} and b"max_cost" in (response.content or b"")[:2000]:
            logger.warning("scraperapi refused the request because it would cost more than max_cost")
        elif scraperapi and response.status_code in {401, 403}:
            logger.warning("scraperapi answered http=%s; check the key and the remaining credits", response.status_code)
        # The proxy URL has the API key in its query string and its host is not the store's, so the
        # result keeps the store URL. That URL is the base for relative image links and is stored in
        # scrape_error, which owners can read.
        last = _result_from_response(url, url, response.status_code, response.headers, response.content, via)
        logger.info("proxy status=%s via=%s len=%s endpoint=%s", last.status, via, len(last.html or ""), endpoint_host)
        if last.status and last.status < 400 and len(last.html or "") > 800:
            return last
    return last


def fetch_image(url: str, referer: str | None, timeout: float = 15.0) -> tuple[bytes, str]:
    ensure_public_url(url)
    headers = {
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Accept-Language": "pt-BR,pt;q=0.9",
        "User-Agent": BROWSER_HEADERS["User-Agent"],
    }
    if referer:
        headers["Referer"] = referer
    content, content_type = _image_via_curl(url, headers, timeout)
    if content is None:
        content, content_type = _image_via_httpx(url, headers, timeout)
    if content is None:
        raise RuntimeError("image fetch failed")
    if len(content) > MAX_IMAGE_BYTES:
        raise RuntimeError("image too large")
    media = _image_media_type(content, content_type or "")
    if media is None:
        raise RuntimeError("not an image")
    return content, media


_AMAZON_PROFILES = ("chrome136", "chrome131", "safari18_0", "chrome131_android")


def _looks_like_amazon_wall(html: str) -> bool:
    low = (html or "").lower()
    if "window.location.replace" in low and "/error/500" in low and len(low) < 2000:
        return True
    return any(token in low for token in ("validatecaptcha", "api-services-support@amazon.com", "opfcaptcha"))


def _amazon_curl(url: str, timeout: float) -> FetchResult | None:
    """Try a few TLS profiles. Amazon 503s are tiny, so the extra attempts stay cheap."""
    best: FetchResult | None = None
    language = {"Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8"}
    for profile in _AMAZON_PROFILES:
        try:
            result = _with_curl(url, timeout, profile=profile, headers=language)
        except (TimeoutError, ValueError):
            raise
        except Exception as exc:
            logger.info("amazon profile %s failed for %s err=%s", profile, url, type(exc).__name__)
            continue
        if _worth_keeping(result) and not _looks_like_amazon_wall(result.html):
            return result
        if best is None or len(result.html or "") > len(best.html or ""):
            best = result
    return best


def _with_curl(
    url: str, timeout: float, profile: str = "chrome131", headers: dict[str, str] | None = None
) -> FetchResult:
    from curl_cffi import requests as creq

    with creq.Session() as session:
        hop = follow_redirects(
            _curl_hop(session, profile, BROWSER_HEADERS if headers is None else headers, timeout, MAX_HTML_BYTES),
            url,
        )
    return _result_from_response(url, hop.url, hop.status, hop.headers, hop.body, "curl_cffi")


def _with_httpx(url: str, timeout: float) -> FetchResult:
    try:
        with httpx.Client(follow_redirects=False, timeout=timeout, headers=BROWSER_HEADERS, http2=True) as client:
            hop = follow_redirects(_httpx_hop(client, MAX_HTML_BYTES), url)
    except httpx.TimeoutException as exc:
        raise TimeoutError(str(exc)) from exc
    return _result_from_response(url, hop.url, hop.status, hop.headers, hop.body, "httpx")


def decode_body(content: bytes, content_encoding: str | None = None, charset: str | None = None) -> str:
    """Turn a response body into HTML, including gzip and brotli left compressed."""
    raw = content or b""
    encoding = (content_encoding or "").lower()
    if raw.startswith(b"\x1f\x8b"):
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError):
            # A body cut at MAX_HTML_BYTES while still compressed.
            logger.warning("gzip body could not be decoded")
    elif "br" in {part.strip() for part in encoding.split(",")} and raw[:1] not in {b"<", b" ", b"\n", b"\r", b"\t"}:
        try:
            import brotli
        except ImportError:
            brotli = None
        if brotli is not None:
            try:
                raw = brotli.decompress(raw)
            except Exception:
                logger.warning("brotli body could not be decoded")
    elif "deflate" in encoding or raw.startswith(b"\x78"):
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
    text_encoding = charset or "utf-8"
    if text_encoding in {"iso-8859-1", "latin-1"} and raw.startswith((b"<", b"\xef\xbb\xbf")):
        text_encoding = "utf-8"
    try:
        return raw.decode(text_encoding, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _result_from_response(
    url: str,
    final_url: str,
    status: int | None,
    headers: Any,
    content: bytes | str | None,
    via: str,
) -> FetchResult:
    ensure_public_url(final_url)
    ctype = ""
    if headers is not None:
        getter = getattr(headers, "get", None)
        ctype = (getter("content-type") or "") if getter else ""
    ctype = ctype.lower()
    if ctype and not any(token in ctype for token in ("html", "xml", "json", "text/", "octet-stream")):
        return FetchResult(
            True,
            url,
            final_url,
            status,
            "",
            "Esse link não parece uma página de produto.",
            via,
        )
    if isinstance(content, str):
        html = content
    else:
        encoding = ""
        charset = None
        if headers is not None:
            getter = getattr(headers, "get", None)
            if getter:
                encoding = getter("content-encoding") or ""
                if "charset=" in ctype:
                    charset = ctype.split("charset=", 1)[1].split(";", 1)[0].strip()
        html = decode_body(content or b"", encoding, charset)
    if len(html) > MAX_HTML_CHARS:
        html = html[:MAX_HTML_CHARS]
    return FetchResult(True, url, final_url, status, html, None, via)


def _image_via_curl(url: str, headers: dict[str, str], timeout: float) -> tuple[bytes | None, str | None]:
    try:
        from curl_cffi import requests as creq

        with creq.Session() as session:
            # One byte over the limit is enough for fetch_image to refuse the image.
            hop = follow_redirects(_curl_hop(session, "chrome131", headers, timeout, MAX_IMAGE_BYTES + 1), url)
    except Exception as exc:
        logger.info("image via curl_cffi failed err=%s", type(exc).__name__)
        return None, None
    return hop.body, _header(hop.headers, "content-type") or ""


def _image_via_httpx(url: str, headers: dict[str, str], timeout: float) -> tuple[bytes | None, str | None]:
    try:
        with httpx.Client(follow_redirects=False, timeout=timeout, headers=headers) as client:
            hop = follow_redirects(_httpx_hop(client, MAX_IMAGE_BYTES + 1), url)
    except Exception as exc:
        logger.info("image via httpx failed err=%s", type(exc).__name__)
        return None, None
    return hop.body, _header(hop.headers, "content-type")


def _image_media_type(content: bytes, header: str) -> str | None:
    header = header.split(";")[0].strip().lower()
    if header.startswith("image/") and header != "image/svg+xml":
        return header
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"GIF87a") or content.startswith(b"GIF89a"):
        return "image/gif"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    if len(content) > 12 and content[4:8] == b"ftyp":
        return "image/avif"
    return None
