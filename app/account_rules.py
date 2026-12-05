"""Validation for the sign-up and profile fields.

Every rule raises `HTTPException(400)` with a pt-BR message the web shows as it is. The web repeats
the same rules in `lib/cpf.ts`, `lib/signup.ts` and `lib/password-policy.ts` for early feedback;
this module is the one that decides.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timezone

from fastapi import HTTPException

# Versions of the legal texts the person accepts. They live in wishly-web/lib/legal.ts too and must
# change together: the sign-up is refused when the web sends an older one.
TERMS_VERSION = "2026-12-05"
PRIVACY_VERSION = "2026-12-05"
# Versions still accepted while the web deploy that shows the new texts goes out after the API.
# The account stores the version it was shown. Empty this once both deploys are done.
PREVIOUS_TERMS_VERSIONS = frozenset({"2026-12-04"})
PREVIOUS_PRIVACY_VERSIONS = frozenset({"2026-12-04"})


def accepted_versions(terms: str | None, privacy: str | None) -> tuple[str, str] | None:
    """The (terms, privacy) versions a sign-up accepted, when both are current or still accepted."""
    terms_ok = terms == TERMS_VERSION or terms in PREVIOUS_TERMS_VERSIONS
    privacy_ok = privacy == PRIVACY_VERSION or privacy in PREVIOUS_PRIVACY_VERSIONS
    if not (terms_ok and privacy_ok) or terms is None or privacy is None:
        return None
    return terms, privacy


MIN_AGE = 13
MIN_BIRTH_YEAR = 1900
NEW_PASSWORD_MIN = 12
PASSWORD_MAX = 200
GENDERS = ("masculino", "feminino", "outro")
BR_STATES = (
    "AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA",
    "PB", "PR", "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO",
)  # fmt: skip

# The most used passwords in Brazil and worldwide, compared after lower-casing. The web adds
# zxcvbn on top; this list is what the API refuses on its own.
COMMON_PASSWORDS = frozenset(
    """
    1234567890 123456789a 12345678910 0123456789 1q2w3e4r5t 1qaz2wsx3e qwertyuiop asdfghjkl
    zxcvbnm123 qwerty1234 qwerty12345 qwe123qwe senha12345 senha123456 senhasenha senha@123
    senha1234 minhasenha minhasenha1 minhasenha123 brasil2020 brasil2021 brasil2022 brasil2023
    brasil2024 brasil2025 brasil2026 brasil1234 brasileiro flamengo10 flamengo123 corinthians
    corinthians1 palmeiras1 saopaulo10 santos1234 gremio1234 inter123456 cruzeiro10 vasco12345
    password12 password123 password1234 passw0rd123 p@ssw0rd123 p@ssword12 iloveyou12 iloveyou123
    letmein123 welcome123 welcome1234 admin12345 administrator abc1234567 abcd123456 abcdefg123
    wishly1234 wishly12345 wishlywishly mudar12345 mudar@123 trocar12345 teste12345 teste@12345
    """.split()
)


def _bad(message: str) -> HTTPException:
    return HTTPException(400, message)


def _squash(value: str | None) -> str:
    return " ".join((value or "").split())


def _has_control(value: str) -> bool:
    return any(unicodedata.category(char).startswith("C") for char in value)


def clean_text(value: str | None, label: str, *, maximum: int, required: bool = True) -> str | None:
    text = _squash(value)
    if not text:
        if required:
            raise _bad(f"Informe {label}.")
        return None
    if len(text) > maximum:
        raise _bad(f"{label[0].upper()}{label[1:]} pode ter no máximo {maximum} caracteres.")
    if _has_control(text):
        raise _bad(f"{label[0].upper()}{label[1:]} tem caracteres inválidos.")
    return text


def clean_full_name(value: str | None) -> str:
    name = clean_text(value, "seu nome completo", maximum=120)
    assert name is not None
    if len(name.split(" ")) < 2 or any(len(part) < 2 for part in name.split(" ")[:2]):
        raise _bad("Informe nome e sobrenome.")
    return name


def clean_display_name(value: str | None) -> str | None:
    return clean_text(value, "o nome", maximum=80, required=False)


def first_name(full_name: str) -> str:
    return full_name.split(" ", 1)[0][:80]


def digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def clean_cpf(value: str | None) -> str:
    cpf = digits(value)
    if len(cpf) != 11 or cpf == cpf[0] * 11:
        raise _bad("Informe um CPF válido.")
    for size in (9, 10):
        total = sum(int(cpf[index]) * (size + 1 - index) for index in range(size))
        check = (total * 10) % 11 % 10
        if check != int(cpf[size]):
            raise _bad("Informe um CPF válido.")
    return cpf


def _age(born: date, today: date) -> int:
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def clean_birth_date(value: str | None, *, today: date | None = None) -> str:
    try:
        born = datetime.strptime((value or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        raise _bad("Informe a data de nascimento no formato dia/mês/ano.") from None
    now = today or datetime.now(timezone.utc).date()
    if born.year < MIN_BIRTH_YEAR or born > now:
        raise _bad("Informe uma data de nascimento válida.")
    if _age(born, now) < MIN_AGE:
        raise _bad(f"É preciso ter pelo menos {MIN_AGE} anos para criar uma conta.")
    return born.isoformat()


def clean_gender(value: str | None) -> str:
    gender = (value or "").strip().lower()
    if gender not in GENDERS:
        raise _bad("Escolha uma opção de gênero.")
    return gender


def clean_country(value: str | None) -> str:
    country = (value or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", country):
        raise _bad("Escolha o país.")
    return country


def clean_postal_code(value: str | None, country: str) -> str:
    if country == "BR":
        code = digits(value)
        if len(code) != 8:
            raise _bad("Informe um CEP com 8 números.")
        return f"{code[:5]}-{code[5:]}"
    code = clean_text(value, "o código postal", maximum=20)
    assert code is not None
    return code.upper()


def clean_state(value: str | None, country: str) -> str:
    if country == "BR":
        state = (value or "").strip().upper()
        if state not in BR_STATES:
            raise _bad("Escolha o estado.")
        return state
    state = clean_text(value, "o estado ou a região", maximum=80)
    assert state is not None
    return state


def clean_address(data: dict[str, str | None]) -> dict[str, str | None]:
    country = clean_country(data.get("country"))
    city = clean_text(data.get("city"), "a cidade", maximum=100)
    street = clean_text(data.get("street"), "a rua", maximum=160)
    number = clean_text(data.get("number"), "o número", maximum=20)
    district = clean_text(data.get("district"), "o bairro", maximum=100, required=country == "BR")
    return {
        "country": country,
        "postal_code": clean_postal_code(data.get("postal_code"), country),
        "state": clean_state(data.get("state"), country),
        "city": city,
        "district": district,
        "street": street,
        "number": number,
        "complement": clean_text(data.get("complement"), "o complemento", maximum=80, required=False),
    }


def new_password_error(password: str | None, *, email: str = "") -> str | None:
    """Why a new password is refused, or None. Logins keep accepting older, weaker passwords."""
    value = password or ""
    if len(value) > PASSWORD_MAX:
        return "A senha é longa demais."
    if len(value) < NEW_PASSWORD_MIN:
        return f"A senha precisa ter pelo menos {NEW_PASSWORD_MIN} caracteres."
    if not re.search(r"[A-Za-zÀ-ÿ]", value) or not re.search(r"\d", value):
        return "Use letras e números na senha."
    # Anything that is not a letter or a digit counts, spaces included. Keep in step with the web.
    if not re.search(r"[^A-Za-zÀ-ÿ0-9]", value):
        return "Use pelo menos um caractere especial, como ! @ # $."
    lowered = value.lower()
    if lowered in COMMON_PASSWORDS or len(set(lowered)) < 4:
        return "Essa senha é muito comum. Escolha outra."
    local = email.split("@", 1)[0].lower()
    if len(local) >= 4 and local in lowered:
        return "A senha não pode conter o seu e-mail."
    return None


def clean_new_password(password: str | None, *, email: str = "") -> str:
    problem = new_password_error(password, email=email)
    if problem:
        raise _bad(problem)
    assert password is not None
    return password
