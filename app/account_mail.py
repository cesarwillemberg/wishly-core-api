"""E-mails about the account: confirmation codes, e-mail change, password reset, password changed and
the reminder before a Pix-paid year of Wishly Plus ends.

They use the same layout and colors as the price e-mail (`email_templates/layout.html`). Every value
that comes from a person goes through `html.escape`. Delivery is best effort and returns a bool;
logs carry the account id and Resend's error name, never the address, the code or the link.

`WISHLY_MAIL_OUTBOX` (a directory) writes each e-mail to a JSON file instead of sending it. It is for
development and the end-to-end tests, and is ignored whenever Resend is configured, so production
can never leak codes to disk by mistake.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from string import Template
from typing import Any
from uuid import uuid4

from .email_templates import palette

logger = logging.getLogger("wishly.account_mail")

_TEMPLATES = Path(__file__).resolve().parent / "email_templates"
_PREHEADER_SPACER = "&#847;&zwnj;&nbsp;" * 40
_ERROR_NAME = re.compile(r"[a-z_]{1,64}")


@dataclass(frozen=True)
class AccountEmail:
    subject: str
    preheader: str
    html: str
    text: str


@cache
def _layout() -> Template:
    return Template((_TEMPLATES / "layout.html").read_text(encoding="utf-8"))


def _e(value: str) -> str:
    return html.escape(value, quote=True)


def _row(inner: str, padding: str = "0 32px 16px 32px") -> str:
    return f'<tr>\n<td class="w-pad" style="padding:{padding};">\n{inner}\n</td>\n</tr>'


def _paragraph(text: str, colors: dict[str, str], *, strong: bool = False) -> str:
    weight = "600" if strong else "400"
    return (
        f'<p class="w-ink" style="margin:0 0 12px 0;font-family:{palette.SANS_FONT};font-size:15px;'
        f'line-height:1.5;font-weight:{weight};color:{colors["ink"]};">{_e(text)}</p>'
    )


def _code_box(code: str, colors: dict[str, str]) -> str:
    spaced = " ".join(code)
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="w-card" '
        f'bgcolor="{colors["cream"]}" style="background-color:{colors["cream"]};border-radius:24px;'
        'border-collapse:separate;">\n<tr>\n<td align="center" style="padding:28px 16px;">'
        f'<p class="w-ink" style="margin:0;font-family:\'Courier New\',Courier,monospace;font-size:38px;'
        f'line-height:1.1;font-weight:700;letter-spacing:6px;color:{colors["ink"]};">{_e(spaced)}</p>'
        f'<p class="w-muted" style="margin:10px 0 0 0;font-family:{palette.SANS_FONT};font-size:13px;'
        f'color:{colors["muted"]};">Vale por 15 minutos e só pode ser usado uma vez.</p>'
        "</td>\n</tr>\n</table>"
    )


def _button(label: str, href: str, colors: dict[str, str]) -> str:
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0">\n<tr>\n'
        f'<td class="w-button" bgcolor="{colors["accent"]}" style="background-color:{colors["accent"]};'
        f'border-radius:8px;"><a class="w-button-text" href="{_e(href)}" style="display:inline-block;'
        f"padding:14px 22px;font-family:{palette.SANS_FONT};font-size:16px;line-height:1;font-weight:600;"
        f'color:{colors["on_accent"]};text-decoration:none;border-radius:8px;">{_e(label)}</a></td>\n'
        "</tr>\n</table>"
    )


def _small(text: str, colors: dict[str, str]) -> str:
    return (
        f'<p class="w-muted" style="margin:12px 0 0 0;font-family:{palette.SANS_FONT};font-size:13px;'
        f'line-height:1.5;color:{colors["muted"]};word-break:break-all;">{_e(text)}</p>'
    )


def _render(
    *,
    subject: str,
    preheader: str,
    heading: str,
    intro: str,
    body: str,
    safety: str,
    web: str,
    label: str,
    text_lines: list[str],
) -> AccountEmail:
    colors = palette.light()
    footer = (
        f'<p class="w-muted" style="margin:0;color:{colors["muted"]};">{_e(safety)}</p>'
        f'<p class="w-muted" style="margin:8px 0 0 0;color:{colors["muted"]};">'
        f'Wishly · <a class="w-ink" href="{_e(web)}/" style="color:{colors["ink"]};text-decoration:underline;">'
        "abrir o site</a></p>"
    )
    document = _layout().substitute(
        colors,
        display_font=palette.DISPLAY_FONT,
        sans_font=palette.SANS_FONT,
        title=_e(subject),
        fonts_url=_e(palette.FONTS_URL),
        dark_css=palette.dark_css(),
        preheader=_e(preheader),
        preheader_spacer=_PREHEADER_SPACER,
        home_url=_e(web + "/"),
        heading=_e(heading),
        intro=_e(intro),
        content=_row(body),
        more="",
        reason="",
        label=_e(label),
        footer=footer,
    )
    text = "\n".join([heading, "", intro, "", *text_lines, "", "--", safety, f"Wishly: {web}/"]) + "\n"
    return AccountEmail(subject=subject, preheader=preheader, html=document, text=text)


def _greeting(name: str | None) -> str:
    return f"Olá, {name}." if name else "Olá."


def signup_code_email(code: str, *, name: str | None, web: str) -> AccountEmail:
    colors = palette.light()
    intro = f"{_greeting(name)} Digite este código no Wishly para confirmar o seu e-mail."
    return _render(
        subject=f"{code} é o seu código de confirmação do Wishly",
        preheader="Use este código para confirmar o seu e-mail. Ele vale por 15 minutos.",
        heading="Confirme o seu e-mail",
        intro=intro,
        body=_code_box(code, colors),
        safety="Se você não criou uma conta no Wishly, ignore este e-mail. Ninguém do Wishly vai pedir este código.",
        web=web,
        label="Confirmação de e-mail",
        text_lines=[f"Seu código: {code}", "Ele vale por 15 minutos e só pode ser usado uma vez."],
    )


def email_change_code_email(code: str, *, name: str | None, web: str) -> AccountEmail:
    colors = palette.light()
    return _render(
        subject=f"{code} é o código para trocar o e-mail do Wishly",
        preheader="Use este código para confirmar o novo e-mail. Ele vale por 15 minutos.",
        heading="Confirme o novo e-mail",
        intro=f"{_greeting(name)} Alguém pediu para usar este endereço na conta do Wishly. Digite o código para confirmar.",
        body=_code_box(code, colors),
        safety="Se não foi você, ignore este e-mail. A conta só muda depois que o código for digitado.",
        web=web,
        label="Troca de e-mail",
        text_lines=[f"Seu código: {code}", "Ele vale por 15 minutos e só pode ser usado uma vez."],
    )


def email_changed_notice_email(new_email: str, *, name: str | None, web: str) -> AccountEmail:
    colors = palette.light()
    reset_url = f"{web}/esqueci-senha"
    body = (
        _paragraph(f"Novo e-mail da conta: {new_email}", colors, strong=True)
        + _paragraph("Se foi você, não precisa fazer nada. Se não reconhece a troca, proteja a conta agora:", colors)
        + _button("Redefinir a senha", reset_url, colors)
    )
    return _render(
        subject="O e-mail da sua conta do Wishly foi trocado",
        preheader="O endereço desta conta mudou. Se não foi você, redefina a senha.",
        heading="O e-mail da conta mudou",
        intro=f"{_greeting(name)} O e-mail usado para entrar no Wishly deixou de ser este endereço.",
        body=body,
        safety="Você recebeu este aviso no endereço antigo para poder reagir caso a troca não tenha sido sua.",
        web=web,
        label="Aviso de segurança",
        text_lines=[f"Novo e-mail da conta: {new_email}", f"Não foi você? Redefina a senha: {reset_url}"],
    )


def password_reset_email(link: str, *, name: str | None, web: str) -> AccountEmail:
    colors = palette.light()
    body = (
        _button("Criar uma nova senha", link, colors)
        + _small("O link vale por 1 hora e só pode ser usado uma vez.", colors)
        + _small(f"Se o botão não abrir, copie este endereço no navegador: {link}", colors)
    )
    return _render(
        subject="Redefina a sua senha do Wishly",
        preheader="Use o link para criar uma nova senha. Ele vale por 1 hora.",
        heading="Redefina a sua senha",
        intro=f"{_greeting(name)} Recebemos um pedido para criar uma nova senha para a sua conta.",
        body=body,
        safety="Se você não pediu isso, ignore este e-mail. A sua senha atual continua valendo.",
        web=web,
        label="Recuperação de senha",
        text_lines=[f"Crie uma nova senha: {link}", "O link vale por 1 hora e só pode ser usado uma vez."],
    )


def password_changed_email(*, name: str | None, web: str, when: str) -> AccountEmail:
    colors = palette.light()
    reset_url = f"{web}/esqueci-senha"
    body = (
        _paragraph(f"Quando: {when} (horário de Brasília).", colors, strong=True)
        + _paragraph("Todos os aparelhos precisam entrar de novo. Se não foi você, redefina a senha agora:", colors)
        + _button("Redefinir a senha", reset_url, colors)
    )
    return _render(
        subject="A senha da sua conta do Wishly foi alterada",
        preheader="A senha desta conta mudou. Se não foi você, redefina-a agora.",
        heading="Senha alterada",
        intro=f"{_greeting(name)} A senha da sua conta do Wishly acabou de ser alterada.",
        body=body,
        safety="Este aviso é enviado sempre que a senha muda, para você perceber qualquer acesso indevido.",
        web=web,
        label="Aviso de segurança",
        text_lines=[f"Quando: {when} (horário de Brasília).", f"Não foi você? Redefina a senha: {reset_url}"],
    )


def plus_ending_email(*, name: str | None, until: str, web: str) -> AccountEmail:
    """The one reminder before a Pix-paid year of Wishly Plus ends. `until` is the date already written
    out in pt-BR (for example "10 de janeiro de 2028")."""
    colors = palette.light()
    plan_url = f"{web}/plano"
    advice = (
        "Para continuar sem os limites do plano grátis, pague mais um ano por Pix ou assine no cartão. "
        "Se não fizer nada, nada é apagado: as listas que passam dos limites ficam só para leitura."
    )
    body = _paragraph(advice, colors) + _button("Continuar com o Wishly Plus", plan_url, colors)
    return _render(
        subject=f"Seu Wishly Plus termina em {until}",
        preheader="Ele foi pago por Pix e não renova sozinho.",
        heading="Seu Wishly Plus está terminando",
        intro=(
            f"{_greeting(name)} O ano do Wishly Plus que você pagou por Pix termina em {until}. Ele não renova sozinho."
        ),
        body=body,
        safety="Você recebe este aviso uma vez por ano pago, porque o Wishly Plus pago por Pix não renova sozinho.",
        web=web,
        label="Wishly Plus",
        text_lines=[advice, f"Continuar com o Wishly Plus: {plan_url}"],
    )


# Building blocks for other e-mails that share this layout (the secret Santa ones in `santa_mail.py`).
render_email = _render
paragraph = _paragraph
button = _button
small = _small
greeting = _greeting


# --- Delivery ---


def _credentials() -> tuple[str, str] | None:
    key = (os.environ.get("RESEND_API_KEY") or "").strip()
    sender = (os.environ.get("WISHLY_EMAIL_FROM") or "").strip()
    return (key, sender) if key and sender else None


def configured() -> bool:
    return _credentials() is not None or bool((os.environ.get("WISHLY_MAIL_OUTBOX") or "").strip())


def _error_name(response: Any) -> str:
    try:
        name = response.json().get("name")
    except Exception:
        return "-"
    return name if isinstance(name, str) and _ERROR_NAME.fullmatch(name) else "-"


def _write_outbox(directory: str, to: str, email: AccountEmail, kind: str) -> bool:
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = f"{time.time_ns():020d}-{uuid4().hex[:8]}"
    payload = {"to": to, "kind": kind, "subject": email.subject, "text": email.text, "html": email.html}
    (folder / f"{stamp}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return True


def send_account_email(
    to: str,
    email: AccountEmail,
    *,
    kind: str,
    user_id: str,
    idempotency_key: str,
    headers: dict[str, str] | None = None,
) -> bool:
    """Best effort. True only when Resend answered 2xx (or the outbox file was written).

    `headers` go into the message itself (List-Unsubscribe, for instance)."""
    credentials = _credentials()
    if credentials is None:
        outbox = (os.environ.get("WISHLY_MAIL_OUTBOX") or "").strip()
        if outbox:
            return _write_outbox(outbox, to, email, kind)
        logger.info("account email not sent kind=%s user=%s: e-mail delivery is not configured", kind, user_id)
        return False
    key, sender = credentials
    try:
        import httpx

        response = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {key}", "Idempotency-Key": idempotency_key},
            json={
                "from": sender,
                "to": [to],
                "subject": email.subject,
                "html": email.html,
                "text": email.text,
                **({"headers": headers} if headers else {}),
            },
            timeout=10,
        )
    except Exception as exc:
        logger.info("account email failed kind=%s user=%s err=%s", kind, user_id, type(exc).__name__)
        return False
    if not 200 <= response.status_code < 300:
        logger.info(
            "account email failed kind=%s user=%s http=%s name=%s",
            kind,
            user_id,
            response.status_code,
            _error_name(response),
        )
        return False
    return True
