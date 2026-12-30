"""Pagos del pedido para el detalle del panel (``GET /orders/{id}/payments``)."""
from __future__ import annotations

import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVICE_ROOT = Path(__file__).resolve().parent.parent
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from services import order_service  # noqa: E402
from utils import cognito_order_access  # noqa: E402


def _tx(kind: str, status: str, gateway: str = "Venti", monto: str = "1399440.0") -> dict:
    return {
        "id": f"{kind}-{status}", "kind": kind, "status": status, "gateway": gateway,
        "paymentId": "rBpp", "authorizationCode": None, "createdAt": "2026-12-24T13:56:47Z",
        "amountSet": {"shopMoney": {"amount": monto, "currencyCode": "CLP"}},
    }


@pytest.fixture()
def preparar(monkeypatch):
    def _f(txs, *, puede_ver=True, token="tok"):
        row = SimpleNamespace(shop_domain="t", shopify_order_id="1")
        session = SimpleNamespace(scalar=lambda _q: token)
        llamadas = []
        monkeypatch.setattr(order_service, "get_session", lambda: nullcontext(session))
        monkeypatch.setattr(cognito_order_access, "get_order_by_id", lambda s, i: row)
        monkeypatch.setattr(cognito_order_access, "can_read_order", lambda u, r: puede_ver)

        def _graphql(shop, tok, query, variables, timeout=None):
            llamadas.append(variables)
            return {"order": {"transactions": txs}}

        monkeypatch.setattr(order_service, "graphql_call", _graphql)
        return llamadas

    return _f


def test_solo_pagos_y_reembolsos_exitosos(preparar):
    llamadas = preparar([
        _tx("SALE", "FAILURE", "Transbank Webpay"), _tx("SALE", "PENDING"),
        _tx("AUTHORIZATION", "SUCCESS"), _tx("SALE", "SUCCESS"), _tx("REFUND", "SUCCESS"),
    ])
    pagos = order_service.get_order_payments_for_user({}, "x")
    assert llamadas == [{"id": "gid://shopify/Order/1"}]
    assert [p["kind"] for p in pagos] == ["SALE", "REFUND"]
    assert pagos[0] == {
        "id": "SALE-SUCCESS", "kind": "SALE", "gateway": "Venti", "amount": "1399440.0",
        "currency": "CLP", "payment_id": "rBpp", "authorization_code": None,
        "created_at": "2026-12-24T13:56:47Z",
    }


def test_pedido_ajeno_no_consulta_shopify(preparar):
    llamadas = preparar([_tx("SALE", "SUCCESS")], puede_ver=False)
    assert order_service.get_order_payments_for_user({}, "x") is None
    assert llamadas == []


def test_sin_token_es_error_y_no_lista_vacia(preparar):
    preparar([], token=None)
    with pytest.raises(RuntimeError):
        order_service.get_order_payments_for_user({}, "x")
