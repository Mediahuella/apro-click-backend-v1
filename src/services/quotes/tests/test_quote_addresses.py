"""Pedido creado desde una cotización: lleva las direcciones de la sucursal (#1204)."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

SERVICE_ROOT = Path(__file__).resolve().parent.parent
for _p in (SERVICE_ROOT, SERVICE_ROOT / "shared"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from services import draft_order_service  # noqa: E402

GID = "gid://shopify/DraftOrder/7"
DESPACHO = {
    "firstName": "Ana", "lastName": "Pérez", "companyName": "ACME", "address1": "Calle 1",
    "address2": None, "city": "Quillota", "zoneCode": "VS", "zip": "2260000",
    "countryCode": "CL", "phone": "+56911111111",
}
FACTURACION = {**DESPACHO, "address1": "Calle 2"}


def _completar(monkeypatch, draft, errores=()):
    """Completa la cotización y devuelve ``(inputs de direcciones, order_gid)``."""
    inputs = []

    def _graphql(shop, token, query, variables):
        if "direccionesDraft" in query:
            if isinstance(draft, Exception):
                raise draft
            return {"draftOrder": draft}
        if "draftOrderUpdate" in query:
            inputs.append(variables["input"])
            return {"draftOrderUpdate": {"userErrors": list(errores)}}
        assert "draftOrderComplete" in query
        return {"draftOrderComplete": {"draftOrder": {"order": {"id": "o1"}}, "userErrors": []}}

    monkeypatch.setattr(draft_order_service, "graphql_call", _graphql)
    monkeypatch.setattr(draft_order_service, "resolve_store_token", lambda s, d: ("t", "tok"))
    monkeypatch.setattr(draft_order_service, "_poner_atributos_facturacion", lambda *a: None)
    quote = SimpleNamespace(id="q", shop_domain="t", draft_order_gid=GID, order_gid=None)
    draft_order_service.complete_quote(None, quote)
    return inputs, quote.order_gid


def _draft(ship=None, bill=None, despacho=DESPACHO, facturacion=FACTURACION):
    return {
        "shippingAddress": ship, "billingAddress": bill,
        "purchasingEntity": {
            "location": {"shippingAddress": despacho, "billingAddress": facturacion}
        },
    }


def test_copia_ambas_direcciones(monkeypatch):
    inputs, order = _completar(monkeypatch, _draft())
    esperado = {
        "firstName": "Ana", "lastName": "Pérez", "company": "ACME", "address1": "Calle 1",
        "city": "Quillota", "provinceCode": "VS", "zip": "2260000", "countryCode": "CL",
        "phone": "+56911111111",
    }
    assert inputs == [
        {"shippingAddress": esperado, "billingAddress": {**esperado, "address1": "Calle 2"}}
    ]
    assert order == "o1"


def test_no_pisa_y_usa_la_otra_si_falta_una(monkeypatch):
    inputs, _ = _completar(monkeypatch, _draft(ship={"address1": "Otra"}, facturacion=None))
    assert list(inputs[0]) == ["billingAddress"]
    assert inputs[0]["billingAddress"]["address1"] == "Calle 1"
    completas = _draft(ship={"address1": "A"}, bill={"address1": "B"})
    assert _completar(monkeypatch, completas)[0] == []


def test_sin_sucursal_o_con_error_igual_crea_el_pedido(monkeypatch):
    assert _completar(monkeypatch, _draft(despacho=None, facturacion=None)) == ([], "o1")
    assert _completar(monkeypatch, ValueError("caída")) == ([], "o1")
    _, order = _completar(monkeypatch, _draft(), errores=[{"message": "teléfono inválido"}])
    assert order == "o1"
