"""HTTP API for the Wishly wishlist."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Annotated, Any, Literal
from urllib.parse import urlencode, urlparse

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.datastructures import Default, DefaultPlaceholder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request

from app import db
from app import pii
from app.account_routes import auth_payload, notify_password_changed, public_user, router as account_router
from app.account_rules import clean_new_password
from app import click_db
from app.affiliate import buy_url
from app import billing_routes
from app.billing_routes import router as billing_router
from app.plan_routes import (
    require_list_slot,
    require_member_slot,
    require_share_slot,
    require_writable,
    router as plan_router,
    writable_lists,
)
from app import santa_db
from app.santa_links import valid_santa_image
from app.santa_rules import valid_slug
from app.secret_santa_routes import router as santa_router
from app.event_routes import router as event_router
from app import custom_events_db
from app.custom_event_routes import router as custom_event_router
from app.event_page_routes import public_page as event_public_page, router as event_page_router
from app.auth import current_user, hash_password, jwt_secret, remembered, verify_password
from app.extractor import (
    NOT_FOUND_MESSAGE,
    PENDING_NAME,
    RATE_LIMITED_MESSAGE,
    TIMEOUT_MESSAGE,
    Extracted,
    extract_product,
    fallback_product_name,
    is_block_title,
    store_name,
)
from app.email_links import (
    email_image_url,
    unsubscribe_url,
    valid_event_digest_link,
    valid_image_link,
    valid_unsubscribe_link,
)
from app.fetch import ensure_public_url, fetch_image
from app.limit import limit_account, limit_click, limit_invite, limit_scrape
from app.mail import DropNotice, RenderedEmail, render_price_email
from app.price_alerts import PriceDrop, bell_body, email_worthy, price_drop_from, should_email
from app.rows import (
    Category,
    Editor,
    EmailInviteRow,
    InviteRole,
    Item,
    ListSummary,
    Money,
    Profile,
    Role,
    ScrapeReport,
    StoredUser,
    User,
)
from app.share_codes import new_short_code

logger = logging.getLogger("wishly.api")

# A JSON payload built for a client: a row plus labels, links and the like. Rows from `app.db`
# have their own TypedDicts in `app.rows`.
JsonObject = dict[str, Any]

_image_cache: OrderedDict[tuple[str, str], tuple[bytes, str]] = OrderedDict()
_image_lock = Lock()
_IMAGE_CACHE_MAX = 24
_scrape_cache: OrderedDict[str, tuple[float, Extracted]] = OrderedDict()
_scrape_lock = Lock()
_SCRAPE_TTL = 600.0
_SCRAPE_MAX = 64


class ListBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str


class ReserveBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str | None = None


class CategoryBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str
    parent_id: str | None = None


class CategoryUpdate(BaseModel):
    """Rename and/or move. Sending `parent_id: null` moves the category to the root."""

    model_config = ConfigDict(extra="ignore")
    name: str | None = None
    parent_id: str | None = None


class CategoryOrder(BaseModel):
    """Every category of the list, or, with `parent_id` (null for the root), exactly one level."""

    model_config = ConfigDict(extra="ignore")
    ids: list[str]
    parent_id: str | None = None


class ItemOrder(BaseModel):
    model_config = ConfigDict(extra="ignore")
    ids: list[str]


class ItemCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str | None = None
    url: str
    category_id: str | None = None
    priority: str | None = None
    note: str | None = None
    color: str | None = None
    size_label: str | None = None
    voltage: str | None = None
    quantity: int | None = None
    price: float | None = None
    currency: str | None = None
    image_url: str | None = None


class ItemUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str | None = None
    url: str | None = None
    image_url: str | None = None
    price: float | None = None
    currency: str | None = None
    category_id: str | None = None
    purchased: bool | None = None
    priority: str | None = None
    position: int | None = None
    note: str | None = None
    color: str | None = None
    size_label: str | None = None
    voltage: str | None = None
    quantity: int | None = None


class ListSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")
    reservations_enabled: bool | None = None
    show_reservations: bool | None = None
    budget: float | None = None
    budget_currency: str | None = None


class AlertSetting(BaseModel):
    model_config = ConfigDict(extra="ignore")
    email_price_alerts: bool


class ProfileBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    display_name: str | None = None
    email_price_alerts: bool | None = None


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="ignore")
    current_password: str
    new_password: str


class MemberBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    email: str
    role: str


class InviteMember(BaseModel):
    user_id: str
    email: str
    label: str
    initials: str
    role: Role
    has_avatar: bool
    avatar_at: str | None


class EmailInvite(BaseModel):
    id: str
    email: str
    role: InviteRole
    expires_at: str
    status: Literal["pending", "failed"]
    created_at: str


class EmailInviteMemberResult(BaseModel):
    kind: Literal["member"]
    members: list[InviteMember]


class EmailInviteCreatedResult(BaseModel):
    kind: Literal["invite"]
    invite: EmailInvite


EmailInviteCreationResponse = Annotated[
    EmailInviteMemberResult | EmailInviteCreatedResult,
    Field(discriminator="kind"),
]


class EmailInviteListResponse(BaseModel):
    invites: list[EmailInvite]


class EmailInviteResendResponse(BaseModel):
    invite: EmailInvite


class InvitePreview(BaseModel):
    kind: Literal["link", "email"]
    list_id: str
    list_name: str
    role: InviteRole
    expires_at: str | None


class RoleBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    role: str


class InviteEmailDeliveryError(Exception):
    """A safe, provider-independent invitation email delivery failure."""


def _web_dir() -> Path:
    configured = os.environ.get("QUERO_WEB_DIR")
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "frontend" / "build" / "web"


def _split_totals(items: list[JsonObject]) -> tuple[list[Money], list[Money], int]:
    remaining = [item for item in items if not item.get("purchased")]
    bought = [item for item in items if item.get("purchased")]
    unpriced = sum(1 for item in remaining if item["price"] is None)
    return db.money_totals(remaining), db.money_totals(bought), unpriced


_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _clean_email(value: str) -> str:
    email = (value or "").strip().lower()
    if not _EMAIL.match(email) or len(email) > 200:
        raise HTTPException(400, "Informe um e-mail válido.")
    return email


def _short_base(request: Request) -> str:
    configured = (os.environ.get("PUBLIC_SHORT_BASE") or "").strip().rstrip("/")
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


def _web_base() -> str:
    return (os.environ.get("PUBLIC_WEB_BASE") or "https://wishly-web-sigma.vercel.app").rstrip("/")


def _owner_label(user: User | None) -> str:
    if not user:
        return "alguém"
    return db.person_label(user["email"], user["display_name"])


def _present_list(payload: Mapping[str, Any], request: Request | None = None) -> JsonObject:
    data: JsonObject = dict(payload)
    data.pop("items", None)
    data.pop("user_id", None)
    role = data.get("role") or "owner"
    data["role"] = role
    members = data.get("members") or []
    data["members"] = members
    data["collaborative"] = len(members) > 1
    # Read-only on the free plan is decided per account; `get_lists` and `get_items` fill it in.
    data.setdefault("writable", True)
    editor_code = data.pop("invite_editor_code", None)
    viewer_code = data.pop("invite_viewer_code", None)
    data.pop("invite_role", None)
    code = data.get("short_code")
    token = data.get("share_token")
    public_id = code or token
    data["share_path"] = f"/l/{public_id}" if public_id else None
    data["short_url"] = f"{_short_base(request)}/s/{code}" if request is not None and code else None
    if role == "owner" and request is not None:
        base = _short_base(request)
        data["invite_editor_url"] = f"{base}/c/{editor_code}" if editor_code else None
        data["invite_viewer_url"] = f"{base}/c/{viewer_code}" if viewer_code else None
    else:
        data["share_token"] = None
        data["short_code"] = None
        data["short_url"] = None
        data["share_path"] = None
        data["invite_editor_url"] = None
        data["invite_viewer_url"] = None
    return data


def _fresh_invite_code() -> str:
    for _ in range(12):
        code = new_short_code()
        if not db.invite_code_taken(code) and not db.short_code_taken(code):
            return code
    raise HTTPException(500, "Não foi possível gerar um convite.")


def _fresh_short_code(list_id: str) -> str:
    for _ in range(12):
        code = new_short_code()
        if not db.short_code_taken(code, except_list_id=list_id):
            return code
    raise HTTPException(500, "Não foi possível gerar um código curto.")


def _present_item(
    item: Item,
    *,
    owner: bool,
    mine: bool,
    added_by_label: str | None = None,
    purchased_by_label: str | None = None,
    reveal_reservations: bool = True,
    added_by_id: str | None = None,
    added_by_has_avatar: bool = False,
    added_by_avatar_at: str | None = None,
    reserved_by_id: str | None = None,
    reserved_by_has_avatar: bool = False,
    reserved_by_avatar_at: str | None = None,
    resolved_reserved_label: str | None = None,
) -> JsonObject:
    hidden = {"reserved_token_hash", "added_by", "reserved_by", "purchased_by"}
    if not owner:
        hidden = hidden | {"scrape_error"}
    data: JsonObject = {key: value for key, value in item.items() if key not in hidden}
    if not reveal_reservations:
        data["reserved"] = False
        data["reserved_label"] = None
        data["reserved_by_me"] = False
        data["reserved_at"] = None
    elif not owner and not mine:
        data["reserved_label"] = None
    else:
        data["reserved_by_me"] = mine
    if reveal_reservations:
        data["reserved_by_me"] = mine
    data["added_by_label"] = added_by_label
    data["purchased_by_label"] = purchased_by_label
    if added_by_id:
        data["added_by_id"] = added_by_id
        data["added_by_has_avatar"] = added_by_has_avatar
        if added_by_avatar_at:
            data["added_by_avatar_at"] = added_by_avatar_at
    if reserved_by_id and reveal_reservations and (owner or mine):
        data["reserved_by_id"] = reserved_by_id
        data["reserved_by_has_avatar"] = reserved_by_has_avatar
        if reserved_by_avatar_at:
            data["reserved_by_avatar_at"] = reserved_by_avatar_at
        if resolved_reserved_label:
            data["reserved_label"] = resolved_reserved_label
    data.setdefault("priority", item["priority"] or "quero")
    return data


def _profile_of(profiles: Mapping[str, Profile], user_id: str | None) -> Mapping[str, Any]:
    """The profile of `user_id`, or an empty one when the item has nobody in that role."""
    found = profiles.get(user_id) if user_id else None
    return found if found is not None else {}


def _present_items(
    items: list[Item],
    *,
    member: bool,
    user_id: str | None,
    claims: dict[str, str] | None = None,
    reveal_reservations: bool = True,
) -> list[JsonObject]:
    ids = [item["added_by"] for item in items if item["added_by"]]
    ids.extend(item["purchased_by"] for item in items if item["purchased_by"])
    profiles = db.profiles_for_users(ids)
    presented = []
    for item in items:
        mine = bool(user_id and item["reserved_by"] == user_id)
        if not mine and claims is not None:
            mine = _claim_matches(item, claims.get(item["id"]))
        added = _profile_of(profiles, item["added_by"])
        bought = _profile_of(profiles, item["purchased_by"])
        reserved = _profile_of(profiles, item["reserved_by"])
        presented.append(
            {
                **_present_item(
                    item,
                    owner=member,
                    mine=mine,
                    added_by_label=added.get("label"),
                    purchased_by_label=bought.get("label") if item["purchased"] else None,
                    reveal_reservations=reveal_reservations,
                    added_by_id=item["added_by"] if member else None,
                    added_by_has_avatar=bool(added.get("has_avatar")) if member else False,
                    added_by_avatar_at=added.get("avatar_at") if member else None,
                    reserved_by_id=item["reserved_by"] if member and reveal_reservations else None,
                    reserved_by_has_avatar=bool(reserved.get("has_avatar")),
                    reserved_by_avatar_at=reserved.get("avatar_at"),
                    resolved_reserved_label=reserved.get("label") if item["reserved_by"] else None,
                ),
                # The link a click opens, with the store's affiliate code; the saved `url` is unchanged.
                "buy_url": buy_url(item["url"]),
            }
        )
    return presented


def _reveal_reservations(found: ListSummary) -> bool:
    if found["role"] in {"owner", "editor"} and not found["show_reservations"]:
        return False
    return True


def _attach_history(items: list[JsonObject]) -> list[JsonObject]:
    grouped = db.history_for_items([item["id"] for item in items if item.get("id")])
    for item in items:
        points = grouped.get(item["id"], [])
        item["price_history"] = points[-24:]
        current = item.get("price")
        if points and current is not None and current < points[0]["price"]:
            item["price_drop"] = round(points[0]["price"] - float(current), 2)
        else:
            item["price_drop"] = None
    return items


def _claim_matches(item: Item, token: str | None) -> bool:
    stored = item["reserved_token_hash"]
    if not token or not stored:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    return hmac.compare_digest(digest, stored)


def _claims(header: str | None) -> dict[str, str]:
    found: dict[str, str] = {}
    if not header:
        return found
    for part in header.split(","):
        if ":" not in part:
            continue
        item_id, token = part.split(":", 1)
        item_id = item_id.strip()
        token = token.strip()
        if item_id and token:
            found[item_id] = token
    return found


_public_user = public_user
_auth_payload = auth_payload


_ROLE_RANK: dict[Role, int] = {"viewer": 1, "editor": 2, "owner": 3}
_INVITE_ROLES: dict[str, InviteRole] = {"editor": "editor", "viewer": "viewer"}


def _clean_invite_role(value: str) -> InviteRole:
    role = _INVITE_ROLES.get((value or "").strip().lower())
    if role is None:
        raise HTTPException(400, "Escolha Pode editar ou Só pode ver.")
    return role


def _access(list_id: str, user: User, minimum: Role = "viewer", *, write: bool | None = None) -> ListSummary:
    """The list as `user` sees it, with at least `minimum`.

    `write` (by default, every editor action) also refuses a list that is read-only on the free
    plan. Removing things, leaving and the sharing switches stay open so anyone can get back under
    the limits.
    """
    found = db.get_list_for_member(list_id, user["id"])
    if found is None:
        raise HTTPException(404, "Lista não encontrada.")
    if _ROLE_RANK[found["role"]] < _ROLE_RANK[minimum]:
        raise HTTPException(403, "Você só pode ver esta lista.")
    if write if write is not None else minimum == "editor":
        require_writable(found, user)
    return found


def _access_item(item_id: str, user: User, minimum: Role = "editor", *, write: bool | None = None) -> Item:
    item = db.get_item(item_id)
    if item is None:
        raise HTTPException(404, "Item não encontrado.")
    _access(item["list_id"], user, minimum, write=write)
    return item


def _require_category(category_id: str, user: User, minimum: Role = "editor") -> Category:
    category = db.get_category(category_id)
    if category is None:
        raise HTTPException(404, "Categoria não encontrada.")
    _access(category["list_id"], user, minimum)
    return category


def _category_on_list(list_id: str, category_id: str | None) -> str | None:
    if category_id is None or not str(category_id).strip():
        return None
    category = db.get_category(category_id)
    if category is None or category["list_id"] != list_id:
        raise HTTPException(400, "Escolha uma categoria desta lista.")
    return category["id"]


def _require_item(item_id: str, user: User) -> Item:
    return _access_item(item_id, user, "editor")


def _clean_name(name: str) -> str:
    text = " ".join((name or "").split())
    if not text:
        raise HTTPException(400, "Informe um nome.")
    if len(text) > 160:
        raise HTTPException(400, "O nome pode ter no máximo 160 caracteres.")
    return text


def _clean_currency(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip().upper()
    if not text:
        return None
    if len(text) != 3 or not text.isalpha():
        raise HTTPException(400, "Use um código de moeda com 3 letras, como BRL.")
    return text


def _fields_from_extraction(extracted: Extracted, url: str) -> JsonObject:
    return {
        "image_url": extracted.image_url,
        "price": extracted.price,
        "currency": extracted.currency,
        "store": store_name(url),
        "status": extracted.status,
        "message": extracted.message,
        "image_source": extracted.image_source,
        "price_source": extracted.price_source,
        "scrape_error": (extracted.scrape_error or "")[:240] or None,
    }


def _cached_extract(url: str) -> Extracted:
    return _cached_extract_hit(url)[0]


def _cached_extract_hit(url: str) -> tuple[Extracted, bool]:
    """The extraction and whether it came from the in-memory cache."""
    now = time.monotonic()
    with _scrape_lock:
        hit = _scrape_cache.get(url)
        if hit is not None and now - hit[0] < _SCRAPE_TTL:
            _scrape_cache.move_to_end(url)
            return hit[1], True
    extracted = extract_product(url)
    with _scrape_lock:
        _scrape_cache[url] = (time.monotonic(), extracted)
        _scrape_cache.move_to_end(url)
        while len(_scrape_cache) > _SCRAPE_MAX:
            _scrape_cache.popitem(last=False)
    return extracted, False


def _attempt_domain(url: str) -> str:
    host = (urlparse(url).hostname or "").strip().rstrip(".").lower()
    if host.startswith("www."):
        host = host[4:]
    return host or "desconhecido"


def _record_attempt(
    url: str,
    trigger: db.AttemptTrigger,
    extracted: Extracted | None,
    started: float,
    *,
    item_id: str | None = None,
    cached: bool = False,
    failure: str | None = None,
) -> None:
    """Store one page read for the per-store report. It never stops the scrape from saving."""
    try:
        duration = int((time.monotonic() - started) * 1000)
        if extracted is None:
            db.record_scrape_attempt(
                domain=_attempt_domain(url),
                trigger=trigger,
                item_id=item_id,
                status="failed",
                kind="exception",
                reason=failure,
                duration_ms=duration,
            )
            return
        kind = extracted.kind or ("ok" if extracted.price is not None else None)
        db.record_scrape_attempt(
            domain=_attempt_domain(url),
            trigger=trigger,
            item_id=item_id,
            status=extracted.status,
            kind=kind,
            reason=extracted.reason,
            via="cache" if cached else extracted.via,
            http_status=extracted.http_status,
            proxy_used=bool(extracted.proxy_used) and not cached,
            price_found=extracted.price is not None,
            image_found=bool(extracted.image_url),
            duration_ms=duration,
        )
    except Exception:
        logger.exception("could not record the scrape attempt for %s", _attempt_domain(url))


def _replace_changes(extracted: Extracted, url: str, *, update_name: bool) -> JsonObject:
    """New link: store, photo and price come only from this page."""
    changes: JsonObject = {
        "store": store_name(url),
        "image_url": extracted.image_url,
        "price": extracted.price,
        "currency": extracted.currency,
        "status": extracted.status,
        "message": extracted.message,
        "image_source": extracted.image_source,
        "price_source": extracted.price_source,
        "scrape_error": (extracted.scrape_error or "")[:240] or None,
    }
    _apply_scraped_name(changes, extracted, url, update_name=update_name)
    return changes


def _kept_refresh_message(extracted: Extracted) -> str:
    if extracted.kind == "not_found":
        return NOT_FOUND_MESSAGE
    if extracted.kind == "rate_limited":
        return RATE_LIMITED_MESSAGE
    if extracted.kind == "timeout":
        return TIMEOUT_MESSAGE
    note = f"{extracted.message or ''} {extracted.scrape_error or ''}".lower()
    if "bloque" in note or (extracted.scrape_error or "").startswith("blocked"):
        return "A loja bloqueou a busca automática. Edite o preço ou toque em Tentar de novo."
    return "Não consegui atualizar agora. Edite o preço ou toque em Tentar de novo."


def _refresh_changes(extracted: Extracted, url: str, previous: Item) -> JsonObject:
    changes: JsonObject = {"store": store_name(url)}
    if extracted.image_url:
        changes["image_url"] = extracted.image_url
        changes["image_source"] = extracted.image_source
    if extracted.price is not None:
        changes["price"] = extracted.price
        changes["currency"] = extracted.currency
        changes["price_source"] = extracted.price_source
    image = changes.get("image_url", previous["image_url"])
    price = changes.get("price", previous["price"])
    if extracted.image_url is None and extracted.price is None:
        changes["message"] = _kept_refresh_message(extracted)
        changes["status"] = "failed"
    elif image and price is not None:
        changes["status"] = "ok"
        changes["message"] = None
    elif image:
        changes["status"] = "partial"
        changes["message"] = "Atualizamos a foto, mas o preço continua indisponível."
    else:
        changes["status"] = "partial"
        changes["message"] = "Atualizamos o preço, mas a foto continua indisponível."
    changes["scrape_error"] = (extracted.scrape_error or "")[:240] or None
    if is_block_title(previous["name"]) or previous["name"] == PENDING_NAME:
        _apply_scraped_name(changes, extracted, url, update_name=True)
    return changes


def _apply_scrape(
    item_id: str,
    url: str,
    previous: Item | None,
    *,
    use_cache: bool,
    replace: bool = False,
    update_name: bool = False,
) -> None:
    token = db.detach_request()
    trigger = "create" if replace or previous is None else "refresh"
    started = time.monotonic()
    extracted: Extracted | None = None
    try:
        if use_cache:
            extracted, cached = _cached_extract_hit(url)
        else:
            extracted, cached = extract_product(url), False
        _record_attempt(url, trigger, extracted, started, item_id=item_id, cached=cached)
        if replace or previous is None:
            changes = (
                _replace_changes(extracted, url, update_name=update_name)
                if replace
                else _fields_from_extraction(extracted, url)
            )
            if not replace:
                _apply_scraped_name(changes, extracted, url, update_name=update_name)
        else:
            changes = _refresh_changes(extracted, url, previous)
        current = db.get_item(item_id)
        if current and current.get("price_source") == "manual":
            for key in ("price", "currency", "price_source"):
                changes.pop(key, None)
        if current and current.get("image_source") == "manual" and current.get("image_url"):
            changes.pop("image_url", None)
            changes.pop("image_source", None)
        saved = db.update_item(item_id, changes)
        if saved and saved.get("price") is not None and ("price" in changes):
            _deliver_price_emails(_note_price_change(saved))
    except Exception as exc:
        logger.exception("scrape failed for item %s", item_id)
        if extracted is None:
            _record_attempt(url, trigger, None, started, item_id=item_id, failure=type(exc).__name__)
        failed = {
            "status": "failed",
            "message": "Não consegui ler o preço; edite manualmente",
            "store": store_name(url),
            "scrape_error": "exception",
        }
        if update_name:
            failed["name"] = fallback_product_name(url)
        if replace:
            failed["image_url"] = None
            failed["price"] = None
            failed["currency"] = None
        db.update_item(item_id, failed)
    finally:
        db.restore_request(token)


def schedule_scrape(
    item_id: str,
    url: str,
    previous: Item | None = None,
    *,
    use_cache: bool = True,
    replace: bool = False,
    update_name: bool = False,
) -> None:
    db.commit_request()
    inline = (os.environ.get("WISHLY_SCRAPE_INLINE") or "").strip().lower() in {"1", "true", "yes"}
    if inline:
        _apply_scrape(item_id, url, previous, use_cache=use_cache, replace=replace, update_name=update_name)
        return
    threading.Thread(
        target=_apply_scrape,
        args=(item_id, url, previous),
        kwargs={"use_cache": use_cache, "replace": replace, "update_name": update_name},
        daemon=True,
        name="wishly-scrape",
    ).start()


PRICE_DROP_TITLE = "O preço caiu"
# Who should get an e-mail about which drop; `_deliver_price_emails` decides and sends.
PendingPriceEmail = tuple[Editor, PriceDrop]


def _note_price_change(item: Item) -> list[PendingPriceEmail]:
    """Record the price, tell owners and editors in the bell, and return the drops worth an e-mail."""
    current = item["price"]
    if current is None:
        return []
    recorded = db.record_price(item["id"], current, item["currency"])
    drop = price_drop_from(item, recorded)
    if drop is None:
        return []
    body = bell_body(drop)
    worthy = email_worthy(drop)
    pending: list[PendingPriceEmail] = []
    for person in db.editors_of_list(item["list_id"]):
        db.add_notification(
            person["id"], "price_drop", PRICE_DROP_TITLE, body, item_id=item["id"], list_id=item["list_id"]
        )
        if worthy and person["email_price_alerts"]:
            pending.append((person, drop))
    return pending


def _email_configured() -> bool:
    return bool(
        (os.environ.get("RESEND_API_KEY") or "").strip() and (os.environ.get("WISHLY_EMAIL_FROM") or "").strip()
    )


def _deliver_price_emails(pending: list[PendingPriceEmail]) -> int:
    """One e-mail per person with every drop still due. Never raises; returns how many were sent."""
    if not pending or not _email_configured():
        return 0
    people: dict[str, tuple[Editor, dict[str, PriceDrop]]] = {}
    for person, drop in pending:
        people.setdefault(person["id"], (person, {}))[1][drop.item_id] = drop
    sent = 0
    now = datetime.now(timezone.utc)
    list_names: dict[str, str] = {}
    for person, drops in people.values():
        try:
            last = db.last_price_alerts(person["id"], list(drops))
            due = [drop for drop in drops.values() if should_email(drop, last.get(drop.item_id), now)]
            if not due:
                continue
            notices = []
            for drop in due:
                if drop.list_id not in list_names:
                    list_names[drop.list_id] = db.get_list_name(drop.list_id) or "Sua lista"
                notices.append(
                    DropNotice(
                        drop=drop,
                        list_name=list_names[drop.list_id],
                        image_src=email_image_url(drop.item_id, drop.image_url),
                    )
                )
            rendered = render_price_email(notices, web_base=_web_base())
            if not _send_price_email(person["email"], rendered, user_id=person["id"]):
                continue
            for notice in rendered.shown:
                db.record_price_alert(person["id"], notice.drop.item_id, notice.drop.price, notice.drop.currency)
            sent += 1
        except Exception:
            logger.exception("price email skipped user=%s", person["id"])
    return sent


_RESEND_ERROR_NAME = re.compile(r"[a-z_]{1,64}")


def _resend_error_name(response: Any) -> str:
    """Resend's error type (`validation_error`, ...). Never its message, which can quote addresses."""
    try:
        name = response.json().get("name")
    except Exception:
        return "-"
    return name if isinstance(name, str) and _RESEND_ERROR_NAME.fullmatch(name) else "-"


def _price_email_headers(user_id: str) -> dict[str, str]:
    one_click = unsubscribe_url(user_id)
    if one_click is None:
        return {"List-Unsubscribe": f"<{_web_base()}/configuracoes>"}
    return {"List-Unsubscribe": f"<{one_click}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}


def _send_price_email(email: str, rendered: RenderedEmail, *, user_id: str) -> bool:
    """Best effort. Logs carry the account id, never the address. True only when Resend accepted it."""
    key = (os.environ.get("RESEND_API_KEY") or "").strip()
    sender = (os.environ.get("WISHLY_EMAIL_FROM") or "").strip()
    if not key or not sender:
        return False
    payload = {
        "from": sender,
        "to": [email],
        "subject": rendered.subject,
        "html": rendered.html,
        "text": rendered.text,
        "headers": _price_email_headers(user_id),
    }
    # The same e-mail sent again within 24 hours (a retry after a timeout Resend had in fact
    # accepted) gets Resend's first answer instead of a second copy. A different e-mail has a
    # different key, so it is never mistaken for a repeat.
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:32]
    try:
        import httpx

        response = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {key}", "Idempotency-Key": f"price-alert/{user_id}/{digest}"},
            json=payload,
            timeout=10,
        )
    except Exception as exc:
        logger.info("price email failed user=%s err=%s", user_id, type(exc).__name__)
        return False
    if not 200 <= response.status_code < 300:
        logger.info(
            "price email failed user=%s http=%s name=%s", user_id, response.status_code, _resend_error_name(response)
        )
        return False
    return True


def _send_invitation_email(email: str, *, list_name: str, role: InviteRole, token: str) -> None:
    key = (os.environ.get("RESEND_API_KEY") or "").strip()
    sender = (os.environ.get("WISHLY_EMAIL_FROM") or "").strip()
    if not key or not sender:
        raise InviteEmailDeliveryError("Invitation email delivery is not configured.")

    role_label = "Pode editar (editor)" if role == "editor" else "Só pode ver (viewer)"
    invitation_url = f"{_web_base()}/c/{token}"
    message = (
        f"Você recebeu um convite para a lista {list_name} no Wishly.\n"
        f"Papel: {role_label}.\n"
        "Este convite é válido por sete dias.\n"
        f"Para aceitar, acesse: {invitation_url}"
    )
    try:
        import httpx

        response = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "from": sender,
                "to": [email],
                "subject": f"Convite para {list_name} no Wishly",
                "text": message,
            },
            timeout=10,
        )
    except httpx.HTTPError as exc:
        logger.info("invite email failed err=%s", type(exc).__name__)
        raise InviteEmailDeliveryError("Invitation email provider request failed.") from exc
    if not 200 <= response.status_code < 300:
        # A 403 here usually means WISHLY_EMAIL_FROM is not on a domain verified in Resend.
        logger.info("invite email failed http=%s name=%s", response.status_code, _resend_error_name(response))
        raise InviteEmailDeliveryError("Invitation email provider rejected the request.")


def _email_invite_expiry() -> str:
    return (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()


def _email_invite_public(invite: EmailInviteRow) -> JsonObject:
    return {
        "id": invite["id"],
        "email": invite["email"],
        "role": invite["role"],
        "expires_at": invite["expires_at"],
        "status": invite["status"],
        "created_at": invite["created_at"],
    }


def _deliver_email_invite(invite: EmailInviteRow, *, list_name: str, token: str) -> None:
    try:
        _send_invitation_email(
            invite["email"],
            list_name=list_name,
            role=invite["role"],
            token=token,
        )
    except InviteEmailDeliveryError:
        db.set_email_invite_status(invite["id"], "failed")
        db.commit_request()
        raise HTTPException(
            502,
            "Não foi possível enviar o convite por e-mail. Tente novamente.",
        ) from None


def _apply_scraped_name(changes: JsonObject, extracted: Extracted, url: str, *, update_name: bool) -> None:
    if not update_name:
        return
    title = (extracted.title or "").strip()
    if extracted.status == "failed" or not title or is_block_title(title):
        changes["name"] = fallback_product_name(url)
        return
    changes["name"] = title[:160]


def _enable_info_logs() -> None:
    import logging

    log = logging.getLogger("wishly")
    log.setLevel(logging.INFO)
    if not any(isinstance(handler, logging.StreamHandler) for handler in log.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        log.addHandler(handler)


# Image routes download from the store, which can take 30 s. Holding the request
# connection meanwhile let a list page full of images drain the Postgres pool, so
# their few queries each check out and return a connection on their own.
_STORE_IMAGE_PATH = re.compile(
    r"/api/(?:items/[^/]+|share/[^/]+/items/[^/]+|email/items/[^/]+|secret-santa/[^/]+/items/[^/]+)/image"
)


def _needs_db(request: Request) -> bool:
    path = request.url.path
    if path == "/api/health" or _STORE_IMAGE_PATH.fullmatch(path):
        return False
    return path.startswith("/api") or path.startswith("/s/") or path.startswith("/c/")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    _enable_info_logs()
    jwt_secret()
    # The CPF is stored encrypted, so a missing key must stop the start, not fail the first sign-up.
    pii.require()
    db.migrate()
    db.open_pool()
    web = _web_dir()
    if os.environ.get("QUERO_DISABLE_WEB") != "1" and (web / "index.html").is_file():
        _app.mount("/", StaticFiles(directory=str(web), html=True), name="web")
    yield
    db.close_pool()


_PAGES_ORIGIN = "https://cesarwillemberg.github.io"


def _cors_origins() -> list[str]:
    configured = os.environ.get("CORS_ORIGINS", _PAGES_ORIGIN)
    origins: list[str] = []
    for part in configured.split(","):
        origin = part.strip().rstrip("/")
        if origin and origin not in origins:
            origins.append(origin)
    if _PAGES_ORIGIN not in origins:
        origins.append(_PAGES_ORIGIN)
    return origins


class _JsonRoute(APIRoute):
    """Keeps FastAPI from turning a handler's return annotation into a response model.

    Handlers carry precise return types (rows from `app.rows`, `JsonObject`) for the type checker.
    Left alone, FastAPI would validate each response against them and rewrite the OpenAPI schema
    the web and Flutter clients are built from. A route that sets `response_model` keeps it.
    """

    def __init__(
        self, path: str, endpoint: Callable[..., Any], *, response_model: Any = Default(None), **kwargs: Any
    ) -> None:
        if isinstance(response_model, DefaultPlaceholder):
            response_model = None
        super().__init__(path, endpoint, response_model=response_model, **kwargs)


app = FastAPI(title="Wishly", lifespan=lifespan)
app.router.route_class = _JsonRoute
app.include_router(account_router)
app.include_router(plan_router)
app.include_router(billing_router)
app.include_router(santa_router)
app.include_router(event_router)
app.include_router(custom_event_router)
app.include_router(event_page_router)


@app.middleware("http")
async def one_db_connection(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    if not _needs_db(request):
        return await call_next(request)
    conn, token = db.begin_request()
    try:
        response = await call_next(request)
    except Exception:
        db.end_request(conn, token, commit=False)
        raise
    db.end_request(conn, token, commit=response.status_code < 400)
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?|chrome-extension://[\w-]+|moz-extension://[\w-]+",
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(ValueError)
async def value_error_handler(_request: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


def _require_debug(header: str | None) -> None:
    """Debug routes answer only with WISHLY_DEBUG_FETCH=1 or the WISHLY_DEBUG_TOKEN header; otherwise 404."""
    enabled = (os.environ.get("WISHLY_DEBUG_FETCH") or "").strip() == "1"
    secret = (os.environ.get("WISHLY_DEBUG_TOKEN") or "").strip()
    if enabled:
        return
    if secret and header and hmac.compare_digest(header.encode(), secret.encode()):
        return
    raise HTTPException(404, "Não encontrado.")


def _proxy_on_cron() -> bool:
    return (os.environ.get("WISHLY_PROXY_ON_CRON") or "").strip() == "1"


@app.get("/api/debug/fetch")
def debug_fetch(url: str, x_wishly_debug: str | None = Header(default=None)) -> JsonObject:
    _require_debug(x_wishly_debug)
    ensure_public_url(url)
    started = time.monotonic()
    result = extract_product(url)
    _record_attempt(url, "debug", result, started)
    return {
        "status": result.status,
        "http_status": result.http_status,
        "via": result.via,
        "final_url": result.final_url,
        "price": result.price,
        "currency": result.currency,
        "image_url": result.image_url,
        "title": result.title,
        "message": result.message,
        "scrape_error": result.scrape_error,
        "kind": result.kind,
        "proxy_used": result.proxy_used,
    }


@app.get("/api/debug/scrape-report", include_in_schema=False)
def scrape_report(days: str = "30", x_wishly_debug: str | None = Header(default=None)) -> ScrapeReport:
    # `days` is checked after the token so the route stays a plain 404 for anyone else.
    _require_debug(x_wishly_debug)
    try:
        window = int(days)
    except ValueError:
        window = 0
    if not 1 <= window <= 365:
        raise HTTPException(400, "Informe days entre 1 e 365.")
    return db.scrape_report(window)


@app.get("/api/debug/clicks-report", include_in_schema=False)
def clicks_report(days: str = "30", x_wishly_debug: str | None = Header(default=None)) -> JsonObject:
    """Clicks on product links per store domain, origin and whether the link had an affiliate code."""
    _require_debug(x_wishly_debug)
    try:
        window = int(days)
    except ValueError:
        window = 0
    if not 1 <= window <= 365:
        raise HTTPException(400, "Informe days entre 1 e 365.")
    return {"days": window, "clicks": click_db.click_report(window)}


class ClickBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    item_id: str | None = None
    source: str | None = None


_CLICK_SOURCES = frozenset({"member", "public", "santa"})


@app.post("/api/clicks", status_code=204)
def record_click(body: ClickBody, _: None = Depends(limit_click)) -> Response:
    """A click on an item's product link. Stores only the store's domain and where it came from."""
    item_id = (body.item_id or "").strip()
    item = db.get_item(item_id) if item_id and len(item_id) <= 64 else None
    if item is None:
        raise HTTPException(404, "Item não encontrado.")
    link = buy_url(item["url"])
    host = (urlparse(link).hostname or "").lower() if link else ""
    if link and host:
        source = body.source if body.source in _CLICK_SOURCES else "public"
        store = (urlparse(item["url"]).hostname or host).lower().removeprefix("www.")
        click_db.record_click(store, source, affiliate=link != item["url"])
    return Response(status_code=204)


@app.post("/api/cron/check-prices")
def check_prices(x_cron_secret: str | None = Header(default=None), limit: int = 10) -> JsonObject:
    secret = (os.environ.get("WISHLY_CRON_SECRET") or "").strip()
    if not secret:
        raise HTTPException(404, "Não encontrado.")
    if not x_cron_secret or not hmac.compare_digest(x_cron_secret, secret):
        raise HTTPException(401, "Segredo inválido.")
    checked = 0
    # Drops found in this run go out together: one e-mail per person, after every item was read.
    pending: list[PendingPriceEmail] = []
    # The proxy is paid per request, so the daily check skips it unless WISHLY_PROXY_ON_CRON=1.
    allow_proxy = _proxy_on_cron()
    for item in db.items_due_for_price_check(max(1, min(limit, 25))):
        started = time.monotonic()
        try:
            extracted = extract_product(item["url"], allow_proxy=allow_proxy)
        except Exception as exc:
            logger.exception("price check failed for item %s", item["id"])
            _record_attempt(item["url"], "cron", None, started, item_id=item["id"], failure=type(exc).__name__)
            time.sleep(0.15)
            continue
        _record_attempt(item["url"], "cron", extracted, started, item_id=item["id"])
        if extracted.price is None:
            time.sleep(0.15)
            continue
        updated = db.update_item(
            item["id"],
            {
                "price": extracted.price,
                "currency": extracted.currency or item.get("currency"),
                "status": extracted.status if extracted.status != "failed" else item.get("status") or "ok",
                "scrape_error": (extracted.scrape_error or "")[:240] or None,
            },
        )
        if updated and updated.get("price") is not None:
            pending.extend(_note_price_change(updated))
            checked += 1
        time.sleep(0.15)
    _deliver_price_emails(pending)
    # A failure here never fails the price run, which already did its work.
    reminders = 0
    try:
        reminders = billing_routes.remind_pix_years()
    except Exception:
        logger.exception("pix reminders failed")
    return {"checked": checked, "plus_reminders": reminders}


@app.get("/api/items/{item_id}/prices")
def item_prices(item_id: str, user: User = Depends(current_user)) -> JsonObject:
    _access_item(item_id, user, "viewer")
    points = db.price_history(item_id)
    low = min((point["price"] for point in points), default=None)
    high = max((point["price"] for point in points), default=None)
    return {"prices": points, "lowest": low, "highest": high}


@app.get("/api/health")
def health(db_check: str | None = Query(default=None, alias="db")) -> JsonObject:
    payload: JsonObject = {"ok": True, "database": db.engine_name()}
    if db_check == "1":
        started = time.perf_counter()
        conn = db.checkout()
        try:
            conn.execute("SELECT 1")
            conn.commit()
        finally:
            conn.release()
        payload["db_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return payload


@app.get("/.well-known/assetlinks.json")
def asset_links() -> JSONResponse:
    package = (os.environ.get("ANDROID_PACKAGE") or "com.wishly.app").strip()
    raw = os.environ.get("ANDROID_SHA256_FINGERPRINTS") or ""
    fingerprints = [item.strip() for item in raw.split(",") if item.strip()]
    if not fingerprints:
        fingerprints = ["REPLACE_WITH_SHA256_FINGERPRINT"]
    return JSONResponse(
        [
            {
                "relation": ["delegate_permission/common.handle_all_urls"],
                "target": {
                    "namespace": "android_app",
                    "package_name": package,
                    "sha256_cert_fingerprints": fingerprints,
                },
            }
        ]
    )


@app.get("/.well-known/apple-app-site-association")
def apple_app_site_association() -> JSONResponse:
    app_id = (os.environ.get("IOS_APP_ID") or "TEAMID.com.wishly.app").strip()
    return JSONResponse(
        {
            "applinks": {
                "apps": [],
                "details": [{"appID": app_id, "paths": ["/s/*", "/c/*"]}],
            }
        }
    )


@app.get("/s/{code}")
def short_link(code: str, request: Request) -> Response:
    found = db.get_list_by_share_token(code)
    if found is None:
        page = "<!doctype html><html lang='pt-BR'><head><meta charset='utf-8'><title>Link indisponível</title></head><body><p>Esse link não está mais disponível.</p></body></html>"
        return Response(page, status_code=404, media_type="text/html; charset=utf-8")
    public_id = found.get("short_code") or code
    target = f"{_web_base()}/#/l/{public_id}"
    owner = _owner_label(db.get_user(found["user_id"]))
    title = found["name"]
    description = f"Lista de {owner} no Wishly"
    image = ""
    for item in found.get("items") or []:
        if item.get("image_url"):
            image = f"{_short_base(request)}/api/share/{public_id}/items/{item['id']}/image"
            break
    image_tag = f'<meta property="og:image" content="{html.escape(image, quote=True)}">' if image else ""
    page = f"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<title>{html.escape(title)} — Wishly</title>
<meta property="og:site_name" content="Wishly">
<meta property="og:type" content="website">
<meta property="og:title" content="{html.escape(title, quote=True)}">
<meta property="og:description" content="{html.escape(description, quote=True)}">
<meta property="og:url" content="{html.escape(_short_base(request) + "/s/" + public_id, quote=True)}">
{image_tag}
<meta http-equiv="refresh" content="0;url={html.escape(target, quote=True)}">
<script>location.replace({json.dumps(target)});</script>
</head>
<body>
<p>Abrindo a lista… <a href="{html.escape(target, quote=True)}">Continuar</a></p>
</body>
</html>"""
    return Response(page, media_type="text/html; charset=utf-8")


@app.get("/c/{code}")
def invite_link(code: str, request: Request) -> Response:
    found = db.get_invite(code)
    if found is None:
        page = "<!doctype html><html lang='pt-BR'><head><meta charset='utf-8'><title>Convite indisponível</title></head><body><p>Esse convite não está mais disponível.</p></body></html>"
        return Response(page, status_code=404, media_type="text/html; charset=utf-8")
    role = found["invite_role"]
    role_label = "pode editar" if role == "editor" else "só pode ver"
    target = f"{_web_base()}/#/c/{code}"
    owner = _owner_label(db.get_user(found["user_id"]))
    title = found["name"]
    description = f"{owner} convidou você para esta lista. Você {role_label}."
    image = ""
    for item in found.get("items") or []:
        if item.get("image_url"):
            public_id = found.get("short_code") or found.get("share_token")
            if public_id:
                image = f"{_short_base(request)}/api/share/{public_id}/items/{item['id']}/image"
            break
    image_tag = f'<meta property="og:image" content="{html.escape(image, quote=True)}">' if image else ""
    page = f"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<title>{html.escape(title)} — Wishly</title>
<meta property="og:site_name" content="Wishly">
<meta property="og:type" content="website">
<meta property="og:title" content="{html.escape(title, quote=True)}">
<meta property="og:description" content="{html.escape(description, quote=True)}">
<meta property="og:url" content="{html.escape(_short_base(request) + "/c/" + code, quote=True)}">
{image_tag}
<meta http-equiv="refresh" content="0;url={html.escape(target, quote=True)}">
<script>location.replace({json.dumps(target)});</script>
</head>
<body>
<p>Abrindo o convite… <a href="{html.escape(target, quote=True)}">Continuar</a></p>
</body>
</html>"""
    return Response(page, media_type="text/html; charset=utf-8")


def _image_media(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _require_password(user: User, password: str) -> StoredUser:
    """The stored account, once `password` matches it. Callers reuse it instead of reading it again."""
    found = db.get_user_by_email(user["email"])
    if found is None or not verify_password(password, found["password_hash"]):
        raise HTTPException(401, "Senha atual incorreta.")
    return found


@app.get("/api/me")
@app.get("/api/auth/me")
def me(user: User = Depends(current_user)) -> JsonObject:
    return _public_user(user)


@app.patch("/api/me")
@app.patch("/api/auth/me")
def patch_me(body: ProfileBody, user: User = Depends(current_user)) -> JsonObject:
    sent = body.model_fields_set
    stored = user
    if "email_price_alerts" in sent and body.email_price_alerts is not None:
        updated = db.set_email_price_alerts(user["id"], body.email_price_alerts)
        if updated is None:
            raise HTTPException(404, "Conta não encontrada.")
        stored = updated
    if "display_name" in sent:
        raw = " ".join((body.display_name or "").split())
        if len(raw) > 80:
            raise HTTPException(400, "O nome pode ter no máximo 80 caracteres.")
        updated = db.set_display_name(user["id"], raw or None)
        if updated is None:
            raise HTTPException(404, "Conta não encontrada.")
        stored = updated
    return _public_user(stored)


@app.post("/api/me/password")
def change_password(
    body: PasswordChange,
    user: User = Depends(current_user),
    authorization: str | None = Header(default=None),
    _: None = Depends(limit_account),
) -> JsonObject:
    account = _require_password(user, body.current_password or "")
    if body.new_password and verify_password(body.new_password, account["password_hash"]):
        raise HTTPException(400, "Escolha uma senha diferente da atual.")
    new_password = clean_new_password(body.new_password, email=user["email"])
    stored = db.replace_password(user["id"], hash_password(new_password))
    if stored is None:
        raise HTTPException(404, "Conta não encontrada.")
    db.commit_request()
    notify_password_changed(stored)
    return _auth_payload(stored, remember=remembered(authorization))


@app.put("/api/me/avatar")
async def put_avatar(
    request: Request, user: User = Depends(current_user), _: None = Depends(limit_account)
) -> JsonObject:
    data = await request.body()
    if len(data) > 1_000_000:
        raise HTTPException(400, "A imagem precisa ter no máximo 1 MB.")
    media = _image_media(data)
    if media is None:
        raise HTTPException(400, "Envie uma imagem JPEG, PNG ou WebP.")
    stored = db.save_avatar(user["id"], data, media)
    if stored is None:
        raise HTTPException(404, "Conta não encontrada.")
    return _public_user(stored)


@app.delete("/api/me/avatar")
def remove_avatar(user: User = Depends(current_user), _: None = Depends(limit_account)) -> JsonObject:
    db.delete_avatar(user["id"])
    stored = db.get_user(user["id"])
    if stored is None:
        raise HTTPException(404, "Conta não encontrada.")
    return _public_user(stored)


@app.get("/api/users/{user_id}/avatar")
def user_avatar(user_id: str, request: Request) -> Response:
    found = db.get_avatar(user_id)
    if found is None:
        raise HTTPException(404, "Foto não encontrada.")
    tag = f'"{found["updated_at"]}"'
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers={"ETag": tag, "Cache-Control": "public, max-age=86400"})
    return Response(
        content=found["content"],
        media_type=found["media_type"],
        headers={"ETag": tag, "Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/notifications")
def get_notifications(
    scope: Literal["active", "trash"] = "active",
    limit: int = Query(default=40, ge=1, le=200),
    user: User = Depends(current_user),
) -> JsonObject:
    rows = db.notifications_for(user["id"], trash=scope == "trash", limit=limit)
    unread, trash = db.notification_counts(user["id"])
    return {"notifications": rows, "unread": unread, "trash_count": trash}


@app.post("/api/notifications/read", status_code=204)
def read_notifications(user: User = Depends(current_user)) -> Response:
    db.mark_notifications_read(user["id"])
    return Response(status_code=204)


def _notification_done(done: bool) -> Response:
    if not done:
        raise HTTPException(404, "Aviso não encontrado.")
    return Response(status_code=204)


@app.post("/api/notifications/{notification_id}/read", status_code=204)
def read_notification(notification_id: str, user: User = Depends(current_user)) -> Response:
    return _notification_done(db.mark_notification_read(user["id"], notification_id))


@app.delete("/api/notifications/{notification_id}", status_code=204)
def delete_notification(notification_id: str, user: User = Depends(current_user)) -> Response:
    return _notification_done(db.trash_notification(user["id"], notification_id))


@app.post("/api/notifications/{notification_id}/restore", status_code=204)
def restore_notification(notification_id: str, user: User = Depends(current_user)) -> Response:
    return _notification_done(db.restore_notification(user["id"], notification_id))


@app.delete("/api/notifications/{notification_id}/permanent", status_code=204)
def purge_notification(notification_id: str, user: User = Depends(current_user)) -> Response:
    return _notification_done(db.purge_notification(user["id"], notification_id))


@app.get("/api/lists")
def get_lists(request: Request, user: User = Depends(current_user)) -> JsonObject:
    rows = db.lists_for_user(user["id"])
    allowed = writable_lists(user, rows)
    return {"lists": [{**_present_list(item, request), "writable": item["id"] in allowed} for item in rows]}


@app.post("/api/lists", status_code=201)
def post_list(body: ListBody, request: Request, user: User = Depends(current_user)) -> JsonObject:
    name = _clean_name(body.name)
    require_list_slot(user)
    return _present_list(db.create_list(user["id"], name), request)


@app.patch("/api/lists/{list_id}")
def patch_list(list_id: str, body: ListBody, request: Request, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "owner", write=True)
    updated = db.rename_list(list_id, user["id"], _clean_name(body.name))
    if updated is None:
        raise HTTPException(404, "Lista não encontrada.")
    return _present_list(updated, request)


@app.delete("/api/lists/{list_id}", status_code=204)
def remove_list(list_id: str, user: User = Depends(current_user)) -> Response:
    _access(list_id, user, "owner")
    if not db.delete_list(list_id, user["id"]):
        raise HTTPException(404, "Lista não encontrada.")
    return Response(status_code=204)


def _new_share_token() -> str:
    return secrets.token_urlsafe(18)


def _save_share(list_id: str, user_id: str, token: str | None, code: str | None) -> ListSummary:
    try:
        updated = db.set_share(list_id, user_id, token, code)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if updated is None:
        raise HTTPException(404, "Lista não encontrada.")
    return updated


@app.post("/api/lists/{list_id}/share")
def create_share(list_id: str, request: Request, user: User = Depends(current_user)) -> JsonObject:
    current = _access(list_id, user, "owner")
    if current["share_token"] and current["short_code"]:
        return _present_list(current, request)
    require_share_slot(list_id, user)
    token = current["share_token"] or _new_share_token()
    code = current["short_code"] or _fresh_short_code(list_id)
    updated = _save_share(list_id, user["id"], token, code)
    return _present_list(updated, request)


@app.post("/api/lists/{list_id}/share/regenerate")
def regenerate_share(list_id: str, request: Request, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "owner")
    require_share_slot(list_id, user)
    updated = _save_share(list_id, user["id"], _new_share_token(), _fresh_short_code(list_id))
    return _present_list(updated, request)


@app.delete("/api/lists/{list_id}/share", status_code=200)
def revoke_share(list_id: str, request: Request, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "owner")
    updated = _save_share(list_id, user["id"], None, None)
    return _present_list(updated, request)


def _save_invite(list_id: str, user_id: str, role: InviteRole, code: str | None, request: Request) -> JsonObject:
    try:
        saved = db.set_invite_code(list_id, role, code)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not saved:
        raise HTTPException(404, "Lista não encontrada.")
    found = db.get_list_for_member(list_id, user_id)
    if found is None:
        raise HTTPException(404, "Lista não encontrada.")
    return _present_list(found, request)


@app.post("/api/lists/{list_id}/invites/{role}")
def create_invite(list_id: str, role: str, request: Request, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "owner")
    invite_role = _clean_invite_role(role)
    current = db.get_list_for_member(list_id, user["id"])
    assert current is not None
    existing = current["invite_editor_code"] if invite_role == "editor" else current["invite_viewer_code"]
    if existing:
        return _present_list(current, request)
    require_share_slot(list_id, user)
    return _save_invite(list_id, user["id"], invite_role, _fresh_invite_code(), request)


@app.post("/api/lists/{list_id}/invites/{role}/regenerate")
def regenerate_invite(list_id: str, role: str, request: Request, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "owner")
    require_share_slot(list_id, user)
    return _save_invite(list_id, user["id"], _clean_invite_role(role), _fresh_invite_code(), request)


@app.delete("/api/lists/{list_id}/invites/{role}")
def disable_invite(list_id: str, role: str, request: Request, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "owner")
    return _save_invite(list_id, user["id"], _clean_invite_role(role), None, request)


@app.get("/api/invites/{code}")
def preview_invite(code: str, user: User = Depends(current_user)) -> JsonObject:
    found = db.get_invite(code)
    if found is None:
        raise HTTPException(404, "Esse convite não está mais disponível.")
    return {"list_id": found["id"], "name": found["name"], "role": found["invite_role"]}


@app.get("/api/invites/{token}/preview", response_model=InvitePreview)
def preview_any_invite(token: str) -> JsonObject:
    digest = hashlib.sha256(token.encode()).hexdigest()
    email_invite = db.get_email_invite_by_digest(digest)
    if email_invite is not None and email_invite["status"] in {"pending", "failed"}:
        list_name = db.get_list_name(email_invite["list_id"])
        if list_name is None:
            raise HTTPException(404, "Esse convite não está mais disponível.")
        return {
            "kind": "email",
            "list_id": email_invite["list_id"],
            "list_name": list_name,
            "role": email_invite["role"],
            "expires_at": email_invite["expires_at"],
        }

    found = db.get_invite(token)
    if found is None:
        raise HTTPException(404, "Esse convite não está mais disponível.")
    return {
        "kind": "link",
        "list_id": found["id"],
        "list_name": found["name"],
        "role": found["invite_role"],
        "expires_at": None,
    }


@app.post("/api/invites/{code}/accept")
def accept_invite(code: str, request: Request, user: User = Depends(current_user)) -> JsonObject:
    found = db.get_invite(code)
    if found is not None:
        if found["user_id"] != user["id"]:
            require_member_slot(found["id"], user)
            db.add_member(found["id"], user["id"], found["invite_role"])
        updated = db.get_list_for_member(found["id"], user["id"])
        if updated is None:
            raise HTTPException(404, "Lista não encontrada.")
        return _present_list(updated, request)

    email_invite = db.get_email_invite_by_digest(
        hashlib.sha256(code.encode()).hexdigest(),
        include_accepted=True,
    )
    if email_invite is None:
        raise HTTPException(404, "Esse convite não está mais disponível.")
    if _clean_email(user["email"]) != _clean_email(email_invite["email"]):
        raise HTTPException(403, "Este convite foi enviado para outro e-mail.")
    if email_invite["status"] != "accepted":
        require_member_slot(email_invite["list_id"], user)
    if not db.accept_email_invite(email_invite["id"], user["id"]):
        raise HTTPException(404, "Esse convite não está mais disponível.")
    updated = db.get_list_for_member(email_invite["list_id"], user["id"])
    if updated is None:
        raise HTTPException(404, "Lista não encontrada.")
    return _present_list(updated, request)


@app.get("/api/lists/{list_id}/members")
def get_members(list_id: str, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "viewer")
    return {"members": db.list_members(list_id)}


@app.post("/api/lists/{list_id}/members")
def invite_member(list_id: str, body: MemberBody, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "owner")
    role = _clean_invite_role(body.role)
    email = _clean_email(body.email)
    account = db.get_user_by_email(email)
    if account is None:
        raise HTTPException(404, "Não há conta com esse e-mail. Envie o link de convite.")
    if account["id"] == user["id"]:
        raise HTTPException(400, "Você já é o dono desta lista.")
    require_share_slot(list_id, user)
    require_member_slot(list_id, account, added_by_owner=True)
    db.add_member(list_id, account["id"], role)
    db.cancel_pending_email_invite(list_id, _clean_email(email))
    return {"members": db.list_members(list_id)}


@app.post("/api/lists/{list_id}/email-invites", response_model=EmailInviteCreationResponse)
def invite_member_by_email(
    list_id: str,
    body: MemberBody,
    request: Request,
    user: User = Depends(current_user),
) -> JsonObject:
    found = _access(list_id, user, "owner")
    role = _clean_invite_role(body.role)
    email = _clean_email(body.email)
    account = db.get_user_by_email(_clean_email(email))
    if account is not None and account["id"] == user["id"]:
        raise HTTPException(400, "Você já é o dono desta lista.")
    require_share_slot(list_id, user)
    if account is not None:
        require_member_slot(list_id, account, added_by_owner=True)
        db.add_member(list_id, account["id"], role)
        db.cancel_pending_email_invite(list_id, _clean_email(email))
        return {"kind": "member", "members": db.list_members(list_id)}

    limit_invite(request)
    token = secrets.token_urlsafe(32)
    invite = db.upsert_email_invite(
        list_id,
        _clean_email(email),
        role,
        hashlib.sha256(token.encode()).hexdigest(),
        _email_invite_expiry(),
    )
    db.commit_request()
    _deliver_email_invite(invite, list_name=found["name"], token=token)
    return {"kind": "invite", "invite": _email_invite_public(invite)}


@app.get("/api/lists/{list_id}/email-invites", response_model=EmailInviteListResponse)
def list_email_invites(list_id: str, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "owner")
    invites = [
        _email_invite_public(invite)
        for invite in db.list_email_invites(list_id)
        if invite["status"] in {"pending", "failed"}
    ]
    return {"invites": invites}


@app.post(
    "/api/lists/{list_id}/email-invites/{invite_id}/resend",
    response_model=EmailInviteResendResponse,
)
def resend_email_invite(
    list_id: str,
    invite_id: str,
    request: Request,
    user: User = Depends(current_user),
) -> JsonObject:
    found = _access(list_id, user, "owner")
    invite = next(
        (
            candidate
            for candidate in db.list_email_invites(list_id)
            if candidate["id"] == invite_id and candidate["status"] in {"pending", "failed"}
        ),
        None,
    )
    if invite is None:
        raise HTTPException(404, "Esse convite não está mais disponível.")
    limit_invite(request)
    token = secrets.token_urlsafe(32)
    rotated = db.rotate_email_invite(
        list_id,
        invite_id,
        hashlib.sha256(token.encode()).hexdigest(),
        _email_invite_expiry(),
    )
    if rotated is None:
        raise HTTPException(404, "Esse convite não está mais disponível.")
    db.commit_request()
    _deliver_email_invite(rotated, list_name=found["name"], token=token)
    return {"invite": _email_invite_public(rotated)}


@app.delete("/api/lists/{list_id}/email-invites/{invite_id}", status_code=204)
def cancel_email_invite(list_id: str, invite_id: str, user: User = Depends(current_user)) -> Response:
    _access(list_id, user, "owner")
    invite = next(
        (
            candidate
            for candidate in db.list_email_invites(list_id)
            if candidate["id"] == invite_id and candidate["status"] in {"pending", "failed"}
        ),
        None,
    )
    if invite is None:
        raise HTTPException(404, "Esse convite não está mais disponível.")
    if not db.cancel_pending_email_invite(list_id, _clean_email(invite["email"])):
        raise HTTPException(404, "Esse convite não está mais disponível.")
    return Response(status_code=204)


@app.patch("/api/lists/{list_id}/members/{member_id}")
def change_member_role(list_id: str, member_id: str, body: RoleBody, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "owner")
    role = _clean_invite_role(body.role)
    if not db.set_member_role(list_id, member_id, role):
        raise HTTPException(404, "Esse membro não pode mudar de papel.")
    return {"members": db.list_members(list_id)}


@app.delete("/api/lists/{list_id}/members/{member_id}")
def remove_member(list_id: str, member_id: str, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "owner")
    if member_id == user["id"]:
        raise HTTPException(400, "O dono não sai da lista por aqui. Exclua a lista se quiser encerrá-la.")
    if not db.remove_member(list_id, member_id):
        raise HTTPException(404, "Membro não encontrado.")
    return {"members": db.list_members(list_id)}


@app.post("/api/lists/{list_id}/leave", status_code=204)
def leave_list(list_id: str, user: User = Depends(current_user)) -> Response:
    found = _access(list_id, user, "viewer")
    if found["role"] == "owner":
        raise HTTPException(400, "O dono não pode sair da lista. Exclua a lista se quiser encerrá-la.")
    if not db.remove_member(list_id, user["id"]):
        raise HTTPException(404, "Lista não encontrada.")
    return Response(status_code=204)


@app.patch("/api/lists/{list_id}/settings")
def patch_list_settings(
    list_id: str, body: ListSettings, request: Request, user: User = Depends(current_user)
) -> JsonObject:
    _access(list_id, user, "owner", write=True)
    sent = body.model_fields_set
    fields: JsonObject = {}
    if "reservations_enabled" in sent and body.reservations_enabled is not None:
        fields["reservations_enabled"] = 1 if body.reservations_enabled else 0
    if "show_reservations" in sent and body.show_reservations is not None:
        fields["show_reservations"] = 1 if body.show_reservations else 0
    if "budget" in sent:
        if body.budget is not None and (body.budget < 0 or body.budget > 100_000_000):
            raise HTTPException(400, "Informe um orçamento válido.")
        fields["budget"] = None if body.budget is None else round(float(body.budget), 2)
    if "budget_currency" in sent:
        fields["budget_currency"] = _clean_currency(body.budget_currency)
    updated = db.update_list_settings(list_id, user["id"], fields)
    if updated is None:
        raise HTTPException(404, "Lista não encontrada.")
    return _present_list(updated, request)


@app.get("/api/lists/{list_id}/items")
def get_items(list_id: str, request: Request, user: User = Depends(current_user)) -> JsonObject:
    found = _access(list_id, user, "viewer")
    items = _attach_history(
        _present_items(
            db.list_items(list_id),
            member=True,
            user_id=user["id"],
            reveal_reservations=_reveal_reservations(found),
        )
    )
    totals, purchased_totals, unpriced = _split_totals(items)
    return {
        "list": {**_present_list(found, request), "writable": list_id in writable_lists(user, [found])},
        "categories": db.list_categories(list_id),
        "items": items,
        "totals": totals,
        "purchased_totals": purchased_totals,
        "unpriced_count": unpriced,
    }


@app.post("/api/lists/{list_id}/categories", status_code=201)
def post_category(list_id: str, body: CategoryBody, user: User = Depends(current_user)) -> Category:
    _access(list_id, user, "editor")
    name = _clean_name(body.name)
    parent_id = _category_on_list(list_id, body.parent_id)
    try:
        return db.create_category(list_id, name, parent_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.patch("/api/categories/{category_id}")
def patch_category(category_id: str, body: CategoryUpdate, user: User = Depends(current_user)) -> Category:
    category = _require_category(category_id, user)
    sent = body.model_fields_set
    if "name" not in sent and "parent_id" not in sent:
        raise HTTPException(400, "Informe um nome.")
    changes: JsonObject = {}
    if "name" in sent:
        changes["name"] = _clean_name(body.name or "")
    if "parent_id" in sent:
        changes["parent_id"] = _category_on_list(category["list_id"], body.parent_id)
    try:
        updated = db.update_category(category_id, **changes)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if updated is None:
        raise HTTPException(404, "Categoria não encontrada.")
    return updated


@app.delete("/api/categories/{category_id}", status_code=204)
def remove_category(category_id: str, user: User = Depends(current_user)) -> Response:
    _require_category(category_id, user)
    if not db.delete_category(category_id):
        raise HTTPException(404, "Categoria não encontrada.")
    return Response(status_code=204)


@app.post("/api/lists/{list_id}/categories/reorder")
def reorder_categories(list_id: str, body: CategoryOrder, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "editor")
    try:
        if "parent_id" in body.model_fields_set:
            parent_id = _category_on_list(list_id, body.parent_id)
            return {"categories": db.reorder_categories(list_id, body.ids, parent_id)}
        return {"categories": db.reorder_categories(list_id, body.ids)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/lists/{list_id}/items/reorder")
def reorder_list_items(list_id: str, body: ItemOrder, user: User = Depends(current_user)) -> JsonObject:
    _access(list_id, user, "editor")
    try:
        db.reorder_items(list_id, body.ids)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@app.post("/api/lists/{list_id}/items", status_code=201)
def create_item(
    list_id: str, body: ItemCreate, user: User = Depends(current_user), _: None = Depends(limit_scrape)
) -> JsonObject:
    _access(list_id, user, "editor")
    typed = " ".join((body.name or "").split())
    name = _clean_name(typed) if typed else PENDING_NAME
    url = (body.url or "").strip()
    if len(url) > 2000:
        raise HTTPException(400, "Esse link é longo demais.")
    ensure_public_url(url)
    manual_price = None
    if body.price is not None:
        if body.price < 0 or body.price > 100_000_000:
            raise HTTPException(400, "Informe um preço válido.")
        manual_price = round(float(body.price), 2)
    image = (body.image_url or "").strip()
    if image:
        if len(image) > 2000:
            raise HTTPException(400, "A URL da imagem é longa demais.")
        ensure_public_url(image)
    if body.quantity is not None and (body.quantity < 1 or body.quantity > 999):
        raise HTTPException(400, "A quantidade precisa ficar entre 1 e 999.")
    item = db.insert_item(
        list_id,
        {
            "name": name,
            "url": url,
            "category_id": _category_on_list(list_id, body.category_id),
            "added_by": user["id"],
            "store": store_name(url),
            "status": "pending",
            "message": "Lendo a página da loja…",
            "priority": body.priority if body.priority in {"muito", "quero", "talvez"} else "quero",
            "note": (body.note or "").strip()[:2000] or None,
            "color": (body.color or "").strip()[:40] or None,
            "size_label": (body.size_label or "").strip()[:40] or None,
            "voltage": (body.voltage or "").strip()[:20] or None,
            "quantity": body.quantity,
            "price": manual_price,
            "currency": _clean_currency(body.currency) if manual_price is not None else None,
            "price_source": "manual" if manual_price is not None else None,
            "image_url": image or None,
            "image_source": "manual" if image else None,
        },
    )
    schedule_scrape(item["id"], url, update_name=not typed)
    return _present_items([item], member=True, user_id=user["id"])[0]


@app.patch("/api/items/{item_id}")
def patch_item(item_id: str, body: ItemUpdate, user: User = Depends(current_user)) -> JsonObject:
    current = _require_item(item_id, user)
    sent = body.model_fields_set
    changes: JsonObject = {}
    new_url = None
    if "url" in sent:
        new_url = (body.url or "").strip()
        if len(new_url) > 2000:
            raise HTTPException(400, "Esse link é longo demais.")
        if new_url == current["url"]:
            # Same link as before: nothing to look up, so editing a name or note never depends on DNS.
            new_url = None
        else:
            ensure_public_url(new_url)
    if "name" in sent:
        changes["name"] = _clean_name(body.name or "")
    if new_url is None and "image_url" in sent:
        raw = (body.image_url or "").strip()
        if not raw:
            changes["image_url"] = None
            changes["image_source"] = "manual"
        else:
            if len(raw) > 2000:
                raise HTTPException(400, "A URL da imagem é longa demais.")
            ensure_public_url(raw)
            changes["image_url"] = raw
            changes["image_source"] = "manual"
    if new_url is None and "price" in sent:
        if body.price is None:
            changes["price"] = None
            changes["price_source"] = "manual"
        else:
            if body.price < 0 or body.price > 100_000_000:
                raise HTTPException(400, "Informe um preço válido.")
            changes["price"] = round(float(body.price), 2)
            changes["price_source"] = "manual"
    if new_url is None and "currency" in sent:
        changes["currency"] = _clean_currency(body.currency)
    if "category_id" in sent:
        changes["category_id"] = _category_on_list(current["list_id"], body.category_id)
    if "priority" in sent:
        priority = (body.priority or "").strip().lower()
        if priority not in {"muito", "quero", "talvez"}:
            raise HTTPException(400, "Escolha quero muito, quero ou talvez.")
        changes["priority"] = priority
    if "position" in sent and body.position is not None:
        changes["position"] = body.position
    for key, limit in (("note", 2000), ("color", 40), ("size_label", 40), ("voltage", 20)):
        if key in sent:
            raw = (getattr(body, key) or "").strip()
            changes[key] = raw[:limit] or None
    if "quantity" in sent:
        if body.quantity is not None and (body.quantity < 1 or body.quantity > 999):
            raise HTTPException(400, "A quantidade precisa ficar entre 1 e 999.")
        changes["quantity"] = body.quantity
    if "purchased" in sent:
        if body.purchased:
            changes["purchased"] = 1
            changes["purchased_at"] = datetime.now(timezone.utc).isoformat()
            changes["purchased_by"] = user["id"]
        else:
            changes["purchased"] = 0
            changes["purchased_at"] = None
            changes["purchased_by"] = None
    if not changes and new_url is None:
        return _present_items([current], member=True, user_id=user["id"])[0]
    content_changed = any(key in changes for key in ("image_url", "price", "currency"))
    image = changes["image_url"] if "image_url" in changes else current["image_url"]
    price = changes["price"] if "price" in changes else current["price"]
    # Saving the form with the price and photo still empty must not replace a scrape message.
    already_empty = current.get("price") is None and not (current.get("image_url") or "").strip()
    still_empty = price is None and not image
    if content_changed and already_empty and still_empty:
        content_changed = False
    if content_changed and image and price is not None:
        changes["status"] = "ok"
        changes["message"] = None
    elif content_changed and (image or price is not None):
        changes["status"] = "partial"
        if price is None:
            changes["message"] = "Preço informado manualmente ainda está vazio."
        else:
            changes["message"] = "Foto informada manualmente ainda está vazia."
    elif content_changed:
        changes["status"] = "failed"
        changes["message"] = "Foto e preço não informados."
    if new_url is not None:
        changes["url"] = new_url
        changes["store"] = store_name(new_url)
        changes["price"] = None
        changes["currency"] = None
        changes["image_url"] = None
        changes["image_source"] = None
        changes["price_source"] = None
        changes["status"] = "pending"
        changes["message"] = "Lendo a página da loja…"
    updated = db.update_item(item_id, changes)
    if updated is None:
        raise HTTPException(404, "Item não encontrado.")
    if new_url is not None:
        name_edited = "name" in sent and changes.get("name") != current["name"]
        schedule_scrape(item_id, new_url, previous=current, use_cache=False, replace=True, update_name=not name_edited)
    return _present_items([updated], member=True, user_id=user["id"])[0]


@app.post("/api/items/{item_id}/refresh")
def refresh_item(item_id: str, user: User = Depends(current_user), _: None = Depends(limit_scrape)) -> JsonObject:
    current = _require_item(item_id, user)
    pending = db.update_item(item_id, {"status": "pending", "message": "Atualizando a página da loja…"})
    if pending is None:
        raise HTTPException(404, "Item não encontrado.")
    schedule_scrape(item_id, current["url"], previous=current, use_cache=False)
    return _present_items([pending], member=True, user_id=user["id"])[0]


@app.post("/api/items/{item_id}/reservation")
def member_reserve(item_id: str, body: ReserveBody, user: User = Depends(current_user)) -> JsonObject:
    item = _access_item(item_id, user, "viewer")
    if item["reserved"]:
        raise HTTPException(409, "Alguém já marcou este item.")
    label = " ".join((body.name or "").split())[:80] or db.person_label(user["email"], user.get("display_name"))
    updated = db.update_item(
        item_id,
        {
            "reserved_label": label,
            "reserved_by": user["id"],
            "reserved_token_hash": None,
            "reserved_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    if updated is None:
        raise HTTPException(404, "Item não encontrado.")
    return _present_items([updated], member=True, user_id=user["id"])[0]


@app.delete("/api/items/{item_id}/reservation", status_code=204)
def owner_clear_reservation(item_id: str, user: User = Depends(current_user)) -> Response:
    item = _access_item(item_id, user, "viewer")
    membership = db.get_list_for_member(item["list_id"], user["id"])
    if membership and membership["role"] == "viewer" and item.get("reserved_by") != user["id"]:
        raise HTTPException(403, "Só quem reservou pode desmarcar.")
    db.update_item(
        item["id"],
        {"reserved_label": None, "reserved_token_hash": None, "reserved_at": None, "reserved_by": None},
    )
    return Response(status_code=204)


@app.delete("/api/items/{item_id}", status_code=204)
def remove_item(item_id: str, user: User = Depends(current_user)) -> Response:
    # Removing stays open on a read-only list: it is how someone gets back under the limits.
    _access_item(item_id, user, "editor", write=False)
    if not db.delete_item(item_id):
        raise HTTPException(404, "Item não encontrado.")
    return Response(status_code=204)


@app.get("/api/share/{token}")
def share_view(token: str, x_claims: str | None = Header(default=None)) -> JsonObject:
    found = db.get_list_by_share_token(token)
    if found is None:
        raise HTTPException(404, "Esse link não está mais disponível.")
    claims = _claims(x_claims)
    items = _present_items(found["items"], member=False, user_id=None, claims=claims)
    totals, purchased_totals, unpriced = _split_totals(items)
    return {
        # The row has no share_path (the list payload builds it for members), so the path is always the token's.
        "list": {"name": found["name"], "share_path": f"/l/{token}"},
        "categories": db.list_categories(found["id"]),
        "items": items,
        "totals": totals,
        "purchased_totals": purchased_totals,
        "unpriced_count": unpriced,
    }


@app.post("/api/share/{token}/items/{item_id}/reservation")
def reserve_item(token: str, item_id: str, body: ReserveBody) -> JsonObject:
    found = db.get_list_by_share_token(token)
    if found is None:
        raise HTTPException(404, "Esse link não está mais disponível.")
    item = next((entry for entry in found["items"] if entry["id"] == item_id), None)
    if item is None:
        raise HTTPException(404, "Item não encontrado.")
    if not found.get("reservations_enabled", True):
        raise HTTPException(403, "Reservas estão desligadas nesta lista.")
    if item["reserved"]:
        raise HTTPException(409, "Alguém já marcou este item.")
    label = " ".join((body.name or "").split())[:80] or None
    claim = secrets.token_urlsafe(24)
    digest = hashlib.sha256(claim.encode()).hexdigest()
    db.update_item(
        item_id,
        {
            "reserved_label": label,
            "reserved_token_hash": digest,
            "reserved_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return {"claim_token": claim, "reserved_label": label}


@app.delete("/api/share/{token}/items/{item_id}/reservation", status_code=204)
def clear_reservation(token: str, item_id: str, x_claim_token: str | None = Header(default=None)) -> Response:
    found = db.get_list_by_share_token(token)
    if found is None:
        raise HTTPException(404, "Esse link não está mais disponível.")
    item = next((entry for entry in found["items"] if entry["id"] == item_id), None)
    if item is None:
        raise HTTPException(404, "Item não encontrado.")
    if not _claim_matches(item, x_claim_token):
        raise HTTPException(403, "Só quem reservou pode desmarcar.")
    db.update_item(item_id, {"reserved_label": None, "reserved_token_hash": None, "reserved_at": None})
    return Response(status_code=204)


@app.get("/api/items/{item_id}/image")
def item_image(item_id: str, user: User = Depends(current_user)) -> Response:
    item = _access_item(item_id, user, "viewer")
    return _image_response(item)


@app.get("/api/share/{token}/items/{item_id}/image")
def shared_item_image(token: str, item_id: str) -> Response:
    found = db.get_list_by_share_token(token)
    if found is None:
        raise HTTPException(404, "Esse link não está mais disponível.")
    item = next((entry for entry in found["items"] if entry["id"] == item_id), None)
    if item is None:
        raise HTTPException(404, "Imagem indisponível.")
    return _image_response(item)


@app.get("/api/secret-santa/{slug}/items/{item_id}/image", include_in_schema=False)
def santa_item_image(slug: str, item_id: str, v: str = "", sig: str = "") -> Response:
    # A photo from a Wishly list linked to a secret Santa group, for the person who drew its owner.
    # No session: only a link signed for this group, item and photo. Every refusal is the same 404.
    group = santa_db.group_by_slug(slug) if valid_slug(slug) else None
    item = santa_db.item_on_linked_list(group["id"], item_id) if group else None
    if group is None or item is None or not valid_santa_image(slug, item_id, item["image_url"], v, sig):
        raise HTTPException(404, "Imagem indisponível.")
    try:
        return _image_response(item)
    except HTTPException as exc:
        raise HTTPException(404, "Imagem indisponível.") from exc


@app.get("/api/event-pages/{slug}/items/{item_id}/image")
def event_item_image(slug: str, item_id: str) -> Response:
    # A photo of the list linked to a published custom event. The slug is the link anyone with the
    # page has, like a share token; the item must still be on that list.
    item = custom_events_db.item_on_page(event_public_page(slug), item_id)
    if item is None:
        raise HTTPException(404, "Imagem indisponível.")
    return _image_response(item)


@app.get("/api/email/items/{item_id}/image", include_in_schema=False)
def email_item_image(item_id: str, v: str = "", sig: str = "") -> Response:
    # The photo in a price e-mail: no session, only a link signed for this item and this photo.
    # Every refusal is the same 404, so the link does not tell whether the item exists.
    item = db.get_item(item_id)
    if item is None or not valid_image_link(item_id, item["image_url"], v, sig):
        raise HTTPException(404, "Imagem indisponível.")
    try:
        return _image_response(item)
    except HTTPException as exc:
        raise HTTPException(404, "Imagem indisponível.") from exc


def _unsubscribe_page(title: str, body: str, *, status_code: int = 200) -> Response:
    settings = html.escape(f"{_web_base()}/configuracoes", quote=True)
    page = f"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{html.escape(title)} — Wishly</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1.25rem;line-height:1.5;color:#1f1a17}}
button{{font:inherit;padding:.6rem 1.1rem;border-radius:.5rem;border:0;background:#1f1a17;color:#fff;cursor:pointer}}
a{{color:inherit}}
</style>
</head>
<body>
<h1>{html.escape(title)}</h1>
{body}
<p><a href="{settings}">Abrir Configurações</a></p>
</body>
</html>"""
    return Response(
        page,
        status_code=status_code,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def _unsubscribe_unavailable() -> Response:
    return _unsubscribe_page(
        "Link indisponível",
        "<p>Esse link não está mais disponível. Você pode desligar os alertas de preço em Configurações.</p>",
        status_code=404,
    )


@app.get("/api/email/unsubscribe", include_in_schema=False)
def email_unsubscribe_page(u: str = "", sig: str = "") -> Response:
    # Opening the link changes nothing, because mail scanners open every link in an e-mail.
    # The button posts to the same address, which is also where one-click unsubscribe posts.
    if not valid_unsubscribe_link(u, sig) or db.get_user(u) is None:
        return _unsubscribe_unavailable()
    action = html.escape(f"/api/email/unsubscribe?{urlencode({'u': u, 'sig': sig})}", quote=True)
    return _unsubscribe_page(
        "Parar os alertas de preço por e-mail",
        "<p>Você vai deixar de receber e-mails quando um item da sua lista baixar de preço. "
        "Os avisos no sino do Wishly continuam.</p>"
        f'<form method="post" action="{action}"><button type="submit">Parar os e-mails</button></form>',
    )


@app.post("/api/email/unsubscribe", include_in_schema=False)
def email_unsubscribe(u: str = "", sig: str = "") -> Response:
    # RFC 8058 one-click unsubscribe: the mail program posts here with no session. The signed
    # link is the only proof needed, and the only thing it can do is turn price e-mails off.
    if not valid_unsubscribe_link(u, sig) or db.set_email_price_alerts(u, False) is None:
        return _unsubscribe_unavailable()
    return _unsubscribe_page(
        "Pronto",
        "<p>Você não vai mais receber alertas de preço por e-mail. Os avisos no sino do Wishly continuam. "
        "Para voltar a receber, ligue os alertas em Configurações.</p>",
    )


def _event_digest_unavailable() -> Response:
    return _unsubscribe_page(
        "Link indisponível",
        "<p>Esse link não está mais disponível. Você pode desligar o resumo no painel do evento.</p>",
        status_code=404,
    )


@app.get("/api/email/event-digest/unsubscribe", include_in_schema=False)
def event_digest_unsubscribe_page(e: str = "", sig: str = "") -> Response:
    # Opening the link changes nothing (mail scanners open every link); the button posts.
    if not valid_event_digest_link(e, sig) or not custom_events_db.event_exists(e):
        return _event_digest_unavailable()
    action = html.escape(f"/api/email/event-digest/unsubscribe?{urlencode({'e': e, 'sig': sig})}", quote=True)
    return _unsubscribe_page(
        "Parar o resumo deste evento",
        "<p>Você vai deixar de receber o resumo diário das respostas deste evento. "
        "Os avisos no sino do Wishly continuam.</p>"
        f'<form method="post" action="{action}"><button type="submit">Parar os e-mails</button></form>',
    )


@app.post("/api/email/event-digest/unsubscribe", include_in_schema=False)
def event_digest_unsubscribe(e: str = "", sig: str = "") -> Response:
    # RFC 8058 one-click: no session, the signed link only turns this event's summary off.
    if not valid_event_digest_link(e, sig) or not custom_events_db.set_email_digest(e, False):
        return _event_digest_unavailable()
    return _unsubscribe_page(
        "Pronto",
        "<p>Você não vai mais receber o resumo deste evento por e-mail. Os avisos no sino do Wishly continuam. "
        "Para voltar a receber, ligue “Receber resumo diário por e-mail” no evento.</p>",
    )


def _image_response(item: Item) -> Response:
    image_url = item["image_url"]
    if not image_url:
        raise HTTPException(404, "Imagem indisponível.")
    item_id = item["id"]
    key = (item_id, image_url)
    with _image_lock:
        cached = _image_cache.get(key)
        if cached:
            _image_cache.move_to_end(key)
            content, media = cached
            return Response(content, media_type=media, headers={"Cache-Control": "public, max-age=86400"})
    try:
        content, media = fetch_image(image_url, referer=item["url"])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(404, "Não foi possível carregar a imagem da loja.") from exc
    with _image_lock:
        _image_cache[key] = (content, media)
        _image_cache.move_to_end(key)
        while len(_image_cache) > _IMAGE_CACHE_MAX:
            _image_cache.popitem(last=False)
    return Response(content, media_type=media, headers={"Cache-Control": "public, max-age=86400"})
