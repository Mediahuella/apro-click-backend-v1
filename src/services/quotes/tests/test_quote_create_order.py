"""Tests de «Crear pedido y enviar cobro» (``POST /api/v1/quotes/{id}/order``).

Completa el Draft Order impago (``paymentPending``) y manda el correo de cobro
de Shopify (``orderInvoiceSend``). Si el correo falla, el pedido no se pierde.

Ejecutar con:
  cd backend-v1 && python3 -m pytest src/services/quotes/tests/test_quote_create_order.py -v
"""
from __future__ import annotations

import sys
import uuid as uuid_mod
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

SERVICE_ROOT = Path(__file__).resolve().parent.parent
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))
SHARED_ROOT = SERVICE_ROOT / "shared"
if str(SHARED_ROOT) not in sys.path:
    sys.path.insert(0, str(SHARED_ROOT))

from database.base import Base  # noqa: E402
import database.models  # noqa: E402,F401  registra todos los modelos en Base
from database.models.company import Company  # noqa: E402
from database.models.quote_request import QuoteRequest  # noqa: E402

from services import draft_order_service, quote_service  # noqa: E402

ORDER_GID = "gid://shopify/Order/999"


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def entorno(monkeypatch):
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
    llamadas: list[str] = []

    def _complete(session, quote, *, payment_pending=True):
        llamadas.append(f"complete(payment_pending={payment_pending})")
        quote.order_gid = ORDER_GID
        return {"id": quote.draft_order_gid, "order": {"id": ORDER_GID, "name": "#1050"}}

    def _invoice(session, quote):
        llamadas.append(f"invoice({quote.order_gid})")
        return {"id": quote.order_gid, "name": "#1050"}

    monkeypatch.setattr(draft_order_service, "complete_quote", _complete)
    monkeypatch.setattr(draft_order_service, "send_order_invoice", _invoice)

    def _crear(**kwargs) -> str:
        with _get_session() as session:
            company = Company(id=uuid_mod.uuid4(), name="Empresa")
            session.add(company)
            session.flush()
            datos = {
                "status": "COTIZADA",
                "draft_order_gid": "gid://shopify/DraftOrder/1",
                **kwargs,
            }
            quote = QuoteRequest(
                id=uuid_mod.uuid4(),
                company_id=company.id,
                shopify_company_id="1",
                shop_domain="aproclick.myshopify.com",
                **datos,
            )
            session.add(quote)
            session.commit()
            return str(quote.id)

    def _leer(quote_id: str) -> QuoteRequest:
        with _get_session() as session:
            q = session.get(QuoteRequest, uuid_mod.UUID(quote_id))
            session.expunge(q)
            return q

    return _crear, _leer, llamadas, monkeypatch


def test_crea_pedido_impago_y_envia_cobro(entorno):
    crear, leer, llamadas, _ = entorno
    qid = crear()
    res = quote_service.create_order_and_send_payment(qid)
    assert llamadas == ["complete(payment_pending=True)", f"invoice({ORDER_GID})"]
    assert res["payment_sent"] is True
    assert res["order_name"] == "#1050"
    q = leer(qid)
    assert q.order_gid == ORDER_GID
    assert q.status == "ACEPTADA"


def test_sin_draft_no_crea_pedido(entorno):
    crear, _, llamadas, _ = entorno
    qid = crear(status="SOLICITADA", draft_order_gid=None)
    with pytest.raises(ValueError, match="Draft Order"):
        quote_service.create_order_and_send_payment(qid)
    assert llamadas == []


def test_estado_no_pagable_rechaza(entorno):
    crear, _, llamadas, _ = entorno
    qid = crear(status="ANULADA")
    with pytest.raises(ValueError):
        quote_service.create_order_and_send_payment(qid)
    assert llamadas == []


def test_pedido_existente_solo_reenvia_cobro(entorno):
    crear, _, llamadas, _ = entorno
    qid = crear(status="ACEPTADA", order_gid=ORDER_GID)
    res = quote_service.create_order_and_send_payment(qid)
    assert llamadas == [f"invoice({ORDER_GID})"]
    assert res["payment_sent"] is True


def test_falla_del_correo_conserva_el_pedido(entorno):
    crear, leer, llamadas, monkeypatch = entorno

    def _falla(session, quote):
        raise ValueError("orderInvoiceSend: el pedido no tiene email")

    monkeypatch.setattr(draft_order_service, "send_order_invoice", _falla)
    qid = crear()
    res = quote_service.create_order_and_send_payment(qid)
    assert res["payment_sent"] is False
    assert "email" in res["payment_error"]
    q = leer(qid)
    assert q.order_gid == ORDER_GID
    assert q.status == "ACEPTADA"
