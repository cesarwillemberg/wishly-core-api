from pathlib import Path

import pytest

from app.extractor import (
    BLOCKED_MESSAGE,
    PARSE_MESSAGE,
    clean_product_title,
    extract_html,
    extract_product,
    fallback_product_name,
    is_block_title,
    parse_price,
    product_from_kabum_catalog,
)
from app.fetch import fetch_via_proxy, proxy_targets
from app.fetch import ensure_public_url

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
    assert result.image_url.endswith("_AC_SL1500_.jpg")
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
    assert "mlstatic.com" in result.image_url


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
    assert result.image_url.endswith("kindle-large.jpg")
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
        lambda url, timeout=10: FetchResult(True, url, url, 200, _html("mercadolivre_challenge.html"), None, "curl_cffi"),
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
    assert result.image_url.endswith("xlarge.jpg")
    assert result.price_source == "kabum-api"


def test_kabum_api_is_used_before_the_html_page(monkeypatch):
    monkeypatch.setattr(
        "app.extractor.fetch_kabum_product",
        lambda url: (
            product_from_kabum_catalog(
                {"attributes": {"title": "Smart Tv", "price_with_discount": 1788.8, "images": ["https://images.kabum.com.br/a.jpg"]}},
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

    def get(self, endpoint, params=None):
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
