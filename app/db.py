"""Persistence for wishlist items.

`DATABASE_URL` (Postgres, including Render, Neon, or Supabase) is used when
set. Otherwise the list is a SQLite file at `WISHLY_DB`, or `QUERO_DB` if that is unset, or `data/wishlist.db`.
Render's free web disk is ephemeral, so a hosted Postgres URL is what keeps
the list after a restart.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar, Token
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Protocol, Self
from uuid import uuid4

from app.rows import (
    Address,
    Avatar,
    Category,
    DomainReport,
    Editor,
    EmailCode,
    EmailInviteRow,
    InvitedList,
    InviteRole,
    Item,
    ListBase,
    ListSummary,
    Member,
    Money,
    Notification,
    PriceAlertSent,
    PricePoint,
    PriceRecord,
    Profile,
    Role,
    ScrapeReport,
    SharedList,
    StoredUser,
    User,
)

logger = logging.getLogger("wishly.db")

# One borrowed connection per request. Helpers call connect() and reuse it
# instead of opening another. Background work clears the context and checks
# out its own connection so a scrape does not hold a pool slot.
_request_conn: ContextVar["_Conn | None"] = ContextVar("wishly_request_conn", default=None)
_pool = None
_pool_guard = threading.Lock()
checkouts = 0

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  url TEXT NOT NULL,
  image_url TEXT,
  price REAL,
  currency TEXT,
  store TEXT,
  status TEXT NOT NULL,
  message TEXT,
  image_source TEXT,
  price_source TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""


def database_url() -> str | None:
    url = (os.environ.get("DATABASE_URL") or "").strip()
    return url or None


def engine_name() -> str:
    return "postgres" if database_url() else "sqlite"


def sqlalchemy_url() -> str:
    url = database_url()
    if url:
        if url.startswith("postgres://"):
            return "postgresql+psycopg://" + url[len("postgres://") :]
        if url.startswith("postgresql://"):
            return "postgresql+psycopg://" + url[len("postgresql://") :]
        return url
    path = db_path().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return "sqlite:///" + path.as_posix()


def _migrate_enabled() -> bool:
    flag = (os.environ.get("WISHLY_MIGRATE") or "1").strip().lower()
    return flag not in {"0", "false", "no", "off"}


def migrate() -> None:
    """Upgrade to head, or return after one version read when already there.

    `WISHLY_MIGRATE=0` skips this entirely. Leave it on unless Render's
    pre-deploy command runs `alembic upgrade head`.
    """
    if not _migrate_enabled():
        logger.info("skipping startup migrations because WISHLY_MIGRATE is off")
        return
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", sqlalchemy_url())
    head = ScriptDirectory.from_config(cfg).get_current_head()
    current = _alembic_version()
    if current == head:
        logger.info("database already at alembic head %s", head)
        return
    logger.info("upgrading database from %s to %s", current, head)
    command.upgrade(cfg, "head")


def _alembic_version() -> str | None:
    try:
        with connect() as conn:
            row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    except Exception:
        logger.info("alembic version is not readable yet")
        return None
    if row is None:
        return None
    if isinstance(row, dict) or hasattr(row, "keys"):
        try:
            value = row["version_num"]
        except (KeyError, IndexError, TypeError):
            value = None
        if isinstance(value, str):
            return value
    try:
        value = row[0]
    except (KeyError, IndexError, TypeError):
        return None
    return value if isinstance(value, str) else None


def db_path() -> Path:
    configured = (os.environ.get("WISHLY_DB") or os.environ.get("QUERO_DB") or "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[1] / "data" / "wishlist.db"


class Row(Protocol):
    """A result row. sqlite3.Row and psycopg's dict rows both read by column name."""

    def __getitem__(self, key: str, /) -> Any: ...

    def keys(self) -> Iterable[str]: ...


class Connection(Protocol):
    """What the query helpers need from `connect()`: the connection itself, or the request's borrowed one."""

    _postgres: bool

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any: ...

    def __enter__(self) -> Connection: ...

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]: ...


class _Conn:
    def __init__(self, raw: Any, postgres: bool, release: Callable[[], None] | None) -> None:
        self._raw = raw
        self._postgres = postgres
        self._release = release

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        statement = sql.replace("?", "%s") if self._postgres else sql
        return self._raw.execute(statement, params)

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def release(self) -> None:
        release = self._release
        self._release = None
        if release is not None:
            release()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]:
        try:
            if exc_type:
                self.rollback()
            else:
                self.commit()
        finally:
            self.release()
        return False


class _Borrow:
    """Uses the request connection and lets the request commit or roll back."""

    def __init__(self, conn: _Conn) -> None:
        self._conn = conn
        self._postgres = conn._postgres

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        return self._conn.execute(sql, params)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]:
        return False


def _postgres_dsn() -> str:
    url = database_url() or ""
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    return url


def pool() -> Any:
    """Lazy psycopg pool. A `-pooler` host in DATABASE_URL is used as-is."""
    global _pool
    if _pool is not None:
        return _pool
    with _pool_guard:
        if _pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            min_size = _pool_size("WISHLY_DB_POOL_MIN", 1)
            max_size = max(_pool_size("WISHLY_DB_POOL_MAX", 6), min_size)
            _pool = ConnectionPool(
                conninfo=_postgres_dsn(),
                min_size=min_size,
                max_size=max_size,
                timeout=15,
                max_idle=300,
                max_lifetime=1800,
                check=ConnectionPool.check_connection,
                kwargs={
                    "row_factory": dict_row,
                    "autocommit": False,
                    "prepare_threshold": None,
                    "connect_timeout": 15,
                    "keepalives": 1,
                    "keepalives_idle": 30,
                    "keepalives_interval": 10,
                    "keepalives_count": 5,
                },
                open=True,
            )
            logger.info("postgres pool min=%s max=%s", min_size, max_size)
    return _pool


def _pool_size(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def open_pool() -> None:
    if database_url():
        pool().open()


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def checkout() -> _Conn:
    global checkouts
    checkouts += 1
    if database_url():
        raw = pool().getconn()

        def _put(connection: Any = raw) -> None:
            pool().putconn(connection)

        return _Conn(raw, True, _put)
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(path, timeout=15, check_same_thread=False)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA journal_mode=WAL")
    raw.execute("PRAGMA foreign_keys=ON")
    return _Conn(raw, False, raw.close)


def connect() -> Connection:
    current = _request_conn.get()
    if current is not None:
        return _Borrow(current)
    return checkout()


def begin_request() -> tuple[_Conn, Token]:
    conn = checkout()
    token = _request_conn.set(conn)
    return conn, token


def end_request(conn: _Conn, token: Token, *, commit: bool) -> None:
    try:
        if commit:
            conn.commit()
        else:
            conn.rollback()
    finally:
        _request_conn.reset(token)
        conn.release()


def commit_request() -> None:
    """Make a pending insert visible to a background scrape."""
    current = _request_conn.get()
    if current is not None:
        current.commit()


def detach_request() -> Token:
    return _request_conn.set(None)


def restore_request(token: Token) -> None:
    _request_conn.reset(token)


def init_db() -> None:
    with connect() as conn:
        conn.execute(SCHEMA)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _money(value: Any) -> float | None:
    if value is None:
        return None
    return round(float(value), 2)


def _count(row: Any) -> int:
    if row is None:
        return 0
    if isinstance(row, dict):
        return int(next(iter(row.values())))
    try:
        return int(row["n"])
    except (KeyError, TypeError, IndexError):
        return int(row[0])


def _id_list(raw: Any) -> list[str]:
    """A JSON list of ids stored as text. Anything else reads as an empty list."""
    if not isinstance(raw, str) or not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, str)]


def row_to_user(row: Row) -> User:
    keys = row.keys()
    alerts = row["email_price_alerts"] if "email_price_alerts" in keys else 1
    display = row["display_name"] if "display_name" in keys else None
    if isinstance(display, str):
        display = display.strip() or None
    version = int(row["token_version"]) if "token_version" in keys and row["token_version"] is not None else 0
    avatar_at = row["avatar_at"] if "avatar_at" in keys else None
    full_name = row["full_name"] if "full_name" in keys else None
    birth_date = row["birth_date"] if "birth_date" in keys else None
    gender = row["gender"] if "gender" in keys else None
    has_cpf = bool(row["cpf_cipher"]) if "cpf_cipher" in keys else False
    country = row["address_country"] if "address_country" in keys else None
    verified_at = row["email_verified_at"] if "email_verified_at" in keys else None
    # A foreigner has no CPF, so the address country decides whether one is expected.
    complete = bool(full_name and birth_date and gender and country and (has_cpf or country != "BR"))
    return {
        "id": row["id"],
        "email": row["email"],
        "created_at": row["created_at"],
        "email_price_alerts": bool(alerts),
        "display_name": display,
        "token_version": version,
        "has_avatar": bool(avatar_at),
        "avatar_at": avatar_at,
        "full_name": full_name,
        "birth_date": birth_date,
        "gender": gender,
        "has_cpf": has_cpf,
        "address_country": country,
        "email_verified_at": verified_at,
        "terms_version": row["terms_version"] if "terms_version" in keys else None,
        "privacy_version": row["privacy_version"] if "privacy_version" in keys else None,
        "stripe_customer_id": row["stripe_customer_id"] if "stripe_customer_id" in keys else None,
        "stripe_subscription_id": row["stripe_subscription_id"] if "stripe_subscription_id" in keys else None,
        "plus_status": row["plus_status"] if "plus_status" in keys else None,
        "plus_until": row["plus_until"] if "plus_until" in keys else None,
        "plus_ended_at": row["plus_ended_at"] if "plus_ended_at" in keys else None,
        "editable_lists": _id_list(row["editable_lists"] if "editable_lists" in keys else None),
        "email_verified": bool(verified_at),
        "profile_complete": complete,
    }


_USER_SQL = """
SELECT users.id, users.email, users.password_hash, users.created_at,
       users.display_name, users.token_version, users.email_price_alerts,
       users.full_name, users.birth_date, users.gender, users.cpf_cipher,
       users.email_verified_at, users.terms_version, users.privacy_version,
       users.stripe_customer_id, users.stripe_subscription_id, users.plus_status, users.plus_until,
       users.plus_ended_at, users.editable_lists,
       avatars.updated_at AS avatar_at,
       addresses.country AS address_country
FROM users
LEFT JOIN user_avatars AS avatars ON avatars.user_id = users.id
LEFT JOIN user_addresses AS addresses ON addresses.user_id = users.id
"""


def money_totals(items: Sequence[Mapping[str, Any]]) -> list[Money]:
    buckets: dict[str, float] = {}
    for item in items:
        if item["price"] is None:
            continue
        code = item["currency"] or ""
        buckets[code] = buckets.get(code, 0.0) + float(item["price"])
    return [
        {"currency": key or None, "amount": round(value, 2)}
        for key, value in sorted(buckets.items(), key=lambda pair: (pair[0] != "BRL", pair[0] == "", pair[0]))
    ]


def row_to_list(row: Row, items: list[Item] | None = None) -> ListBase:
    rows = items or []
    remaining = [item for item in rows if not item.get("purchased")]
    bought = [item for item in rows if item.get("purchased")]
    return {
        "id": row["id"],
        "name": row["name"],
        "user_id": row["user_id"],
        "share_token": row["share_token"],
        "short_code": row["short_code"],
        "item_count": len(rows),
        "unpriced_count": sum(1 for item in remaining if item["price"] is None),
        "totals": money_totals(remaining),
        "purchased_totals": money_totals(bought),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def row_to_item(row: Row) -> Item:
    return {
        "id": row["id"],
        "list_id": row["list_id"],
        "category_id": row["category_id"] if "category_id" in row.keys() else None,
        "name": row["name"],
        "url": row["url"],
        "image_url": row["image_url"],
        "price": _money(row["price"]),
        "currency": row["currency"],
        "store": row["store"],
        "status": row["status"],
        "message": row["message"],
        "scrape_error": row["scrape_error"] if "scrape_error" in row.keys() else None,
        "image_source": row["image_source"],
        "price_source": row["price_source"],
        "reserved": bool(row["reserved_at"]),
        "reserved_label": row["reserved_label"],
        "reserved_token_hash": row["reserved_token_hash"],
        "reserved_at": row["reserved_at"],
        "reserved_by": row["reserved_by"] if "reserved_by" in row.keys() else None,
        "added_by": row["added_by"] if "added_by" in row.keys() else None,
        "purchased": bool(row["purchased"]) if "purchased" in row.keys() else False,
        "purchased_at": row["purchased_at"] if "purchased_at" in row.keys() else None,
        "purchased_by": row["purchased_by"] if "purchased_by" in row.keys() else None,
        "priority": row["priority"] if "priority" in row.keys() and row["priority"] else "quero",
        "position": int(row["position"]) if "position" in row.keys() and row["position"] is not None else 0,
        "note": row["note"] if "note" in row.keys() else None,
        "color": row["color"] if "color" in row.keys() else None,
        "size_label": row["size_label"] if "size_label" in row.keys() else None,
        "voltage": row["voltage"] if "voltage" in row.keys() else None,
        "quantity": int(row["quantity"]) if "quantity" in row.keys() and row["quantity"] is not None else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def person_label(email: str | None, display_name: str | None = None) -> str:
    if isinstance(display_name, str) and display_name.strip():
        return display_name.strip()
    if not email or "@" not in email:
        return "alguém"
    name = email.split("@", 1)[0].replace(".", " ").replace("_", " ").strip()
    return name[:1].upper() + name[1:] if name else "alguém"


def person_initials(email: str | None, display_name: str | None = None) -> str:
    if isinstance(display_name, str) and display_name.strip():
        parts = [part for part in display_name.replace("-", " ").split() if part]
        if len(parts) >= 2:
            return (parts[0][0] + parts[1][0]).upper()
        cleaned = "".join(char for char in display_name if char.isalnum())
        return (cleaned[:2] or "?").upper()
    if not email or "@" not in email:
        return "?"
    local = email.split("@", 1)[0]
    parts = [part for part in local.replace(".", " ").replace("_", " ").replace("-", " ").split() if part]
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    cleaned = "".join(char for char in local if char.isalnum())
    return (cleaned[:2] or "?").upper()


def _member_from_row(row: Row) -> Member:
    email = row["email"]
    keys = row.keys()
    display = row["display_name"] if "display_name" in keys else None
    avatar_at = row["avatar_at"] if "avatar_at" in keys else None
    return {
        "user_id": row["user_id"],
        "email": email,
        "label": person_label(email, display),
        "initials": person_initials(email, display),
        "role": row["role"],
        "has_avatar": bool(avatar_at),
        "avatar_at": avatar_at,
    }


def _member_rows(conn: Connection, list_id: str) -> list[Member]:
    rows = conn.execute(
        """
        SELECT list_members.user_id, list_members.role, users.email, users.display_name,
               avatars.updated_at AS avatar_at
        FROM list_members
        JOIN users ON users.id = list_members.user_id
        LEFT JOIN user_avatars AS avatars ON avatars.user_id = users.id
        WHERE list_members.list_id = ?
        ORDER BY CASE list_members.role WHEN 'owner' THEN 0 WHEN 'editor' THEN 1 ELSE 2 END, users.email
        """,
        (list_id,),
    ).fetchall()
    return [_member_from_row(row) for row in rows]


def _insert_owner(conn: Connection, list_id: str, user_id: str, now: str) -> None:
    conn.execute(
        "INSERT INTO list_members (id, list_id, user_id, role, created_at) VALUES (?, ?, ?, 'owner', ?)",
        (str(uuid4()), list_id, user_id, now),
    )


def public_item(item: Item, *, mine: bool) -> dict[str, Any]:
    data: dict[str, Any] = {
        key: value for key, value in item.items() if key not in {"reserved_token_hash", "reserved_label"}
    }
    data["reserved_by_me"] = mine
    return data


def get_user(user_id: str) -> User | None:
    with connect() as conn:
        row = conn.execute(_USER_SQL + " WHERE users.id = ?", (user_id,)).fetchone()
    return row_to_user(row) if row else None


def set_password_hash(user_id: str, password_hash: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))


def replace_password(user_id: str, password_hash: str) -> User | None:
    with connect() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, token_version = COALESCE(token_version, 0) + 1 WHERE id = ?",
            (password_hash, user_id),
        )
    return get_user(user_id)


def set_display_name(user_id: str, display_name: str | None) -> User | None:
    with connect() as conn:
        conn.execute("UPDATE users SET display_name = ? WHERE id = ?", (display_name, user_id))
    return get_user(user_id)


def set_user_email(user_id: str, email: str) -> User | None:
    with connect() as conn:
        taken = conn.execute("SELECT id FROM users WHERE email = ? AND id != ?", (email, user_id)).fetchone()
        if taken is not None:
            raise ValueError("Este e-mail já tem uma conta.")
        conn.execute("UPDATE users SET email = ? WHERE id = ?", (email, user_id))
    return get_user(user_id)


def save_avatar(user_id: str, content: bytes, media_type: str) -> User | None:
    now = utc_now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO user_avatars (user_id, content, media_type, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
              content = excluded.content,
              media_type = excluded.media_type,
              updated_at = excluded.updated_at
            """,
            (user_id, content, media_type, now),
        )
    return get_user(user_id)


def delete_avatar(user_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM user_avatars WHERE user_id = ?", (user_id,))


def get_avatar(user_id: str) -> Avatar | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT content, media_type, updated_at FROM user_avatars WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if row is None:
        return None
    content = row["content"]
    if not isinstance(content, bytes):
        content = bytes(content)
    return {"content": content, "media_type": row["media_type"], "updated_at": row["updated_at"]}


def get_user_by_email(email: str) -> StoredUser | None:
    with connect() as conn:
        row = conn.execute(_USER_SQL + " WHERE users.email = ?", (email,)).fetchone()
    if row is None:
        return None
    return StoredUser(**row_to_user(row), password_hash=row["password_hash"])


def register_user(
    email: str,
    password_hash: str,
    *,
    profile: Mapping[str, Any] | None = None,
    address: Mapping[str, Any] | None = None,
    cpf_cipher: Callable[[str], str] | None = None,
    cpf_lookup: str | None = None,
    verified: bool = True,
) -> User:
    """Create the account, its first list and, with `profile`, the sign-up data, in one transaction.

    `verified=True` (the default) keeps the old behavior for scripts and seeds: the e-mail counts as
    confirmed. The sign-up route passes `verified=False` and the account waits for its code.
    """
    now = utc_now()
    user_id = str(uuid4())
    list_id = str(uuid4())
    data = profile or {}
    with connect() as conn:
        if not verified:
            # An account that never confirmed its e-mail must not keep the address or the CPF away
            # from their real owner. Everything it owns cascades; one that holds items is left alone.
            stale = conn.execute(
                """
                SELECT users.id FROM users
                WHERE users.email_verified_at IS NULL
                  AND (users.email = ? OR (users.cpf_lookup IS NOT NULL AND users.cpf_lookup = ?))
                  AND NOT EXISTS (
                    SELECT 1 FROM items JOIN lists ON lists.id = items.list_id WHERE lists.user_id = users.id
                  )
                """,
                (email, cpf_lookup or ""),
            ).fetchall()
            for row in stale:
                conn.execute("DELETE FROM users WHERE id = ?", (row["id"],))
        exists = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if exists:
            raise ValueError("Este e-mail já tem uma conta.")
        if cpf_lookup is not None:
            taken = conn.execute("SELECT id FROM users WHERE cpf_lookup = ?", (cpf_lookup,)).fetchone()
            if taken:
                raise ValueError("Este CPF já tem uma conta.")
        conn.execute(
            """
            INSERT INTO users (
              id, email, password_hash, created_at, updated_at, display_name, full_name, birth_date, gender,
              cpf_cipher, cpf_lookup, email_verified_at,
              terms_version, terms_accepted_at, privacy_version, privacy_accepted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                email,
                password_hash,
                now,
                now,
                data.get("display_name"),
                data.get("full_name"),
                data.get("birth_date"),
                data.get("gender"),
                cpf_cipher(user_id) if cpf_cipher is not None else None,
                cpf_lookup,
                now if verified else None,
                data.get("terms_version"),
                now if data.get("terms_version") else None,
                data.get("privacy_version"),
                now if data.get("privacy_version") else None,
            ),
        )
        if address is not None:
            _write_address(conn, user_id, address, now)
        conn.execute(
            "INSERT INTO lists (id, user_id, name, share_token, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (list_id, user_id, "Minha lista", None, now, now),
        )
        _insert_owner(conn, list_id, user_id, now)
        count = _count(conn.execute("SELECT COUNT(*) AS n FROM users").fetchone())
        if count == 1:
            _adopt_legacy(conn, list_id, now)
    user = get_user(user_id)
    assert user is not None
    return user


def _table_exists(conn: Connection, name: str) -> bool:
    if conn._postgres:
        row = conn.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = ?",
            (name,),
        ).fetchone()
    else:
        row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    return row is not None


def _adopt_legacy(conn: Connection, list_id: str, now: str) -> None:
    if not _table_exists(conn, "legacy_items"):
        return
    rows = conn.execute("SELECT * FROM legacy_items").fetchall()
    for row in rows:
        data = dict(row)
        conn.execute(
            """
            INSERT INTO items (
              id, list_id, name, url, image_url, price, currency, store, status, message,
              image_source, price_source, reserved_label, reserved_token_hash, reserved_at,
              created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data.get("id") or str(uuid4()),
                list_id,
                data.get("name") or "Item",
                data.get("url") or "https://example.invalid",
                data.get("image_url"),
                data.get("price"),
                data.get("currency"),
                data.get("store"),
                data.get("status") or "failed",
                data.get("message"),
                data.get("image_source"),
                data.get("price_source"),
                None,
                None,
                None,
                data.get("created_at") or now,
                data.get("updated_at") or now,
            ),
        )
    if conn._postgres:
        conn.execute("DROP TABLE legacy_items")
    else:
        conn.execute("DROP TABLE legacy_items")


def _marks(ids: list[str]) -> tuple[str, tuple[str, ...]]:
    return ", ".join("?" for _ in ids), tuple(ids)


def _money_rows(rows: Iterable[Row], amount_key: str) -> list[Money]:
    pairs = []
    for row in rows:
        amount = row[amount_key]
        if amount is None:
            continue
        value = round(float(amount), 2)
        if value == 0:
            continue
        pairs.append((row["currency"] or "", value))
    return [
        {"currency": key or None, "amount": value}
        for key, value in sorted(pairs, key=lambda pair: (pair[0] != "BRL", pair[0] == "", pair[0]))
    ]


def _counts_for(conn: Connection, list_ids: list[str]) -> dict[str, tuple[int, int]]:
    if not list_ids:
        return {}
    marks, params = _marks(list_ids)
    rows = conn.execute(
        f"""
        SELECT list_id,
               COUNT(*) AS item_count,
               SUM(CASE WHEN price IS NULL AND COALESCE(purchased, 0) = 0 THEN 1 ELSE 0 END) AS unpriced_count
        FROM items
        WHERE list_id IN ({marks})
        GROUP BY list_id
        """,
        params,
    ).fetchall()
    return {row["list_id"]: (int(row["item_count"]), int(row["unpriced_count"] or 0)) for row in rows}


def _totals_for(conn: Connection, list_ids: list[str]) -> dict[str, tuple[list[Money], list[Money]]]:
    if not list_ids:
        return {}
    marks, params = _marks(list_ids)
    rows = conn.execute(
        f"""
        SELECT list_id,
               COALESCE(currency, '') AS currency,
               SUM(CASE WHEN COALESCE(purchased, 0) = 0 THEN price ELSE 0 END) AS remaining,
               SUM(CASE WHEN COALESCE(purchased, 0) != 0 THEN price ELSE 0 END) AS bought
        FROM items
        WHERE list_id IN ({marks}) AND price IS NOT NULL
        GROUP BY list_id, COALESCE(currency, '')
        """,
        params,
    ).fetchall()
    grouped: dict[str, list[Row]] = {}
    for row in rows:
        grouped.setdefault(row["list_id"], []).append(row)
    return {
        list_id: (_money_rows(bucket, "remaining"), _money_rows(bucket, "bought"))
        for list_id, bucket in grouped.items()
    }


def _members_for(conn: Connection, list_ids: list[str]) -> dict[str, list[Member]]:
    if not list_ids:
        return {}
    marks, params = _marks(list_ids)
    rows = conn.execute(
        f"""
        SELECT list_members.list_id, list_members.user_id, list_members.role,
               users.email, users.display_name, avatars.updated_at AS avatar_at
        FROM list_members
        JOIN users ON users.id = list_members.user_id
        LEFT JOIN user_avatars AS avatars ON avatars.user_id = users.id
        WHERE list_members.list_id IN ({marks})
        ORDER BY CASE list_members.role WHEN 'owner' THEN 0 WHEN 'editor' THEN 1 ELSE 2 END, users.email
        """,
        params,
    ).fetchall()
    grouped: dict[str, list[Member]] = {}
    for row in rows:
        grouped.setdefault(row["list_id"], []).append(_member_from_row(row))
    return grouped


def _summary(
    row: Row,
    role: Role,
    counts: dict[str, tuple[int, int]],
    totals: dict[str, tuple[list[Money], list[Money]]],
    members: dict[str, list[Member]],
) -> ListSummary:
    list_id = row["id"]
    item_count, unpriced = counts.get(list_id, (0, 0))
    remaining, bought = totals.get(list_id, ([], []))
    keys = row.keys()
    return {
        "id": list_id,
        "name": row["name"],
        "user_id": row["user_id"],
        "share_token": row["share_token"],
        "short_code": row["short_code"] if "short_code" in keys else None,
        "item_count": item_count,
        "unpriced_count": unpriced,
        "totals": remaining,
        "purchased_totals": bought,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "role": role,
        "members": members.get(list_id, []),
        "invite_editor_code": row["invite_editor_code"] if "invite_editor_code" in keys else None,
        "invite_viewer_code": row["invite_viewer_code"] if "invite_viewer_code" in keys else None,
        "reservations_enabled": bool(row["reservations_enabled"]) if "reservations_enabled" in keys else True,
        "show_reservations": bool(row["show_reservations"]) if "show_reservations" in keys else False,
        "budget": _money(row["budget"]) if "budget" in keys else None,
        "budget_currency": row["budget_currency"] if "budget_currency" in keys else None,
    }


def lists_for_user(user_id: str) -> list[ListSummary]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT lists.*, list_members.role AS member_role
            FROM list_members
            JOIN lists ON lists.id = list_members.list_id
            WHERE list_members.user_id = ?
            ORDER BY lists.updated_at DESC
            """,
            (user_id,),
        ).fetchall()
        ids = [row["id"] for row in rows]
        counts = _counts_for(conn, ids)
        totals = _totals_for(conn, ids)
        members = _members_for(conn, ids)
        return [_summary(row, row["member_role"], counts, totals, members) for row in rows]


def get_list_for_member(list_id: str, user_id: str) -> ListSummary | None:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT lists.*, list_members.role AS member_role
            FROM lists
            JOIN list_members ON list_members.list_id = lists.id AND list_members.user_id = ?
            WHERE lists.id = ?
            """,
            (user_id, list_id),
        ).fetchone()
        if row is None:
            return None
        ids = [list_id]
        return _summary(
            row, row["member_role"], _counts_for(conn, ids), _totals_for(conn, ids), _members_for(conn, ids)
        )


def get_owned_list(list_id: str, user_id: str) -> ListSummary | None:
    found = get_list_for_member(list_id, user_id)
    if found is None or found.get("role") != "owner":
        return None
    return found


def create_list(user_id: str, name: str) -> ListSummary:
    now = utc_now()
    list_id = str(uuid4())
    with connect() as conn:
        conn.execute(
            "INSERT INTO lists (id, user_id, name, share_token, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (list_id, user_id, name, None, now, now),
        )
        _insert_owner(conn, list_id, user_id, now)
    found = get_owned_list(list_id, user_id)
    assert found is not None
    return found


def rename_list(list_id: str, user_id: str, name: str) -> ListSummary | None:
    now = utc_now()
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE lists SET name = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (name, now, list_id, user_id),
        )
        if cursor.rowcount == 0:
            return None
    return get_owned_list(list_id, user_id)


def delete_list(list_id: str, user_id: str) -> bool:
    with connect() as conn:
        cursor = conn.execute("DELETE FROM lists WHERE id = ? AND user_id = ?", (list_id, user_id))
        return cursor.rowcount > 0


def short_code_taken(code: str, *, except_list_id: str | None = None) -> bool:
    with connect() as conn:
        if except_list_id:
            row = conn.execute(
                "SELECT 1 FROM lists WHERE short_code = ? AND id != ?",
                (code, except_list_id),
            ).fetchone()
        else:
            row = conn.execute("SELECT 1 FROM lists WHERE short_code = ?", (code,)).fetchone()
    return row is not None


def set_share(list_id: str, user_id: str, token: str | None, code: str | None) -> ListSummary | None:
    now = utc_now()
    with connect() as conn:
        if code:
            clash = conn.execute(
                "SELECT id FROM lists WHERE short_code = ? AND id != ?",
                (code, list_id),
            ).fetchone()
            if clash:
                raise ValueError("Esse código curto já está em uso.")
        cursor = conn.execute(
            "UPDATE lists SET share_token = ?, short_code = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (token, code, now, list_id, user_id),
        )
        if cursor.rowcount == 0:
            return None
    return get_owned_list(list_id, user_id)


def get_list_by_share_token(token: str) -> SharedList | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM lists WHERE short_code = ? OR share_token = ?",
            (token, token),
        ).fetchone()
        if row is None:
            return None
        items = [
            row_to_item(item)
            for item in conn.execute(
                "SELECT * FROM items WHERE list_id = ? ORDER BY created_at DESC",
                (row["id"],),
            ).fetchall()
        ]
        keys = row.keys()
        return SharedList(
            **row_to_list(row, items),
            reservations_enabled=bool(row["reservations_enabled"]) if "reservations_enabled" in keys else True,
            items=items,
        )


def list_items(list_id: str) -> list[Item]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM items WHERE list_id = ? ORDER BY created_at DESC",
            (list_id,),
        ).fetchall()
    return [row_to_item(row) for row in rows]


def get_item(item_id: str) -> Item | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    return row_to_item(row) if row else None


def user_owns_item(user_id: str, item_id: str) -> Item | None:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT items.* FROM items
            JOIN lists ON lists.id = items.list_id
            WHERE items.id = ? AND lists.user_id = ?
            """,
            (item_id, user_id),
        ).fetchone()
    return row_to_item(row) if row else None


def insert_item(list_id: str, fields: Mapping[str, Any]) -> Item:
    now = utc_now()
    item_id = str(uuid4())
    with connect() as conn:
        if fields.get("position") is None:
            current = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM items WHERE list_id = ?",
                (list_id,),
            ).fetchone()
            position = int(current["next_pos"])
        else:
            position = int(fields["position"])
        conn.execute(
            """
            INSERT INTO items (
              id, list_id, category_id, name, url, image_url, price, currency, store, status, message,
              image_source, price_source, reserved_label, reserved_token_hash, reserved_at, reserved_by,
              added_by, priority, position, note, color, size_label, voltage, quantity, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id,
                list_id,
                fields.get("category_id"),
                fields["name"],
                fields["url"],
                fields.get("image_url"),
                fields.get("price"),
                fields.get("currency"),
                fields.get("store"),
                fields.get("status") or "failed",
                fields.get("message"),
                fields.get("image_source"),
                fields.get("price_source"),
                None,
                None,
                None,
                None,
                fields.get("added_by"),
                fields.get("priority") or "quero",
                position,
                fields.get("note"),
                fields.get("color"),
                fields.get("size_label"),
                fields.get("voltage"),
                fields.get("quantity"),
                now,
                now,
            ),
        )
        conn.execute("UPDATE lists SET updated_at = ? WHERE id = ?", (now, list_id))
    item = get_item(item_id)
    assert item is not None
    return item


def update_item(item_id: str, fields: Mapping[str, Any]) -> Item | None:
    current = get_item(item_id)
    if current is None:
        return None
    allowed = {
        "name",
        "url",
        "image_url",
        "price",
        "currency",
        "store",
        "status",
        "message",
        "scrape_error",
        "image_source",
        "price_source",
        "category_id",
        "reserved_label",
        "reserved_token_hash",
        "reserved_at",
        "reserved_by",
        "purchased",
        "purchased_at",
        "purchased_by",
        "priority",
        "position",
        "note",
        "color",
        "size_label",
        "voltage",
        "quantity",
    }
    changes = {key: value for key, value in fields.items() if key in allowed}
    if not changes:
        return current
    changes["updated_at"] = utc_now()
    assignments = ", ".join(f"{key} = ?" for key in changes)
    with connect() as conn:
        conn.execute(
            f"UPDATE items SET {assignments} WHERE id = ?",
            (*changes.values(), item_id),
        )
    return get_item(item_id)


MAX_CATEGORY_DEPTH = 5


def row_to_category(row: Row) -> Category:
    return {
        "id": row["id"],
        "list_id": row["list_id"],
        "parent_id": row["parent_id"] if "parent_id" in row.keys() else None,
        "name": row["name"],
        "position": int(row["position"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_categories(list_id: str) -> list[Category]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM categories WHERE list_id = ? ORDER BY position ASC, created_at ASC",
            (list_id,),
        ).fetchall()
    return [row_to_category(row) for row in rows]


def get_category(category_id: str) -> Category | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM categories WHERE id = ?", (category_id,)).fetchone()
    return row_to_category(row) if row else None


def _category_parents(conn: Connection, list_id: str) -> dict[str, str | None]:
    """Map every category of a list to its parent, for tree checks done in Python."""
    rows = conn.execute("SELECT id, parent_id FROM categories WHERE list_id = ?", (list_id,)).fetchall()
    return {row["id"]: row["parent_id"] for row in rows}


def _category_depth(parents: dict[str, str | None], category_id: str | None) -> int:
    """Levels from the root down to the category; a root category is 1, no category is 0."""
    depth = 0
    seen: set[str] = set()
    while category_id is not None and category_id in parents and category_id not in seen:
        seen.add(category_id)
        depth += 1
        category_id = parents[category_id]
    return depth


def _category_descendants(parents: dict[str, str | None], category_id: str) -> set[str]:
    children: dict[str, list[str]] = {}
    for child, parent in parents.items():
        if parent is not None:
            children.setdefault(parent, []).append(child)
    found: set[str] = set()
    pending = list(children.get(category_id, []))
    while pending:
        current = pending.pop()
        if current in found or current == category_id:
            continue
        found.add(current)
        pending.extend(children.get(current, []))
    return found


def _category_height(parents: dict[str, str | None], category_id: str) -> int:
    """Levels in the subtree that starts at the category, the category included."""
    base = _category_depth(parents, category_id)
    deepest = base
    for descendant in _category_descendants(parents, category_id):
        deepest = max(deepest, _category_depth(parents, descendant))
    return deepest - base + 1


def _next_category_position(conn: Connection, list_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS n FROM categories WHERE list_id = ?",
        (list_id,),
    ).fetchone()
    return _count(row)


def _too_deep() -> ValueError:
    return ValueError(f"As categorias podem ter no máximo {MAX_CATEGORY_DEPTH} níveis.")


def create_category(list_id: str, name: str, parent_id: str | None = None) -> Category:
    """Add a category at the end of its siblings. The caller checks that the parent is on the list."""
    now = utc_now()
    category_id = str(uuid4())
    with connect() as conn:
        if parent_id is not None:
            parents = _category_parents(conn, list_id)
            if parent_id not in parents:
                raise ValueError("Escolha uma categoria desta lista.")
            if _category_depth(parents, parent_id) + 1 > MAX_CATEGORY_DEPTH:
                raise _too_deep()
        position = _next_category_position(conn, list_id)
        conn.execute(
            "INSERT INTO categories (id, list_id, parent_id, name, position, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (category_id, list_id, parent_id, name, position, now, now),
        )
    found = get_category(category_id)
    assert found is not None
    return found


class _Unset(Enum):
    """Marks "the caller did not send this", which is different from sending None (the root)."""

    KEEP = 0


_KEEP = _Unset.KEEP


def update_category(
    category_id: str, *, name: str | None = None, parent_id: str | None | Literal[_Unset.KEEP] = _KEEP
) -> Category | None:
    """Rename and/or move a category. `parent_id=None` moves it to the root.

    A moved category goes to the end of its new siblings and keeps its own
    subcategories and items. Raises ValueError for a parent on another list,
    a cycle, or a tree deeper than MAX_CATEGORY_DEPTH.
    """
    now = utc_now()
    with connect() as conn:
        row = conn.execute("SELECT * FROM categories WHERE id = ?", (category_id,)).fetchone()
        if row is None:
            return None
        current = row_to_category(row)
        if parent_id is not _KEEP and parent_id != current["parent_id"]:
            parents = _category_parents(conn, current["list_id"])
            if parent_id is not None:
                if parent_id not in parents:
                    raise ValueError("Escolha uma categoria desta lista.")
                if parent_id == category_id or parent_id in _category_descendants(parents, category_id):
                    raise ValueError("Uma categoria não pode ficar dentro dela mesma ou de uma subcategoria sua.")
            new_depth = _category_depth(parents, parent_id) + 1
            if new_depth + _category_height(parents, category_id) - 1 > MAX_CATEGORY_DEPTH:
                raise _too_deep()
            conn.execute(
                "UPDATE categories SET parent_id = ?, position = ?, updated_at = ? WHERE id = ?",
                (parent_id, _next_category_position(conn, current["list_id"]), now, category_id),
            )
        if name is not None:
            conn.execute(
                "UPDATE categories SET name = ?, updated_at = ? WHERE id = ?",
                (name, now, category_id),
            )
    return get_category(category_id)


def delete_category(category_id: str) -> bool:
    """Delete one category. Its subcategories move up to its parent; its own items lose their category."""
    now = utc_now()
    with connect() as conn:
        row = conn.execute("SELECT list_id, parent_id FROM categories WHERE id = ?", (category_id,)).fetchone()
        if row is None:
            return False
        children = conn.execute(
            "SELECT id FROM categories WHERE parent_id = ? ORDER BY position ASC, created_at ASC",
            (category_id,),
        ).fetchall()
        position = _next_category_position(conn, row["list_id"])
        for offset, child in enumerate(children):
            conn.execute(
                "UPDATE categories SET parent_id = ?, position = ?, updated_at = ? WHERE id = ?",
                (row["parent_id"], position + offset, now, child["id"]),
            )
        conn.execute("UPDATE items SET category_id = NULL WHERE category_id = ?", (category_id,))
        cursor = conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
        return cursor.rowcount > 0


def reorder_categories(
    list_id: str, ids: list[str], parent_id: str | None | Literal[_Unset.KEEP] = _KEEP
) -> list[Category]:
    """Reorder categories.

    Without `parent_id` (older clients), `ids` must hold every category of the
    list. With it (None for the root), `ids` must hold exactly the siblings
    under that parent; they reuse their current positions in the new order, so
    the rest of the list keeps its place.
    """
    now = utc_now()
    with connect() as conn:
        if parent_id is _KEEP:
            rows = conn.execute("SELECT id FROM categories WHERE list_id = ?", (list_id,)).fetchall()
            if set(ids) != {row["id"] for row in rows} or len(ids) != len(rows):
                raise ValueError("A ordem precisa incluir todas as categorias da lista.")
            positions = list(range(len(ids)))
        else:
            if parent_id is None:
                rows = conn.execute(
                    "SELECT id, position FROM categories WHERE list_id = ? AND parent_id IS NULL",
                    (list_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, position FROM categories WHERE list_id = ? AND parent_id = ?",
                    (list_id, parent_id),
                ).fetchall()
            if set(ids) != {row["id"] for row in rows} or len(ids) != len(rows):
                raise ValueError("A ordem precisa incluir todas as categorias do mesmo nível.")
            positions = []
            for value in sorted(int(row["position"]) for row in rows):
                positions.append(max(value, positions[-1] + 1) if positions else value)
        for position, category_id in zip(positions, ids, strict=True):
            conn.execute(
                "UPDATE categories SET position = ?, updated_at = ? WHERE id = ? AND list_id = ?",
                (position, now, category_id, list_id),
            )
    return list_categories(list_id)


def profiles_for_users(user_ids: Iterable[str]) -> dict[str, Profile]:
    unique = [user_id for user_id in dict.fromkeys(user_ids) if user_id]
    if not unique:
        return {}
    marks = ", ".join("?" for _ in unique)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT users.id, users.email, users.display_name, avatars.updated_at AS avatar_at
            FROM users
            LEFT JOIN user_avatars AS avatars ON avatars.user_id = users.id
            WHERE users.id IN ({marks})
            """,
            tuple(unique),
        ).fetchall()
    return {
        row["id"]: {
            "label": person_label(row["email"], row["display_name"]),
            "has_avatar": bool(row["avatar_at"]),
            "avatar_at": row["avatar_at"],
        }
        for row in rows
    }


def labels_for_users(user_ids: list[str]) -> dict[str, str]:
    return {user_id: profile["label"] for user_id, profile in profiles_for_users(user_ids).items()}


def list_members(list_id: str) -> list[Member]:
    with connect() as conn:
        return _member_rows(conn, list_id)


def add_member(list_id: str, user_id: str, role: str) -> None:
    if role not in {"editor", "viewer"}:
        raise ValueError("Escolha Pode editar ou Só pode ver.")
    now = utc_now()
    with connect() as conn:
        existing = conn.execute(
            "SELECT id, role FROM list_members WHERE list_id = ? AND user_id = ?",
            (list_id, user_id),
        ).fetchone()
        if existing is not None:
            if existing["role"] == "owner":
                return
            conn.execute("UPDATE list_members SET role = ? WHERE id = ?", (role, existing["id"]))
            return
        conn.execute(
            "INSERT INTO list_members (id, list_id, user_id, role, created_at) VALUES (?, ?, ?, ?, ?)",
            (str(uuid4()), list_id, user_id, role, now),
        )


def set_member_role(list_id: str, user_id: str, role: str) -> bool:
    if role not in {"editor", "viewer"}:
        raise ValueError("Escolha Pode editar ou Só pode ver.")
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE list_members SET role = ? WHERE list_id = ? AND user_id = ? AND role != 'owner'",
            (role, list_id, user_id),
        )
        return cursor.rowcount > 0


def remove_member(list_id: str, user_id: str) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            "DELETE FROM list_members WHERE list_id = ? AND user_id = ? AND role != 'owner'",
            (list_id, user_id),
        )
        return cursor.rowcount > 0


_EMAIL_INVITE_STATUSES = {"pending", "failed", "cancelled", "expired"}
_ACTIVE_EMAIL_INVITE_STATUSES = ("pending", "failed")


def _normalize_invite_expiry(expires_at: str) -> str:
    parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _email_invite_from_row(row: Row) -> EmailInviteRow:
    return {
        "id": row["id"],
        "list_id": row["list_id"],
        "email": row["email"],
        "role": row["role"],
        "expires_at": row["expires_at"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "accepted_by": row["accepted_by"],
        "accepted_at": row["accepted_at"],
    }


def _expire_email_invites(
    conn: Connection,
    *,
    list_id: str | None = None,
    email: str | None = None,
    invite_id: str | None = None,
    token_digest: str | None = None,
) -> None:
    where = ["status IN ('pending', 'failed')", "expires_at <= ?"]
    params: list[str] = [utc_now()]
    if list_id is not None:
        where.append("list_id = ?")
        params.append(list_id)
    if email is not None:
        where.append("email = ?")
        params.append(email)
    if invite_id is not None:
        where.append("id = ?")
        params.append(invite_id)
    if token_digest is not None:
        where.append("token_digest = ?")
        params.append(token_digest)
    conn.execute(
        f"UPDATE email_invites SET status = 'expired', updated_at = ? WHERE {' AND '.join(where)}",
        (utc_now(), *params),
    )


def upsert_email_invite(
    list_id: str,
    email: str,
    role: str,
    token_digest: str,
    expires_at: str,
) -> EmailInviteRow:
    if role not in {"editor", "viewer"}:
        raise ValueError("Escolha Pode editar ou Só pode ver.")
    if not email:
        raise ValueError("Informe um e-mail válido.")
    expiry = _normalize_invite_expiry(expires_at)
    now = utc_now()
    status = "pending" if expiry > now else "expired"
    with connect() as conn:
        _expire_email_invites(conn, list_id=list_id, email=email)
        existing = conn.execute(
            """
            SELECT id FROM email_invites
            WHERE list_id = ? AND email = ? AND status IN ('pending', 'failed')
            """,
            (list_id, email),
        ).fetchone()
        if existing is None:
            invite_id = str(uuid4())
            conn.execute(
                """
                INSERT INTO email_invites
                    (id, list_id, email, role, token_digest, expires_at, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (invite_id, list_id, email, role, token_digest, expiry, status, now, now),
            )
        else:
            invite_id = existing["id"]
            conn.execute(
                """
                UPDATE email_invites
                SET role = ?, token_digest = ?, expires_at = ?, status = ?,
                    updated_at = ?, accepted_by = NULL, accepted_at = NULL
                WHERE id = ?
                """,
                (role, token_digest, expiry, status, now, invite_id),
            )
        row = conn.execute("SELECT * FROM email_invites WHERE id = ?", (invite_id,)).fetchone()
    return _email_invite_from_row(row)


def list_email_invites(list_id: str) -> list[EmailInviteRow]:
    with connect() as conn:
        _expire_email_invites(conn, list_id=list_id)
        rows = conn.execute(
            "SELECT * FROM email_invites WHERE list_id = ? ORDER BY created_at DESC, id",
            (list_id,),
        ).fetchall()
    return [_email_invite_from_row(row) for row in rows]


def get_email_invite_by_digest(token_digest: str, *, include_accepted: bool = False) -> EmailInviteRow | None:
    statuses = "('pending', 'failed', 'accepted')" if include_accepted else "('pending', 'failed')"
    with connect() as conn:
        _expire_email_invites(conn, token_digest=token_digest)
        row = conn.execute(
            f"""
            SELECT * FROM email_invites
            WHERE token_digest = ? AND status IN {statuses}
            """,
            (token_digest,),
        ).fetchone()
    return _email_invite_from_row(row) if row is not None else None


def get_list_name(list_id: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT name FROM lists WHERE id = ?", (list_id,)).fetchone()
    return row["name"] if row is not None else None


def rotate_email_invite(
    list_id: str,
    invite_id: str,
    token_digest: str,
    expires_at: str,
) -> EmailInviteRow | None:
    expiry = _normalize_invite_expiry(expires_at)
    now = utc_now()
    status = "pending" if expiry > now else "expired"
    with connect() as conn:
        _expire_email_invites(conn, list_id=list_id, invite_id=invite_id)
        cursor = conn.execute(
            """
            UPDATE email_invites
            SET token_digest = ?, expires_at = ?, status = ?, updated_at = ?
            WHERE id = ? AND list_id = ? AND status IN ('pending', 'failed')
            """,
            (token_digest, expiry, status, now, invite_id, list_id),
        )
        if cursor.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM email_invites WHERE id = ?", (invite_id,)).fetchone()
    return _email_invite_from_row(row)


def cancel_pending_email_invite(list_id: str, email: str) -> bool:
    now = utc_now()
    with connect() as conn:
        _expire_email_invites(conn, list_id=list_id, email=email)
        cursor = conn.execute(
            """
            UPDATE email_invites
            SET status = 'cancelled', updated_at = ?
            WHERE list_id = ? AND email = ? AND status IN ('pending', 'failed')
            """,
            (now, list_id, email),
        )
        return cursor.rowcount > 0


def set_email_invite_status(
    invite_id: str,
    status: str,
    *,
    accepted_by: str | None = None,
) -> bool:
    if status not in _EMAIL_INVITE_STATUSES:
        raise ValueError("Estado de convite inválido.")
    now = utc_now()
    with connect() as conn:
        _expire_email_invites(conn, invite_id=invite_id)
        cursor = conn.execute(
            """
            UPDATE email_invites
            SET status = ?, updated_at = ?,
                accepted_by = ?, accepted_at = ?
            WHERE id = ? AND status IN ('pending', 'failed')
            """,
            (
                status,
                now,
                accepted_by if status == "accepted" else None,
                now if status == "accepted" else None,
                invite_id,
            ),
        )
        return cursor.rowcount > 0


def accept_email_invite(invite_id: str, user_id: str) -> bool:
    now = utc_now()
    with connect() as conn:
        _expire_email_invites(conn, invite_id=invite_id)
        lock_clause = " FOR UPDATE" if conn._postgres else ""
        invite = conn.execute(
            f"SELECT * FROM email_invites WHERE id = ?{lock_clause}",
            (invite_id,),
        ).fetchone()
        if invite is None:
            return False
        if invite["status"] == "accepted":
            return invite["accepted_by"] == user_id
        if invite["status"] not in _ACTIVE_EMAIL_INVITE_STATUSES:
            return False

        user = conn.execute("SELECT email FROM users WHERE id = ?", (user_id,)).fetchone()
        if user is None or user["email"] != invite["email"]:
            return False
        if invite["role"] not in {"editor", "viewer"}:
            return False

        updated = conn.execute(
            """
            UPDATE email_invites
            SET status = 'accepted', accepted_by = ?, accepted_at = ?, updated_at = ?
            WHERE id = ? AND status IN ('pending', 'failed') AND expires_at > ?
            """,
            (user_id, now, now, invite_id, now),
        )
        if updated.rowcount == 0:
            return False

        membership = conn.execute(
            "SELECT id, role FROM list_members WHERE list_id = ? AND user_id = ?",
            (invite["list_id"], user_id),
        ).fetchone()
        if membership is None:
            conn.execute(
                """
                INSERT INTO list_members (id, list_id, user_id, role, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (str(uuid4()), invite["list_id"], user_id, invite["role"], now),
            )
        elif membership["role"] != "owner":
            conn.execute(
                "UPDATE list_members SET role = ? WHERE id = ?",
                (invite["role"], membership["id"]),
            )
    return True


def invite_code_taken(code: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM lists WHERE invite_editor_code = ? OR invite_viewer_code = ?",
            (code, code),
        ).fetchone()
    return row is not None


def set_invite_code(list_id: str, role: str, code: str | None) -> bool:
    if role == "editor":
        column = "invite_editor_code"
        other = "invite_viewer_code"
    elif role == "viewer":
        column = "invite_viewer_code"
        other = "invite_editor_code"
    else:
        raise ValueError("Escolha Pode editar ou Só pode ver.")
    now = utc_now()
    with connect() as conn:
        if code:
            clash = conn.execute(
                f"SELECT id FROM lists WHERE ({column} = ? OR {other} = ?) AND NOT (id = ? AND {column} = ?)",
                (code, code, list_id, code),
            ).fetchone()
            if clash:
                raise ValueError("Esse código já está em uso.")
        cursor = conn.execute(
            f"UPDATE lists SET {column} = ?, updated_at = ? WHERE id = ?",
            (code, now, list_id),
        )
        return cursor.rowcount > 0


def get_invite(code: str) -> InvitedList | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM lists WHERE invite_editor_code = ? OR invite_viewer_code = ?",
            (code, code),
        ).fetchone()
        if row is None:
            return None
        role: InviteRole = "editor" if row["invite_editor_code"] == code else "viewer"
        items = [
            row_to_item(item)
            for item in conn.execute(
                "SELECT * FROM items WHERE list_id = ? ORDER BY created_at DESC",
                (row["id"],),
            ).fetchall()
        ]
        return InvitedList(**row_to_list(row, items), items=items, invite_role=role)


def delete_item(item_id: str) -> bool:
    current = get_item(item_id)
    if current is None:
        return False
    with connect() as conn:
        cursor = conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
        conn.execute("UPDATE lists SET updated_at = ? WHERE id = ?", (utc_now(), current["list_id"]))
        return cursor.rowcount > 0


def set_email_price_alerts(user_id: str, enabled: bool) -> User | None:
    with connect() as conn:
        conn.execute("UPDATE users SET email_price_alerts = ? WHERE id = ?", (1 if enabled else 0, user_id))
    return get_user(user_id)


def update_list_settings(list_id: str, user_id: str, fields: Mapping[str, Any]) -> ListSummary | None:
    allowed = {"reservations_enabled", "show_reservations", "budget", "budget_currency"}
    changes = {key: value for key, value in fields.items() if key in allowed}
    if not changes:
        return get_owned_list(list_id, user_id)
    changes["updated_at"] = utc_now()
    assignments = ", ".join(f"{key} = ?" for key in changes)
    with connect() as conn:
        cursor = conn.execute(
            f"UPDATE lists SET {assignments} WHERE id = ? AND user_id = ?",
            (*changes.values(), list_id, user_id),
        )
        if cursor.rowcount == 0:
            return None
    return get_owned_list(list_id, user_id)


def record_price(item_id: str, price: float, currency: str | None) -> PriceRecord:
    """Append a price check. Returns the previous point, when there was one."""
    now = utc_now()
    with connect() as conn:
        previous = conn.execute(
            "SELECT price, currency, checked_at FROM price_history WHERE item_id = ? ORDER BY checked_at DESC LIMIT 1",
            (item_id,),
        ).fetchone()
        first = conn.execute(
            "SELECT price, currency, checked_at FROM price_history WHERE item_id = ? ORDER BY checked_at ASC LIMIT 1",
            (item_id,),
        ).fetchone()
        summary = conn.execute(
            "SELECT MIN(price) AS lowest, COUNT(*) AS samples FROM price_history WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        conn.execute(
            "INSERT INTO price_history (id, item_id, price, currency, checked_at) VALUES (?, ?, ?, ?, ?)",
            (str(uuid4()), item_id, round(float(price), 2), currency, now),
        )
    return {
        "previous": None if previous is None else round(float(previous["price"]), 2),
        "first": None if first is None else round(float(first["price"]), 2),
        "currency": None if previous is None else previous["currency"],
        "lowest": _money(summary["lowest"]),
        "samples": int(summary["samples"] or 0),
    }


def last_price_alerts(user_id: str, item_ids: list[str]) -> dict[str, PriceAlertSent]:
    """The last price-drop e-mail this person got for each of these items, by item id."""
    if not item_ids:
        return {}
    marks, params = _marks(item_ids)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT item_id, price, currency, sent_at FROM price_alert_emails WHERE user_id = ? AND item_id IN ({marks})",
            (user_id, *params),
        ).fetchall()
    return {
        row["item_id"]: {
            "item_id": row["item_id"],
            "price": round(float(row["price"]), 2),
            "currency": row["currency"],
            "sent_at": row["sent_at"],
        }
        for row in rows
    }


def record_price_alert(user_id: str, item_id: str, price: float, currency: str | None) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO price_alert_emails (user_id, item_id, price, currency, sent_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, item_id) DO UPDATE SET
              price = excluded.price,
              currency = excluded.currency,
              sent_at = excluded.sent_at
            """,
            (user_id, item_id, round(float(price), 2), currency, utc_now()),
        )


def price_history(item_id: str) -> list[PricePoint]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT price, currency, checked_at FROM price_history WHERE item_id = ? ORDER BY checked_at ASC",
            (item_id,),
        ).fetchall()
    return [
        {"price": round(float(row["price"]), 2), "currency": row["currency"], "checked_at": row["checked_at"]}
        for row in rows
    ]


def history_for_items(item_ids: list[str]) -> dict[str, list[PricePoint]]:
    if not item_ids:
        return {}
    marks, params = _marks(item_ids)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT item_id, price, currency, checked_at FROM price_history WHERE item_id IN ({marks}) ORDER BY checked_at ASC",
            params,
        ).fetchall()
    grouped: dict[str, list[PricePoint]] = {}
    for row in rows:
        grouped.setdefault(row["item_id"], []).append(
            {"price": round(float(row["price"]), 2), "currency": row["currency"], "checked_at": row["checked_at"]}
        )
    return grouped


def items_due_for_price_check(limit: int = 15) -> list[Item]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT items.* FROM items
            LEFT JOIN (
              SELECT item_id, MAX(checked_at) AS checked_at FROM price_history GROUP BY item_id
            ) latest ON latest.item_id = items.id
            WHERE COALESCE(items.purchased, 0) = 0 AND items.price IS NOT NULL
            ORDER BY latest.checked_at IS NOT NULL, latest.checked_at ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [row_to_item(row) for row in rows]


SCRAPE_ATTEMPT_DAYS = 90
_ATTEMPT_TEXT_LIMIT = 120
# What started a page read, as stored in scrape_attempts.trigger.
AttemptTrigger = Literal["create", "refresh", "cron", "debug"]


def scrape_attempt_days() -> int:
    raw = (os.environ.get("WISHLY_SCRAPE_ATTEMPT_DAYS") or "").strip()
    if not raw:
        return SCRAPE_ATTEMPT_DAYS
    try:
        return min(max(1, int(raw)), 3650)
    except ValueError:
        return SCRAPE_ATTEMPT_DAYS


def _clip(value: object, limit: int = _ATTEMPT_TEXT_LIMIT) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] or None


def record_scrape_attempt(
    *,
    domain: str,
    trigger: AttemptTrigger,
    item_id: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    reason: str | None = None,
    via: str | None = None,
    http_status: int | None = None,
    proxy_used: bool = False,
    price_found: bool = False,
    image_found: bool = False,
    duration_ms: int | None = None,
    now: datetime | None = None,
) -> None:
    """Store one page read and drop rows older than WISHLY_SCRAPE_ATTEMPT_DAYS.

    Inside a request this shares the request transaction. On Postgres a failed
    insert would abort that transaction, so it runs in a savepoint.
    """
    moment = now or datetime.now(timezone.utc)
    cutoff = (moment - timedelta(days=scrape_attempt_days())).isoformat()
    with connect() as conn:
        postgres = bool(getattr(conn, "_postgres", False))
        if postgres:
            conn.execute("SAVEPOINT scrape_attempt")
        try:
            conn.execute(
                """
                INSERT INTO scrape_attempts
                  (id, item_id, domain, trigger, status, kind, reason, via, http_status,
                   proxy_used, price_found, image_found, duration_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    item_id,
                    _clip(domain, 253) or "desconhecido",
                    _clip(trigger, 20) or "unknown",
                    _clip(status, 20),
                    _clip(kind, 40),
                    _clip(reason),
                    _clip(via, 40),
                    int(http_status) if http_status is not None else None,
                    1 if proxy_used else 0,
                    1 if price_found else 0,
                    1 if image_found else 0,
                    max(0, int(duration_ms)) if duration_ms is not None else None,
                    moment.isoformat(),
                ),
            )
            conn.execute("DELETE FROM scrape_attempts WHERE created_at < ?", (cutoff,))
        except Exception:
            if postgres:
                conn.execute("ROLLBACK TO SAVEPOINT scrape_attempt")
            raise
        if postgres:
            conn.execute("RELEASE SAVEPOINT scrape_attempt")


def scrape_report(days: int = 30, *, now: datetime | None = None) -> ScrapeReport:
    """Per-domain counts of page reads in the last `days` days, busiest domain first."""
    moment = now or datetime.now(timezone.utc)
    since = (moment - timedelta(days=days)).isoformat()
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT domain, status, kind, proxy_used, price_found, image_found, duration_ms
            FROM scrape_attempts WHERE created_at >= ?
            """,
            (since,),
        ).fetchall()
    domains: dict[str, DomainReport] = {}
    durations: dict[str, list[int]] = {}
    for row in rows:
        domain = row["domain"]
        if domain not in domains:
            fresh: DomainReport = {
                "domain": domain,
                "total": 0,
                "ok": 0,
                "partial": 0,
                "failed": 0,
                "kinds": {},
                "price_found": 0,
                "image_found": 0,
                "proxy_used": 0,
                "proxy_success": 0,
                "avg_duration_ms": None,
            }
            domains[domain] = fresh
        entry = domains[domain]
        entry["total"] += 1
        status = row["status"]
        if status == "ok":
            entry["ok"] += 1
        elif status == "partial":
            entry["partial"] += 1
        elif status == "failed":
            entry["failed"] += 1
        kind = row["kind"] or "unknown"
        entry["kinds"][kind] = entry["kinds"].get(kind, 0) + 1
        price_found = bool(row["price_found"])
        entry["price_found"] += 1 if price_found else 0
        entry["image_found"] += 1 if row["image_found"] else 0
        if row["proxy_used"]:
            entry["proxy_used"] += 1
            entry["proxy_success"] += 1 if price_found else 0
        if row["duration_ms"] is not None:
            durations.setdefault(domain, []).append(int(row["duration_ms"]))
    for domain, values in durations.items():
        domains[domain]["avg_duration_ms"] = round(sum(values) / len(values))
    ordered = sorted(domains.values(), key=lambda entry: (-entry["total"], entry["domain"]))
    return {"days": days, "since": since, "total": len(rows), "domains": ordered}


def editors_of_list(list_id: str) -> list[Editor]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT users.id, users.email, users.email_price_alerts, list_members.role
            FROM list_members
            JOIN users ON users.id = list_members.user_id
            WHERE list_members.list_id = ? AND list_members.role IN ('owner', 'editor')
            """,
            (list_id,),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "email": row["email"],
            "role": row["role"],
            "email_price_alerts": bool(row["email_price_alerts"]),
        }
        for row in rows
    ]


def add_notification(
    user_id: str,
    kind: str,
    title: str,
    body: str,
    *,
    item_id: str | None,
    list_id: str | None,
    event_id: str | None = None,
) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO notifications (
              id, user_id, kind, title, body, item_id, list_id, event_id, read_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (str(uuid4()), user_id, kind, title, body, item_id, list_id, event_id, utc_now()),
        )


def _notification(row: Any) -> Notification:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "body": row["body"],
        "item_id": row["item_id"],
        "list_id": row["list_id"],
        "event_id": row["event_id"],
        "read": row["read_at"] is not None,
        "created_at": row["created_at"],
        "deleted_at": row["deleted_at"],
    }


def notifications_for(user_id: str, *, trash: bool = False, limit: int = 40) -> list[Notification]:
    """The newest notifications of one person: the shown ones, or the ones in the trash."""
    condition = "deleted_at IS NOT NULL" if trash else "deleted_at IS NULL"
    order = "deleted_at DESC, created_at DESC" if trash else "created_at DESC"
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM notifications WHERE user_id = ? AND {condition} ORDER BY {order} LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [_notification(row) for row in rows]


def notification_counts(user_id: str) -> tuple[int, int]:
    """(unread, in the trash) over every notification of the person, not only the ones listed."""
    with connect() as conn:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN deleted_at IS NULL AND read_at IS NULL THEN 1 ELSE 0 END), 0) AS unread,
                COALESCE(SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS trash
            FROM notifications WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()
    return int(row["unread"]), int(row["trash"])


def mark_notification_read(user_id: str, notification_id: str) -> bool:
    """Marks one shown notification as read. False when it is not this person's or is in the trash."""
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE notifications SET read_at = COALESCE(read_at, ?)
            WHERE id = ? AND user_id = ? AND deleted_at IS NULL
            """,
            (utc_now(), notification_id, user_id),
        )
        return cursor.rowcount > 0


def trash_notification(user_id: str, notification_id: str) -> bool:
    """Moves a shown notification to the trash. It also counts as read, so it never inflates the badge."""
    now = utc_now()
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE notifications SET deleted_at = ?, read_at = COALESCE(read_at, ?)
            WHERE id = ? AND user_id = ? AND deleted_at IS NULL
            """,
            (now, now, notification_id, user_id),
        )
        return cursor.rowcount > 0


def restore_notification(user_id: str, notification_id: str) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE notifications SET deleted_at = NULL WHERE id = ? AND user_id = ? AND deleted_at IS NOT NULL",
            (notification_id, user_id),
        )
        return cursor.rowcount > 0


def purge_notification(user_id: str, notification_id: str) -> bool:
    """Removes a notification for good. Only what is already in the trash can be removed."""
    with connect() as conn:
        cursor = conn.execute(
            "DELETE FROM notifications WHERE id = ? AND user_id = ? AND deleted_at IS NOT NULL",
            (notification_id, user_id),
        )
        return cursor.rowcount > 0


def reorder_items(list_id: str, ids: list[str]) -> None:
    with connect() as conn:
        rows = conn.execute("SELECT id FROM items WHERE list_id = ?", (list_id,)).fetchall()
        existing = {row["id"] for row in rows}
        if len(ids) != len(existing) or set(ids) != existing:
            raise ValueError("A ordem precisa incluir cada item da lista uma vez.")
        for position, item_id in enumerate(ids):
            conn.execute("UPDATE items SET position = ? WHERE id = ? AND list_id = ?", (position, item_id, list_id))


def mark_notifications_read(user_id: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL AND deleted_at IS NULL",
            (utc_now(), user_id),
        )


# --- Profile, address, e-mail confirmation codes and password resets (migration 015) ---


def _write_address(conn: Connection, user_id: str, address: Mapping[str, Any], now: str) -> None:
    conn.execute(
        """
        INSERT INTO user_addresses
          (user_id, country, postal_code, state, city, district, street, number, complement, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
          country = excluded.country,
          postal_code = excluded.postal_code,
          state = excluded.state,
          city = excluded.city,
          district = excluded.district,
          street = excluded.street,
          number = excluded.number,
          complement = excluded.complement,
          updated_at = excluded.updated_at
        """,
        (
            user_id,
            address["country"],
            address.get("postal_code"),
            address.get("state"),
            address["city"],
            address.get("district"),
            address["street"],
            address["number"],
            address.get("complement"),
            now,
        ),
    )


def set_address(user_id: str, address: Mapping[str, Any]) -> User | None:
    with connect() as conn:
        _write_address(conn, user_id, address, utc_now())
        conn.execute("UPDATE users SET updated_at = ? WHERE id = ?", (utc_now(), user_id))
    return get_user(user_id)


def get_address(user_id: str) -> Address | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM user_addresses WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        return None
    return {
        "country": row["country"],
        "postal_code": row["postal_code"],
        "state": row["state"],
        "city": row["city"],
        "district": row["district"],
        "street": row["street"],
        "number": row["number"],
        "complement": row["complement"],
        "updated_at": row["updated_at"],
    }


def set_profile(
    user_id: str,
    *,
    full_name: str | None = None,
    birth_date: str | None = None,
    gender: str | None = None,
) -> User | None:
    """Writes only the fields given; a None leaves the stored value alone."""
    sets: list[str] = []
    params: list[Any] = []
    for column, value in (("full_name", full_name), ("birth_date", birth_date), ("gender", gender)):
        if value is not None:
            sets.append(f"{column} = ?")
            params.append(value)
    if sets:
        with connect() as conn:
            conn.execute(
                f"UPDATE users SET {', '.join(sets)}, updated_at = ? WHERE id = ?", (*params, utc_now(), user_id)
            )
    return get_user(user_id)


def set_cpf(user_id: str, cipher: str, lookup: str) -> User | None:
    with connect() as conn:
        taken = conn.execute("SELECT id FROM users WHERE cpf_lookup = ? AND id != ?", (lookup, user_id)).fetchone()
        if taken is not None:
            raise ValueError("Este CPF já tem uma conta.")
        conn.execute(
            "UPDATE users SET cpf_cipher = ?, cpf_lookup = ?, updated_at = ? WHERE id = ?",
            (cipher, lookup, utc_now(), user_id),
        )
    return get_user(user_id)


def get_cpf_cipher(user_id: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT cpf_cipher FROM users WHERE id = ?", (user_id,)).fetchone()
    return row["cpf_cipher"] if row is not None else None


def mark_email_verified(user_id: str) -> User | None:
    with connect() as conn:
        conn.execute(
            "UPDATE users SET email_verified_at = COALESCE(email_verified_at, ?), updated_at = ? WHERE id = ?",
            (utc_now(), utc_now(), user_id),
        )
    return get_user(user_id)


def set_unverified_email(user_id: str, email: str) -> User | None:
    """Before the first confirmation the address can still be corrected."""
    with connect() as conn:
        taken = conn.execute("SELECT id FROM users WHERE email = ? AND id != ?", (email, user_id)).fetchone()
        if taken is not None:
            raise ValueError("Este e-mail já tem uma conta.")
        conn.execute(
            "UPDATE users SET email = ?, updated_at = ? WHERE id = ? AND email_verified_at IS NULL",
            (email, utc_now(), user_id),
        )
    return get_user(user_id)


def _code_from_row(row: Row) -> EmailCode:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "purpose": row["purpose"],
        "email": row["email"],
        "code_digest": row["code_digest"],
        "expires_at": row["expires_at"],
        "attempts": int(row["attempts"]),
        "consumed_at": row["consumed_at"],
        "created_at": row["created_at"],
    }


def create_email_code(
    code_id: str,
    user_id: str,
    purpose: str,
    email: str,
    code_digest: str,
    expires_at: str,
) -> EmailCode:
    """Stores a new code and retires the earlier ones for the same account and purpose."""
    now = utc_now()
    with connect() as conn:
        conn.execute(
            "UPDATE email_codes SET consumed_at = ? WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL",
            (now, user_id, purpose),
        )
        conn.execute(
            """
            INSERT INTO email_codes (id, user_id, purpose, email, code_digest, expires_at, attempts, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (code_id, user_id, purpose, email, code_digest, expires_at, now),
        )
        row = conn.execute("SELECT * FROM email_codes WHERE id = ?", (code_id,)).fetchone()
    return _code_from_row(row)


def get_active_email_code(user_id: str, purpose: str) -> EmailCode | None:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT * FROM email_codes
            WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL AND expires_at > ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (user_id, purpose, utc_now()),
        ).fetchone()
    return _code_from_row(row) if row is not None else None


def email_code_activity(user_id: str, purpose: str, since: str) -> tuple[str | None, int]:
    """(when the newest code was made, how many were made since `since`). Used to pace re-sends."""
    with connect() as conn:
        newest = conn.execute(
            "SELECT MAX(created_at) AS at FROM email_codes WHERE user_id = ? AND purpose = ?",
            (user_id, purpose),
        ).fetchone()
        recent = conn.execute(
            "SELECT COUNT(*) AS n FROM email_codes WHERE user_id = ? AND purpose = ? AND created_at >= ?",
            (user_id, purpose, since),
        ).fetchone()
    return (newest["at"] if newest is not None else None), _count(recent)


def bump_code_attempt(code_id: str, maximum: int) -> bool:
    """Counts one try before the code is compared. False when the code is spent or out of tries."""
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE email_codes SET attempts = attempts + 1 WHERE id = ? AND consumed_at IS NULL AND attempts < ?",
            (code_id, maximum),
        )
        return cursor.rowcount > 0


def consume_email_code(code_id: str) -> bool:
    now = utc_now()
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE email_codes SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL AND expires_at > ?",
            (now, code_id, now),
        )
        return cursor.rowcount > 0


def pending_email_change(user_id: str) -> str | None:
    code = get_active_email_code(user_id, "email_change")
    return code["email"] if code is not None else None


def create_password_reset(user_id: str, token_digest: str, expires_at: str) -> None:
    now = utc_now()
    with connect() as conn:
        conn.execute("UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL", (now, user_id))
        conn.execute(
            """
            INSERT INTO password_resets (id, user_id, token_digest, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (str(uuid4()), user_id, token_digest, expires_at, now),
        )


def password_reset_user(token_digest: str) -> str | None:
    """The account a reset link belongs to, while the link is unused and unexpired."""
    with connect() as conn:
        row = conn.execute(
            "SELECT user_id FROM password_resets WHERE token_digest = ? AND used_at IS NULL AND expires_at > ?",
            (token_digest, utc_now()),
        ).fetchone()
    return row["user_id"] if row is not None else None


def consume_password_reset(token_digest: str) -> str | None:
    """Spends the link. Only the first caller gets the account id back."""
    now = utc_now()
    with connect() as conn:
        row = conn.execute(
            "SELECT id, user_id FROM password_resets WHERE token_digest = ? AND used_at IS NULL AND expires_at > ?",
            (token_digest, now),
        ).fetchone()
        if row is None:
            return None
        cursor = conn.execute(
            "UPDATE password_resets SET used_at = ? WHERE id = ? AND used_at IS NULL", (now, row["id"])
        )
        return row["user_id"] if cursor.rowcount > 0 else None
