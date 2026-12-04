"""The Connect feasibility script (scripts/connect_check.py) against a fake Stripe."""

import importlib.util
import sys
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest

from app import billing

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "connect_check.py"


def _load():
    spec = importlib.util.spec_from_file_location("connect_check", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def fake(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        calls.append((request.method, path, dict(parse_qsl(request.content.decode())) if request.content else {}))
        answers = {
            "/account": {"id": "acct_platform", "country": "BR", "default_currency": "brl"},
            "/accounts": {"id": "acct_123"},
            "/account_links": {"url": "https://connect.stripe.com/setup/e/acct_123"},
            "/accounts/acct_123": {"charges_enabled": True, "payouts_enabled": True, "capabilities": {}},
            "/checkout/sessions": {"id": "cs_test_1", "url": "https://checkout.stripe.com/c/pay/cs_test_1"},
            "/checkout/sessions/cs_test_1": {
                "payment_status": "paid",
                "payment_intent": {
                    "application_fee_amount": 288,
                    "latest_charge": {
                        "amount": 5000,
                        "payment_method_details": {"type": "pix"},
                        "transfer": {"id": "tr_1", "destination": "acct_123"},
                        "balance_transaction": {"fee": 60, "fee_details": []},
                    },
                },
            },
        }
        return httpx.Response(200, json=answers.get(path, {}))

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")
    monkeypatch.setattr(billing, "transport", httpx.MockTransport(handler))
    return calls


def test_a_live_key_is_refused(monkeypatch):
    module = _load()
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_real")
    monkeypatch.setattr(sys, "argv", ["connect_check.py", "account"])
    with pytest.raises(SystemExit):
        module.main()


def test_the_three_steps_ask_stripe_the_right_things(fake, capsys):
    module = _load()
    module.check_account()
    created = next(body for method, path, body in fake if path == "/accounts")
    assert created["type"] == "express" and created["country"] == "BR"
    assert created["capabilities[transfers][requested]"] == "true"

    module.check_charge("acct_123")
    session = next(body for method, path, body in fake if method == "POST" and path == "/checkout/sessions")
    assert session["payment_intent_data[transfer_data][destination]"] == "acct_123"
    assert session["payment_intent_data[application_fee_amount]"] == "288"
    assert session["payment_method_types[0]"] == "pix"

    module.check_verify("cs_test_1")
    out = capsys.readouterr().out
    assert "Destino do repasse: acct_123" in out
    assert "Taxa da Stripe (%): 1.2" in out
