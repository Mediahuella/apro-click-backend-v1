"""Alta desde el carrito: «a pedido» se calcula con el stock real (AC-000851).

El carrito usa el stock de cuando cargó la página, así que un producto agregado
después sin recargar llegaba con ``on_demand: false`` aunque no tuviera stock.
"""
from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

SERVICE_ROOT = Path(__file__).resolve().parent.parent
for _p in (SERVICE_ROOT, SERVICE_ROOT / "shared"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from database.base import Base  # noqa: E402
import database.models  # noqa: E402,F401
from database.models.quote_request import QuoteRequestLine  # noqa: E402

from services import quote_service  # noqa: E402

GID = "gid://shopify/ProductVariant/"


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def crear(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    @contextmanager
    def _get_session():
        with Session(engine) as session:
            yield session

    def _sin_auto_proceso(*_a, **_k):
        raise ValueError("fuera del alcance de la prueba")

    monkeypatch.setattr(quote_service, "get_session", _get_session)
    monkeypatch.setattr(quote_service, "encolar_nueva_cotizacion", lambda **_k: None)
    monkeypatch.setattr(quote_service, "_sync_apro_ia_and_pdf", _sin_auto_proceso)
    monkeypatch.setattr(quote_service, "resolve_store_token", lambda s, d: ("t", "tok"))

    def _crear(stock, lines):
        monkeypatch.setattr(quote_service.draft_order_service, "fetch_variants_stock", stock)
        quote_service.create_public_request(
            "t.myshopify.com", {"shopify_company_id": "1", "lines": lines}
        )
        with Session(engine) as session:
            filas = session.scalars(
                select(QuoteRequestLine).order_by(QuoteRequestLine.line_number)
            )
            return [ln.on_demand for ln in filas]

    return _crear


def test_corrige_la_marca_del_carrito(crear):
    stock = {f"{GID}1": 0, f"{GID}2": 5, f"{GID}3": 5}
    marcas = crear(
        lambda *_a: stock,
        [
            {"variant_id": 1, "quantity": 10, "on_demand": False},
            {"variant_id": 2, "quantity": 5, "on_demand": True},
            {"variant_id": 3, "quantity": 6, "on_demand": False},
        ],
    )
    assert marcas == [True, False, True]


def test_si_shopify_falla_queda_la_marca_del_carrito(crear):
    def _falla(*_a):
        raise ValueError("caída")

    marcas = crear(
        _falla,
        [
            {"variant_id": 1, "quantity": 1, "on_demand": True},
            {"variant_id": 2, "quantity": 1, "on_demand": False},
        ],
    )
    assert marcas == [True, False]
