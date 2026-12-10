"""Pedidos B2B sin todos los datos de facturación: el webhook los completa.

Los Draft Orders completados desde el admin no pasan por la extensión
``manejo-factura`` (#1156, #1162), y la extensión puede cortarse después de
escribir ``Documento`` y ``Rut`` (#1180, #1189).
"""
from __future__ import annotations

import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parent.parent
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from services import order_service  # noqa: E402

B2B = {"company": {"id": 6086459576}}


COMPLETOS = [
    {"name": k, "value": "x"}
    for k in ("Documento", "Rut", "Razon Social", "Giro", "Region", "Dirección", "Vendedor")
]


def test_b2b_sin_datos_necesita_facturacion():
    assert order_service._needs_billing_attributes({"source_name": "shopify_draft_order", **B2B})
    # Completado por la app (source_name = id numérico de la app)
    assert order_service._needs_billing_attributes({"source_name": "347415740417", **B2B})
    assert order_service._needs_billing_attributes({"source_name": "web", **B2B})


def test_extension_cortada_con_solo_rut_necesita_facturacion():
    order = {
        "source_name": "shopify_draft_order", **B2B,
        "note_attributes": [
            {"name": "Documento", "value": "Factura"},
            {"name": "Rut", "value": "77650579-K"},
        ],
    }
    assert order_service._needs_billing_attributes(order)


def test_no_aplica_completo_o_sin_empresa():
    assert not order_service._needs_billing_attributes({"source_name": "shopify_draft_order"})
    assert not order_service._needs_billing_attributes({
        "source_name": "web", **B2B, "note_attributes": COMPLETOS,
    })


def test_faltantes_solo_lo_que_el_crm_puede_aportar():
    order = {"note_attributes": [{"name": "Rut", "value": "1-9"}, {"name": "Giro", "value": ""}]}
    billing = [
        {"key": "Documento", "value": "Factura"},
        {"key": "Rut", "value": "1-9"},
        {"key": "Razon Social", "value": "ACME"},
        {"key": "Giro", "value": "Venta"},
    ]
    assert order_service._billing_attributes_missing(order, billing) == ["Razon Social", "Giro"]
    # Empresa sin vendedor en el CRM: no hay nada que aportar, no se reintenta.
    completo = {"note_attributes": [{"name": "Rut", "value": "1-9"}, {"name": "Razon Social", "value": "ACME"}]}
    assert order_service._billing_attributes_missing(completo, billing[:3]) == []


def test_conserva_atributos_existentes(monkeypatch):
    enviados = {}

    def _graphql(shop, token, query, variables, timeout=None):
        enviados.update(variables)
        return {"orderUpdate": {"order": {"id": "x"}, "userErrors": []}}

    monkeypatch.setattr(order_service, "graphql_call", _graphql)
    order = {
        "id": 1, "admin_graphql_api_id": "gid://shopify/Order/1",
        "note_attributes": [{"name": "fecha_retiro", "value": "20-11-2026"}],
    }
    order_service._add_billing_attributes(
        "t.myshopify.com", "tok", order,
        [{"key": "Documento", "value": "Factura"}, {"key": "Rut", "value": "1-9"}],
    )
    attrs = {a["key"]: a["value"] for a in enviados["input"]["customAttributes"]}
    assert attrs == {"Documento": "Factura", "Rut": "1-9", "fecha_retiro": "20-11-2026"}


def test_no_pisa_datos_que_ya_traia(monkeypatch):
    enviados = {}

    def _graphql(shop, token, query, variables, timeout=None):
        enviados.update(variables)
        return {"orderUpdate": {"order": {"id": "x"}, "userErrors": []}}

    monkeypatch.setattr(order_service, "graphql_call", _graphql)
    order = {
        "id": 1, "admin_graphql_api_id": "gid://shopify/Order/1",
        "note_attributes": [
            {"name": "Documento", "value": "Factura"},
            {"name": "Rut", "value": "77650579-K"},
            {"name": "Giro", "value": ""},
        ],
    }
    order_service._add_billing_attributes(
        "t.myshopify.com", "tok", order,
        [
            {"key": "Documento", "value": "Factura"},
            {"key": "Rut", "value": "11111111-1"},
            {"key": "Razon Social", "value": "C3VM SPA"},
            {"key": "Giro", "value": "Venta"},
        ],
    )
    attrs = {a["key"]: a["value"] for a in enviados["input"]["customAttributes"]}
    assert attrs == {
        "Documento": "Factura", "Rut": "77650579-K", "Razon Social": "C3VM SPA", "Giro": "Venta",
    }
