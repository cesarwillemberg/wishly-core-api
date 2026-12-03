import re
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import pytest

from app.email_links import email_image_url, image_signature, image_version, valid_image_link
from app.email_templates import palette
from app.mail import MAX_ITEMS, DropNotice, product_href, render_price_email
from app.price_alerts import (
    PriceDrop,
    bell_body,
    email_worthy,
    format_money,
    price_drop_from,
    should_email,
)
from app.rows import Item, PriceAlertSent, PriceRecord

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
WEB = "https://wishly.example"


def _item(**changes: Any) -> Item:
    base = {
        "id": "item-1",
        "list_id": "list-1",
        "name": "MSI Cabo MAG A850GL PCIE5 EU",
        "url": "https://www.kabum.com.br/produto/1/fonte",
        "image_url": "https://images.example.com/fonte.jpg",
        "price": 499.90,
        "currency": "BRL",
        "store": "KaBuM",
    }
    base.update(changes)
    return cast(Item, base)


def _record(previous=1065.16, *, currency="BRL", lowest=None, samples=1) -> PriceRecord:
    return {
        "previous": previous,
        "first": previous,
        "currency": currency,
        "lowest": previous if lowest is None else lowest,
        "samples": samples,
    }


def _drop(previous=100.0, price=80.0, **changes: Any) -> PriceDrop:
    fields = {
        "item_id": "item-1",
        "list_id": "list-1",
        "name": "TV",
        "url": "https://loja.example/tv",
        "store": "Loja",
        "image_url": None,
        "previous": previous,
        "price": price,
        "currency": "BRL",
        "lowest": False,
    }
    fields.update(changes)
    return PriceDrop(**fields)


def _sent(price: float, days_ago: float, currency: str | None = "BRL") -> PriceAlertSent:
    return {
        "item_id": "item-1",
        "price": price,
        "currency": currency,
        "sent_at": (NOW - timedelta(days=days_ago)).isoformat(),
    }


# --- Money and the bell text ---


@pytest.mark.parametrize(
    ("value", "currency", "expected"),
    [
        (1065.16, "BRL", "R$ 1.065,16"),
        (1234567.5, "brl", "R$ 1.234.567,50"),
        (0.5, "BRL", "R$ 0,50"),
        (1234.5, "USD", "US$ 1,234.50"),
        (1234.5, "EUR", "€ 1.234,50"),
        (1234.5, "GBP", "£ 1,234.50"),
        (1234.5, None, "1.234,50"),
        (1234.5, "", "1.234,50"),
        (1234.5, "JPY", "JPY 1,234.50"),
        (-12.3, "BRL", "R$ -12,30"),
    ],
)
def test_format_money_matches_the_web_and_flutter_format(value, currency, expected):
    assert format_money(value, currency) == expected


def test_bell_body_shows_both_prices_and_the_percent():
    drop = price_drop_from(_item(), _record())
    assert drop is not None
    assert drop.amount == 565.26
    assert bell_body(drop) == "MSI Cabo MAG A850GL PCIE5 EU baixou de R$ 1.065,16 para R$ 499,90 (-53%)."


def test_bell_body_names_an_item_without_a_name():
    drop = price_drop_from(_item(name="  "), _record())
    assert drop is not None
    assert bell_body(drop).startswith("Um item baixou de")


def test_a_drop_needs_one_percent_a_previous_price_and_the_same_currency():
    assert price_drop_from(_item(price=99.01), _record(100)) is None
    assert price_drop_from(_item(price=99.0), _record(100)) is not None
    assert price_drop_from(_item(price=120.0), _record(100)) is None
    assert price_drop_from(_item(), _record(None)) is None
    assert price_drop_from(_item(price=None), _record(100)) is None
    assert price_drop_from(_item(price=80.0, currency="USD"), _record(100, currency="BRL")) is None
    assert price_drop_from(_item(price=80.0, currency=None), _record(100, currency="BRL")) is not None


def test_a_small_drop_still_shows_at_least_one_percent():
    assert _drop(100, 99.4).percent_label == "1%"
    assert _drop(100, 52.5).percent_label == "48%"


# --- Lowest price ever ---


def test_lowest_needs_a_history_and_a_price_below_every_earlier_one():
    # 100 -> 120 -> 90: below both.
    assert _lowest(90.0, _record(120, lowest=100, samples=2)) is True
    # 100 -> 80 -> 90 -> 85: 80 was lower.
    assert _lowest(85.0, _record(90, lowest=80, samples=3)) is False
    # 100 -> 80: a single earlier sample says nothing.
    assert _lowest(80.0, _record(100, lowest=100, samples=1)) is False


def _lowest(price: float, record: PriceRecord) -> bool:
    drop = price_drop_from(_item(price=price), record)
    assert drop is not None
    return drop.lowest


# --- When an e-mail is due ---


def test_email_needs_five_percent_or_twenty():
    assert email_worthy(_drop(100, 95.1)) is False
    assert email_worthy(_drop(100, 95)) is True
    assert email_worthy(_drop(1000, 980.01)) is False
    assert email_worthy(_drop(1000, 980)) is True


def test_email_waits_seven_days_unless_the_price_falls_five_percent_more():
    drop = _drop(100, 94)
    assert should_email(drop, None, NOW) is True
    assert should_email(drop, _sent(95, days_ago=6), NOW) is False
    assert should_email(drop, _sent(95, days_ago=7), NOW) is True
    assert should_email(drop, _sent(95, days_ago=8), NOW) is True
    assert should_email(_drop(100, 90.25), _sent(95, days_ago=1), NOW) is True
    assert should_email(_drop(100, 90.26), _sent(95, days_ago=1), NOW) is False


def test_email_skips_small_drops_even_without_history():
    assert should_email(_drop(100, 98), None, NOW) is False


def test_email_after_a_currency_change_or_an_unreadable_date():
    assert should_email(_drop(100, 94, currency="USD"), _sent(95, days_ago=1, currency="BRL"), NOW) is True
    broken: PriceAlertSent = {"item_id": "item-1", "price": 95, "currency": "BRL", "sent_at": "ontem"}
    assert should_email(_drop(100, 94), broken, NOW) is True


# --- Signed photo links ---


def test_email_image_link_needs_the_api_origin_and_a_photo(monkeypatch):
    monkeypatch.delenv("PUBLIC_SHORT_BASE", raising=False)
    assert email_image_url("item-1", "https://images.example.com/a.jpg") is None
    monkeypatch.setenv("PUBLIC_SHORT_BASE", "https://api.wishly.example/")
    assert email_image_url("item-1", None) is None
    link = email_image_url("item-1", "https://images.example.com/a.jpg")
    assert link is not None
    match = re.fullmatch(r"https://api\.wishly\.example/api/email/items/item-1/image\?v=(\w+)&sig=(\w+)", link)
    assert match is not None
    version, signature = match.groups()
    assert valid_image_link("item-1", "https://images.example.com/a.jpg", version, signature)


def test_email_image_link_is_bound_to_the_item_and_the_photo():
    photo = "https://images.example.com/a.jpg"
    version = image_version(photo)
    signature = image_signature("item-1", version)
    assert valid_image_link("item-1", photo, version, signature)
    assert not valid_image_link("item-2", photo, version, signature)
    assert not valid_image_link("item-1", "https://images.example.com/b.jpg", version, signature)
    assert not valid_image_link("item-1", photo, version, signature[:-1] + ("0" if signature[-1] != "0" else "1"))
    assert not valid_image_link("item-1", photo, "", signature)
    assert not valid_image_link("item-1", None, version, signature)


# --- The e-mail itself ---


def _notice(drop: PriceDrop | None = None, list_name="Setup novo", image_src=None) -> DropNotice:
    return DropNotice(drop=drop or _drop(), list_name=list_name, image_src=image_src)


def _after_heading(document: str) -> str:
    """The e-mail after its heading: the lists, the cards and the footer, without the hidden preview line."""
    return document.split("</h1>", 1)[1]


def test_single_item_email_has_prices_links_and_footer():
    drop = price_drop_from(_item(), _record(lowest=1100, samples=4))
    assert drop is not None
    rendered = render_price_email([_notice(drop)], web_base=WEB + "/")
    assert rendered.subject == "Baixou 53%: MSI Cabo MAG A850GL PCIE5 EU agora por R$ 499,90"
    assert rendered.preheader == "Era R$ 1.065,16, você economiza R$ 565,26. Lista Setup novo."
    for piece in ("R$ 1.065,16", "R$ 499,90", "R$ 565,26", "−53%", "Menor preço já visto", "KaBuM"):
        assert piece in rendered.html
        assert piece.replace("−", "-") in rendered.text
    assert f'href="{WEB}/list/list-1"' in rendered.html
    assert 'href="https://www.kabum.com.br/produto/1/fonte"' in rendered.html
    assert f'href="{WEB}/configuracoes"' in rendered.html
    assert "Ver na loja" in rendered.html
    assert "pode editar a lista “Setup novo”" in rendered.html
    assert f"Abrir na lista: {WEB}/list/list-1" in rendered.text
    assert f"Configurações: {WEB}/configuracoes" in rendered.text
    assert "<" not in rendered.text
    assert [notice.drop.item_id for notice in rendered.shown] == ["item-1"]


def test_long_names_are_cut_in_the_subject_only():
    name = "Fonte " + "muito longa " * 10
    rendered = render_price_email([_notice(_drop(name=name))], web_base=WEB)
    assert rendered.subject.startswith("Baixou 20%: Fonte muito longa")
    assert "…" in rendered.subject
    assert len(rendered.subject) < 100
    assert " ".join(name.split()) in rendered.html


def test_store_and_person_values_are_escaped():
    drop = _drop(name='<script>alert("x")</script> "aspas"', store="Loja & <b>Cia</b>")
    rendered = render_price_email(
        [_notice(drop, list_name="<i>Lista</i>", image_src='https://api.example/x?v=1&sig="2"')], web_base=WEB
    )
    assert "<script>" not in rendered.html
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &quot;aspas&quot;" in rendered.html
    assert "Loja &amp; &lt;b&gt;Cia&lt;/b&gt;" in rendered.html
    assert "<i>Lista</i>" not in rendered.html
    assert 'src="https://api.example/x?v=1&amp;sig=&quot;2&quot;"' in rendered.html


def test_photo_only_with_a_signed_link_and_store_button_only_for_real_links():
    plain = render_price_email([_notice(_drop(url="https://old.invalid/item"))], web_base=WEB)
    assert "<img" not in plain.html
    assert "Ver na loja" not in plain.html
    assert "Ver na loja" not in plain.text
    photo = render_price_email(
        [_notice(image_src="https://api.example/api/email/items/item-1/image?v=1")], web_base=WEB
    )
    assert '<img src="https://api.example/api/email/items/item-1/image?v=1" alt="TV"' in photo.html


def test_product_href_follows_the_web_rule():
    assert product_href("https://loja.example/a") == "https://loja.example/a"
    assert product_href("http://loja.example/a") == "http://loja.example/a"
    assert product_href("https://item.invalid/a") is None
    assert product_href("javascript:alert(1)") is None
    assert product_href("/relativo") is None
    assert product_href(None) is None


def test_every_project_color_is_used_in_both_themes():
    document = render_price_email([_notice(image_src="https://api.example/p.jpg")], web_base=WEB).html
    head, body = document.split("<body", 1)
    media = head.split("@media (prefers-color-scheme: dark)", 1)[1]
    for token, (light, dark) in palette.PALETTE.items():
        assert light in body, f"light {token} missing from the inline styles"
        if dark != light:
            assert dark in media, f"dark {token} missing from the dark media query"
    assert "fonts.googleapis.com/css2?family=Fraunces" in head
    assert "Outfit" in head
    assert "Georgia" in body
    assert 'name="color-scheme" content="light dark"' in head


def test_digest_orders_by_percent_and_groups_by_list():
    drops = [
        _notice(_drop(item_id="a", name="Fone", previous=100, price=90), list_name="Casa"),
        _notice(_drop(item_id="b", name="Mesa", previous=100, price=50, list_id="list-2"), list_name="Escritório"),
        _notice(_drop(item_id="c", name="Sofá", previous=1000, price=700), list_name="Casa"),
    ]
    rendered = render_price_email(drops, web_base=WEB)
    assert rendered.subject == "3 itens baixaram de preço"
    assert rendered.preheader == "Maior queda: Mesa -50%, agora por R$ 50,00."
    assert [notice.drop.item_id for notice in rendered.shown] == ["b", "c", "a"]
    html = _after_heading(rendered.html)
    assert html.index("Escritório") < html.index("Mesa") < html.index("Casa") < html.index("Sofá") < html.index("Fone")
    assert "pode editar as listas “Escritório” e “Casa”" in rendered.html
    assert rendered.text.index("Lista: Escritório") < rendered.text.index("Lista: Casa")
    assert "E mais" not in rendered.html


@pytest.mark.parametrize(
    ("count", "line"), [(12, "E mais 2 itens baixaram de preço."), (11, "E mais 1 item baixou de preço.")]
)
def test_digest_shows_ten_items_and_counts_the_rest(count, line):
    drops = [_notice(_drop(item_id=f"i{n}", name=f"Item {n}", price=90 - n)) for n in range(count)]
    rendered = render_price_email(drops, web_base=WEB)
    assert len(rendered.shown) == MAX_ITEMS
    assert line in rendered.html
    assert line in rendered.text
    assert rendered.html.count('class="w-card"') == MAX_ITEMS


def test_render_needs_a_drop():
    with pytest.raises(ValueError):
        render_price_email([], web_base=WEB)
