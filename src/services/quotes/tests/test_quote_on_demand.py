"""Marca «a pedido» de las líneas de cotización (misma regla que la tienda).

Ejecutar con:
  cd backend-v1 && python3 -m pytest src/services/quotes/tests/test_quote_on_demand.py -v
"""
from __future__ import annotations

import pytest

from services import draft_order_service as dos


@pytest.mark.parametrize(
    ("stock", "cantidad", "esperado"),
    [
        (None, 1, True),  # sin dato de stock
        (0, 1, True),
        (-3, 1, True),
        (5, 5, False),
        (5, 6, True),  # pide más de lo que hay
        (10, 1, False),
    ],
)
def test_regla_a_pedido(stock, cantidad, esperado):
    assert dos.is_on_demand(stock, cantidad) is esperado


@pytest.mark.parametrize(
    ("nodo", "esperado"),
    [
        ({"stock": {"value": "7"}}, 7),
        ({"stock": {"value": "-2"}}, -2),
        ({"stock": None}, None),
        ({"stock": {"value": "abc"}}, None),
        ({}, None),
        (None, None),
    ],
)
def test_stock_del_metafield(nodo, esperado):
    assert dos.variant_stock(nodo) == esperado


def test_stock_en_lote_omite_variantes_borradas(monkeypatch):
    llamadas = []

    def fake(shop, token, query, variables=None, **_kw):
        llamadas.append(variables)
        return {
            "nodes": [
                {"id": "gid://shopify/ProductVariant/1", "stock": {"value": "3"}},
                None,  # variante borrada
                {"id": "gid://shopify/ProductVariant/3", "stock": None},
            ]
        }

    monkeypatch.setattr(dos, "graphql_call", fake)
    out = dos.fetch_variants_stock(
        "aproclick.myshopify.com",
        "tok",
        ["gid://shopify/ProductVariant/1", "gid://shopify/ProductVariant/2",
         "gid://shopify/ProductVariant/3", "gid://shopify/ProductVariant/1"],
    )
    assert out == {"gid://shopify/ProductVariant/1": 3, "gid://shopify/ProductVariant/3": None}
    assert len(llamadas[0]["ids"]) == 3  # sin duplicados
