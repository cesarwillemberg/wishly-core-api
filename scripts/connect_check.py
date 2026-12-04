"""Feasibility check for the Pix "vaquinha" (Task 14): can this Stripe account run Connect in Brazil?

Runs only against a test key (`sk_test_...` in STRIPE_SECRET_KEY) and writes nothing to the Wishly
database. Three steps, run one after the other:

    python scripts/connect_check.py account
        Shows the platform account's country and whether Connect answers. Then creates an Express
        connected account in Brazil (an individual) and prints the onboarding link. Open it and fill
        the form with Stripe's test data (https://docs.stripe.com/connect/testing).

    python scripts/connect_check.py charge acct_...
        Once that account can take charges, creates a R$ 50,00 Checkout session by Pix (and card)
        that pays the connected account and keeps R$ 2,88 (5.77%) for Wishly
        (`transfer_data.destination` + `application_fee_amount`). Prints the page to pay; in test
        mode "Simular digitalização" pays the Pix.

    python scripts/connect_check.py verify cs_test_...
        After paying, reads the payment: the transfer to the connected account, the application fee
        that came back, and the fee Stripe kept for the Pix. Copy the output into the API README.

If `account` or `charge` fails with an error about the country, Connect or Pix, the vaquinha cannot
run on Stripe from Brazil and is planned again with Mercado Pago or Asaas split payments.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import billing  # noqa: E402

AMOUNT_CENTS = 5000
FEE_BPS = 577  # 5.52% (4% net after 27.5% tax) + 0.25% Connect, before the Pix fee.
RETURN = "https://wishly-web-sigma.vercel.app/configuracoes"


def _require_test_key() -> None:
    key = billing.secret_key()
    if not key.startswith("sk_test_"):
        sys.exit("Use uma chave de teste (sk_test_...) em STRIPE_SECRET_KEY. Nada foi enviado.")


def _show(label: str, value: Any) -> None:
    print(f"{label}: {value}")


def _fail(step: str, exc: billing.StripeError) -> None:
    print(f"FALHOU em {step}: HTTP {exc.status} code={exc.code} message={exc}")
    print("Se a mensagem fala de país, Connect ou Pix, a vaquinha não roda na Stripe a partir do Brasil.")
    sys.exit(1)


def check_account() -> None:
    try:
        platform = billing.request("GET", "/account")
    except billing.StripeError as exc:
        _fail("ler a conta da plataforma", exc)
        return
    _show("Conta da plataforma", platform.get("id"))
    _show("País", platform.get("country"))
    _show("Moeda padrão", platform.get("default_currency"))
    try:
        connected = billing.request(
            "POST",
            "/accounts",
            {
                "type": "express",
                "country": "BR",
                "business_type": "individual",
                "capabilities": {"card_payments": {"requested": True}, "transfers": {"requested": True}},
                "metadata": {"purpose": "wishly-connect-check"},
            },
        )
    except billing.StripeError as exc:
        _fail("criar a conta conectada (Express, BR)", exc)
        return
    account_id = connected.get("id")
    _show("Conta conectada criada", account_id)
    try:
        link = billing.request(
            "POST",
            "/account_links",
            {"account": account_id, "refresh_url": RETURN, "return_url": RETURN, "type": "account_onboarding"},
        )
    except billing.StripeError as exc:
        _fail("gerar o link de cadastro", exc)
        return
    _show("Abra e preencha com os dados de teste", link.get("url"))
    print(f"Depois: python scripts/connect_check.py charge {account_id}")


def check_charge(account_id: str) -> None:
    try:
        account = billing.request("GET", f"/accounts/{account_id}")
    except billing.StripeError as exc:
        _fail("ler a conta conectada", exc)
        return
    _show("charges_enabled", account.get("charges_enabled"))
    _show("payouts_enabled", account.get("payouts_enabled"))
    _show("capabilities", account.get("capabilities"))
    fee = AMOUNT_CENTS * FEE_BPS // 10_000
    try:
        session = billing.request(
            "POST",
            "/checkout/sessions",
            {
                "mode": "payment",
                "line_items": [
                    {
                        "quantity": 1,
                        "price_data": {
                            "currency": "brl",
                            "unit_amount": AMOUNT_CENTS,
                            "product_data": {"name": "Teste de vaquinha do Wishly"},
                        },
                    }
                ],
                "payment_method_types": ["pix", "card"],
                "payment_intent_data": {
                    "application_fee_amount": fee,
                    "transfer_data": {"destination": account_id},
                    "metadata": {"purpose": "wishly-connect-check"},
                },
                "success_url": f"{RETURN}?session_id={{CHECKOUT_SESSION_ID}}",
                "cancel_url": RETURN,
            },
        )
    except billing.StripeError as exc:
        _fail("criar o Checkout com Pix e repasse", exc)
        return
    _show("Taxa do Wishly (centavos)", fee)
    _show("Pague (Pix: 'Simular digitalização')", session.get("url"))
    print(f"Depois: python scripts/connect_check.py verify {session.get('id')}")


def check_verify(session_id: str) -> None:
    try:
        session = billing.request(
            "GET",
            f"/checkout/sessions/{session_id}",
            {"expand": ["payment_intent.latest_charge.balance_transaction", "payment_intent.latest_charge.transfer"]},
        )
    except billing.StripeError as exc:
        _fail("ler o pagamento", exc)
        return
    _show("payment_status", session.get("payment_status"))
    intent = _obj(session.get("payment_intent"))
    charge = _obj(intent.get("latest_charge"))
    _show("Forma de pagamento", _obj(charge.get("payment_method_details")).get("type"))
    _show("application_fee_amount", intent.get("application_fee_amount"))
    transfer = _obj(charge.get("transfer"))
    _show("Repasse", transfer.get("id"))
    _show("Destino do repasse", transfer.get("destination"))
    balance = _obj(charge.get("balance_transaction"))
    fee = balance.get("fee")
    _show("Taxa da Stripe (centavos)", fee)
    _show("Detalhe da taxa", balance.get("fee_details"))
    amount = charge.get("amount")
    if isinstance(amount, int) and isinstance(fee, int) and amount:
        _show("Taxa da Stripe (%)", round(fee / amount * 100, 2))


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=["account", "charge", "verify"])
    parser.add_argument("target", nargs="?", help="acct_... para charge, cs_test_... para verify")
    args = parser.parse_args()
    _require_test_key()
    if args.step == "account":
        check_account()
    elif not args.target:
        sys.exit("Informe o id da conta (charge) ou da sessão (verify).")
    elif args.step == "charge":
        check_charge(args.target)
    else:
        check_verify(args.target)


if __name__ == "__main__":
    main()
