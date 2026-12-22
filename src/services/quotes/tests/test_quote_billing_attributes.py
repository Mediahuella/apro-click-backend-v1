"""Pedido creado desde una cotización: lleva los datos de facturación del checkout.

``draftOrderComplete`` no pasa por el checkout, así que la extensión
``manejo-factura`` no escribe ``Rut``/``Razon Social``/… (pedidos #1161 y #1162).
``complete_quote`` los pone en el Draft Order antes de completarlo.
"""
from __future__ import annotations

import sys
import uuid as uuid_mod
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

SERVICE_ROOT = Path(__file__).resolve().parent.parent
SHARED_ROOT = SERVICE_ROOT / "shared"
for _p in (SERVICE_ROOT, SHARED_ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from database.base import Base  # noqa: E402
import database.models  # noqa: E402,F401
from database.models.company import Company  # noqa: E402
from database.models.quote_request import QuoteRequest  # noqa: E402
from database.models.user import User  # noqa: E402
from database.models.user_company import UserCompany  # noqa: E402

from services import draft_order_service  # noqa: E402


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def entorno(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = Session(engine)
    llamadas: list[tuple[str, dict]] = []

    def _graphql(shop, token, query, variables):
        if "direccionesDraft" in query:
            return {"draftOrder": None}
        if "draftOrderUpdate" in query:
            llamadas.append(("update", variables))
            return {"draftOrderUpdate": {"draftOrder": {"id": variables["id"]}, "userErrors": []}}
        llamadas.append(("complete", variables))
        return {"draftOrderComplete": {"draftOrder": {"id": variables["id"], "order": {"id": "gid://shopify/Order/1", "name": "#1"}}, "userErrors": []}}

    monkeypatch.setattr(draft_order_service, "graphql_call", _graphql)
    monkeypatch.setattr(draft_order_service, "resolve_store_token", lambda s, d: ("tienda.myshopify.com", "tok"))
    yield session, llamadas
    session.close()


def _cotizacion(session, shopify_company_id: str) -> QuoteRequest:
    q = QuoteRequest(
        id=uuid_mod.uuid4(), shop_domain="tienda.myshopify.com", status="COTIZADA",
        shopify_company_id=shopify_company_id, draft_order_gid="gid://shopify/DraftOrder/7",
    )
    session.add(q)
    session.flush()
    return q


def test_atributos_en_el_draft_antes_de_completar(entorno):
    session, llamadas = entorno
    empresa = Company(
        id=uuid_mod.uuid4(), name="HUELPACK SPA", shopify_company_id="6086459576",
        billing_documento="Boleta", billing_rut="76.123.456-7", billing_razon_social=None,
        billing_giro="Comercio", billing_region="Metropolitana", billing_direccion="Calle 1",
    )
    vendedor = User(
        id=uuid_mod.uuid4(), email="v@x.cl", cognito_sub="s1", role="SALES", status="ACTIVE",
        codigo_sap="1234", given_name="V", family_name="V",
    )
    session.add_all([empresa, vendedor])
    session.flush()
    session.add(UserCompany(user_id=vendedor.id, company_id=empresa.id))
    q = _cotizacion(session, "gid://shopify/Company/6086459576")

    draft_order_service.complete_quote(session, q)

    assert [n for n, _ in llamadas] == ["update", "complete"]
    attrs = {a["key"]: a["value"] for a in llamadas[0][1]["input"]["customAttributes"]}
    assert attrs == {
        "Documento": "Factura",  # igual que la extensión del checkout
        "Rut": "76.123.456-7",
        "Razon Social": "HUELPACK SPA",  # sin razón social cae al nombre
        "Giro": "Comercio",
        "Region": "Metropolitana",
        "Dirección": "Calle 1",
        "Vendedor": "1234",
    }
    assert q.order_gid == "gid://shopify/Order/1"


def test_empresa_fuera_del_crm_no_bloquea(entorno):
    session, llamadas = entorno
    q = _cotizacion(session, "999")
    draft_order_service.complete_quote(session, q)
    assert [n for n, _ in llamadas] == ["complete"]
