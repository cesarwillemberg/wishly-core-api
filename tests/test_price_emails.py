"""Price-drop e-mails end to end: bell text, daily summary, repeat rules, Resend failures and the photo link."""

import re
from datetime import datetime, timedelta, timezone
from html import unescape

import httpx
import pytest

from app.extractor import Extracted

CRON = {"x-cron-secret": "cron-secret-for-tests"}
WEB = "https://wishly.example"
API = "https://api.wishly.example"


def _auth(client, email):
    from app import db
    from app.auth import hash_password

    db.register_user(email, hash_password("senha-forte"))
    response = client.post("/api/auth/login", json={"email": email, "password": "senha-forte"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}, response.json()["user"]


@pytest.fixture()
def shop(client, monkeypatch):
    """Store prices by link, a fake Resend that records each e-mail, and one account with a list."""
    prices: dict[str, float] = {}
    sent: list[dict] = []
    status = {"code": 200}

    names: dict[str, str] = {}

    def fake_extract(url, **kwargs):
        return Extracted(
            title=names[url],
            price=prices[url],
            currency="BRL",
            status="ok",
            image_url=f"https://images.example.com/{url.rsplit('/', 1)[-1]}.jpg",
            image_source="json-ld",
            price_source="json-ld",
            final_url=url,
        )

    requests: list[dict] = []

    def fake_post(url, **kwargs):
        assert url == "https://api.resend.com/emails"
        sent.append(kwargs["json"])
        requests.append(kwargs["headers"])
        return httpx.Response(status["code"], json={"id": "e"})

    monkeypatch.setattr("app.main.extract_product", fake_extract)
    monkeypatch.setattr("app.main.ensure_public_url", lambda url: url)
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("RESEND_API_KEY", "test-resend-key")
    monkeypatch.setenv("WISHLY_EMAIL_FROM", "Wishly <alertas@example.com>")
    monkeypatch.setenv("WISHLY_CRON_SECRET", "cron-secret-for-tests")
    monkeypatch.setenv("PUBLIC_WEB_BASE", WEB)
    monkeypatch.setenv("PUBLIC_SHORT_BASE", API)
    headers, user = _auth(client, "alerta@example.com")
    list_id = client.get("/api/lists", headers=headers).json()["lists"][0]["id"]

    class Shop:
        def __init__(self):
            self.prices = prices
            self.sent = sent
            self.requests = requests
            self.status = status
            self.headers = headers
            self.user = user
            self.list_id = list_id

        def add(self, name, price):
            url = f"https://loja.example/produto/{name.lower()}"
            prices[url] = price
            names[url] = name
            created = client.post(f"/api/lists/{list_id}/items", json={"name": name, "url": url}, headers=headers)
            assert created.status_code in {200, 201}, created.text
            return created.json()["id"], url

        def check(self):
            assert client.post("/api/cron/check-prices?limit=25", headers=CRON).status_code == 200

        def bells(self):
            notes = client.get("/api/notifications", headers=headers).json()["notifications"]
            return [note["body"] for note in notes if note["kind"] == "price_drop"]

    return Shop()


def test_daily_check_sends_one_summary_with_every_drop(shop):
    tv, tv_url = shop.add("TV", 100)
    sofa, sofa_url = shop.add("Sofa", 1000)
    fone, fone_url = shop.add("Fone", 300)
    shop.prices.update({tv_url: 80, sofa_url: 700, fone_url: 240})
    shop.check()

    assert len(shop.sent) == 1
    email = shop.sent[0]
    assert email["to"] == ["alerta@example.com"]
    assert email["subject"] == "3 itens baixaram de preço"
    assert email["headers"]["List-Unsubscribe"].startswith(f"<{API}/api/email/unsubscribe?u={shop.user['id']}&sig=")
    assert email["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    html = email["html"]
    assert html.index("Sofa") < html.index("Fone") < html.index("R$ 80,00")
    assert f"{WEB}/list/{shop.list_id}" in html
    assert "Sofa" in email["text"] and "<" not in email["text"]
    assert sorted(shop.bells()) == [
        "Fone baixou de R$ 300,00 para R$ 240,00 (-20%).",
        "Sofa baixou de R$ 1.000,00 para R$ 700,00 (-30%).",
        "TV baixou de R$ 100,00 para R$ 80,00 (-20%).",
    ]


def test_repeat_rules_small_drops_and_further_drops(shop):
    tv, tv_url = shop.add("TV", 100)
    sofa, sofa_url = shop.add("Sofa", 200)
    shop.prices.update({tv_url: 80, sofa_url: 150})
    shop.check()
    assert len(shop.sent) == 1

    # TV goes back up, then drops 13% to 78: within seven days and not 5% below the 80 e-mailed.
    shop.prices[tv_url] = 90
    shop.check()
    shop.prices[tv_url] = 78
    shop.check()
    assert len(shop.sent) == 1
    assert "TV baixou de R$ 90,00 para R$ 78,00 (-13%)." in shop.bells()

    # Sofa falls from 150 to 140: 6.7% and more than 5% below the 150 e-mailed.
    shop.prices[sofa_url] = 140
    shop.check()
    assert len(shop.sent) == 2
    assert shop.sent[1]["subject"] == "Baixou 7%: Sofa agora por R$ 140,00"

    # 2% and less than 20: the bell only.
    shop.prices[sofa_url] = 137.2
    shop.check()
    assert len(shop.sent) == 2
    assert "Sofa baixou de R$ 140,00 para R$ 137,20 (-2%)." in shop.bells()


def test_the_quiet_week_ends(shop):
    from app import db

    tv, tv_url = shop.add("TV", 100)
    shop.prices[tv_url] = 80
    shop.check()
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE price_alert_emails SET sent_at = ?", (old,))
    shop.prices[tv_url] = 90
    shop.check()
    shop.prices[tv_url] = 78
    shop.check()
    assert len(shop.sent) == 2


def test_no_email_when_alerts_are_off_but_the_bell_still_rings(shop, client):
    assert client.patch("/api/me", json={"email_price_alerts": False}, headers=shop.headers).status_code == 200
    tv, tv_url = shop.add("TV", 100)
    shop.prices[tv_url] = 50
    shop.check()
    assert shop.sent == []
    assert shop.bells() == ["TV baixou de R$ 100,00 para R$ 50,00 (-50%)."]


def test_refresh_sends_one_item_email_right_away(shop, client):
    tv, tv_url = shop.add("TV", 100)
    shop.prices[tv_url] = 80
    assert client.post(f"/api/items/{tv}/refresh", headers=shop.headers).status_code == 200
    assert len(shop.sent) == 1
    assert shop.sent[0]["subject"] == "Baixou 20%: TV agora por R$ 80,00"


def test_a_refused_email_is_not_recorded(shop):
    from app import db

    tv, tv_url = shop.add("TV", 100)
    shop.status["code"] = 500
    shop.prices[tv_url] = 80
    shop.check()
    assert len(shop.sent) == 1
    assert db.last_price_alerts(shop.user["id"], [tv]) == {}
    shop.status["code"] = 200
    shop.prices[tv_url] = 90
    shop.check()
    shop.prices[tv_url] = 78
    shop.check()
    assert len(shop.sent) == 2


def test_no_email_without_resend(shop, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY")
    tv, tv_url = shop.add("TV", 100)
    shop.prices[tv_url] = 80
    shop.check()
    assert shop.sent == []
    assert len(shop.bells()) == 1


def test_email_photo_link_opens_only_that_photo_of_that_item(shop, client, monkeypatch):
    from app import db

    monkeypatch.setattr("app.main.fetch_image", lambda url, referer=None: (b"\xff\xd8jpeg", "image/jpeg"))
    tv, tv_url = shop.add("TV", 100)
    shop.prices[tv_url] = 80
    shop.check()
    match = re.search(r'<img src="([^"]+)"', shop.sent[0]["html"])
    assert match is not None
    link = unescape(match.group(1))
    assert link.startswith(f"{API}/api/email/items/{tv}/image?v=")
    path = link[len(API) :]

    photo = client.get(path)
    assert photo.status_code == 200
    assert photo.content == b"\xff\xd8jpeg"
    assert photo.headers["content-type"] == "image/jpeg"

    assert client.get(path[:-1] + ("0" if path[-1] != "0" else "1")).status_code == 404
    assert client.get(path.replace(tv, "outro-item")).status_code == 404
    assert client.get(f"/api/email/items/{tv}/image").status_code == 404
    db.update_item(tv, {"image_url": "https://images.example.com/nova.jpg"})
    assert client.get(path).status_code == 404
    db.update_item(tv, {"image_url": "https://images.example.com/tv.jpg"})
    assert client.get(path).status_code == 200
    assert client.delete(f"/api/items/{tv}", headers=shop.headers).status_code in {200, 204}
    assert client.get(path).status_code == 404


def test_email_photo_route_is_not_in_openapi(client):
    from app.main import app

    assert not any(path.startswith("/api/email") for path in app.openapi()["paths"])


def _unsubscribe_path(shop):
    link = shop.sent[-1]["headers"]["List-Unsubscribe"].strip("<>")
    assert link.startswith(API)
    return link[len(API) :]


def _alerts_on(client, shop):
    return client.get("/api/me", headers=shop.headers).json()["email_price_alerts"]


def test_one_click_unsubscribe_turns_price_emails_off(shop, client):
    tv, tv_url = shop.add("TV", 100)
    shop.prices[tv_url] = 80
    shop.check()
    path = _unsubscribe_path(shop)

    # Opening the link (a mail scanner, or the person) changes nothing.
    page = client.get(path)
    assert page.status_code == 200
    assert "Parar os e-mails" in page.text
    assert 'method="post"' in page.text
    assert page.headers["cache-control"] == "no-store"
    assert _alerts_on(client, shop) is True

    # What Gmail and Yahoo send (RFC 8058): a form post, no session.
    done = client.post(
        path, content="List-Unsubscribe=One-Click", headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    assert done.status_code == 200
    assert "Você não vai mais receber alertas de preço por e-mail" in done.text
    assert _alerts_on(client, shop) is False
    assert client.post(path).status_code == 200

    shop.prices[tv_url] = 90
    shop.check()
    shop.prices[tv_url] = 50
    shop.check()
    assert len(shop.sent) == 1
    assert "TV baixou de R$ 90,00 para R$ 50,00 (-44%)." in shop.bells()


def test_unsubscribe_link_works_only_for_its_account(shop, client):
    tv, tv_url = shop.add("TV", 100)
    shop.prices[tv_url] = 80
    shop.check()
    path = _unsubscribe_path(shop)
    other_headers, other = _auth(client, "outra@example.com")

    forged = path.replace(shop.user["id"], other["id"])
    tampered = path[:-1] + ("0" if path[-1] != "0" else "1")
    for bad in (forged, tampered, "/api/email/unsubscribe", f"/api/email/unsubscribe?u={other['id']}"):
        assert client.get(bad).status_code == 404
        assert client.post(bad).status_code == 404
    assert client.get("/api/me", headers=other_headers).json()["email_price_alerts"] is True
    assert _alerts_on(client, shop) is True

    # The photo signature does not open the unsubscribe link, nor the other way round.
    match = re.search(r'<img src="([^"]+)"', shop.sent[0]["html"])
    assert match is not None
    photo = unescape(match.group(1))
    photo_sig = photo.rsplit("sig=", 1)[1]
    assert client.post(f"/api/email/unsubscribe?u={shop.user['id']}&sig={photo_sig}").status_code == 404


def test_without_short_base_the_unsubscribe_header_points_to_settings(shop, monkeypatch):
    monkeypatch.delenv("PUBLIC_SHORT_BASE")
    tv, tv_url = shop.add("TV", 100)
    shop.prices[tv_url] = 80
    shop.check()
    assert shop.sent[0]["headers"] == {"List-Unsubscribe": f"<{WEB}/configuracoes>"}


def test_price_email_carries_an_idempotency_key_bound_to_its_content(shop):
    tv, tv_url = shop.add("TV", 100)
    sofa, sofa_url = shop.add("Sofa", 200)
    shop.prices[tv_url] = 80
    shop.check()
    shop.prices[sofa_url] = 150
    shop.check()
    first, second = (headers["Idempotency-Key"] for headers in shop.requests)
    assert first.startswith(f"price-alert/{shop.user['id']}/")
    assert len(first) <= 256
    assert first != second
    assert shop.requests[0]["Authorization"] == "Bearer test-resend-key"


def test_a_refused_email_logs_the_reason_but_not_the_address(shop, caplog):
    tv, tv_url = shop.add("TV", 100)
    shop.status["code"] = 403
    shop.prices[tv_url] = 80
    with caplog.at_level("INFO"):
        shop.check()
    assert f"price email failed user={shop.user['id']} http=403" in caplog.text
    assert "alerta@example.com" not in caplog.text


def test_deleting_an_item_removes_its_email_record(shop, client):
    from app import db

    tv, tv_url = shop.add("TV", 100)
    shop.prices[tv_url] = 80
    shop.check()
    assert tv in db.last_price_alerts(shop.user["id"], [tv])
    assert client.delete(f"/api/items/{tv}", headers=shop.headers).status_code in {200, 204}
    assert db.last_price_alerts(shop.user["id"], [tv]) == {}
