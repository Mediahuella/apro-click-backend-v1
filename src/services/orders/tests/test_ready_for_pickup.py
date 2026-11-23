"""Tests de «listo para retiro» contra Shopify (solo se mockea ``_graphql``).

Ejecutar con:
  cd backend-v1 && python3 -m pytest src/services/orders/tests/test_ready_for_pickup.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SERVICE_ROOT = Path(__file__).resolve().parent.parent
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))
SHARED_ROOT = SERVICE_ROOT / "shared"
if str(SHARED_ROOT) not in sys.path:
    sys.path.insert(0, str(SHARED_ROOT))

from services import shopify_order_graphql as gql  # noqa: E402


def _fo(fo_id: str, status: str, method: str | None) -> dict:
    node = {"id": fo_id, "status": status}
    node["deliveryMethod"] = {"methodType": method} if method else None
    return {"node": node}


class _Fake:
    def __init__(self, edges: list, user_errors: list | None = None) -> None:
        self.edges = edges
        self.user_errors = user_errors or []
        self.llamadas: list[dict] = []

    def __call__(self, shop, token, query, variables=None, **_kw):
        self.llamadas.append({"query": query, "variables": variables})
        if "fulfillmentOrders" in query:
            return {"order": {"fulfillmentOrders": {"edges": self.edges}}}
        return {"fulfillmentOrderLineItemsPreparedForPickup": {"userErrors": self.user_errors}}


def test_marca_solo_los_fulfillment_orders_de_retiro_abiertos(monkeypatch):
    fake = _Fake(
        [
            _fo("gid://shopify/FulfillmentOrder/1", "OPEN", "PICK_UP"),
            _fo("gid://shopify/FulfillmentOrder/2", "OPEN", "SHIPPING"),
            _fo("gid://shopify/FulfillmentOrder/3", "CLOSED", "PICK_UP"),
            _fo("gid://shopify/FulfillmentOrder/4", "IN_PROGRESS", "PICK_UP"),
        ]
    )
    monkeypatch.setattr(gql, "_graphql", fake)
    gql.prepare_pickup_fulfillment_orders("aproclick.myshopify.com", "tok", "123")
    mutacion = fake.llamadas[1]
    assert "fulfillmentOrderLineItemsPreparedForPickup" in mutacion["query"]
    assert mutacion["variables"]["input"]["lineItemsByFulfillmentOrder"] == [
        {"fulfillmentOrderId": "gid://shopify/FulfillmentOrder/1"},
        {"fulfillmentOrderId": "gid://shopify/FulfillmentOrder/4"},
    ]


def test_sin_retiro_pendiente_no_llama_la_mutacion(monkeypatch):
    fake = _Fake([_fo("gid://shopify/FulfillmentOrder/2", "OPEN", "SHIPPING")])
    monkeypatch.setattr(gql, "_graphql", fake)
    with pytest.raises(ValueError, match="retiro"):
        gql.prepare_pickup_fulfillment_orders("aproclick.myshopify.com", "tok", "123")
    assert len(fake.llamadas) == 1


def test_user_errors_de_shopify_se_informan(monkeypatch):
    fake = _Fake(
        [_fo("gid://shopify/FulfillmentOrder/1", "OPEN", "PICK_UP")],
        user_errors=[{"field": None, "message": "Access denied", "code": None}],
    )
    monkeypatch.setattr(gql, "_graphql", fake)
    with pytest.raises(ValueError, match="Access denied"):
        gql.prepare_pickup_fulfillment_orders("aproclick.myshopify.com", "tok", "123")
