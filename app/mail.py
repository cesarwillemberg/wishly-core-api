"""The price-drop e-mail: subject, preview line, HTML and plain text.

One renderer covers a single item (after "atualizar preço") and the daily summary. Every value
that comes from a store or a person goes through `html.escape`, links included.
"""

from __future__ import annotations

import html
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from string import Template
from urllib.parse import urlsplit

from .email_templates import palette
from .price_alerts import PriceDrop, format_money

MAX_ITEMS = 10
SUBJECT_NAME_LIMIT = 60
_TEMPLATES = Path(__file__).resolve().parent / "email_templates"
# Keeps the body text out of the inbox preview after the preheader.
_PREHEADER_SPACER = "&#847;&zwnj;&nbsp;" * 40


@dataclass(frozen=True)
class DropNotice:
    """One drop as one person will read it."""

    drop: PriceDrop
    list_name: str
    image_src: str | None = None


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    preheader: str
    html: str
    text: str
    # The drops the e-mail shows; the ones past MAX_ITEMS only appear in the "e mais" line.
    shown: tuple[DropNotice, ...]


@cache
def _template(name: str) -> Template:
    return Template((_TEMPLATES / name).read_text(encoding="utf-8"))


def product_href(url: str | None) -> str | None:
    """Same rule as productHref in wishly-web/lib/domain.ts: http(s) only, not the `.invalid` placeholder."""
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or not host or host.endswith(".invalid"):
        return None
    return url.strip()


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _join(names: Sequence[str]) -> str:
    quoted = [f"“{name}”" for name in names]
    if len(quoted) == 1:
        return quoted[0]
    return ", ".join(quoted[:-1]) + " e " + quoted[-1]


def _ordered(notices: Sequence[DropNotice]) -> list[DropNotice]:
    unique: dict[str, DropNotice] = {}
    for notice in notices:
        unique[notice.drop.item_id] = notice
    return sorted(unique.values(), key=lambda notice: (-notice.drop.percent, notice.drop.name.lower()))


def _by_list(notices: Sequence[DropNotice]) -> list[tuple[str, str, list[DropNotice]]]:
    groups: dict[str, tuple[str, str, list[DropNotice]]] = {}
    for notice in notices:
        key = notice.drop.list_id
        if key not in groups:
            groups[key] = (key, notice.list_name, [])
        groups[key][2].append(notice)
    return list(groups.values())


def render_price_email(notices: Sequence[DropNotice], *, web_base: str) -> RenderedEmail:
    ordered = _ordered(notices)
    if not ordered:
        raise ValueError("render_price_email needs at least one drop")
    web = web_base.rstrip("/")
    shown = ordered[:MAX_ITEMS]
    hidden = len(ordered) - len(shown)
    groups = _by_list(shown)
    top = ordered[0].drop
    count = len(ordered)

    if count == 1:
        subject = (
            f"Baixou {top.percent_label}: {_short(top.name, SUBJECT_NAME_LIMIT)} "
            f"agora por {format_money(top.price, top.currency)}"
        )
        preheader = (
            f"Era {format_money(top.previous, top.currency)}, você economiza "
            f"{format_money(top.amount, top.currency)}. Lista {ordered[0].list_name}."
        )
        heading = "O preço caiu"
        intro = f"Um item da lista {_join([ordered[0].list_name])} ficou mais barato."
    else:
        subject = f"{count} itens baixaram de preço"
        preheader = (
            f"Maior queda: {_short(top.name, SUBJECT_NAME_LIMIT)} -{top.percent_label}, "
            f"agora por {format_money(top.price, top.currency)}."
        )
        heading = f"{count} itens baixaram de preço"
        intro = "Alguns itens das suas listas ficaram mais baratos."

    list_names = [name for _, name, _ in _by_list(ordered)]
    plural = len(list_names) > 1
    reason = (
        f"Você recebe este aviso porque pode editar {'as listas' if plural else 'a lista'} "
        f"{_join(list_names)} no Wishly."
    )
    settings_url = f"{web}/configuracoes"
    more_text = ""
    if hidden:
        more_text = f"E mais {hidden} {'itens baixaram' if hidden > 1 else 'item baixou'} de preço."

    colors = palette.light()
    fonts = {"display_font": palette.DISPLAY_FONT, "sans_font": palette.SANS_FONT}
    sections = []
    for list_id, list_name, items in groups:
        list_url = f"{web}/list/{list_id}"
        cards = "\n".join(_item_html(notice, list_url, colors, fonts) for notice in items)
        sections.append(
            _template("list.html").substitute(
                colors, **fonts, list_url=_e(list_url), list_name=_e(list_name), items=cards
            )
        )
    more_html = ""
    if hidden:
        more_html = (
            '<tr>\n<td class="w-pad" style="padding:8px 32px 0 32px;">\n'
            f'<p class="w-ink" style="margin:0;font-family:{palette.SANS_FONT};font-size:15px;line-height:1.5;'
            f'color:{colors["ink"]};">{_e(more_text)} '
            f'<a class="w-ink" href="{_e(web + "/")}" style="color:{colors["ink"]};text-decoration:underline;">'
            "Ver no Wishly</a></p>\n</td>\n</tr>"
        )
    document = _template("layout.html").substitute(
        colors,
        **fonts,
        title=_e(subject),
        fonts_url=_e(palette.FONTS_URL),
        dark_css=palette.dark_css(),
        preheader=_e(preheader),
        preheader_spacer=_PREHEADER_SPACER,
        home_url=_e(web + "/"),
        heading=_e(heading),
        intro=_e(intro),
        content="\n".join(sections),
        more=more_html,
        reason=_e(reason),
        label="Alerta de preço",
        footer=(
            f'<p class="w-muted" style="margin:8px 0 0 0;color:{colors["muted"]};">'
            "Para parar de receber estes e-mails, desligue os alertas de preço em "
            f'<a class="w-ink" href="{_e(settings_url)}" style="color:{colors["ink"]};text-decoration:underline;">'
            "Configurações</a>.</p>"
        ),
    )
    text = _text(heading, intro, groups, web, more_text, reason, settings_url)
    return RenderedEmail(subject=subject, preheader=preheader, html=document, text=text, shown=tuple(shown))


def _e(value: str) -> str:
    return html.escape(value, quote=True)


def _item_html(notice: DropNotice, list_url: str, colors: dict[str, str], fonts: dict[str, str]) -> str:
    drop = notice.drop
    href = product_href(drop.url)
    sans = fonts["sans_font"]
    photo = ""
    if notice.image_src:
        image = (
            f'<img src="{_e(notice.image_src)}" alt="{_e(drop.name)}" width="200" '
            'style="display:block;width:200px;max-width:100%;height:auto;border:0;'
            f'font-family:{sans};font-size:14px;color:{colors["muted"]};">'
        )
        linked = f'<a href="{_e(href or list_url)}" style="text-decoration:none;">{image}</a>'
        photo = (
            f'<tr>\n<td class="w-photo" align="center" bgcolor="{colors["surface"]}" '
            f'style="background-color:{colors["surface"]};border-radius:24px 24px 0 0;padding:20px;">'
            f"{linked}</td>\n</tr>"
        )
    store = ""
    if drop.store:
        store = (
            f'<p class="w-muted" style="margin:0 0 4px 0;font-family:{sans};font-size:14px;line-height:1.4;'
            f'color:{colors["muted"]};">{_e(drop.store)}</p>'
        )
    name = _e(drop.name)
    if href:
        name = f'<a class="w-ink" href="{_e(href)}" style="color:{colors["ink"]};text-decoration:none;">{name}</a>'
    lowest = ""
    if drop.lowest:
        lowest = (
            f'<td class="w-forest" style="padding-left:10px;font-family:{sans};font-size:13px;line-height:1.2;'
            f'font-weight:700;color:{colors["forest"]};">Menor preço já visto</td>'
        )
    store_button = ""
    if href:
        store_button = (
            '<td class="w-button-cell" style="padding:0;">\n'
            '<table role="presentation" cellpadding="0" cellspacing="0" border="0">\n<tr>\n'
            f'<td class="w-outline" bgcolor="{colors["cream"]}" style="background-color:{colors["cream"]};'
            f'border:1px solid {colors["control"]};border-radius:8px;">'
            f'<a class="w-outline-text" href="{_e(href)}" style="display:inline-block;padding:13px 18px;'
            f"font-family:{sans};font-size:16px;line-height:1;font-weight:600;color:{colors['ink']};"
            'text-decoration:none;border-radius:8px;">Ver na loja</a></td>\n'
            "</tr>\n</table>\n</td>"
        )
    return _template("item.html").substitute(
        colors,
        **fonts,
        photo=photo,
        store=store,
        name=name,
        percent=_e(f"−{drop.percent_label}"),
        lowest=lowest,
        old_price=_e(format_money(drop.previous, drop.currency)),
        new_price=_e(format_money(drop.price, drop.currency)),
        saving=_e(format_money(drop.amount, drop.currency)),
        list_url=_e(list_url),
        store_button=store_button,
    )


def _text(
    heading: str,
    intro: str,
    groups: list[tuple[str, str, list[DropNotice]]],
    web: str,
    more: str,
    reason: str,
    settings_url: str,
) -> str:
    lines = [heading, "", intro]
    for list_id, list_name, items in groups:
        lines += ["", f"Lista: {list_name}"]
        for notice in items:
            drop = notice.drop
            lines += ["", drop.name]
            if drop.store:
                lines.append(drop.store)
            lines.append(
                f"De {format_money(drop.previous, drop.currency)} por {format_money(drop.price, drop.currency)} "
                f"(-{drop.percent_label}, você economiza {format_money(drop.amount, drop.currency)})"
            )
            if drop.lowest:
                lines.append("Menor preço já visto.")
            lines.append(f"Abrir na lista: {web}/list/{list_id}")
            href = product_href(drop.url)
            if href:
                lines.append(f"Ver na loja: {href}")
    if more:
        lines += ["", f"{more} Ver no Wishly: {web}/"]
    lines += ["", "--", reason, f"Para parar de receber, desligue os alertas de preço em Configurações: {settings_url}"]
    return "\n".join(lines) + "\n"
