"""Wishly colors for e-mail, light and dark.

Copied from the tokens in wishly-web/app/globals.css (`:root` and `.dark`), which come from
wishly-mobile/lib/theme/tokens.dart. Change a color there and here together.

Light colors go into inline styles, the only ones every mail program honors. Dark colors go into
`@media (prefers-color-scheme: dark)` (Apple Mail, iOS Mail, Outlook for Mac and phones) and into
Outlook.com's `[data-ogsc]`/`[data-ogsb]` selectors. Gmail ignores both and inverts colors itself.
"""

from __future__ import annotations

# token: (light, dark)
PALETTE: dict[str, tuple[str, str]] = {
    "paper": ("#f3eee6", "#141414"),
    "cream": ("#fffcf8", "#1c1c1c"),
    "surface": ("#ffffff", "#262626"),
    "ink": ("#241c17", "#f0f0f0"),
    "muted": ("#6e6258", "#b0b0b0"),
    "line": ("#e4dcd0", "#3d3d3d"),
    "control": ("#8a7f74", "#7d7d7d"),
    "forest": ("#1e5c45", "#8fcbb2"),
    "accent": ("#ab1638", "#fd959b"),
    "on_accent": ("#ffffff", "#141414"),
    "chip": ("#f4d6db", "#4a2830"),
    "brand": ("#241c17", "#1c1c1c"),
    # Fixed in both themes, like --color-brand-cream and --color-on-ink in globals.css.
    "brand_cream": ("#fffcf8", "#fffcf8"),
    "on_ink": ("#d7cdc2", "#d7cdc2"),
}

# CSS class used in the templates: the properties it sets and the token for each.
DARK_RULES: dict[str, tuple[tuple[str, str], ...]] = {
    "w-bg": (("background-color", "paper"),),
    "w-card": (("background-color", "cream"),),
    "w-photo": (("background-color", "surface"),),
    "w-brand": (("background-color", "brand"),),
    "w-ink": (("color", "ink"),),
    "w-muted": (("color", "muted"),),
    "w-line": (("border-color", "line"),),
    "w-forest": (("color", "forest"),),
    "w-chip": (("background-color", "chip"), ("color", "accent")),
    "w-button": (("background-color", "accent"),),
    "w-button-text": (("color", "on_accent"),),
    "w-outline": (("background-color", "cream"), ("border-color", "control")),
    "w-outline-text": (("color", "ink"),),
}

DISPLAY_FONT = "'Fraunces', Georgia, 'Times New Roman', serif"
SANS_FONT = "'Outfit', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif"
FONTS_URL = (
    "https://fonts.googleapis.com/css2?family=Fraunces:ital,opsz,wght@0,9..144,600;1,9..144,600"
    "&family=Outfit:wght@400;600;700&display=swap"
)


def light() -> dict[str, str]:
    return {token: colors[0] for token, colors in PALETTE.items()}


def dark_css() -> str:
    """The dark theme as CSS, built from PALETTE so no color is written twice."""
    blocks = []
    for selector in ("", "[data-ogsc] ", "[data-ogsb] "):
        rules = []
        for css_class, properties in DARK_RULES.items():
            body = " ".join(f"{prop}: {PALETTE[token][1]} !important;" for prop, token in properties)
            rules.append(f"  {selector}.{css_class} {{ {body} }}")
        blocks.append("\n".join(rules))
    media = "\n".join(f"  {line}" for line in blocks[0].splitlines())
    return f"@media (prefers-color-scheme: dark) {{\n{media}\n}}\n" + "\n".join(blocks[1:])
