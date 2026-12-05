"""Shapes of the dictionaries that `app.db` hands to the routes.

They are TypedDicts, so at run time they stay plain dicts and nothing about the JSON the
clients receive changes. Their only job is to let the type checker catch a misspelled key or
a missing `None` check. Dictionaries the routes build for the clients (a list with its share
links, an item with its reservation labels) are not rows and stay `dict[str, Any]`.
"""

from __future__ import annotations

from typing import Literal, TypedDict

# Roles on a list. Request bodies keep `role: str` and go through `_clean_invite_role`, so a bad
# value answers 400 with the pt-BR message the clients show instead of Pydantic's 422.
Role = Literal["owner", "editor", "viewer"]
InviteRole = Literal["editor", "viewer"]
EmailInviteStatus = Literal["pending", "failed", "accepted", "cancelled", "expired"]


class Money(TypedDict):
    """One total in one currency. `currency` is None for items saved without one."""

    currency: str | None
    amount: float


class User(TypedDict):
    id: str
    email: str
    created_at: str
    email_price_alerts: bool
    display_name: str | None
    token_version: int
    has_avatar: bool
    avatar_at: str | None
    full_name: str | None
    birth_date: str | None
    gender: str | None
    has_cpf: bool
    address_country: str | None
    email_verified_at: str | None
    terms_version: str | None
    privacy_version: str | None
    # Wishly Plus (migration 018). `plus_until` is the end of the paid period plus the grace days;
    # `editable_lists` holds the lists picked to stay editable once Plus ends.
    stripe_customer_id: str | None
    stripe_subscription_id: str | None
    plus_status: str | None
    plus_until: str | None
    plus_ended_at: str | None
    editable_lists: list[str]

    # Derived in `row_to_user`.
    email_verified: bool
    profile_complete: bool


class Address(TypedDict):
    country: str
    postal_code: str | None
    state: str | None
    city: str
    district: str | None
    street: str
    number: str
    complement: str | None
    updated_at: str


class EmailCode(TypedDict):
    id: str
    user_id: str
    purpose: Literal["signup", "email_change"]
    email: str
    code_digest: str
    expires_at: str
    attempts: int
    consumed_at: str | None
    created_at: str


class StoredUser(User):
    """A user read for a password check. `password_hash` never leaves the API."""

    password_hash: str


class Avatar(TypedDict):
    content: bytes
    media_type: str
    updated_at: str


class Profile(TypedDict):
    label: str
    has_avatar: bool
    avatar_at: str | None


class Member(TypedDict):
    user_id: str
    email: str
    label: str
    initials: str
    role: Role
    has_avatar: bool
    avatar_at: str | None


class Editor(TypedDict):
    """A person who can be told about a price drop."""

    id: str
    email: str
    role: Role
    email_price_alerts: bool


class Item(TypedDict):
    id: str
    list_id: str
    category_id: str | None
    name: str
    url: str
    image_url: str | None
    price: float | None
    currency: str | None
    store: str | None
    status: str
    message: str | None
    scrape_error: str | None
    image_source: str | None
    price_source: str | None
    reserved: bool
    reserved_label: str | None
    reserved_token_hash: str | None
    reserved_at: str | None
    reserved_by: str | None
    added_by: str | None
    purchased: bool
    purchased_at: str | None
    purchased_by: str | None
    priority: str
    position: int
    note: str | None
    color: str | None
    size_label: str | None
    voltage: str | None
    quantity: int | None
    created_at: str
    updated_at: str


class Category(TypedDict):
    id: str
    list_id: str
    parent_id: str | None
    name: str
    position: int
    created_at: str
    updated_at: str


class ListBase(TypedDict):
    id: str
    name: str
    user_id: str
    share_token: str | None
    short_code: str | None
    item_count: int
    unpriced_count: int
    totals: list[Money]
    purchased_totals: list[Money]
    created_at: str
    updated_at: str


class ListSummary(ListBase):
    """A list as one of its members sees it."""

    role: Role
    members: list[Member]
    invite_editor_code: str | None
    invite_viewer_code: str | None
    reservations_enabled: bool
    show_reservations: bool
    budget: float | None
    budget_currency: str | None


class SharedList(ListBase):
    """A list read through its public share link."""

    reservations_enabled: bool
    items: list[Item]


class InvitedList(ListBase):
    """A list read through one of its invite links."""

    items: list[Item]
    invite_role: InviteRole


class EmailInviteRow(TypedDict):
    id: str
    list_id: str
    email: str
    role: InviteRole
    expires_at: str
    status: EmailInviteStatus
    created_at: str
    updated_at: str
    accepted_by: str | None
    accepted_at: str | None


class Notification(TypedDict):
    id: str
    kind: str
    title: str
    body: str
    item_id: str | None
    list_id: str | None
    # A custom event the notice is about (migration 023).
    event_id: str | None
    read: bool
    created_at: str
    deleted_at: str | None


class PricePoint(TypedDict):
    price: float
    currency: str | None
    checked_at: str


class PriceRecord(TypedDict):
    """What `record_price` knew before it stored the new sample."""

    previous: float | None
    first: float | None
    currency: str | None
    # The lowest earlier price and how many earlier samples there were.
    lowest: float | None
    samples: int


class PriceAlertSent(TypedDict):
    """The last price-drop e-mail one person got about one item."""

    item_id: str
    price: float
    currency: str | None
    sent_at: str


class PixReminder(TypedDict):
    """A Pix year that ends soon and has not been reminded yet, with who to e-mail."""

    id: str
    user_id: str
    email: str
    display_name: str | None
    full_name: str | None
    expires_at: str


class DomainReport(TypedDict):
    domain: str
    total: int
    ok: int
    partial: int
    failed: int
    kinds: dict[str, int]
    price_found: int
    image_found: int
    proxy_used: int
    proxy_success: int
    avg_duration_ms: int | None


class ScrapeReport(TypedDict):
    days: int
    since: str
    total: int
    domains: list[DomainReport]


# The custom event kinds (`app/event_kinds/`). Each one is also its own `category`, so the clients
# can pick an icon from either column.
CustomKind = Literal["cha_de_bebe", "aniversario", "vaquinha", "ajuda", "doacao", "outro"]
# Kinds of event in the `events` table. A new kind adds a value here and an entry in
# `app/events.py`; the table has no CHECK, so no migration is needed for that.
EventKind = Literal["secret_santa", "cha_de_bebe", "aniversario", "vaquinha", "ajuda", "doacao", "outro"]
EventCategory = CustomKind
EventRole = Literal["organizer", "participant"]
EventPageStatus = Literal["draft", "published"]
GuestAnswer = Literal["going", "maybe", "not_going"]


class EventRow(TypedDict):
    """What every kind of event shares. Its kind's own table carries the rest under the same `id`."""

    id: str
    kind: str
    category: str | None
    custom_label: str | None
    owner_id: str
    title: str
    starts_at: str | None
    delete_after: str
    created_at: str
    updated_at: str


class EventPage(TypedDict):
    """A custom event: the shared event columns plus its public page (`event_pages`).

    `details` holds the kind's own columns (its table in `app/event_kinds/`), by field name.
    """

    id: str
    kind: CustomKind
    custom_label: str | None
    owner_id: str
    title: str
    starts_at: str | None
    delete_after: str
    created_at: str
    slug: str
    status: EventPageStatus
    published_at: str | None
    closed_at: str | None
    location: str | None
    description: str | None
    list_id: str | None
    show_guests: bool
    show_messages: bool
    email_digest: bool
    digest_sent_at: str | None
    pix_key: str | None
    pix_name: str | None
    pix_city: str | None
    updated_at: str
    details: dict[str, str | int | None]


class EventGuest(TypedDict):
    """Someone who answered a custom event. `token_hash` never leaves the API."""

    id: str
    event_id: str
    name: str
    name_key: str
    answer: GuestAnswer
    message: str | None
    message_at: str | None
    token_hash: str | None
    user_id: str | None
    created_at: str
    updated_at: str


SantaStatus = Literal["draft", "drawn"]


class SantaGroup(TypedDict):
    """A secret Santa group. Only its organizer (`owner_id`) manages it.

    `owner_id`, `name`, `event_at`, `delete_after` and `created_at` live in `events` (`title`,
    `starts_at`); `app/santa_db.py` joins them back under these names.
    """

    id: str
    owner_id: str
    slug: str
    name: str
    event_at: str | None
    budget_min_cents: int | None
    budget_max_cents: int | None
    allow_self_join: bool
    avoid_reciprocal: bool
    status: SantaStatus
    draw_version: int
    relaxed: bool
    drawn_at: str | None
    delete_after: str
    created_at: str
    updated_at: str


class SantaParticipant(TypedDict):
    """A person in a group. `token_hash` and `email` never reach the organizer."""

    id: str
    group_id: str
    name: str
    name_key: str
    claimed_at: str | None
    token_hash: str | None
    email: str | None
    email_consent_at: str | None
    wishlist_list_id: str | None
    first_viewed_at: str | None
    viewed_version: int
    created_at: str
    # The Wishly account tied to this person (the organizer taking part), if any.
    user_id: str | None


class SantaWish(TypedDict):
    id: str
    participant_id: str
    title: str
    url: str | None
    price_cents: int | None
    position: int
    created_at: str
