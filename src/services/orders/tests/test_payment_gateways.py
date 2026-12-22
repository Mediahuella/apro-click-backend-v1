"""Los intentos de pago fallidos no cuentan como medio de pago (#1204)."""
from __future__ import annotations

import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

SERVICE_ROOT = Path(__file__).resolve().parent.parent
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from services import order_service  # noqa: E402

WEBPAY = "Transbank Webpay"


def _tx(gateway: str, status: str) -> dict:
    return {"gateway": gateway, "status": status}


PEDIDO_1204 = [_tx(WEBPAY, "FAILURE")] * 3 + [_tx("manual", "PENDING"), _tx("manual", "SUCCESS")]


def test_webpay_fallido_y_transferencia():
    f = order_service.gateways_sin_fallidos
    assert f([WEBPAY, "manual"], PEDIDO_1204, ["Transferencia"]) == ["Bank Deposit"]
    assert f([WEBPAY, "manual"], PEDIDO_1204, []) == ["manual"]


def test_conserva_reintento_exitoso_y_pagos_mixtos():
    f = order_service.gateways_sin_fallidos
    txs = [_tx(WEBPAY, "FAILURE"), _tx(WEBPAY, "SUCCESS"), _tx("manual", "SUCCESS")]
    assert f([WEBPAY, "manual"], txs, []) == [WEBPAY, "manual"]


def test_conserva_si_no_hay_transacciones_o_fallaron_todas():
    f = order_service.gateways_sin_fallidos
    assert f([WEBPAY, "Otro"], [], []) == [WEBPAY, "Otro"]
    assert f([WEBPAY], [_tx(WEBPAY, "FAILURE")], []) == [WEBPAY]
    assert f([], [], ["transferencia"]) == []


def _preparar(monkeypatch, graphql):
    session = SimpleNamespace(scalar=lambda _q: "tok")
    monkeypatch.setattr(order_service, "get_session", lambda: nullcontext(session))
    monkeypatch.setattr(order_service, "graphql_call", graphql)


def test_webhook_consulta_transacciones(monkeypatch):
    def _graphql(shop, token, query, variables, timeout=None):
        assert variables == {"id": "gid://shopify/Order/1"}
        return {"order": {"tags": ["transferencia"], "transactions": PEDIDO_1204}}

    _preparar(monkeypatch, _graphql)
    order = {"id": 1, "payment_gateway_names": [WEBPAY, "manual"]}
    assert order_service._resolve_payment_gateways("t", order) == ["Bank Deposit"]


def test_un_solo_medio_no_consulta_y_error_no_bloquea(monkeypatch):
    llamadas = []

    def _graphql(*_a, **_k):
        llamadas.append(1)
        raise ValueError("caída")

    _preparar(monkeypatch, _graphql)
    f = order_service._resolve_payment_gateways
    assert f("t", {"id": 1, "payment_gateway_names": [WEBPAY]}) == [WEBPAY]
    assert not llamadas
    assert f("t", {"id": 1, "payment_gateway_names": [WEBPAY, "manual"]}) == [WEBPAY, "manual"]
    assert llamadas
