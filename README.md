# Wishly — backend

API da lista de desejos. Você cola o link de um produto; o servidor abre a página, lê a foto e o preço e guarda o item num SQLite. A interface fica no app Flutter.

## Run locally

Python 3.11 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # PowerShell: Copy-Item .env.example .env
python -m app
```

The API listens on `http://127.0.0.1:47231`. Fill at least `JWT_SECRET` (16+ characters) and `WISHLY_PII_KEY` (32+ characters) in `.env` before starting.

Configuration lives in `.env`, which git ignores; `.env.example` lists every variable with empty values and is the only one committed. `python -m app`, the `alembic` command and `scripts/preview_email.py` read `.env` (`app/local_env.py`): a variable already in the environment (Render, your shell) always wins, and an empty line keeps the default below. `pytest`, `uvicorn app.main:app` and the migration that runs on startup never read it, so a `DATABASE_URL` in `.env` cannot reach the tests. `tests/test_local_env.py` fails when the code reads a variable that `.env.example` does not list, or when the example carries a value.

| Variable | Default | |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | Bind address |
| `PORT` | `47231` | Port |
| `WISHLY_DB` | `data/wishlist.db` | SQLite file. `QUERO_DB` is still read if `WISHLY_DB` is unset |
| `QUERO_WEB_DIR` | `../frontend/build/web` when that folder exists | Optional Flutter web build served on `/` |
| `DATABASE_URL` | unset | Postgres URL (`postgres://` or `postgresql://`). When set, SQLite is not used |
| `JWT_SECRET` | required | Signs login tokens. At least 16 characters. On Render, `render.yaml` generates it |
| `PUBLIC_SHORT_BASE` | the request host | Origin of short links and of the photo links in price e-mails, no trailing slash. Production: `https://lista-desejos-backend.onrender.com`. Unset, price e-mails go without photos |
| `PUBLIC_WEB_BASE` | `https://wishly-web-sigma.vercel.app` | The web site that `/s/{code}`, invites and e-mail links open. Locally, `http://localhost:3000` |
| `ANDROID_PACKAGE` | `com.wishly.app` | Package name inside `/.well-known/assetlinks.json` |
| `ANDROID_SHA256_FINGERPRINTS` | placeholder | Comma-separated signing cert fingerprints. Until you set this, the file contains `REPLACE_WITH_SHA256_FINGERPRINT` |
| `IOS_APP_ID` | `TEAMID.com.wishly.app` | Apple team id plus bundle id for `apple-app-site-association`. Replace `TEAMID` |
| `CORS_ORIGINS` | `https://cesarwillemberg.github.io` | Comma-separated browser origins. Localhost is always allowed |
| `WISHLY_AUTH_RATE` | `20` | Logins and sign-ups allowed per IP each minute. `0` turns the limit off |
| `WISHLY_INVITE_RATE` | `5` | Email invitations and resends allowed per IP each minute. `0` turns the limit off |
| `WISHLY_PII_KEY` | required | At least 32 random characters. Encrypts the CPF (AES-GCM) and keys the lookup that keeps one CPF per account. **Back it up**: without it the stored CPFs cannot be read, and changing it makes them unreadable. Separate from `JWT_SECRET` on purpose. The API refuses to start without it |
| `WISHLY_LOGIN_FAILURES` | `10` | Wrong passwords per e-mail address in 15 minutes before sign-in for that address pauses. A right password clears the count |
| `WISHLY_VERIFY_RATE` / `WISHLY_FORGOT_RATE` | `30` / `10` | Confirmation-code and reset-link attempts, and password-recovery requests, allowed per IP each minute. Per address, recovery sends at most 5 e-mails an hour (`WISHLY_FORGOT_EMAIL_RATE`) |
| `WISHLY_MAIL_OUTBOX` | unset | A directory. Account e-mails (codes, links) are written there as JSON instead of being sent. For development and the e2e tests; ignored whenever `RESEND_API_KEY` and `WISHLY_EMAIL_FROM` are set |
| `WISHLY_SCRAPE_RATE` | `30` | Product reads allowed per IP each minute |
| `RESEND_API_KEY` | unset | Resend API key used to deliver invitation and price-alert email |
| `WISHLY_EMAIL_FROM` | unset | Sender of every e-mail, e.g. `Wishly <nao-responda@example.com>`. Must be on a domain verified in Resend; `onboarding@resend.dev` only delivers to the Resend account's own address |
| `WISHLY_DB_POOL_MIN` | `1` | Postgres pool size. Ignored for SQLite |
| `WISHLY_DB_POOL_MAX` | `6` | Postgres pool size. A Neon `-pooler` host in `DATABASE_URL` is used as-is; prepared statements stay off so transaction-mode pooling works |
| `WISHLY_MIGRATE` | `1` | `0` skips `alembic upgrade` on startup. Leave it on unless the Render pre-deploy command runs the upgrade |
| `WISHLY_SCRAPE_INLINE` | unset | `1` runs the product fetch in the request. Tests set this. Production fills the photo and price in a background thread |
| `WISHLY_FETCH_PROXY_URL` | unset | Optional. A Cloudflare Worker that accepts `?url=`. Used only after a direct fetch is blocked. See `proxy-worker/README.md` |
| `WISHLY_PROXY_SECRET` | unset | Sent as the `WISHLY_PROXY_SECRET` header when the Worker URL is set |
| `SCRAPER_API_KEY` | unset | Optional ScraperAPI key, also used only after a direct fetch is blocked or rate limited. The key never reaches `scrape_error`, `final_url`, or the logs |
| `SCRAPER_API_PARAMS` | unset | Extra ScraperAPI flags, e.g. `premium=true&render=true`. Only `premium`, `ultra_premium`, `render`, `country_code`, and `device_type` are accepted |
| `SCRAPER_API_MAX_COST` | `10` | Credits one ScraperAPI request may cost before it is refused. Without the variable the default follows `SCRAPER_API_PARAMS` (25 for premium with render, 30 ultra premium, 75 ultra premium with render). `0` sends no limit |
| `SCRAPER_API_TIMEOUT` | `65` | Seconds to wait for ScraperAPI (5 to 120). The Worker always gets 20 |
| `WISHLY_PROXY_ON_CRON` | unset | `1` lets the daily price check use the proxy. Off by default because each call costs credits |
| `WISHLY_DEBUG_TOKEN` | unset | Opens `/api/debug/fetch` and `/api/debug/scrape-report` for the `x-wishly-debug` header. Without it both answer 404 |
| `WISHLY_SCRAPE_ATTEMPT_DAYS` | `90` | Days the per-store report keeps page reads |

```bash
pytest
ruff check app tests
ty check
python scripts/live_report.py
```

`ty check` type-checks `app`, `tests`, `alembic`, and `scripts` (see `ty.toml`). Ruff requires type annotations on every function outside `tests/`. The dictionaries that `app/db.py` returns are described by the TypedDicts in `app/rows.py`. `psycopg` may be missing locally (Python 3.15 has no wheel for it), so its imports are allowed to stay unresolved.

Accounts, lists, and items are created by Alembic. Startup runs `alembic upgrade head`, and if the database is already at head it stops after reading `alembic_version`. Set `WISHLY_MIGRATE=0` only after Render's pre-deploy command is `alembic upgrade head` (`render.yaml` sets that for a new Blueprint). If this database still has the old single `items` table, those rows move into **Minha lista** for the first account that signs up. A brand-new Postgres database starts empty. The free Render disk does not keep SQLite across restarts, so production must set `DATABASE_URL`.

Postgres uses a small `psycopg_pool` (1–6 connections, TCP keepalives, a check before each checkout). Each API request holds one connection. SQLite still opens a connection per request and does not use the pool. Adding or refreshing an item saves it immediately with status `pending` and reads the store page in the background (about 10 seconds). `GET /api/health?db=1` adds `db_ms`, the time to check out a connection and run `SELECT 1`.

## API

- `POST /api/auth/register` and `POST /api/auth/login` — `{ "email", "password" }` returns a JWT (30 days). Send `Authorization: Bearer …`
- `GET /api/auth/me`
- `GET/POST /api/lists`, `PATCH/DELETE /api/lists/{id}` — a list is visible to its owner, editors (“Pode editar”) and viewers (“Só pode ver”). Editors change items and categories. Viewers can read and reserve. Only the owner renames, deletes, shares, or invites. Existing lists keep their owner when Alembic runs.
- `POST /api/lists/{id}/members` with `{ "email", "role": "editor" | "viewer" }` adds an account that already exists. `POST /api/lists/{id}/email-invites` adds existing accounts immediately or emails a seven-day, address-bound invite to new addresses. Owners can list pending/failed invitations, resend (rotating the token), and cancel them at `/api/lists/{id}/email-invites`. Delivery requires `RESEND_API_KEY` and `WISHLY_EMAIL_FROM`; provider failures return `502` and leave a retryable failed invitation.
- `PATCH/DELETE /api/lists/{id}/members/{user_id}` changes a role or removes someone. `POST /api/lists/{id}/leave` is how an editor or viewer leaves.
- `POST /api/lists/{id}/invites/{role}`, `POST …/regenerate`, `DELETE …/{role}` manage two invite links. `GET /api/invites/{code}/preview` publicly previews either an invite link or email invite without exposing its recipient; `POST /api/invites/{code}/accept` joins after login and checks the account email for individual invitations. The existing authenticated `GET /api/invites/{code}` link preview remains supported.
- `POST /api/lists/{id}/share`, `POST …/share/regenerate`, `DELETE …/share`
- `GET /api/share/{token}` — public read-only list. `POST/DELETE …/items/{id}/reservation` marks “Já comprei”
- `GET/POST /api/lists/{id}/items`, plus `PATCH /api/items/{id}` (`purchased` marks it bought), refresh, delete, and the image proxy. A new item and a refresh answer immediately with `"status": "pending"`; the photo and price arrive on a later read. `totals` is what is still to buy. `purchased_totals` is what is already bought. Viewers and the public link can see that flag and cannot change it.
- `GET /api/health` and `GET /api/health?db=1` (`db_ms` is the checkout plus `SELECT 1`)
- `GET /api/debug/scrape-report?days=30` (1 to 365), only with `WISHLY_DEBUG_TOKEN` in the `x-wishly-debug` header: page reads per store domain with ok, partial, and failed counts, each failure class (`blocked`, `not_found`, `rate_limited`, `timeout`, `network`, `parse`, `exception`), proxy use, proxy successes, and the average duration. It keeps only the domain of each link, not the link. Not listed in OpenAPI

## Accounts, e-mail confirmation and password recovery

Sign-up is POST /api/auth/register with the full body (name, birth date, gender, CPF for Brazil, address, acceptance of the terms and privacy versions in pp/account_rules.py). It creates the account with an unconfirmed e-mail and answers `201` with a `pending_token`. That token opens only `GET/POST /api/auth/verify`, `/verify/resend` and `/verify/email`; every other route answers 401 until the 6-digit code is typed (valid 15 minutes, one use, 5 tries per code, a new code at most every 60 seconds and 5 an hour). The old body (e-mail and password only) answers `400` "Para criar uma conta, use o site do Wishly.", which is what the old app and the browser extension show.

- Sign-in (`POST /api/auth/login`) takes `remember`. `true` (the default, so the app and the extension are unchanged) gives a 30-day token, `false` a 12-hour one. An unconfirmed account that sends the right password gets `403` with `detail` (text), `code: "email_not_verified"` and a fresh `pending_token`. Ten wrong passwords for one address in 15 minutes pause that address, whether or not an account exists.
- Recovery: `POST /api/auth/password/forgot` always answers `202`. The link is `{PUBLIC_WEB_BASE}/redefinir-senha#t=...`, valid 1 hour, one use (only a digest is stored). `password/reset` changes the password, ends every session (`token_version`), confirms an e-mail still pending and sends "Senha alterada".
- Profile: `GET/PATCH /api/me/profile` and `PUT /api/me/address`. `/api/me` stays small (`email_verified`, `profile_complete`, `pending_email`) because the web reads it on every page. The CPF is encrypted (`app/pii.py`), unique per account and returned only masked (`***.982.247-**`); setting or changing it needs the current password.
- E-mail change: `POST /api/me/email` sends a code to the new address and changes nothing; `POST /api/me/email/confirm` swaps it and warns the old address.
- Accounts created before migration 015 count as confirmed (`email_verified_at` takes `created_at`) and keep signing in. `profile_complete` is false for them until they fill in the data.
- A new sign-up replaces an unconfirmed account that holds the same e-mail or CPF (when it owns no items), so nobody can keep an address or a CPF away from its owner by registering it first.

## Events ("Meus eventos")

`events` (migration `021_events`) holds what every kind of event shares: `kind`, `owner_id`, `title`, `starts_at`, `delete_after`, `created_at`, `updated_at`, and `category`/`custom_label` for the custom events planned next (`cha_de_bebe`, `aniversario`, `vaquinha`, `ajuda`, `doacao`, `outro` with a free label). Each kind keeps the rest in its own table under the same id, which cascades from `events`. A secret Santa group is the first kind: `santa_groups` lost `owner_id`, `name`, `event_at`, `delete_after` and `created_at`, and `app/santa_db.py` joins them back under the old names, so no secret Santa answer changed. There is no CHECK on `kind` or `category`; the API validates them, and a new kind needs no table rebuild. Code: `app/events_db.py`, `app/events.py` (the registry `EVENT_KINDS`), `app/santa_events.py`, `app/event_routes.py`. Tests: `tests/test_events.py` and the migration test in `tests/test_secret_santa.py`.

`GET /api/me/events` (session) lists the live events the account organizes or takes part in: upcoming first (soonest first), then those without a date (newest first), then past ones (latest first). Each has `kind`, `kind_label` ("Amigo secreto"), `category`, `custom_label`, `title`, `starts_at`, `created_at`, `role` (`organizer` or `participant`; organizer wins when both), `status` (the kind's own state), `status_label` and `detail` in pt-BR, `attention` (a draw not seen yet) and `public_id` (the group slug, only for participants). The organizer's secret Santa card says "N de M já entraram"; a participant's says only their own name and state. An event of a kind the registry does not know is left out.

A new kind: add the value to `EventKind` in `app/rows.py`, write its table with `id` referencing `events.id` (cascade), and add an entry to `EVENT_KINDS` with its label, where an account takes part, and how to describe each event.

## Custom events (chá de bebê, aniversário, vaquinha, ajuda, doação, outro)

Each one is its own `kind` (and the same value in `category`). Migration `023_custom_events` adds `event_pages` (the public page every custom kind shares: 12-character base58 `slug`, `status` draft/published, `published_at`, `closed_at`, `location`, `description`, `list_id` FK `lists` SET NULL, `show_guests`, `show_messages`, `email_digest`, `digest_sent_at`, `pix_key`, `pix_name`, `pix_city`), one table per kind with fields of its own (`baby_shower_events`, `birthday_events`, `fundraiser_events`, `help_events`, `donation_events`; "outro" has none, its name is `events.custom_label`), `event_guests` (name unique per event, `answer` going/maybe/not_going, `message`, `token_hash` SHA-256, `user_id` unique per event) and `notifications.event_id`. Code: `app/event_kinds/` (one module per kind: label, fields and their rules), `app/custom_event_rules.py` (text, dates, Pix key, retention), `app/custom_events_db.py`, `app/custom_events.py` (the `EVENT_KINDS` entries), `app/custom_event_plans.py` (who publishes and edits), `app/custom_event_routes.py` (organizer and crons), `app/event_page_routes.py` (public page), `app/event_mail.py`. Tests: `tests/test_custom_events.py`.

- Organizer (session, models published): `POST /api/events` (`kind`, `title`, `custom_label` for "outro", `starts_at`, `location`, `description`, `details` with the kind's fields, `pix_key`/`pix_name`/`pix_city`, the three switches, and `list_id` or `new_list`), `GET`/`PATCH`/`DELETE /api/events/{id}`, `POST …/publish`, `…/close`, `…/reopen`, `PUT …/list` (`list_id`, null unlinks), `POST …/list/new`, `DELETE …/guests/{guest_id}` and `…/guests/{guest_id}/message`. Another account's event is the same 404 as a missing one.
- Publishing needs Wishly Plus or the event pass (`pass_event`, `STRIPE_PRICE_PASS_EVENT`, R$ 15,00 in the Stripe dashboard), for every account: legacy accounts and the time before `WISHLY_PLANS_START` too. With Plus the event is born published; otherwise it is a draft (only the organizer sees it; the page answers 404) and `publish` is a 402. A paid pass publishes the event in the webhook (or `billing/sync`) and lasts until the event's `delete_after`, moving with a new date. Once Plus ends, an event published with it is read-only (402 on edits, except `email_digest`); deleting, closing, reopening and removing answers or messages stay open, and so do the guests' answers and reservations. At most 10 live drafts per account.
- Kinds: vaquinha needs `goal_text`, `goal_cents` and a Pix key; ajuda needs `beneficiary`, `reason` and a Pix key; doação needs `cause`; aniversário needs `person_name`; chá de bebê has only optional fields; "outro" needs `custom_label`. `raised_cents` is marked by hand: money never passes through Wishly. A Pix key is CPF or CNPJ (check digits), e-mail, +55 phone or random key, stored the way the BR Code takes it, and needs the receiver's name (25) and city (15).
- Public page (no session needed, models published): `GET /api/event-pages/{slug}` (`X-Claims` marks this browser's reservations) shows the kind's fields, the Pix, the linked list without purchased items, and who is coming and the messages only while `show_guests`/`show_messages` are on (both start off). `POST …/guests` (`name`, `answer`, `message`) returns a personal token once, or ties the answer to the signed-in account (`token: null`); `GET`/`PATCH`/`DELETE …/me` with `X-Guest-Token` or the session (a token wins); `POST …/me/account` trades the token for the account. A closed event takes no new answers (409); at most 500 guests. Reservations of the linked list: `POST`/`DELETE …/items/{item_id}/reservation`, the same columns as a shared list, so the list needs no public link; `GET …/items/{item_id}/image` (in `main.py`). Rate limits `WISHLY_EVENT_CREATE_RATE` (10/min) and `WISHLY_EVENT_GUEST_RATE` (30/min). Guests with an account see the event in `GET /api/me/events` as participants (`public_id` is the slug).
- Notices: each new answer, changed answer or new message is a bell notification to the organizer ("Bia confirmou presença em Chá da Lia.", `kind` `event_answer`/`event_message`, `event_id`). `POST /api/cron/event-digest` (`WISHLY_CRON_SECRET`, not in OpenAPI) sends one e-mail per event with the answers since the last one, only where `email_digest` is on; `digest_sent_at` is written only when Resend accepted it. The one-click unsubscribe is `GET`/`POST /api/email/event-digest/unsubscribe?e=&sig=` on `PUBLIC_SHORT_BASE` (HMAC key of its own from `JWT_SECRET`; `GET` changes nothing; 404 on any refusal).
- Retention: a draft is deleted 30 days after it was created; a published event 180 days after its date, or a year after it was published without one. `POST /api/cron/events-cleanup` deletes them (guests, pages and kind rows cascade; the linked list stays). `.github/workflows/events-daily.yml` runs the summary and the cleanup at 07:00 UTC.

## Secret Santa (amigo secreto)

A Wishly account organizes a group; the people in it have no account. Code: `app/secret_santa_routes.py` (routes and models, published in OpenAPI), `app/santa_db.py`, `app/santa_rules.py` (limits, dates, slug), `app/santa_draw.py` (the draw), `app/santa_mail.py`, `app/santa_links.py`, migration `016_secret_santa`. Tests: `tests/test_santa_draw.py`, `tests/test_secret_santa.py`.

Organizer (`Authorization`; another account's group, or an expired one, is `404 "Grupo não encontrado."`):

- `GET/POST /api/secret-santa/groups`, `GET/PATCH/DELETE /api/secret-santa/groups/{id}`. Create takes `name`, optional `event_at` (ISO with a time zone, from yesterday up to a year ahead, stored in UTC), `budget_min_cents`/`budget_max_cents`, `allow_self_join` (default on), `avoid_reciprocal` (default on with 4 people or more), `participants` (names) and `exclusions` (`[giver, receiver]` positions in `participants`).
- `POST …/participants`, `PATCH/DELETE …/participants/{pid}`, `POST …/participants/{pid}/release` (frees the name: token, e-mail, linked list and viewed state go; wishes stay), `PUT …/exclusions` (`{"pairs": [[giver_id, receiver_id]]}`, directional).
- `POST …/draw` with `{expected_version, redo}`: draws once for the `draw_version` the organizer saw (row lock on Postgres plus a version check in the UPDATE); a second click is `409`. An impossible draw is `400` naming the blocked person. `relaxed: true` means "no direct swap" could not hold. `POST …/reopen` goes back to `draft` and deletes the pairs.
- People and exclusions change only in `draft`; renaming a person, the group's name, date and budget change any time.
- No organizer answer ever carries draw pairs, participant tokens or e-mail addresses.

Participant (no session):

- `GET /api/secret-santa/{slug}`: name, date, budget, status, `delete_after` and the names (with `claimed`).
- `POST …/claim {participant_id}` and `POST …/join {name}` (only in `draft` with `allow_self_join`, 100 people at most) return `{token, participant_id}` once. The token is `token_urlsafe(24)`; only its SHA-256 digest is stored. Claiming is a compare-and-set on `claimed_at IS NULL`: the loser gets `409 "Alguém acabou de escolher esse nome."`.
- With `X-Participant-Token`: `GET …/me` (own data, and after the draw `receiver` with their wishes and linked list), `POST …/me/viewed`, `GET/POST …/me/wishes`, `PATCH/DELETE …/me/wishes/{id}` (title up to 80, optional http(s) link never fetched, optional price, 30 items), `PUT/DELETE …/me/email` (`consent: true` required), `DELETE …/me/list`. A missing, wrong or released token is `403 "Seu nome foi liberado. Escolha de novo."`.
- `PUT …/me/list {participant_token, list_id}` needs a Wishly session too, and only lists that account owns. The drawer sees the items still to buy, with no reservation data. Their photos open through `GET /api/secret-santa/{slug}/items/{id}/image?v=&sig=` (HMAC with its own key from `JWT_SECRET`, uniform 404, not in OpenAPI).

The organizer taking part (migration 017, `santa_participants.user_id`): create takes `organizer_index` (that person is tied to the account and counts as joined); `PUT /api/secret-santa/groups/{id}/me {participant_id | null}` ("Esse sou eu" / "Não sou eu") ties an existing free name, moves the tie, or unties it, and refuses a name that already joined by link with `409`. The organizer view marks that person `is_me`. The participant routes (`me`, `me/viewed`, `me/wishes*`, `me/list`, `me/email`) also accept the session (`Authorization`) of the tied account when no `X-Participant-Token` is sent; a token always wins. `MeResponse.via_account` says which, and `MeResponse.organizer` says the tied person is the organizer. A tied person has no token and cannot save an e-mail (`PUT me/email` is `409 "Você entra pela sua conta do Wishly."`). Releasing the name unties the account.

Any participant on their own account (so the group shows in `GET /api/me/events`):

- `POST …/claim` and `POST …/join` with a session tie the name to that account instead of making a token, and answer `token: null`. Without a session they work as before. The web sends the session only when the person keeps "Guardar na minha conta Wishly" ticked. One person per account in each group: a second one is `409 "Você já está neste grupo com a sua conta."`.
- `POST …/me/account {participant_token}` (session required) trades the token of a name picked earlier for the account; the token stops working. `409` when the account already has another person in the group, `403` for a wrong token.
- `DELETE …/me/account` (session required) unties the account and answers `{token, participant_id}` with a new personal token: wishes, the draw, the viewed state and a saved e-mail stay, the linked Wishly list goes (it belongs to the account). `404` when the account is not tied there; the organizer gets `409` and unties with "Não sou eu" in the panel.
- The organizer never learns that another participant has an account (`is_me` is only for the organizer).

E-mails (Resend, best effort, logs carry only the kind and the participant id): `santa-link` right after an address is saved, with `{PUBLIC_WEB_BASE}/g/{slug}#p={token}` (the token sits in the fragment, which never reaches a server); `santa-drawn` to everyone with an address after each draw, linking to the group without a token and never naming who anyone drew. Both state the deletion date.

Retention: `delete_after` is the event date + 60 days, or the creation date + 120 days without one; a new event date recomputes it. Every read ignores an expired group. `POST /api/cron/santa-cleanup` (header `X-Cron-Secret` = `WISHLY_CRON_SECRET`, 404 while unset, not in OpenAPI) deletes expired groups and everything in them, and answers only `{"deleted": n}`. `.github/workflows/santa-cleanup.yml` calls it daily at 06:00 UTC.

Rate limits per visitor IP: `WISHLY_SANTA_CREATE_RATE` (10/min, creating groups), `WISHLY_SANTA_JOIN_RATE` (60/min, claim and join), `WISHLY_SANTA_EMAIL_RATE` (5/min).

The draw checks feasibility with a bipartite matching, then runs a randomized backtracking search (`secrets.SystemRandom`), and falls back to a randomized matching, so a feasible group always draws. It does not choose uniformly among every valid draw.

## Plans and Wishly Plus

Code: `app/plans.py` (pure rules), `app/plan_db.py` (counts), `app/plan_routes.py` (`GET /api/me/plan`, `PUT /api/me/plan/editable-lists` and the guards), `app/billing.py` (the Stripe REST calls through httpx, API version `2026-04-22.dahlia` pinned, and the webhook signature), `app/billing_db.py`, `app/billing_routes.py`, migrations `018_billing`, `019_event_passes` and `022_plus_pix_years`. Tests: `tests/test_plans.py`, `tests/test_billing.py` (Stripe is an `httpx.MockTransport`).

Nothing is limited until `WISHLY_PLANS_START` (an ISO date-time) is set and reached. Accounts created before it are legacy: they keep everything and only stop creating past the limits.

| Free plan | Limit | Checked in |
| --- | --- | --- |
| Own lists ("Minha lista" counts) | 2 | `post_list` |
| Own lists shared (public link, invite link, member or live e-mail invite) | 1 | share and invite routes; a list already shared is free; revoking frees it |
| Lists of other people joined | 1 (the joiner's plan) | invite accept, adding a member; a role change is free |
| Secret Santa groups organized, live and before the event | 1 | `create_group` |
| People per group (the organizer counts) | 8 (100 with Plus) | create, add, join by link |

A limit answers `402` with a pt-BR message, never `401`. When the owner adds someone who is at their own limit, the answer is `409` naming the other person's limit. Someone joining a full group by link gets `409 "O grupo está cheio. Avise o organizador."`.

After Plus ends (and only for accounts that are not legacy), lists past the free limits are read-only: `_access` refuses editor actions, rename and list settings with `402 "Esta lista está só para leitura…"`. Removing items, deleting the list, revoking links, removing members, leaving and reserving stay open. The two oldest own lists stay editable unless the person picks others (`PUT /api/me/plan/editable-lists`); for lists of other people, the first one joined. `GET /api/lists` and the list snapshot carry `writable`.

Stripe: `GET /api/billing/offers` (prices read from Stripe, kept an hour; `available: false` without `STRIPE_SECRET_KEY`), `POST /api/billing/checkout {kind: plus_monthly|plus_yearly, method}` (hosted Checkout; Pix Automático with `mandate_options` only with `STRIPE_PIX_AUTOMATICO=1`, because Stripe accounts based in Brazil take Pix only for one-off payments), `POST /api/billing/portal`, `POST /api/billing/sync {session_id}` (back from Checkout, reads the session from Stripe with its payment intent, only the account's own) and `POST /api/billing/webhook` (not in OpenAPI).

`method` is `card` or `pix`; missing means `card`. Each one-off session lists only the chosen method (`payment_method_types: ["card"]` or `["pix"]`), so an account without Pix still sells by card; a Pix code expires after one hour (`PIX_EXPIRES_SECONDS`). Plus monthly is card only (`pix` answers `400 "O plano mensal é só no cartão. Para pagar por Pix, escolha o plano anual."`); any other value answers `400 "Escolha Cartão ou Pix."`; both before any Stripe call. When Stripe refuses a Pix session because the account cannot take Pix there (`billing.pix_refused`: a 400 `invalid_request_error` on `payment_method_types`, or the codes `payment_method_unactivated`/`payment_method_unsupported_type`), the answer is `409 "O pagamento por Pix não está disponível agora. Escolha Cartão para continuar."`; any other refusal stays `502`. A refused Stripe call logs only `status`, `type`, `code` and `param` (a field name chosen by Stripe), never Stripe's message or a value sent. `sync` answers `pending`, `failed` (the payment will not happen any more: the session expired, or its payment intent is `canceled` or `requires_payment_method`, and it was not paid) and `method` (`card` or `pix` when the session listed one method, otherwise `null`); a Plus session of either mode reports `purchase: "plus"`. Each event id is stored in `billing_events` and applied once; every event re-reads the subscription from Stripe, so late or out-of-order events cannot bring back an old state. Plus lasts until the end of the paid period plus 3 days (`active`/`trialing`), or 7 days from the start of an unpaid period (`past_due`). `plus_ended_at` records when it ran out.

Event passes (migration `019_event_passes`): `POST /api/billing/checkout {kind: pass_list|pass_santa, target_id, method}` opens a one-off Checkout, card only or Pix only, for a list or a secret Santa group the account owns (another account's is 404; one already freed or a Plus account is 409). Cancelling on Stripe's page returns to that list or group; with `back: "plano"` (sent by the plans page) it returns to `/plano`. Any other `back` is ignored, so the address never comes from the client, and Plus always returns to `/plano`. The pass is recorded once per paid session (`checkout.session.completed` with `payment_status: paid`, or `checkout.session.async_payment_succeeded` for a Pix that settled later, or `/api/billing/sync`). A list pass lasts 12 months; a group pass, until the group's `delete_after`. While it lasts, the list or group counts for nothing: a list is free to share and never read-only, and a group holds 100 people and does not take the one free group. `GET /api/me/plan` lists the live `passes`.

Pix years (migration `022_plus_pix_years`): `{kind: plus_yearly, method: pix}` opens a one-off Pix Checkout (`mode=payment`) for the yearly amount, built as `price_data` from `STRIPE_PRICE_PLUS_YEARLY` (its `unit_amount`, `currency` and `product`; no second price id), with no subscription and no renewal. Each paid session is one row in `plus_pix_years` (`stripe_session_id` unique, so the webhook, Stripe's retries and `sync` add it once) and grants 12 months (`plans.PIX_YEAR_MONTHS`) from the later of now and the current Pix end, so a second year paid early extends from the current end; a day missing in the target month becomes that month's last day (2028-02-29 + 12 months is 2029-02-28). While Plus comes only from Pix, `plus_status` is `pix_year`, which is not a live subscription: the account may pay another Pix year or start a card subscription, and the portal is hidden on the site. `save_subscription` stores the later of the subscription's grant and the Pix end, so a subscription event never shortens a paid Pix year. A card subscription started during a Pix year sends `subscription_data[trial_end]` = the Pix end, but at least 49 hours ahead (`TRIAL_MIN`; Stripe's minimum is 48), so the card is charged first when the Pix year ends; a Pix end more than 730 days away (`TRIAL_MAX`) answers `409 "Seu Wishly Plus já está pago até {data}. Assine no cartão mais perto dessa data."` with no session. Without a running Pix year the subscription session is the same as before. The daily `POST /api/cron/check-prices` also e-mails one reminder (`plus_ending`, "Seu Wishly Plus termina em {data}") for the account's latest Pix year when it ends within 7 days (`PIX_REMINDER_DAYS`) and `plus_status` is still `pix_year`; `reminded_at` is written only after Resend accepts it, so it is sent once per Pix year and retried on the next run after a failure. The cron answer gains `plus_reminders`, the number sent; a reminder failure never fails the price run.

Stripe dashboard setup (test mode first): products with the prices below in BRL; a webhook endpoint at `{API}/api/billing/webhook` on API version `2026-04-22.dahlia` with the events `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted`, `invoice.paid` and `invoice.payment_failed`, plus `checkout.session.async_payment_failed` and `checkout.session.expired` (a Pix not paid; only logged, since nothing was granted; `mandate.updated` is only logged too); the customer portal turned on with cancellation. Env vars: `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_PLUS_MONTHLY`, `STRIPE_PRICE_PLUS_YEARLY`, `STRIPE_PRICE_PASS_LIST`, `STRIPE_PRICE_PASS_SANTA`, `STRIPE_PRICE_PASS_EVENT` (custom events, R$ 15,00), `WISHLY_PLANS_START`, and optionally `WISHLY_BILLING_RATE` (10/min). The Render host sits behind a Cloudflare challenge; if Stripe's webhooks are refused there, `/api/billing/sync` still turns Plus on when the person comes back, and the fix is a relay on Vercel.

### Affiliate links

Every item an API answer carries (members, the public list, secret Santa wishes and linked lists) has `buy_url`: the saved link with the store's affiliate code, built in `app/affiliate.py` at answer time. The saved `url` never changes. Amazon Brasil gets `tag=AFFILIATE_AMAZON_TAG` (an existing tag is replaced); stores listed in `AFFILIATE_AWIN_MERCHANTS` (`domain:merchant_id`) get Awin's deep link with `AFFILIATE_AWIN_ID`; any other store, or a missing code, gets the saved link; the `.invalid` placeholder and non-http(s) links get `null`. Stores are compared with `host_matches`. Price e-mails never use `buy_url` (the Amazon program forbids affiliate links in e-mail; `tests/test_affiliate.py` checks the mail code). Mercado Livre and Magazine Luiza need links made in their own tools and are not covered.

Clicks (migration `020_outbound_clicks`): the web posts `POST /api/clicks {item_id, source}` (`member`, `public` or `santa`; no session; `WISHLY_CLICK_RATE`, 60/min) when someone opens a product link. Only the store's domain, the source, whether the link had a code and the time are stored; never the link, the item or who clicked. An unknown item is 404. `GET /api/debug/clicks-report?days=30` (header `x-wishly-debug`, like the scrape report; not in OpenAPI) counts them per domain.

### Pix "vaquinha": the Connect check comes first

The contributions feature (guests paying part of an item by Pix, straight to the list owner, Wishly keeping a fee) waits for one check that needs the owner's Stripe test key: `scripts/connect_check.py` (`account`, then `charge acct_…`, then `verify cs_test_…`; it refuses a live key). It answers whether a Brazilian platform can create Express accounts for people in Brazil and take a Pix with `transfer_data.destination` and `application_fee_amount`, and prints the fee Stripe keeps for a Pix, which this page does not publish. Known so far: Stripe Brazil declines cross-border payments, and Brazilian accounts take Pix only for one-off payments. If the check fails, the contributions are planned again with Mercado Pago or Asaas split payments. The fee to charge, `WISHLY_CONTRIBUTION_FEE_BPS`, is 552 (4% net after 27.5% tax) + 25 (Connect) + the Pix fee the check prints.

### Prices and how they were set

Consulted on 2026-12-04 at stripe.com/br/pricing and stripe.com/br/billing/pricing: domestic card 3.99% + R$ 0.39 per one-off payment, card through Billing 3.99% + R$ 0.50, +2% for international cards, Billing 0.7% of the billed volume, R$ 55 per dispute. The Pix fee is not published on those pages; the card fee is used for every sale, which covers it.

price = (net ÷ (1 − 0.275) + fixed + 0.55) ÷ (1 − fee − 0.01 − 0.02), rounded up to the next R$ X,90.

- Plus: fee 6.69% (3.99% card + 2% international + 0.7% Billing), fixed R$ 0.50. Passes: fee 5.99%, fixed R$ 0.39.
- Reserves: 1% of sales lost to disputes (R$ 0.55 per sale plus 1% of the price), 2% refunded within the 7 days of the consumer code (Stripe keeps its fee on refunds). Income tax: 27.5% (worst case for a person).

| Product | Net | Price |
| --- | --- | --- |
| Plus monthly | R$ 6,90 | R$ 11,90 |
| Plus yearly | R$ 59,00 | R$ 91,90 |
| List pass (12 months) | R$ 19,90 | R$ 31,90 |
| Secret Santa pass | R$ 9,90 | R$ 16,90 |

Operating rules: refund instead of answering a dispute (answering costs R$ 55, returned only when won, more than any of these prices); keep Smart Disputes off (30% of each won dispute). When a fee changes, recompute and change the price in the Stripe dashboard; the code only holds the price ids. The site shows the prices it reads from `/api/billing/offers` and falls back to the table above.

## Price-drop alerts

Every successful price read is stored in `price_history`. When a price falls at least 1% below the last read (same currency), owners and editors get a bell notification: “{item} baixou de R$ 1.065,16 para R$ 499,90 (-53%).”

People with `email_price_alerts` on also get an e-mail, through Resend, when the drop is at least 5% or at least 20 in the item's currency. After an e-mail, the same item is not e-mailed again for seven days unless the price falls another 5% below the price that e-mail announced. `price_alert_emails` (migration 014) keeps the last e-mail per person and item, and is written only when Resend accepts the e-mail.

- “Atualizar preço” sends a one-item e-mail right away.
- The daily `POST /api/cron/check-prices` collects every drop of the run and sends one summary per person at the end (up to 10 items; the rest are counted in an “E mais N” line).

The rules are in `app/price_alerts.py`, the e-mail in `app/mail.py` and `app/email_templates/` (HTML tables with inline styles, plain text alongside). Colors come from `app/email_templates/palette.py`, a copy of the tokens in `wishly-web/app/globals.css`: change them together. Fraunces and Outfit load from Google Fonts where the mail program allows it, with Georgia and the system font otherwise.

The photo comes from `GET /api/email/items/{id}/image?v=…&sig=…` on `PUBLIC_SHORT_BASE`: no session, a link signed with a key derived from `JWT_SECRET` and bound to that item and that photo address. A new photo or a deleted item ends the link, and every refusal is the same 404. Without `PUBLIC_SHORT_BASE` the e-mail goes without photos. Not listed in OpenAPI.

One-click unsubscribe (RFC 8058): each price e-mail carries `List-Unsubscribe: <{PUBLIC_SHORT_BASE}/api/email/unsubscribe?u=…&sig=…>` and `List-Unsubscribe-Post: List-Unsubscribe=One-Click`. The link is signed for that account with its own key derived from `JWT_SECRET`. `POST` turns `email_price_alerts` off with no session (that is what Gmail and Yahoo send) and answers 200; `GET` changes nothing, because mail scanners open links, and shows a page whose button posts. A bad signature or unknown account gets the same 404. Without `PUBLIC_SHORT_BASE` the header points to `/configuracoes` and there is no one-click. Not listed in OpenAPI.

Every request to Resend for a price e-mail carries an `Idempotency-Key` (`price-alert/{user_id}/{hash of the e-mail}`), so the same e-mail retried within 24 hours is not delivered twice. Invitations need none: each send carries a new invite token. Refusals are logged with the HTTP status and Resend's error `name` (a 403 usually means `WISHLY_EMAIL_FROM` is not on a verified domain), never with the address or Resend's message.

`python scripts/preview_email.py` writes sample e-mails to `data/email-preview/` (also with the dark theme forced). `--photo URL` uses a real image and `--send you@example.com` sends them through Resend.

Prices are numbers. `BRL` is formatted by the app as `R$ 1.299,90`. Other ISO currencies are left as returned by the page. The item is saved even when the store page cannot be read. A failed refresh keeps the previous photo and price. Changing the product link does not: the store name is taken from the new domain and the old photo and price are replaced by a new read. A store that answers with a block page is saved with no price and the message “Essa loja bloqueia a busca automática; edite o preço manualmente”.

## How image and price are read

The HTML is fetched server-side (the browser cannot do this because of CORS).

1. **JSON-LD** `schema.org/Product` and `Offer` (`price`, `lowPrice`, `priceCurrency`, `image`), via [extruct](https://github.com/scrapinghub/extruct) and the `application/ld+json` scripts.
2. **Open Graph / product meta**: `og:image`, `product:price:amount`, `og:price:amount`, and the matching currency tags.
3. **Microdata** (`itemprop="price"`, `priceCurrency`, `image`).
4. **Store HTML** when those graphs are missing or incomplete: Amazon buy box (`.priceToPay` / `#corePriceDisplay_desktop_feature_div`, including the split `a-price-whole` + `a-price-fraction` markup), Mercado Livre `.andes-money-amount__fraction`.
5. **Embedded JSON**, including Next.js `__NEXT_DATA__`, looking for a product-shaped object (`bestPrice`, `priceWithDiscount`, `price`, `image`).
6. A visible `R$` amount, then the best remaining `<img>`.

The request sends a normal browser `Accept-Language: pt-BR` and, first, a Chrome TLS fingerprint through `curl_cffi`. `httpx` is the fallback when that client errors. Private and loopback addresses are rejected.

## Extraction test (16 Nov 2026)

Live fetches from this environment:

| Store | Page | Result |
| --- | --- | --- |
| KaBuM! | [PS5 Slim, código 953110](https://www.kabum.com.br/produto/953110/console-playstation-5-slim-sony-1tb-midia-fisica-cfi-2114a) | Photo and **R$ 6.196,39** (BRL) from JSON-LD `Offer`. HTTP 200 via curl_cffi. |
| Americanas | [Echo Dot 5ª geração](https://www.americanas.com.br/echo-dot-5%C2%AA-geracao-smart-speaker-com-alexa-8387649/p) | Photo and **R$ 616,55** (BRL) from JSON-LD, matching `product:price:amount`. HTTP 200. |
| Amazon.com.br | [Echo Dot `B09B8XVSDP`](https://www.amazon.com.br/dp/B09B8XVSDP) | Photo from `#landingImage` (`data-old-hires`) and **R$ 584,10** from the buy box. The hidden `.a-offscreen` inside `.priceToPay` is blank, so the price is rebuilt from `a-price-whole` + `a-price-fraction`. The same page also shows R$ 649,00; the featured à vista / Pix price is the one kept. `httpx` got HTTP 503; curl_cffi got HTTP 200. |
| Magazine Luiza | [Kindle Paperwhite 12ª geração](https://www.magazineluiza.com.br/kindle-paperwhite-12a-geracao-2024-amazon-7-16gb-300-ppi-wi-fi-a-prova-de-agua-preto-metalico/p/238872100/tb/k12g/) | **Not read.** Akamai returns HTTP 403, “Não é possível acessar a página”, even with a Chrome TLS fingerprint. The item is still saved, with a placeholder and “preço indisponível”. |
| Mercado Livre | [Kindle Paperwhite, MLB25909879](https://www.mercadolivre.com.br/amazon-kindle-paperwhite-11th-genera-68-16-gb-sem-anuncios-cor-preta/p/MLB25909879) | **Not read.** The response is the account-verification wall (`/gz/account-verification`), not the product. Same graceful save. |

`pytest` covers the JSON-LD, Open Graph, microdata, Amazon buy box, Mercado Livre andes classes, and `__NEXT_DATA__` shapes without calling the stores. Those parsers are ready for Magazine Luiza and Mercado Livre when the HTML is actually the product page (a residential network often gets it; this datacenter IP does not).

## Env vars on the existing Render service

The service already live is `https://lista-desejos-backend.onrender.com`. Set these there and redeploy; do not create a second web service.

| Variable | Value |
| --- | --- |
| `DATABASE_URL` | Internal URL of a Postgres database. `render.yaml` wires a free database named `lista-desejos-db`. Free Render Postgres expires 30 days after creation. A Neon or Supabase URL works the same way |
| `JWT_SECRET` | Long random string, at least 16 characters. `render.yaml` uses `generateValue: true` so a new Blueprint creates one and keeps it. If the service already exists, paste one yourself |
| `CORS_ORIGINS` | `https://cesarwillemberg.github.io` |

`PORT` is set by Render. Leave `QUERO_DB` unset in production.

## Deploy on Render (free)

The web service disk is ephemeral. A free restart wipes a SQLite file inside the container. Set `DATABASE_URL` to hosted Postgres and the list survives. With no `DATABASE_URL`, the app uses SQLite.

`render.yaml` is a Blueprint: a free web service (`lista-desejos-api`) plus a free Postgres database (`lista-desejos-db`), wired into `DATABASE_URL`, with CORS open to `https://cesarwillemberg.github.io`. Free Render Postgres expires 30 days after creation, and a workspace can have only one. A Neon or Supabase connection string in `DATABASE_URL` works the same way and does not expire as fast.

```bash
docker build -t quero-api .
docker run --rm -p 47231:10000 -e PORT=10000 quero-api
```

`GET /api/health` returns `"database": "postgres"` or `"sqlite"`. `GET /api/health?db=1` also returns `db_ms`.

### Render and Neon

You do not have to change anything for this deploy to keep working. Startup still migrates, and it returns immediately when the database is already at head.

Optional, on the existing Render service `lista-desejos-backend` (Oregon):

1. Set **Pre-Deploy Command** to `alembic upgrade head`.
2. After a deploy shows that command succeeded, you may set `WISHLY_MIGRATE=0`. If you set that variable without the pre-deploy command, later schema changes will not run.

Do not change the region. Neon can stay in `sa-east-1`. If `DATABASE_URL` already uses the `-pooler` host, it is used as-is. A direct host works too. The app opens at most 6 connections (`WISHLY_DB_POOL_MAX`).

`.github/workflows/keepalive.yml` pings `https://lista-desejos-backend.onrender.com/api/health` every 10 minutes. GitHub schedules are best-effort and often start late. It runs only from the backend repository's default branch.

## Limitations

- No headless browser. Pages that only paint the price with JavaScript, or that answer with a bot wall, come back without a price.
- Store links must use port 80 or 443 and carry no `user:password@`. Redirects are followed one hop at a time (at most 5) and every hop must resolve to public addresses. curl_cffi connects only to the addresses that were checked; httpx checks the address it connected to before reading the body. Pages are cut at 6 MB and images at 5 MB.
- Magazine Luiza and Mercado Livre block this network. Amazon’s featured price can be the Pix price rather than the card price when the page has no JSON-LD.
- One SQLite file. Fine for a single personal list, not for many users.
- The image proxy caches a few images in memory and only fetches URLs already stored on an item.
