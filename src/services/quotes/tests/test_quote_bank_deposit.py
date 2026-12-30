"""Pedido creado desde una cotización: nace con «Bank Deposit», no «manual» (#1215)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services import draft_order_service as svc

GATEWAY = "gid://shopify/PaymentGateway/abc"


def _completar(monkeypatch, *, empresas="100", empresa="100", falla=None, ya_pedido=False, medio=None):
    llamadas = []

    def _graphql(shop, token, query, variables):
        if "linkPagoCotizacion" in query:
            return {"draftOrder": {"order": {"id": "o-previo"} if ya_pedido else None}}
        llamadas.append(variables)
        if falla and "paymentGatewayId" in variables:
            if isinstance(falla, Exception):
                raise falla
            return {"draftOrderComplete": {"userErrors": [{"message": falla}]}}
        return {"draftOrderComplete": {"draftOrder": {"order": {"id": "o1"}}, "userErrors": []}}

    monkeypatch.setenv("BANK_DEPOSIT_GATEWAY_ID", GATEWAY)
    monkeypatch.setenv("BANK_DEPOSIT_GATEWAY_COMPANIES", empresas)
    monkeypatch.setattr(svc, "graphql_call", _graphql)
    monkeypatch.setattr(svc, "resolve_store_token", lambda s, d: ("t", "tok"))
    monkeypatch.setattr(svc, "_poner_atributos_facturacion", lambda *a: None)
    monkeypatch.setattr(svc, "_poner_direcciones", lambda *a: None)
    quote = SimpleNamespace(
        id="q", shop_domain="t", draft_order_gid="d1", order_gid=None,
        shopify_company_id=empresa, payment_method=medio,
    )
    svc.complete_quote(None, quote)
    return [v.get("paymentGatewayId") for v in llamadas], quote.order_gid, llamadas


@pytest.mark.parametrize(
    "empresas, empresa, esperado",
    [
        ("100", "100", GATEWAY),
        ("100", "gid://shopify/Company/100", GATEWAY),
        ("*", "200", GATEWAY),
        ("100", "200", None),
        ("", "100", None),
    ],
)
def test_medio_de_pago_segun_empresa(monkeypatch, empresas, empresa, esperado):
    gateways, order, llamadas = _completar(monkeypatch, empresas=empresas, empresa=empresa)
    assert (gateways, order) == ([esperado], "o1")
    assert llamadas[0]["paymentPending"] is True


@pytest.mark.parametrize("falla", ["Invalid payment gateway", ValueError("Shopify: x")])
def test_si_shopify_rechaza_el_medio_crea_el_pedido_igual(monkeypatch, falla):
    gateways, order, _ = _completar(monkeypatch, falla=falla)
    assert (gateways, order) == ([GATEWAY, None], "o1")


def test_no_completa_dos_veces_si_el_pedido_ya_existe(monkeypatch):
    gateways, order, _ = _completar(monkeypatch, falla=ValueError("timeout"), ya_pedido=True)
    assert (gateways, order) == ([GATEWAY], "o-previo")


def test_pago_con_credito_no_nace_como_transferencia(monkeypatch):
    gateways, order, _ = _completar(monkeypatch, medio="credito")
    assert (gateways, order) == ([None], "o1")
