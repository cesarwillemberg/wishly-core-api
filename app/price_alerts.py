"""Price-drop rules: the money format, the drop itself, the bell text, and when an e-mail is due.

Pure functions only, so they are tested without a database. `format_money` follows
`formatMoney` in wishly-web/lib/money.ts and wishly-mobile/lib/money.dart.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .rows import Item, PriceAlertSent, PriceRecord

# The bell already announced drops of at least 1%; that stays.
BELL_MIN_RATIO = 0.01
# An e-mail needs a drop of at least 5% or 20 in the item's currency.
EMAIL_MIN_PERCENT = 5.0
EMAIL_MIN_AMOUNT = 20.0
# After an e-mail, the same item waits this long, unless the price falls this much below
# the price that e-mail announced.
EMAIL_QUIET_DAYS = 7
EMAIL_FURTHER_PERCENT = 5.0
# "Menor preço já visto" needs a history: with a single earlier sample every drop is the lowest.
LOWEST_MIN_SAMPLES = 2


def format_money(value: float, currency: str | None) -> str:
    code = (currency or "").upper()
    if code == "BRL":
        return f"R$ {_group(value, '.', ',')}"
    if code == "EUR":
        return f"€ {_group(value, '.', ',')}"
    if code == "USD":
        return f"US$ {_group(value, ',', '.')}"
    if code == "GBP":
        return f"£ {_group(value, ',', '.')}"
    if code == "":
        return _group(value, ".", ",")
    return f"{code} {_group(value, ',', '.')}"


def _group(value: float, thousands: str, decimal: str) -> str:
    sign = "-" if value < 0 else ""
    whole, fraction = f"{abs(value):.2f}".split(".")
    grouped = f"{int(whole):,}".replace(",", thousands)
    return f"{sign}{grouped}{decimal}{fraction}"


@dataclass(frozen=True)
class PriceDrop:
    """One confirmed drop of one item, with what the bell and the e-mail need."""

    item_id: str
    list_id: str
    name: str
    url: str
    store: str | None
    image_url: str | None
    previous: float
    price: float
    currency: str | None
    lowest: bool

    @property
    def amount(self) -> float:
        return round(self.previous - self.price, 2)

    @property
    def percent(self) -> float:
        """The exact drop in percent, used by the rules."""
        if self.previous <= 0:
            return 0.0
        return round((self.previous - self.price) / self.previous * 100, 4)

    @property
    def percent_label(self) -> str:
        """Whole percent for people; a drop that passed the bell never shows as 0%."""
        return f"{max(1, round(self.percent))}%"


def price_drop_from(item: Item, record: PriceRecord) -> PriceDrop | None:
    """The drop between the last recorded price and the item's price, or None when it did not fall enough."""
    current = item["price"]
    last = record["previous"]
    if current is None or last is None or last <= 0:
        return None
    price = round(float(current), 2)
    currency = item["currency"]
    before = record["currency"]
    # A store that switched currency did not get cheaper.
    if currency and before and currency.upper() != before.upper():
        return None
    if price > last * (1 - BELL_MIN_RATIO):
        return None
    lowest = record["samples"] >= LOWEST_MIN_SAMPLES and record["lowest"] is not None and price < record["lowest"]
    return PriceDrop(
        item_id=item["id"],
        list_id=item["list_id"],
        name=(item["name"] or "").strip() or "Um item",
        url=item["url"],
        store=item["store"],
        image_url=item["image_url"],
        previous=last,
        price=price,
        currency=currency or before,
        lowest=lowest,
    )


def bell_body(drop: PriceDrop) -> str:
    before = format_money(drop.previous, drop.currency)
    after = format_money(drop.price, drop.currency)
    return f"{drop.name} baixou de {before} para {after} (-{drop.percent_label})."


def email_worthy(drop: PriceDrop) -> bool:
    return drop.percent >= EMAIL_MIN_PERCENT or drop.amount >= EMAIL_MIN_AMOUNT


def should_email(drop: PriceDrop, last: PriceAlertSent | None, now: datetime) -> bool:
    """True when the drop is big enough and the person was not told about this item lately."""
    if not email_worthy(drop):
        return False
    if last is None:
        return True
    sent_currency = (last["currency"] or "").upper()
    if sent_currency and drop.currency and sent_currency != drop.currency.upper():
        return True
    sent_at = _parse_time(last["sent_at"])
    if sent_at is None or now - sent_at >= timedelta(days=EMAIL_QUIET_DAYS):
        return True
    return drop.price <= round(last["price"] * (1 - EMAIL_FURTHER_PERCENT / 100), 2)


def _parse_time(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
