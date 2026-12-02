import logging
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import fetch as fetch_module
from app.extractor import (
    BLOCKED_MESSAGE,
    NOT_FOUND_MESSAGE,
    PARSE_MESSAGE,
    RATE_LIMITED_MESSAGE,
    TIMEOUT_MESSAGE,
    clean_product_title,
    extract_html,
    extract_product,
    fallback_product_name,
    is_block_title,
    kabum_product_id,
    parse_price,
    product_from_kabum_catalog,
)
from app.fetch import (
    MAX_HTML_BYTES,
    MAX_HTML_CHARS,
    MAX_IMAGE_BYTES,
    TIMEOUT_ERROR,
    FetchResult,
    TooManyRedirects,
    _amazon_host,
    _check_httpx_peer,
    _curl_hop,
    _curl_pin,
    _Hop,
    _read_limited,
    ensure_public_url,
    fetch_via_proxy,
    follow_redirects,
    host_matches,
    proxy_targets,
    resolve_public_target,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("raw", "br_text", "expected"),
    [
        ("6196.39", False, 6196.39),
        (6196.39, False, 6196.39),
        ("R$ 6.196,39", True, 6196.39),
        ("R$\u00a0584,10", True, 584.10),
        ("1.299,90", True, 1299.90),
        ("649,00", True, 649.0),
        ("1,299.00", False, 1299.0),
        ("10,5", True, 10.5),
        ("1.299", True, 1299.0),
        ("", True, None),
        ("grátis", True, None),
        ("R$ 10,00 à vista", True, 10.0),
    ],
)
def test_parse_price(raw, br_text, expected):
    assert parse_price(raw, br_text=br_text) == expected


def test_gzip_body_is_decompressed_before_parsing():
    import gzip

    from app.fetch import decode_body

    page = _html("kabum.html").encode()
    html = decode_body(gzip.compress(page), "gzip")
    result = extract_html(html, "https://www.kabum.com.br/produto/953110")
    assert result.price == 6196.39
    assert "__NEXT" not in html[:2]


def test_kabum_jsonld_price_and_image():
    result = extract_html(_html("kabum.html"), "https://www.kabum.com.br/produto/953110")
    assert result.status == "ok"
    assert result.price == 6196.39
    assert result.currency == "BRL"
    assert result.price_source == "json-ld"
    assert result.image_url and "images.kabum.com.br" in result.image_url
    assert "large" in result.image_url


def test_kabum_next_data_prefers_discount_over_list_price():
    result = extract_html(_html("kabum_next.html"), "https://www.kabum.com.br/produto/520369")
    assert result.status == "ok"
    assert result.price == 2499.99
    assert result.currency == "BRL"
    assert result.price_source == "json:next-data"
    assert result.title and "5700X3D" in result.title
    assert result.image_url and "large.jpg" in result.image_url


def test_kabum_offer_list_and_product_meta():
    result = extract_html(_html("kabum_offers.html"), "https://www.kabum.com.br/produto/1")
    assert result.status == "ok"
    assert result.price == 189.90
    assert result.currency == "BRL"
    assert result.price_source == "json-ld"
    assert result.image_url and result.image_url.endswith("teclado-large.jpg")


def test_aggregate_offer_low_price():
    result = extract_html(_html("aggregate_offer.html"), "https://loja.example.com/mouse")
    assert result.price == 89.90
    assert result.currency == "BRL"
    assert result.image_url == "https://cdn.example.com/mouse-large.jpg"


def test_americanas_jsonld_and_meta():
    result = extract_html(
        _html("americanas.html"),
        "https://www.americanas.com.br/echo-dot-5ª-geracao-smart-speaker-com-alexa-8387649/p",
    )
    assert result.status == "ok"
    assert result.price == 616.55
    assert result.currency == "BRL"
    assert result.image_url and "vtexassets.com" in result.image_url


def test_amazon_captcha_page_is_a_block():
    html = """
    <html><body>
      <p>Para continuar, confirme que você não é um robô.</p>
      <form action="/errors/validateCaptcha"></form>
      <a href="mailto:api-services-support@amazon.com">suporte</a>
    </body></html>
    """
    result = extract_html(html, "https://www.amazon.com.br/dp/B0CHX1W1XY", status=200)
    assert result.status == "failed"
    assert result.message == BLOCKED_MESSAGE
    assert result.price is None
    assert result.image_url is None


def test_amazon_503_stub_is_a_block():
    html = '<html><script>window.location.replace("https://www.amazon.com.br/error/500");</script><body></body></html>'
    result = extract_html(html, "https://www.amazon.com.br/dp/B0CHX1W1XY", status=503)
    assert result.message == BLOCKED_MESSAGE
    assert "http-503" in (result.scrape_error or "")


def test_amazon_media_image_is_used_when_the_buy_box_is_missing():
    html = """
    <html><head><title>Fritadeira Philco | Amazon.com.br</title></head>
    <body><img src="https://m.media-amazon.com/images/I/71example._AC_SL1500_.jpg"></body></html>
    """
    result = extract_html(html, "https://www.amazon.com.br/dp/B0EXAMPLE")
    assert (result.image_url or "").endswith("_AC_SL1500_.jpg")
    assert result.message == PARSE_MESSAGE


def test_amazon_buy_box_not_list_price():
    result = extract_html(_html("amazon.html"), "https://www.amazon.com.br/dp/B09B8XVSDP")
    assert result.status == "ok"
    assert result.price == 584.10
    assert result.currency == "BRL"
    assert result.price_source == "html:amazon"
    assert result.image_url and result.image_url.endswith("_AC_SL1000_.jpg")


def test_open_graph_only():
    html = """
    <html><head>
      <meta property="og:title" content="Cadeira de escritório">
      <meta property="og:image" content="https://cdn.example.com/cadeira.jpg">
      <meta property="product:price:amount" content="899.90">
      <meta property="product:price:currency" content="BRL">
    </head><body></body></html>
    """
    result = extract_html(html, "https://loja.example.com/cadeira")
    assert result.price == 899.90
    assert result.currency == "BRL"
    assert result.image_url == "https://cdn.example.com/cadeira.jpg"
    assert result.price_source in {"opengraph", "meta"}


def test_microdata():
    html = """
    <html><body>
      <div itemscope itemtype="https://schema.org/Product">
        <span itemprop="name">Fone</span>
        <img itemprop="image" src="https://cdn.example.com/fone.jpg">
        <div itemprop="offers" itemscope itemtype="https://schema.org/Offer">
          <span itemprop="price" content="199.90">199,90</span>
          <span itemprop="priceCurrency" content="BRL">BRL</span>
        </div>
      </div>
    </body></html>
    """
    result = extract_html(html, "https://loja.example.com/fone")
    assert result.price == 199.90
    assert result.currency == "BRL"
    assert result.image_url == "https://cdn.example.com/fone.jpg"


def test_mercadolivre_saved_page():
    result = extract_html(_html("mercadolivre.html"), "https://www.mercadolivre.com.br/p/MLB25909879")
    assert result.status == "ok"
    assert result.price == 1299.90
    assert result.currency == "BRL"
    assert result.price_source == "html:mercadolivre"
    assert result.image_url and result.image_url.endswith("123-F.jpg")


def test_mercadolivre_andes_markup():
    html = """
    <html><head>
      <meta property="og:image" content="https://http2.mlstatic.com/D_NQ_NP_123-O.jpg">
    </head><body>
      <span class="andes-money-amount__fraction">1.299</span>
      <span class="andes-money-amount__cents">90</span>
    </body></html>
    """
    result = extract_html(html, "https://www.mercadolivre.com.br/produto/p/MLB1")
    assert result.status == "ok"
    assert result.price == 1299.90
    assert result.currency == "BRL"
    assert result.price_source == "html:mercadolivre"
    assert "mlstatic.com" in (result.image_url or "")


def test_next_data_product():
    html = """
    <html><body>
      <script id="__NEXT_DATA__" type="application/json">
      {"props":{"pageProps":{"product":{
        "name":"Kindle",
        "price":{"bestPrice":1034.1,"currency":"BRL"},
        "image":"https://cdn.example.com/kindle-large.jpg"
      }}}}
      </script>
    </body></html>
    """
    result = extract_html(html, "https://www.magazineluiza.com.br/kindle/p/1")
    assert result.status == "ok"
    assert result.price == 1034.1
    assert result.currency == "BRL"
    assert (result.image_url or "").endswith("kindle-large.jpg")
    assert result.price_source == "json:next-data"


def test_visible_brl_text_fallback():
    html = "<html><body><p>Por apenas R$ 42,50 à vista</p><img src='https://cdn.example.com/x-large.jpg'></body></html>"
    result = extract_html(html, "https://loja.example.com/x")
    assert result.price == 42.50
    assert result.currency == "BRL"
    assert result.image_url == "https://cdn.example.com/x-large.jpg"


def test_magalu_block_page_has_no_price():
    result = extract_html(
        _html("magalu_block.html"),
        "https://www.magazineluiza.com.br/kindle/p/238872100",
        status=403,
        final_url="https://www.magazineluiza.com.br/kindle/p/238872100",
    )
    assert result.status == "failed"
    assert result.price is None
    assert result.image_url is None
    assert result.message == "Essa loja bloqueia a busca automática; edite o preço manualmente"


def test_mercadolivre_verification_page():
    html = "<html><head><title>Mercado Libre</title></head><body>account-verification</body></html>"
    result = extract_html(
        html,
        "https://www.mercadolivre.com.br/p/MLB1",
        final_url="https://www.mercadolivre.com.br/gz/account-verification?go=1",
    )
    assert result.status == "failed"
    assert "Mercado Livre" in (result.message or "")


def test_mercadolivre_challenge_page_is_a_block_without_the_logo():
    # Real reCAPTCHA interstitial served with HTTP 200 at the product URL; its og:image is the store logo.
    url = "https://www.mercadolivre.com.br/amazon-kindle-paperwhite/p/MLB25909879"
    result = extract_html(_html("mercadolivre_challenge.html"), url, status=200, final_url=url)
    assert result.status == "failed"
    assert result.image_url is None
    assert result.image_source is None
    assert result.title is None
    assert (result.scrape_error or "").startswith("blocked reason=mercadolivre-challenge")
    assert "Mercado Livre" in (result.message or "")


def test_akamai_challenge_page_with_http_200_is_a_block():
    url = "https://www.magazineluiza.com.br/kindle/p/238872100"
    result = extract_html(_html("magalu_challenge.html"), url, status=200, final_url=url)
    assert result.status == "failed"
    assert result.image_url is None
    assert result.message == BLOCKED_MESSAGE
    assert (result.scrape_error or "").startswith("blocked reason=akamai-challenge")


def test_challenge_page_with_http_200_retries_through_the_proxy(monkeypatch):
    from app.fetch import FetchResult

    monkeypatch.setattr("app.extractor.fetch_kabum_product", lambda url: (None, ""))
    monkeypatch.setattr(
        "app.extractor.fetch_html",
        lambda url, timeout=10: FetchResult(
            True, url, url, 200, _html("mercadolivre_challenge.html"), None, "curl_cffi"
        ),
    )
    page = """<html><head>
      <title>Kindle Paperwhite | Mercado Livre</title>
      <meta property="product:price:amount" content="899.00">
      <meta property="og:image" content="https://http2.mlstatic.com/D_NQ_NP_kindle-O.webp">
    </head></html>"""
    calls = {"n": 0}

    def proxy(url, timeout=20):
        calls["n"] += 1
        return FetchResult(True, url, url, 200, page, None, "proxy")

    monkeypatch.setattr("app.fetch.fetch_via_proxy", proxy)
    result = extract_product("https://www.mercadolivre.com.br/kindle/p/MLB25909879")
    assert calls["n"] == 1
    assert result.price == 899.00
    assert result.image_url == "https://http2.mlstatic.com/D_NQ_NP_kindle-O.webp"


def test_akamai_mention_inside_a_script_is_not_a_block():
    html = "<html><head><script>akamai access denied</script><title>TV AOC</title></head><body><p>Sem preço visível</p></body></html>"
    result = extract_html(html, "https://www.kabum.com.br/produto/1071513/smart-tv", status=200)
    assert result.message == PARSE_MESSAGE
    assert (result.scrape_error or "").startswith("parse")


def test_kabum_catalog_prefers_discount_and_cleans_title():
    result = product_from_kabum_catalog(
        {
            "attributes": {
                "title": "Smart Tv 50u7066 - KaBuM!",
                "price": 2080,
                "price_with_discount": 1788.8,
                "images": ["https://images.kabum.com.br/xlarge.jpg"],
            }
        },
        "https://www.kabum.com.br/produto/1071513/smart-tv-50u7066-78g",
    )
    assert result is not None
    assert result.price == 1788.8
    assert result.currency == "BRL"
    assert result.title == "Smart Tv 50u7066"
    assert (result.image_url or "").endswith("xlarge.jpg")
    assert result.price_source == "kabum-api"


def test_kabum_api_is_used_before_the_html_page(monkeypatch):
    monkeypatch.setattr(
        "app.extractor.fetch_kabum_product",
        lambda url: (
            product_from_kabum_catalog(
                {
                    "attributes": {
                        "title": "Smart Tv",
                        "price_with_discount": 1788.8,
                        "images": ["https://images.kabum.com.br/a.jpg"],
                    }
                },
                url,
            ),
            "ok kabum-api",
        ),
    )

    def explode(_url):
        raise AssertionError("html fetch")

    monkeypatch.setattr("app.extractor.fetch_html", explode)
    result = extract_product("https://www.kabum.com.br/produto/1071513/smart-tv-50u7066-78g")
    assert result.price == 1788.8
    assert result.via == "kabum-api"


def test_slug_becomes_a_readable_fallback_name():
    assert (
        fallback_product_name(
            "https://www.kabum.com.br/produto/1071513/smart-tv-50u7066-78g-dled-50-4k-wi-fi-roku-tv-aoc"
        )
        == "Smart Tv 50u7066 78g Dled 50 4k Wi Fi Roku Tv Aoc"
    )


@pytest.mark.parametrize(
    "title",
    ["Access Denied", "Just a moment...", "Attention Required", "Robot Check", "403 Forbidden"],
)
def test_block_titles_are_discarded(title):
    assert is_block_title(title)
    assert clean_product_title(title) == ""
    html = f"<html><head><title>{title}</title></head><body>{title}</body></html>"
    result = extract_html(
        html,
        "https://www.kabum.com.br/produto/1071513/smart-tv-50u7066-78g-dled-50-4k-wi-fi-roku-tv-aoc",
        status=403,
    )
    assert result.title is None
    assert result.status == "failed"


def test_proxy_stays_off_until_configured(monkeypatch):
    monkeypatch.delenv("WISHLY_FETCH_PROXY_URL", raising=False)
    monkeypatch.delenv("SCRAPER_API_KEY", raising=False)
    assert proxy_targets("https://www.kabum.com.br/produto/1") == []
    assert fetch_via_proxy("https://www.kabum.com.br/produto/1") is None


def test_scraperapi_options_are_whitelisted(monkeypatch):
    monkeypatch.delenv("WISHLY_FETCH_PROXY_URL", raising=False)
    monkeypatch.setenv("SCRAPER_API_KEY", "chave")
    monkeypatch.setenv(
        "SCRAPER_API_PARAMS",
        "render=true&premium=true&api_key=roubada&url=http://evil.example&country_code=BR&device_type=tablet",
    )
    params = proxy_targets("https://www.kabum.com.br/produto/1")[0][1]
    assert params["api_key"] == "chave"
    assert params["url"] == "https://www.kabum.com.br/produto/1"
    assert params["render"] == "true"
    assert params["premium"] == "true"
    assert params["country_code"] == "br"
    assert "device_type" not in params
    monkeypatch.setenv("SCRAPER_API_PARAMS", "premium=true&ultra_premium=true")
    params = proxy_targets("https://www.kabum.com.br/produto/1")[0][1]
    assert params["ultra_premium"] == "true"
    assert "premium" not in params


class _FakeProxyClient:
    seen: dict = {}

    def __init__(self, **kwargs):
        _FakeProxyClient.seen["client"] = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, endpoint, params):
        class Response:
            url = f"{endpoint}?api_key=SEGREDO-DA-CHAVE&url={params['url']}"
            status_code = 200
            headers = {"content-type": "text/html"}
            content = (
                b"<html><head><title>Kindle</title>"
                b'<meta property="product:price:amount" content="899.00">'
                b'</head><body><img class="ui-pdp-image" src="/img/kindle.jpg">' + b"x" * 900 + b"</body></html>"
            )

        return Response()


def test_scraperapi_result_keeps_the_store_url_and_hides_the_key(monkeypatch):
    monkeypatch.delenv("WISHLY_FETCH_PROXY_URL", raising=False)
    monkeypatch.setenv("SCRAPER_API_KEY", "SEGREDO-DA-CHAVE")
    monkeypatch.setattr("app.fetch.httpx.Client", _FakeProxyClient)
    monkeypatch.setattr("app.fetch.ensure_public_url", lambda value: value)
    url = "https://www.mercadolivre.com.br/kindle/p/MLB1"
    fetched = fetch_via_proxy(url)
    assert fetched is not None and fetched.via == "scraperapi"
    assert fetched.final_url == url
    assert _FakeProxyClient.seen["client"]["timeout"] >= 60
    result = extract_html(fetched.html, url, final_url=fetched.final_url)
    assert result.price == 899.0
    assert "SEGREDO" not in (result.scrape_error or "")
    assert result.image_url == "https://www.mercadolivre.com.br/img/kindle.jpg"


def test_proxy_targets_worker_then_scraperapi(monkeypatch):
    monkeypatch.setenv("WISHLY_FETCH_PROXY_URL", "https://wishly.example.workers.dev")
    monkeypatch.setenv("WISHLY_PROXY_SECRET", "segredo")
    monkeypatch.setenv("SCRAPER_API_KEY", "chave")
    targets = proxy_targets("https://www.kabum.com.br/produto/1")
    assert targets[0][0] == "https://wishly.example.workers.dev"
    assert targets[0][1]["url"].startswith("https://www.kabum.com.br/")
    assert targets[0][2]["WISHLY_PROXY_SECRET"] == "segredo"
    assert targets[1][0] == "https://api.scraperapi.com/"
    assert targets[1][1]["api_key"] == "chave"


def test_blocked_page_retries_through_the_proxy_when_configured(monkeypatch):
    monkeypatch.setenv("WISHLY_FETCH_PROXY_URL", "https://wishly.example.workers.dev")
    monkeypatch.setattr("app.extractor.fetch_kabum_product", lambda url: (None, "kabum-api products http=403"))
    monkeypatch.setattr(
        "app.extractor.fetch_html",
        lambda url, timeout=10: __import__("app.fetch", fromlist=["FetchResult"]).FetchResult(
            True, url, url, 403, "<html><title>Access Denied</title></html>", None, "curl_cffi"
        ),
    )
    calls = {"n": 0}

    def proxy(url, timeout=20):
        calls["n"] += 1
        from app.fetch import FetchResult

        page = """<html><head>
          <title>Smart Tv 50u7066</title>
          <meta property="product:price:amount" content="1788.80">
          <meta property="product:price:currency" content="BRL">
          <meta property="og:image" content="https://images.kabum.com.br/tv.jpg">
        </head></html>"""
        return FetchResult(True, url, url, 200, page, None, "proxy")

    monkeypatch.setattr("app.fetch.fetch_via_proxy", proxy)
    result = extract_product("https://www.kabum.com.br/produto/1071513/smart-tv-50u7066-78g")
    assert calls["n"] == 1
    assert result.price == 1788.80
    assert result.title == "Smart Tv 50u7066"
    assert "via-proxy" in (result.scrape_error or "")


def test_private_urls_are_rejected():
    for url in (
        "http://127.0.0.1/secret",
        "http://localhost/x",
        "http://10.1.2.3/x",
        "http://192.168.0.8/x",
        "http://169.254.169.254/latest",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            ensure_public_url(url)


# --- Link rules, redirects and byte limits (no network: DNS and transports are faked) ---

PUBLIC_IP = "93.184.215.14"


def _duck(fake: object) -> Any:
    """Hand a hand-written fake to code that is typed for a library object."""
    return fake


def _fake_dns(monkeypatch, table: dict[str, list[str]]) -> None:
    def getaddrinfo(host, port, *args, **kwargs):
        if host not in table:
            raise socket.gaierror(f"unknown host {host}")
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))
            for ip in table[host]
        ]

    monkeypatch.setattr("app.fetch.socket.getaddrinfo", getaddrinfo)


def test_odd_ports_and_embedded_credentials_are_rejected(monkeypatch):
    _fake_dns(monkeypatch, {"loja.example": [PUBLIC_IP]})
    assert ensure_public_url("https://loja.example/p/1") == "https://loja.example/p/1"
    assert ensure_public_url("https://loja.example:443/p/1") == "https://loja.example:443/p/1"
    assert ensure_public_url("http://loja.example:80/p/1") == "http://loja.example:80/p/1"
    for url in ("https://loja.example:8080/p/1", "http://loja.example:22/", "https://loja.example:99999/"):
        with pytest.raises(ValueError, match="sem porta especial"):
            ensure_public_url(url)
    for url in ("https://a:b@loja.example/x", "https://admin@loja.example/x"):
        with pytest.raises(ValueError, match="usuário e senha"):
            ensure_public_url(url)


def test_local_ipv6_and_mixed_dns_answers_are_rejected(monkeypatch):
    for url in (
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[fc00::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://app.localhost/",
    ):
        with pytest.raises(ValueError):
            ensure_public_url(url)
    # One internal answer among public ones is enough to refuse the host.
    _fake_dns(
        monkeypatch, {"rebind.example": [PUBLIC_IP, "10.0.0.8"], "loja.example": [PUBLIC_IP, "2606:4700::6810:84e5"]}
    )
    with pytest.raises(ValueError, match="rede interna"):
        ensure_public_url("https://rebind.example/p")
    target = resolve_public_target("https://loja.example/p")
    assert target.host == "loja.example"
    assert target.port == 443
    assert set(target.ips) == {PUBLIC_IP, "2606:4700::6810:84e5"}


def test_store_domains_match_on_label_boundaries():
    assert host_matches("www.amazon.com.br", "amazon.com.br")
    assert host_matches("AMAZON.COM.", "amazon.com")
    assert not host_matches("amazon.evil.com", "amazon.com")
    assert not host_matches("evilamazon.com", "amazon.com")
    assert _amazon_host("https://www.amazon.com.br/dp/B09B8XVSDP")
    assert _amazon_host("https://amazon.de/dp/1")
    assert not _amazon_host("https://amazon.evil.com/dp/1")
    assert not _amazon_host("https://www.amazon.com.br.evil.com/dp/1")
    assert kabum_product_id("https://www.kabum.com.br/produto/953110/ps5") == "953110"
    assert kabum_product_id("https://kabum.evil.com/produto/953110/ps5") is None
    assert kabum_product_id("https://www.kabum.com.br.evil.com/produto/953110") is None


def _hop(url, status=200, location=None, body=b"<html>ok</html>"):
    return _Hop(url, status, {"location": location} if location else {}, body)


def test_redirect_to_an_internal_address_stops_before_the_second_request(monkeypatch):
    _fake_dns(monkeypatch, {"loja.example": [PUBLIC_IP]})
    seen = []

    def get_once(url, target):
        seen.append(url)
        return _hop(url, 302, "http://169.254.169.254/latest/meta-data/")

    with pytest.raises(ValueError, match="rede interna"):
        follow_redirects(get_once, "https://loja.example/p/1")
    assert seen == ["https://loja.example/p/1"]


def test_redirect_to_an_odd_port_is_refused(monkeypatch):
    _fake_dns(monkeypatch, {"loja.example": [PUBLIC_IP]})
    seen = []

    def get_once(url, target):
        seen.append(url)
        return _hop(url, 301, "https://loja.example:6379/")

    with pytest.raises(ValueError, match="sem porta especial"):
        follow_redirects(get_once, "https://loja.example/p/1")
    assert len(seen) == 1


def test_redirects_resolve_relative_locations_and_stop_after_five(monkeypatch):
    _fake_dns(monkeypatch, {"loja.example": [PUBLIC_IP], "cdn.example": [PUBLIC_IP]})
    seen = []

    def get_once(url, target):
        seen.append((url, target.host))
        if url.endswith("/p/1"):
            return _hop(url, 301, "/p/2")
        if url.endswith("/p/2"):
            return _hop(url, 307, "https://cdn.example/p/3")
        return _hop(url, 200, body=b"<html>final</html>")

    final = follow_redirects(get_once, "https://loja.example/p/1")
    assert final.url == "https://cdn.example/p/3"
    assert final.body == b"<html>final</html>"
    assert seen == [
        ("https://loja.example/p/1", "loja.example"),
        ("https://loja.example/p/2", "loja.example"),
        ("https://cdn.example/p/3", "cdn.example"),
    ]

    loops = []

    def endless(url, target):
        loops.append(url)
        return _hop(url, 302, f"/hop/{len(loops)}")

    with pytest.raises(TooManyRedirects):
        follow_redirects(endless, "https://loja.example/start")
    assert len(loops) == 6


def test_read_limited_cuts_the_body():
    assert _read_limited([b"aaaa", b"", b"bbbb"], 6) == (b"aaaabb", True)
    assert _read_limited([b"aaaa", b"bbbb"], 8) == (b"aaaabbbb", False)


def test_curl_hop_pins_checked_addresses_and_refuses_an_internal_peer():
    from curl_cffi import CurlOpt

    target = fetch_module.PublicTarget("loja.example", 443, (PUBLIC_IP, "2606:4700::1"))
    assert _curl_pin(target) == f"loja.example:443:{PUBLIC_IP},[2606:4700::1]"

    class Response:
        status_code = 200
        headers = {"content-type": "text/html"}

        def __init__(self, ip):
            self.primary_ip = ip
            self.closed = False

        def iter_content(self):
            yield b"<html>" + b"x" * 10 + b"</html>"

        def close(self):
            self.closed = True

    class Session:
        def __init__(self, ip):
            self.ip = ip
            self.curl_options = None
            self.calls = []
            self.responses = []

        def get(self, url, **kwargs):
            self.calls.append(kwargs)
            response = Response(self.ip)
            self.responses.append(response)
            return response

    good = Session(PUBLIC_IP)
    hop = _curl_hop(_duck(good), "chrome131", {}, 5, 100)("https://loja.example/p", target)
    assert hop.body.startswith(b"<html>")
    assert good.curl_options == {CurlOpt.RESOLVE: [f"loja.example:443:{PUBLIC_IP},[2606:4700::1]"]}
    assert good.calls[0]["allow_redirects"] is False
    assert good.calls[0]["stream"] is True
    assert good.responses[0].closed

    bad = Session("10.1.2.3")
    with pytest.raises(ValueError, match="rede interna"):
        _curl_hop(_duck(bad), "chrome131", {}, 5, 100)("https://loja.example/p", target)
    assert bad.responses[0].closed


def test_httpx_peer_check_refuses_an_internal_address():
    class Stream:
        def __init__(self, address):
            self.address = address

        def get_extra_info(self, name):
            return self.address if name == "server_addr" else None

    class Response:
        def __init__(self, address):
            self.extensions = {"network_stream": Stream(address)}

    _check_httpx_peer(_duck(Response((PUBLIC_IP, 443))), "loja.example")
    with pytest.raises(ValueError, match="rede interna"):
        _check_httpx_peer(_duck(Response(("127.0.0.1", 443))), "loja.example")

    class NoStream:
        extensions: dict = {}

    class Broken:
        def get_extra_info(self, name):
            raise AttributeError(name)

    class BrokenStream:
        extensions = {"network_stream": Broken()}

    # Without the connected address the body is never read.
    for response in (NoStream(), BrokenStream(), Response(None)):
        with pytest.raises(fetch_module.UnverifiedPeer):
            _check_httpx_peer(_duck(response), "loja.example")


def test_unverified_httpx_peer_is_a_network_failure_not_a_page(monkeypatch):
    _fake_dns(monkeypatch, {"loja.example": [PUBLIC_IP]})

    def curl_down(url, timeout, **kwargs):
        raise OSError("curl down")

    monkeypatch.setattr("app.fetch._with_curl", curl_down)
    real_client = httpx.Client

    def client(*args, **kwargs):
        kwargs.pop("http2", None)
        kwargs["transport"] = httpx.MockTransport(
            lambda request: httpx.Response(200, html="<html>" + "x" * 900 + "</html>")
        )
        return real_client(*args, **kwargs)

    monkeypatch.setattr("app.fetch.httpx.Client", client)
    result = fetch_module.fetch_html("https://loja.example/p/1")
    assert result.html == ""
    assert result.status is None


def test_extraction_results_are_immutable():
    import dataclasses

    result = extract_html("<html><head><title>Copo</title></head></html>", "https://loja.example/p/1")
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(result, "price", 10.0)
    fetched = FetchResult(
        True, "https://loja.example/p/1", "https://loja.example/p/1", 200, "<html></html>", None, "test"
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(fetched, "html", "outra")


def _mock_httpx(monkeypatch, handler):
    real_client = httpx.Client

    def client(*args, **kwargs):
        kwargs.pop("http2", None)
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("app.fetch.httpx.Client", client)
    # A mocked transport has no socket, so it reports no address; the real check fails closed.
    monkeypatch.setattr("app.fetch._peer_address", lambda response: PUBLIC_IP)


def test_httpx_follows_checked_redirects_and_cuts_huge_pages(monkeypatch):
    _fake_dns(monkeypatch, {"loja.example": [PUBLIC_IP]})
    requested = []
    huge = b"<html><body>" + b"a" * (MAX_HTML_BYTES + 500_000) + b"</body></html>"

    def handler(request):
        requested.append(str(request.url))
        if request.url.path == "/p/1":
            return httpx.Response(301, headers={"location": "/p/2"})
        if request.url.path == "/p/2":
            return httpx.Response(200, headers={"content-type": "text/html"}, content=huge)
        if request.url.path == "/to-internal":
            return httpx.Response(302, headers={"location": "http://10.0.0.5/admin"})
        return httpx.Response(404)

    _mock_httpx(monkeypatch, handler)
    result = fetch_module._with_httpx("https://loja.example/p/1", 5)
    assert result.status == 200
    assert result.final_url == "https://loja.example/p/2"
    assert len(result.html) == MAX_HTML_CHARS
    assert requested == ["https://loja.example/p/1", "https://loja.example/p/2"]

    requested.clear()
    with pytest.raises(ValueError, match="rede interna"):
        fetch_module._with_httpx("https://loja.example/to-internal", 5)
    assert requested == ["https://loja.example/to-internal"]


def test_image_download_stops_at_the_size_limit(monkeypatch):
    _fake_dns(monkeypatch, {"img.example": [PUBLIC_IP]})
    monkeypatch.setattr("app.fetch._image_via_curl", lambda url, headers, timeout: (None, None))
    streamed = {"bytes": 0}

    def chunks():
        for _ in range(12):
            streamed["bytes"] += 1_000_000
            yield b"\xff" * 1_000_000

    def handler(request):
        if request.url.path == "/small.jpg":
            return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"\xff\xd8\xff\xe0small")
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=chunks())

    _mock_httpx(monkeypatch, handler)
    content, media = fetch_module.fetch_image("https://img.example/small.jpg", referer=None)
    assert media == "image/jpeg"
    assert content.startswith(b"\xff\xd8\xff")
    with pytest.raises(RuntimeError, match="too large"):
        fetch_module.fetch_image("https://img.example/huge.jpg", referer=None)
    assert streamed["bytes"] <= MAX_IMAGE_BYTES + 1_000_000


# --- Failure classes ---


def test_missing_page_is_not_found_without_the_store_logo():
    url = "https://www.loja.example/produto/saiu-de-linha"
    result = extract_html(_html("store_404.html"), url, status=404, final_url=url)
    assert result.status == "failed"
    assert result.kind == "not_found"
    assert result.message == NOT_FOUND_MESSAGE
    assert result.image_url is None
    assert (result.scrape_error or "").startswith("not_found reason=http-404")


def test_rate_limit_and_timeout_have_their_own_retry_messages(monkeypatch):
    url = "https://www.loja.example/produto/1"
    limited = extract_html("<html><title>Too Many Requests</title><body>slow down</body></html>", url, status=429)
    assert limited.kind == "rate_limited"
    assert limited.message == RATE_LIMITED_MESSAGE
    assert "Tentar de novo" in RATE_LIMITED_MESSAGE
    assert "Tentar de novo" in TIMEOUT_MESSAGE
    assert "bloque" not in RATE_LIMITED_MESSAGE.lower()

    monkeypatch.setattr("app.extractor.fetch_kabum_product", lambda url: (None, ""))
    monkeypatch.setattr(
        "app.extractor.fetch_html",
        lambda url, timeout=10: FetchResult(False, url, url, None, "", TIMEOUT_ERROR, "curl_cffi"),
    )
    called = []
    monkeypatch.setattr("app.fetch.fetch_via_proxy", lambda url, timeout=None: called.append(url))
    slow = extract_product(url)
    assert slow.kind == "timeout"
    assert slow.status == "failed"
    assert slow.message == TIMEOUT_MESSAGE
    assert called == []


def test_magalu_403_page_is_a_block():
    url = "https://www.magazineluiza.com.br/kindle/p/238872100"
    result = extract_html(_html("magalu_blocked_403.html"), url, status=403, final_url=url)
    assert result.kind == "blocked"
    assert result.message == BLOCKED_MESSAGE
    assert result.image_url is None


def test_cloudflare_interstitial_is_a_block_but_its_probe_script_is_not():
    url = "https://www.pichau.com.br/produto/1"
    interstitial = (
        "<html><head><title>Just a moment...</title></head><body>"
        "<script>window._cf_chl_opt={cvId:'3'};</script></body></html>"
    )
    blocked = extract_html(interstitial, url, status=200)
    assert blocked.kind == "blocked"
    assert blocked.message == BLOCKED_MESSAGE
    normal = (
        "<html><head><title>Placa de vídeo | Pichau</title>"
        '<meta property="product:price:amount" content="2999.90">'
        '<meta property="og:image" content="https://media.pichau.com.br/placa.jpg">'
        '</head><body><script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></body></html>'
    )
    ok = extract_html(normal, url, status=200)
    assert ok.status == "ok"
    assert ok.price == 2999.90
    assert ok.currency == "BRL"


def test_akamai_challenge_and_rate_limit_retry_through_the_proxy(monkeypatch):
    monkeypatch.setattr("app.extractor.fetch_kabum_product", lambda url: (None, ""))
    page = """<html><head><title>Kindle | Magazine Luiza</title>
      <meta property="product:price:amount" content="799.00">
      <meta property="og:image" content="https://a-static.mlcdn.com.br/kindle.jpg">
    </head></html>"""
    calls = []

    def proxy(url, timeout=None):
        calls.append(url)
        return FetchResult(True, url, url, 200, page, None, "scraperapi")

    monkeypatch.setattr("app.fetch.fetch_via_proxy", proxy)
    url = "https://www.magazineluiza.com.br/kindle/p/238872100"
    for status, html in ((200, _html("magalu_challenge.html")), (429, "<html><body>too many</body></html>")):
        monkeypatch.setattr(
            "app.extractor.fetch_html",
            lambda url, timeout=10, status=status, html=html: FetchResult(
                True, url, url, status, html, None, "curl_cffi"
            ),
        )
        result = extract_product(url)
        assert result.price == 799.0
        assert result.proxy_used is True
        assert (result.scrape_error or "").endswith("via-proxy")
    assert len(calls) == 2

    calls.clear()
    skipped = extract_product(url, allow_proxy=False)
    assert calls == []
    assert skipped.kind == "rate_limited"
    assert skipped.proxy_used is False


# --- ScraperAPI ---


class _RecordingProxyClient:
    """Stands in for httpx.Client in fetch_via_proxy and answers like the proxy would."""

    calls: list = []
    answer: tuple = (200, b"")

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, endpoint, params):
        _RecordingProxyClient.calls.append(
            {"endpoint": endpoint, "params": dict(params), "timeout": self.kwargs.get("timeout")}
        )
        status, body = _RecordingProxyClient.answer
        if status is None:
            raise httpx.ConnectError(f"failed {endpoint}?api_key={params.get('api_key')}")

        class Response:
            url = f"{endpoint}?api_key={params.get('api_key')}&url={params['url']}"
            status_code = status
            headers = {"content-type": "text/html"}
            content = body

        return Response()


def _proxy_client(monkeypatch, status, content):
    _RecordingProxyClient.calls = []
    _RecordingProxyClient.answer = (status, content)
    monkeypatch.setattr("app.fetch.httpx.Client", _RecordingProxyClient)


def test_scraperapi_max_cost_follows_the_chosen_options(monkeypatch):
    monkeypatch.delenv("WISHLY_FETCH_PROXY_URL", raising=False)
    monkeypatch.delenv("SCRAPER_API_PARAMS", raising=False)
    monkeypatch.delenv("SCRAPER_API_MAX_COST", raising=False)
    monkeypatch.setenv("SCRAPER_API_KEY", "chave")
    url = "https://www.kabum.com.br/produto/1"
    assert proxy_targets(url)[0][1]["max_cost"] == "10"
    monkeypatch.setenv("SCRAPER_API_PARAMS", "premium=true&render=true")
    assert proxy_targets(url)[0][1]["max_cost"] == "25"
    monkeypatch.setenv("SCRAPER_API_PARAMS", "ultra_premium=true")
    assert proxy_targets(url)[0][1]["max_cost"] == "30"
    monkeypatch.setenv("SCRAPER_API_MAX_COST", "5")
    assert proxy_targets(url)[0][1]["max_cost"] == "5"
    monkeypatch.setenv("SCRAPER_API_MAX_COST", "0")
    assert "max_cost" not in proxy_targets(url)[0][1]
    monkeypatch.setenv("SCRAPER_API_MAX_COST", "muito")
    assert proxy_targets(url)[0][1]["max_cost"] == "30"


def test_worker_and_scraperapi_get_their_own_timeouts(monkeypatch):
    _fake_dns(monkeypatch, {"www.kabum.com.br": [PUBLIC_IP]})
    monkeypatch.setenv("WISHLY_FETCH_PROXY_URL", "https://wishly.example.workers.dev")
    monkeypatch.setenv("SCRAPER_API_KEY", "chave")
    monkeypatch.delenv("SCRAPER_API_TIMEOUT", raising=False)
    _proxy_client(monkeypatch, 403, b"<html>Access Denied</html>")
    fetch_via_proxy("https://www.kabum.com.br/produto/1")
    assert [call["timeout"] for call in _RecordingProxyClient.calls] == [20.0, 65.0]
    monkeypatch.setenv("SCRAPER_API_TIMEOUT", "30")
    _RecordingProxyClient.calls = []
    fetch_via_proxy("https://www.kabum.com.br/produto/1")
    assert _RecordingProxyClient.calls[1]["timeout"] == 30.0


def test_blocked_store_reads_through_scraperapi_without_leaking_the_key(monkeypatch, caplog):
    key = "CHAVE-SECRETA-123"
    _fake_dns(monkeypatch, {"www.kabum.com.br": [PUBLIC_IP]})
    monkeypatch.delenv("WISHLY_FETCH_PROXY_URL", raising=False)
    monkeypatch.delenv("SCRAPER_API_PARAMS", raising=False)
    monkeypatch.delenv("SCRAPER_API_MAX_COST", raising=False)
    monkeypatch.setenv("SCRAPER_API_KEY", key)
    monkeypatch.setattr("app.extractor.fetch_kabum_product", lambda url: (None, "kabum-api products http=403"))
    monkeypatch.setattr(
        "app.extractor.fetch_html",
        lambda url, timeout=10: FetchResult(
            True, url, url, 403, "<html><title>Access Denied</title></html>", None, "curl_cffi"
        ),
    )
    page = (
        b"<html><head><title>Smart TV 50 | KaBuM!</title>"
        b'<meta property="product:price:amount" content="1788.80">'
        b'</head><body><img class="produto" src="/fotos/tv-gg.jpg">' + b"x" * 900 + b"</body></html>"
    )
    _proxy_client(monkeypatch, 200, page)
    url = "https://www.kabum.com.br/produto/1071513/smart-tv"
    with caplog.at_level(logging.INFO):
        result = extract_product(url)
    assert result.price == 1788.8
    assert result.currency == "BRL"
    assert result.image_url == "https://www.kabum.com.br/fotos/tv-gg.jpg"
    assert result.final_url == url
    assert result.via == "scraperapi"
    assert result.proxy_used is True
    assert (result.scrape_error or "").endswith("via-proxy")
    assert _RecordingProxyClient.calls[0]["params"]["max_cost"] == "10"
    assert key not in (result.scrape_error or "")
    assert key not in (result.final_url or "")
    assert key not in caplog.text

    caplog.clear()
    _proxy_client(monkeypatch, None, b"")
    with caplog.at_level(logging.INFO):
        failed = extract_product(url)
    assert failed.kind == "blocked"
    assert key not in caplog.text
    assert key not in (failed.scrape_error or "")


def test_scraperapi_max_cost_refusal_stays_blocked(monkeypatch, caplog):
    _fake_dns(monkeypatch, {"www.magazineluiza.com.br": [PUBLIC_IP]})
    monkeypatch.delenv("WISHLY_FETCH_PROXY_URL", raising=False)
    monkeypatch.setenv("SCRAPER_API_KEY", "chave")
    monkeypatch.setattr(
        "app.extractor.fetch_html",
        lambda url, timeout=10: FetchResult(True, url, url, 200, _html("magalu_challenge.html"), None, "httpx"),
    )
    refusal = b"This request exceeds your max_cost. You can view the cost per request in your response header."
    _proxy_client(monkeypatch, 403, refusal)
    with caplog.at_level(logging.WARNING):
        result = extract_product("https://www.magazineluiza.com.br/kindle/p/238872100")
    assert result.status == "failed"
    assert result.kind == "blocked"
    assert result.message == BLOCKED_MESSAGE
    assert result.proxy_used is True
    assert (result.scrape_error or "").endswith("proxy-still-blocked")
    assert "max_cost" in caplog.text
