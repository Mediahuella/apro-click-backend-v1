"""Origen del pedido (integración Vambee IA): ``source_tag`` y etiqueta ``vambee-ia``.

El Draft Order nace con la etiqueta y el atributo ``Origen``; el webhook de
pedidos lo revisa como respaldo. Ver ``docs/VAMBEE_IA_COTIZACIONES.md``.
"""
from __future__ import annotations

import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parent.parent
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from services import order_service  # noqa: E402

ORDER = {"id": 1, "admin_graphql_api_id": "gid://shopify/Order/1"}


def test_origen_por_atributo_o_etiqueta():
    assert order_service._origin_from_order(
        {**ORDER, "note_attributes": [{"name": "Origen", "value": "Vambee IA"}]}
    ) == "VAMBEE_IA"
    assert order_service._origin_from_order({**ORDER, "tags": "retiro, vambee-ia"}) == "VAMBEE_IA"
    assert order_service._origin_from_order({**ORDER, "tags": "retiro"}) is None


def test_etiqueta_solo_si_falta(monkeypatch):
    llamadas: list[dict] = []

    def _graphql(shop, token, query, variables, timeout=None):
        llamadas.append(variables)
        return {"tagsAdd": {"userErrors": []}}

    monkeypatch.setattr(order_service, "graphql_call", _graphql)
    order_service._tag_origin_order("t.myshopify.com", "tok", {**ORDER, "tags": "vambee-ia"}, "VAMBEE_IA")
    assert llamadas == []
    order_service._tag_origin_order("t.myshopify.com", "tok", {**ORDER, "tags": ""}, "VAMBEE_IA")
    assert llamadas == [{"id": "gid://shopify/Order/1", "tags": ["vambee-ia"]}]
