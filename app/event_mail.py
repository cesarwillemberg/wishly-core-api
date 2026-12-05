"""The daily summary e-mail of a custom event: who answered and who left a message since the last one.

Same layout as the account e-mails. Names and messages come from guests, so everything goes through
`account_mail`'s helpers, which escape it.
"""

from __future__ import annotations

from collections.abc import Sequence

from app.account_mail import AccountEmail, button, greeting, paragraph, render_email, small
from app.email_templates import palette
from app.rows import EventGuest, EventPage

ANSWERS = {"going": "Vou", "maybe": "Talvez", "not_going": "Não vou"}
MAX_SHOWN = 20
MAX_MESSAGE_IN_MAIL = 200


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_MESSAGE_IN_MAIL else text[: MAX_MESSAGE_IN_MAIL - 1].rstrip() + "…"


def guest_line(guest: EventGuest) -> str:
    line = f"{guest['name']}: {ANSWERS[guest['answer']]}"
    if guest["message"]:
        line += f" · “{_short(guest['message'])}”"
    return line


def digest_email(page: EventPage, news: Sequence[EventGuest], *, name: str | None, web: str) -> AccountEmail:
    colors = palette.light()
    url = f"{web}/eventos/{page['id']}"
    count = len(news)
    who = "1 pessoa respondeu" if count == 1 else f"{count} pessoas responderam"
    lines = [guest_line(guest) for guest in news[:MAX_SHOWN]]
    more = count - len(lines)
    body = "".join(paragraph(line, colors) for line in lines)
    if more > 0:
        body += small(f"E mais {more} no painel do evento.", colors)
    body += button("Abrir o evento", url, colors)
    return render_email(
        subject=f"Novidades em {page['title']}",
        preheader=f"{who} desde o último resumo.",
        heading="Novidades no seu evento",
        intro=f"{greeting(name)} {who} em {page['title']} desde o último resumo.",
        body=body,
        safety=(
            "Você recebe este resumo no máximo uma vez por dia, quando alguém responde. Para parar, desligue "
            "“Receber resumo diário por e-mail” no evento."
        ),
        web=web,
        label="Eventos",
        text_lines=[*lines, *([f"E mais {more} no painel do evento."] if more > 0 else []), f"Abrir o evento: {url}"],
    )
