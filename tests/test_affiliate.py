"""Affiliate links: `buy_url` carries the store's code; the saved link never changes."""

from urllib.parse import parse_qs, unquote, urlparse

import pytest

from app.affiliate import buy_url


@pytest.fixture()
def codes(monkeypatch):
    monkeypatch.setenv("AFFILIATE_AMAZON_TAG", "wishly-20")
    monkeypatch.setenv("AFFILIATE_AWIN_ID", "123456")
    monkeypatch.setenv("AFFILIATE_AWIN_MERCHANTS", "kabum.com.br:17729, pichau.com.br:9999, ruim:abc")


def test_amazon_links_get_the_tag_and_replace_another(codes):
    plain = buy_url("https://www.amazon.com.br/dp/B09B8XVSDP")
    assert plain == "https://www.amazon.com.br/dp/B09B8XVSDP?tag=wishly-20"
    replaced = buy_url("https://www.amazon.com.br/dp/B09B8XVSDP?ref=x&tag=outro-21")
    assert replaced is not None
    assert parse_qs(urlparse(replaced).query) == {"ref": ["x"], "tag": ["wishly-20"]}


def test_lookalike_hosts_get_nothing(codes):
    for url in (
        "https://amazon.com.br.evil.example/dp/1",
        "https://notamazon.com.br/dp/1",
        "https://kabum.com.br.evil.example/produto/1",
    ):
        assert buy_url(url) == url


def test_awin_stores_get_the_deep_link(codes):
    link = buy_url("https://www.kabum.com.br/produto/953110/ps5?x=1")
    assert link is not None and link.startswith("https://www.awin1.com/cread.php?")
    query = parse_qs(urlparse(link).query)
    assert query["awinmid"] == ["17729"] and query["awinaffid"] == ["123456"]
    assert unquote(query["ued"][0]) == "https://www.kabum.com.br/produto/953110/ps5?x=1"


def test_without_codes_and_for_other_stores_the_link_is_the_saved_one(monkeypatch):
    for name in ("AFFILIATE_AMAZON_TAG", "AFFILIATE_AWIN_ID", "AFFILIATE_AWIN_MERCHANTS"):
        monkeypatch.delenv(name, raising=False)
    assert buy_url("https://www.amazon.com.br/dp/1") == "https://www.amazon.com.br/dp/1"
    assert buy_url("https://loja.example/p") == "https://loja.example/p"


def test_placeholders_and_odd_links_have_nothing_to_open(codes):
    for url in (None, "", "https://example.invalid", "javascript:alert(1)", "ftp://loja.example/p", "http://[::1"):
        assert buy_url(url) is None


def test_items_carry_buy_url_and_keep_their_link(client, codes, monkeypatch):
    from app import db
    from app.auth import hash_password
    from app.extractor import Extracted

    monkeypatch.setattr("app.main.ensure_public_url", lambda url: url)
    monkeypatch.setattr("app.main.extract_product", lambda url, **_: Extracted(status="failed", final_url=url))
    db.register_user("ana@example.com", hash_password("senha-forte"))
    token = client.post("/api/auth/login", json={"email": "ana@example.com", "password": "senha-forte"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    url = "https://www.amazon.com.br/dp/B09B8XVSDP"
    created = client.post(f"/api/lists/{list_id}/items", json={"url": url, "name": "Echo"}, headers=headers).json()
    assert created["url"] == url and created["buy_url"] == f"{url}?tag=wishly-20"
    listed = client.get(f"/api/lists/{list_id}/items", headers=headers).json()["items"][0]
    assert listed["url"] == url and listed["buy_url"] == f"{url}?tag=wishly-20"
    share = client.post(f"/api/lists/{list_id}/share", headers=headers).json()
    public = client.get(f"/api/share/{share['short_code']}").json()["items"][0]
    assert public["buy_url"] == f"{url}?tag=wishly-20"
    # The stored link is the one the person saved.
    with db.connect() as conn:
        stored = conn.execute("SELECT url FROM items WHERE list_id = ?", (list_id,)).fetchone()
    assert stored["url"] == url


def test_price_emails_never_carry_the_affiliate_link(codes):
    from pathlib import Path

    sources = "".join(path.read_text(encoding="utf-8") for path in Path("app").glob("*mail*.py"))
    templates = "".join(
        path.read_text(encoding="utf-8")
        for path in Path("app/email_templates").rglob("*")
        if path.is_file() and path.suffix in {".py", ".html", ".txt"}
    )
    assert "buy_url" not in sources and "buy_url" not in templates


# --- Clicks ---


def _item(client, monkeypatch, url):
    from app import db
    from app.auth import hash_password
    from app.extractor import Extracted

    monkeypatch.setattr("app.main.ensure_public_url", lambda value: value)
    monkeypatch.setattr("app.main.extract_product", lambda value, **_: Extracted(status="failed", final_url=value))
    db.register_user("ana@example.com", hash_password("senha-forte"))
    token = client.post("/api/auth/login", json={"email": "ana@example.com", "password": "senha-forte"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]
    return client.post(f"/api/lists/{list_id}/items", json={"url": url, "name": "Echo"}, headers=headers).json()["id"]


def test_a_click_stores_only_the_store_and_where_it_came_from(client, codes, monkeypatch):
    from app import db

    item_id = _item(client, monkeypatch, "https://www.amazon.com.br/dp/B09B8XVSDP?ref=segredo")
    assert client.post("/api/clicks", json={"item_id": item_id, "source": "public"}).status_code == 204
    assert client.post("/api/clicks", json={"item_id": item_id, "source": "estranho"}).status_code == 204
    with db.connect() as conn:
        rows = [dict(row) for row in conn.execute("SELECT * FROM outbound_clicks").fetchall()]
    assert {row["domain"] for row in rows} == {"amazon.com.br"}
    assert {row["source"] for row in rows} == {"public"}
    assert all(row["affiliate"] == 1 for row in rows)
    assert set(rows[0]) == {"id", "domain", "source", "affiliate", "created_at"}
    assert "segredo" not in repr(rows)


def test_a_click_on_an_unknown_item_is_a_404(client):
    assert client.post("/api/clicks", json={"item_id": "nao-existe"}).status_code == 404
    assert client.post("/api/clicks", json={}).status_code == 404


def test_the_click_report_needs_the_debug_token(client, codes, monkeypatch):
    monkeypatch.delenv("WISHLY_DEBUG_FETCH", raising=False)
    monkeypatch.setenv("WISHLY_DEBUG_TOKEN", "token-de-debug-longo")
    item_id = _item(client, monkeypatch, "https://www.kabum.com.br/produto/1")
    client.post("/api/clicks", json={"item_id": item_id, "source": "member"})
    assert client.get("/api/debug/clicks-report").status_code == 404
    report = client.get("/api/debug/clicks-report", headers={"x-wishly-debug": "token-de-debug-longo"}).json()
    assert report == {
        "days": 30,
        "clicks": [{"domain": "kabum.com.br", "source": "member", "affiliate": True, "clicks": 1}],
    }
