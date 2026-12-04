"""E-mails to secret Santa participants who chose to give an address.

Two kinds: the personal link right after the address is saved (`santa-link`), and the notice
that the draw is out (`santa-drawn`). Neither ever names who someone drew: the result is only
shown on the site, to the holder of the personal token. Both say when the group will be deleted.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .account_mail import AccountEmail, button, greeting, paragraph, render_email, small
from .email_templates import palette
from .rows import SantaGroup
from .santa_rules import DAYS_AFTER_EVENT, DAYS_WITHOUT_EVENT

# Brazil has no daylight saving time since 2019, so Brasília time is a fixed UTC-3.
_BRASILIA = timezone(timedelta(hours=-3))
_MONTHS = (
    "janeiro",
    "fevereiro",
    "março",
    "abril",
    "maio",
    "junho",
    "julho",
    "agosto",
    "setembro",
    "outubro",
    "novembro",
    "dezembro",
)


def _local(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(_BRASILIA)


def long_date(value: str) -> str:
    moment = _local(value)
    return f"{moment.day} de {_MONTHS[moment.month - 1]} de {moment.year}"


def event_line(group: SantaGroup) -> str | None:
    if not group["event_at"]:
        return None
    moment = _local(group["event_at"])
    return f"{long_date(group['event_at'])}, às {moment:%H:%M} (horário de Brasília)"


def _money(cents: int) -> str:
    whole, part = divmod(cents, 100)
    return f"R$ {whole:,}".replace(",", ".") + f",{part:02d}"


def budget_line(group: SantaGroup) -> str | None:
    low, high = group["budget_min_cents"], group["budget_max_cents"]
    if low is not None and high is not None:
        return f"{_money(low)} a {_money(high)}"
    if high is not None:
        return f"até {_money(high)}"
    if low is not None:
        return f"a partir de {_money(low)}"
    return None


def delete_notice(group: SantaGroup) -> str:
    reason = (
        f"{DAYS_AFTER_EVENT} dias depois do evento"
        if group["event_at"]
        else f"{DAYS_WITHOUT_EVENT} dias depois da criação"
    )
    return (
        f"Este grupo e os dados de todos os participantes serão apagados em "
        f"{long_date(group['delete_after'])} ({reason})."
    )


def _details(group: SantaGroup) -> list[str]:
    lines = []
    if event := event_line(group):
        lines.append(f"Data: {event}")
    if budget := budget_line(group):
        lines.append(f"Valor do presente: {budget}")
    return lines


def personal_link_email(group: SantaGroup, *, name: str, link: str, web: str) -> AccountEmail:
    colors = palette.light()
    details = _details(group)
    body = (
        paragraph("Use este link para voltar ao grupo em qualquer aparelho:", colors)
        + button("Abrir meu amigo secreto", link, colors)
        + small("Não encaminhe este e-mail: quem abrir o link entra como você.", colors)
        + "".join(paragraph(line, colors) for line in details)
        + small(delete_notice(group), colors)
    )
    return render_email(
        subject=f"Seu link do amigo secreto {group['name']}",
        preheader="Guarde este link para ver quem você tirou em qualquer aparelho.",
        heading=f"Amigo secreto {group['name']}",
        intro=f"{greeting(name)} Você está no amigo secreto {group['name']}.",
        body=body,
        safety="Você recebeu este e-mail porque pediu o seu link no Wishly. Se não foi você, ignore.",
        web=web,
        label="Amigo secreto",
        text_lines=[
            f"Seu link pessoal: {link}",
            "Não encaminhe este e-mail: quem abrir o link entra como você.",
            *details,
            delete_notice(group),
        ],
    )


def drawn_email(group: SantaGroup, *, name: str, link: str, web: str) -> AccountEmail:
    colors = palette.light()
    details = _details(group)
    how = (
        "Abra o grupo no aparelho em que você escolheu o seu nome, ou use o link pessoal que enviamos antes por e-mail."
    )
    body = (
        paragraph("O sorteio saiu. Só você vê quem tirou.", colors, strong=True)
        + button("Ver quem eu tirei", link, colors)
        + small(how, colors)
        + "".join(paragraph(line, colors) for line in details)
        + small(delete_notice(group), colors)
    )
    return render_email(
        subject=f"O sorteio do {group['name']} saiu",
        preheader="Abra o grupo para ver quem você tirou.",
        heading=f"O sorteio do {group['name']} saiu",
        intro=f"{greeting(name)} Já dá para ver quem você tirou no amigo secreto.",
        body=body,
        safety="Você recebeu este e-mail porque pediu avisos deste amigo secreto no Wishly.",
        web=web,
        label="Amigo secreto",
        text_lines=[f"Ver quem você tirou: {link}", how, *details, delete_notice(group)],
    )
