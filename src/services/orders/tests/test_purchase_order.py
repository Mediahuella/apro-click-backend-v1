"""Número de orden de compra: del campo nativo de Shopify al atributo ``OC``."""
from __future__ import annotations

import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parent.parent
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from services import order_service  # noqa: E402

ARCHIVO = {"name": "OC Archivo", "value": "https://api.test/file"}


def test_copia_el_numero_si_hay_archivo():
    order = {"po_number": " 4500 ", "note_attributes": [ARCHIVO]}
    assert order_service._purchase_order_attribute(order) == [{"key": "OC", "value": "4500"}]


def test_no_toca_otros_pedidos_ni_repite():
    f = order_service._purchase_order_attribute
    assert f({"po_number": "4500"}) == []
    assert f({"po_number": None, "note_attributes": [ARCHIVO]}) == []
    # El `orders/updated` que dispara la copia ya trae `OC`: no hay bucle.
    assert f({"po_number": "4500", "note_attributes": [ARCHIVO, {"name": "OC", "value": "4500"}]}) == []


def test_conserva_los_demas_atributos(monkeypatch):
    enviados = {}

    def _graphql(shop, token, query, variables, timeout=None):
        enviados.update(variables)
        return {"orderUpdate": {"order": {"id": "x"}, "userErrors": []}}

    monkeypatch.setattr(order_service, "graphql_call", _graphql)
    order = {"id": 1, "po_number": "4500", "note_attributes": [ARCHIVO, {"name": "Rut", "value": "1-9"}]}
    order_service._add_billing_attributes(
        "t.myshopify.com", "tok", order, order_service._purchase_order_attribute(order)
    )
    attrs = {a["key"]: a["value"] for a in enviados["input"]["customAttributes"]}
    assert attrs == {"OC": "4500", "OC Archivo": ARCHIVO["value"], "Rut": "1-9"}
