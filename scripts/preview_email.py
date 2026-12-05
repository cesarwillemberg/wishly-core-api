"""Write the price-drop e-mail to data/email-preview/ to open in a browser, or send it to yourself.

    python scripts/preview_email.py
    python scripts/preview_email.py --photo https://example.com/produto.jpg
    python scripts/preview_email.py --send voce@example.com   # needs RESEND_API_KEY and WISHLY_EMAIL_FROM
    python scripts/preview_email.py --account                # the account e-mails (codes, recovery, security notices)

Each e-mail is written twice: as sent, and with the dark theme forced (`*-dark.html`), to compare
with the site in both themes. The data is made up; nothing reads the database.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.account_mail import (
    AccountEmail,
    email_change_code_email,
    email_changed_notice_email,
    password_changed_email,
    password_reset_email,
    plus_ending_email,
    signup_code_email,
)
from app.local_env import load_local_env
from app.mail import DropNotice, RenderedEmail, render_price_email
from app.price_alerts import PriceDrop

# --send reads RESEND_API_KEY and WISHLY_EMAIL_FROM, so the local .env counts here too.
load_local_env()
OUT = Path(__file__).resolve().parents[1] / "data" / "email-preview"
WEB = (os.environ.get("PUBLIC_WEB_BASE") or "https://wishly-web-sigma.vercel.app").rstrip("/")
_PLACEHOLDER = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="400" viewBox="0 0 400 400">'
    '<rect width="400" height="400" rx="24" fill="#e4dcd0"/>'
    '<text x="200" y="212" font-family="Arial" font-size="28" text-anchor="middle" fill="#6e6258">Foto</text></svg>'
)


def _drop(item_id: str, list_id: str, name: str, store: str, previous: float, price: float, lowest: bool) -> PriceDrop:
    return PriceDrop(
        item_id=item_id,
        list_id=list_id,
        name=name,
        url=f"https://www.{store.lower().replace(' ', '')}.com.br/produto/{item_id}",
        store=store,
        image_url=None,
        previous=previous,
        price=price,
        currency="BRL",
        lowest=lowest,
    )


def _samples(photo: str) -> dict[str, list[DropNotice]]:
    single = [
        DropNotice(
            _drop("i1", "l1", "MSI Cabo MAG A850GL PCIE5 EU", "KaBuM", 1065.16, 499.90, True), "Setup novo", photo
        )
    ]
    digest = single + [
        DropNotice(
            _drop("i2", "l1", "Monitor LG UltraGear 27GR75Q", "Pichau", 1899.00, 1599.00, False), "Setup novo", photo
        ),
        DropNotice(_drop("i3", "l2", "Cafeteira Nespresso Vertuo Pop", "Amazon", 599.00, 449.10, True), "Casa", None),
        DropNotice(
            _drop("i4", "l2", "Jogo de panelas Tramontina", "Magazine Luiza", 389.90, 349.90, False), "Casa", photo
        ),
    ]
    return {"item": single, "digest": digest}


def _force_dark(document: str) -> str:
    return document.replace("@media (prefers-color-scheme: dark)", "@media all", 1)


def _account_samples() -> dict[str, AccountEmail]:
    return {
        "account-signup-code": signup_code_email("482 913".replace(" ", ""), name="Maria", web=WEB),
        "account-email-change-code": email_change_code_email("205731", name="Maria", web=WEB),
        "account-email-changed": email_changed_notice_email("maria.nova@example.com", name="Maria", web=WEB),
        "account-password-reset": password_reset_email(
            f"{WEB}/redefinir-senha#t=exemplo-de-token", name="Maria", web=WEB
        ),
        "account-password-changed": password_changed_email(name="Maria", web=WEB, when="03/12/2026 às 14:32"),
        "account-plus-ending": plus_ending_email(name="Maria", until="10 de janeiro de 2028", web=WEB),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--photo", help="public image URL for the cards (default: a local placeholder)")
    parser.add_argument("--send", metavar="EMAIL", help="send both e-mails to this address through Resend")
    parser.add_argument("--account", action="store_true", help="write the account e-mails instead of the price ones")
    args = parser.parse_args()
    photo = args.photo or "data:image/svg+xml;charset=utf-8," + quote(_PLACEHOLDER)

    OUT.mkdir(parents=True, exist_ok=True)
    if args.account:
        for name, message in _account_samples().items():
            (OUT / f"{name}.html").write_text(message.html, encoding="utf-8")
            (OUT / f"{name}-dark.html").write_text(_force_dark(message.html), encoding="utf-8")
            (OUT / f"{name}.txt").write_text(message.text, encoding="utf-8")
            print(f"{name}: {message.subject}")
        return
    rendered: dict[str, RenderedEmail] = {}
    for name, notices in _samples(photo).items():
        email = render_price_email(notices, web_base=WEB)
        rendered[name] = email
        (OUT / f"{name}.html").write_text(email.html, encoding="utf-8")
        (OUT / f"{name}-dark.html").write_text(_force_dark(email.html), encoding="utf-8")
        (OUT / f"{name}.txt").write_text(email.text, encoding="utf-8")
        print(f"{name}: {email.subject}")
        print(f"  {OUT / f'{name}.html'}")
    if args.send:
        from app.main import _send_price_email

        for name, email in rendered.items():
            ok = _send_price_email(args.send, email, user_id=f"preview-{name}")
            print(f"sent {name}: {'ok' if ok else 'failed (see RESEND_API_KEY, WISHLY_EMAIL_FROM)'}")


if __name__ == "__main__":
    main()
