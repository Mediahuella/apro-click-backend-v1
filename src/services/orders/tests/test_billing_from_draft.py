"""Pedidos que vienen de un Draft Order: el webhook les agrega los datos de facturación.

No pasan por la extensión ``manejo-factura`` del checkout (#1156, #1162).
"""
from __future__ import annotations

import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parent.parent
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from services import order_service  # noqa: E402

B2B = {"company": {"id": 6086459576}}


def test_draft_sin_rut_necesita_facturacion():
    assert order_service._needs_billing_attributes({"source_name": "shopify_draft_order", **B2B})
    # Completado por la app (source_name = id numérico de la app)
    assert order_service._needs_billing_attributes({"source_name": "347415740417", **B2B})


def test_no_aplica_checkout_con_rut_o_sin_empresa():
    assert not order_service._needs_billing_attributes({"source_name": "web", **B2B})
    assert not order_service._needs_billing_attributes({"source_name": "shopify_draft_order"})
    assert not order_service._needs_billing_attributes({
        "source_name": "shopify_draft_order", **B2B,
        "note_attributes": [{"name": "Rut", "value": "1-9"}],
    })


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
