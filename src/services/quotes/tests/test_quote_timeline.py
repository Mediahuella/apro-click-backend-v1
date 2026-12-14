"""Línea de tiempo interna de la cotización (comentarios + hitos).

Ejecutar con:
  cd backend-v1 && python3 -m pytest src/services/quotes/tests/test_quote_timeline.py -v
"""
from __future__ import annotations

import uuid as uuid_mod
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from database.base import Base
import database.models  # noqa: F401  registra todos los modelos en Base
from database.models.quote_request import QuoteRequest
from database.models.quote_timeline import QuoteTimelineEntry, set_timeline_actor
from services import quote_timeline_service

AUTOR = {
    "id": str(uuid_mod.uuid4()),
    "given_name": "Bryan",
    "family_name": "Ramírez",
    "email": "bryan@example.com",
    "role": "SALES",
}
OTRO = {**AUTOR, "id": str(uuid_mod.uuid4()), "given_name": "Matías"}


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    @contextmanager
    def _get_session():
        session = Session(engine)
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(quote_timeline_service, "get_session", _get_session)
    set_timeline_actor(None)

    quote_id = uuid_mod.uuid4()
    with _get_session() as session:
        session.add(
            QuoteRequest(
                id=quote_id,
                shop_domain="aproclick.myshopify.com",
                status="SOLICITADA",
                requested_by_name="Cliente",
                comment="Lo necesito para el lunes",
            )
        )
        session.commit()
    yield _get_session, str(quote_id)
    set_timeline_actor(None)


def _eventos(get_session, quote_id):
    with get_session() as session:
        return list(
            session.scalars(
                select(QuoteTimelineEntry).where(
                    QuoteTimelineEntry.quote_request_id == uuid_mod.UUID(quote_id),
                    QuoteTimelineEntry.kind == "EVENT",
                )
            ).all()
        )


def test_cambio_de_estado_registra_hito_con_autor(db):
    get_session, quote_id = db
    set_timeline_actor(AUTOR)
    with get_session() as session:
        quote = session.get(QuoteRequest, uuid_mod.UUID(quote_id))
        session.commit()  # expira los atributos: el listener igual ve el anterior
        quote.status = "COTIZADA"
        quote.draft_order_gid = "gid://shopify/DraftOrder/1"
        session.commit()

    eventos = {e.event_type: e for e in _eventos(get_session, quote_id)}
    assert eventos["status_changed"].metadata_ == {
        "from": "SOLICITADA",
        "to": "COTIZADA",
    }
    assert eventos["status_changed"].author_name == "Bryan Ramírez"
    assert eventos["draft_order_changed"].metadata_["to"] == (
        "gid://shopify/DraftOrder/1"
    )


def test_sin_cambio_real_no_registra_hito(db):
    get_session, quote_id = db
    with get_session() as session:
        quote = session.get(QuoteRequest, uuid_mod.UUID(quote_id))
        quote.status = "SOLICITADA"
        quote.validity_days = 30
        session.commit()
    assert _eventos(get_session, quote_id) == []


def test_hito_de_webhook_queda_sin_autor_y_con_medio_de_pago(db):
    get_session, quote_id = db
    with get_session() as session:
        quote = session.get(QuoteRequest, uuid_mod.UUID(quote_id))
        quote.payment_method = "credito"
        quote.transfer_status = "Aprobada"
        session.commit()
    (evento,) = _eventos(get_session, quote_id)
    assert evento.event_type == "payment_status_changed"
    assert evento.author_user_id is None
    assert evento.metadata_["payment_method"] == "credito"


def test_comentario_y_linea_de_tiempo_ordenada(db):
    get_session, quote_id = db
    creado = quote_timeline_service.add_comment(
        quote_id, {"body": "  Llamé al cliente  "}, user=AUTOR
    )
    assert creado["body"] == "Llamé al cliente"
    assert creado["author"]["name"] == "Bryan Ramírez"
    assert creado["editable"] is True

    items = quote_timeline_service.list_timeline(quote_id, user=OTRO)["items"]
    assert [i["event_type"] or i["kind"] for i in items] == [
        "quote_created",
        "COMMENT",
    ]
    assert items[0]["derived"] is True
    assert items[0]["metadata"]["requested_by_name"] == "Cliente"
    # Otro usuario lo ve, pero no lo puede editar.
    assert items[1]["editable"] is False


def test_solo_el_autor_edita_y_queda_marcado(db):
    _, quote_id = db
    creado = quote_timeline_service.add_comment(
        quote_id, {"body": "Primera versión"}, user=AUTOR
    )
    with pytest.raises(PermissionError):
        quote_timeline_service.edit_comment(
            quote_id, creado["id"], {"body": "Hackeado"}, user=OTRO
        )
    editado = quote_timeline_service.edit_comment(
        quote_id, creado["id"], {"body": "Segunda versión"}, user=AUTOR
    )
    assert editado["body"] == "Segunda versión"
    assert editado["edited_at"] is not None


def test_validaciones_del_comentario(db):
    _, quote_id = db
    with pytest.raises(ValueError):
        quote_timeline_service.add_comment(quote_id, {"body": "   "}, user=AUTOR)
    with pytest.raises(ValueError):
        quote_timeline_service.add_comment(
            quote_id, {"body": "x" * 2001}, user=AUTOR
        )
    with pytest.raises(LookupError):
        quote_timeline_service.add_comment(
            str(uuid_mod.uuid4()), {"body": "hola"}, user=AUTOR
        )
    with pytest.raises(LookupError):
        quote_timeline_service.edit_comment(
            quote_id, str(uuid_mod.uuid4()), {"body": "hola"}, user=AUTOR
        )


def test_enviar_comentario_al_cliente_encola_correo_y_deja_hito(db, monkeypatch):
    get_session, quote_id = db
    with get_session() as session:
        quote = session.get(QuoteRequest, uuid_mod.UUID(quote_id))
        quote.requested_by_email = "cliente@example.com"
        quote.folio = "AC-000312"
        session.commit()
    enviados: list[dict] = []
    monkeypatch.setattr(
        quote_timeline_service,
        "encolar_comentario_cotizacion",
        lambda **kw: enviados.append(kw),
    )

    res = quote_timeline_service.send_client_comment(
        quote_id, {"message": " Stock confirmado para el viernes "}, user=AUTOR
    )

    assert res["sent_to"] == "cliente@example.com"
    (correo,) = enviados
    assert correo["message"] == "Stock confirmado para el viernes"
    assert correo["author_name"] == "Bryan Ramírez"
    assert correo["folio"] == "AC-000312"
    assert correo["pdf_url"] is None  # sin PDF generado, sin botón
    (hito,) = _eventos(get_session, quote_id)
    assert hito.event_type == "client_comment_sent"
    assert hito.metadata_ == {
        "to": "cliente@example.com",
        "message": "Stock confirmado para el viernes",
    }


def test_enviar_comentario_sin_correo_de_contacto_falla(db, monkeypatch):
    get_session, quote_id = db
    enviados: list[dict] = []
    monkeypatch.setattr(
        quote_timeline_service,
        "encolar_comentario_cotizacion",
        lambda **kw: enviados.append(kw),
    )
    with pytest.raises(ValueError):
        quote_timeline_service.send_client_comment(
            quote_id, {"message": "hola"}, user=AUTOR
        )
    with pytest.raises(ValueError):
        quote_timeline_service.send_client_comment(
            quote_id, {"message": "  "}, user=AUTOR
        )
    assert enviados == []
    assert _eventos(get_session, quote_id) == []
