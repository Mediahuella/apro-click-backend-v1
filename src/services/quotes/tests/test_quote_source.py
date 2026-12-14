"""Origen de la cotización: sitio web (``CARRITO``) vs. APRO IA (``APRO_IA``).

Ejecutar con:
  cd backend-v1 && python3 -m pytest src/services/quotes/tests/test_quote_source.py -v
"""
from __future__ import annotations

import uuid as uuid_mod
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from database.base import Base
import database.models  # noqa: F401  registra todos los modelos en Base
from database.models.company import Company
from database.models.quote_request import QuoteRequest
from services import quote_service


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def session_factory(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    @contextmanager
    def _get_session():
        session = Session(engine)
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(quote_service, "get_session", _get_session)
    return _get_session


def _crear(session_factory) -> dict[str, str]:
    with session_factory() as session:
        company = Company(id=uuid_mod.uuid4(), name="Seba SPA", billing_rut="76486379-8")
        session.add(company)
        session.flush()
        web = QuoteRequest(
            id=uuid_mod.uuid4(),
            company_id=company.id,
            shop_domain="aproclick.myshopify.com",
            requested_by_email="compras@seba.cl",
        )
        apro = QuoteRequest(
            id=uuid_mod.uuid4(),
            company_id=company.id,
            shop_domain="aproclick.myshopify.com",
            apro_ia_folio="AC-000001",
            source="APRO_IA",
        )
        session.add_all([web, apro])
        session.commit()
        return {"web": str(web.id), "apro": str(apro.id)}


def test_por_defecto_es_sitio_web_y_se_expone(session_factory):
    ids = _crear(session_factory)
    data = quote_service.get_quote(ids["web"])
    assert data["source"] == "CARRITO"
    assert quote_service.get_quote(ids["apro"])["source"] == "APRO_IA"


@pytest.mark.parametrize(
    ("source", "esperado"), [("APRO_IA", "apro"), ("carrito", "web")]
)
def test_filtro_por_origen(session_factory, source, esperado):
    ids = _crear(session_factory)
    data = quote_service.list_quotes(source=source)
    assert data["total"] == 1
    assert str(data["items"][0]["id"]) == ids[esperado]


def test_sin_filtro_lista_todas(session_factory):
    _crear(session_factory)
    assert quote_service.list_quotes()["total"] == 2


def test_origen_invalido(session_factory):
    with pytest.raises(ValueError):
        quote_service.list_quotes(source="OTRO")
