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


def _pedido(shopify_order_id="5550001", **kw):
    from database.models.shopify_order import ShopifyOrder

    return ShopifyOrder(
        shopify_order_id=shopify_order_id,
        shop_domain="aproclick.myshopify.com",
        order_name="#1234",
        internal_status="PENDING",
        **kw,
    )


def test_pedido_nuevo_enlazado_registra_pedido_y_pago(db):
    get_session, quote_id = db
    with get_session() as session:
        quote = session.get(QuoteRequest, uuid_mod.UUID(quote_id))
        session.add(_pedido(financial_status="pending"))
        quote.order_gid = "gid://shopify/Order/5550001"
        quote.status = "ACEPTADA"
        session.commit()

    eventos = {e.event_type: e for e in _eventos(get_session, quote_id)}
    assert eventos["order_linked"].metadata_["order_name"] == "#1234"
    # El pago ya queda como hito propio: no se repite en order_linked.
    assert "financial_status" not in eventos["order_linked"].metadata_
    assert eventos["order_payment_changed"].metadata_["to"] == "pending"


def test_cambios_del_pedido_quedan_en_la_cotizacion(db):
    get_session, quote_id = db
    with get_session() as session:
        session.add(_pedido(financial_status="pending", pickup_date=None))
        session.commit()
        quote = session.get(QuoteRequest, uuid_mod.UUID(quote_id))
        quote.order_gid = "gid://shopify/Order/5550001"
        session.commit()

    from database.models.shopify_order import ShopifyOrder
    from datetime import datetime, timezone

    with get_session() as session:
        pedido = session.scalar(select(ShopifyOrder))
        pedido.financial_status = "paid"
        pedido.pickup_ready_at = datetime.now(timezone.utc)
        session.commit()
        pedido.fulfillment_status = "fulfilled"
        session.commit()

    eventos = {e.event_type: e for e in _eventos(get_session, quote_id)}
    # Se enlazó con el pedido ya existente: el estado de pago viaja en order_linked.
    assert eventos["order_linked"].metadata_["financial_status"] == "pending"
    assert eventos["order_payment_changed"].metadata_ == {
        "order_name": "#1234",
        "is_pickup": False,
        "from": "pending",
        "to": "paid",
    }
    assert "order_ready_for_pickup" in eventos
    assert eventos["order_fulfillment_changed"].metadata_["to"] == "fulfilled"


def test_pedido_sin_cotizacion_no_registra_nada(db):
    get_session, _ = db
    with get_session() as session:
        session.add(_pedido(shopify_order_id="999", financial_status="paid"))
        session.commit()
        assert session.scalars(select(QuoteTimelineEntry)).all() == []


def test_cotizacion_antigua_con_pedido_muestra_su_estado_actual(db):
    get_session, quote_id = db
    with get_session() as session:
        session.add(_pedido(financial_status="paid", fulfillment_status="fulfilled"))
        session.commit()
        # Enlace hecho "antes" de la línea de tiempo: sin hitos registrados.
        session.query(QuoteTimelineEntry).delete()
        session.commit()
    with get_session() as session:
        from sqlalchemy import update

        session.execute(
            update(QuoteRequest)
            .where(QuoteRequest.id == uuid_mod.UUID(quote_id))
            .values(order_gid="gid://shopify/Order/5550001")
        )
        session.commit()

    items = quote_timeline_service.list_timeline(quote_id, user=AUTOR)["items"]
    (foto,) = [i for i in items if i["event_type"] == "order_snapshot"]
    assert foto["derived"] is True
    assert foto["metadata"]["order_name"] == "#1234"
    assert foto["metadata"]["financial_status"] == "paid"
    assert foto["metadata"]["fulfillment_status"] == "fulfilled"


def test_listado_trae_cantidad_y_ultimo_comentario(db):
    from services import quote_service

    get_session, quote_id = db
    from datetime import datetime, timedelta, timezone

    primero = quote_timeline_service.add_comment(quote_id, {"body": "Primero"}, user=AUTOR)
    quote_timeline_service.add_comment(quote_id, {"body": "x" * 300}, user=OTRO)
    with get_session() as session:  # en SQLite ambos quedan con la misma hora
        entry = session.get(QuoteTimelineEntry, uuid_mod.UUID(primero["id"]))
        entry.created_at = datetime.now(timezone.utc) - timedelta(hours=1)
        session.commit()
    otra = {"id": str(uuid_mod.uuid4())}
    items = [{"id": quote_id}, otra]
    with get_session() as session:
        quote_service._attach_comments(session, items)
    assert items[0]["comments_count"] == 2
    ultimo = items[0]["last_comment"]
    assert ultimo["author_name"] == "Matías Ramírez"
    assert len(ultimo["body"]) == quote_service.COMMENT_PREVIEW_CHARS and ultimo["body"].endswith("…")
    assert otra["comments_count"] == 0 and otra["last_comment"] is None


def test_comentario_avisa_al_equipo_sin_el_autor(db, monkeypatch):
    from database.models.company import Company
    from database.models.user import User

    get_session, quote_id = db
    vendedor_id, admin_id, autor_id, previo_id = (uuid_mod.uuid4() for _ in range(4))
    with get_session() as session:
        session.add_all([
            User(id=vendedor_id, cognito_sub="vendedor@x.cl", email="vendedor@x.cl", role="SALES", status="ACTIVE"),
            User(id=admin_id, cognito_sub="admin@x.cl", email="admin@x.cl", role="ADMIN", status="ACTIVE"),
            User(id=uuid_mod.uuid4(), cognito_sub="baja@x.cl", email="baja@x.cl", role="ADMIN", status="DISABLED"),
            User(id=uuid_mod.uuid4(), cognito_sub="otro.vendedor@x.cl", email="otro.vendedor@x.cl", role="SALES", status="ACTIVE"),
            User(id=autor_id, cognito_sub="autor@x.cl", email="autor@x.cl", role="SUPERADMIN", status="ACTIVE"),
            User(id=previo_id, cognito_sub="previo@x.cl", email="previo@x.cl", role="SALES", status="ACTIVE"),
        ])
        company = Company(name="ACME SPA", referred_by_user_id=vendedor_id)
        session.add(company)
        session.flush()
        quote = session.get(QuoteRequest, uuid_mod.UUID(quote_id))
        quote.company_id = company.id
        quote.folio = "CO-000123"
        session.commit()

    enviados = []
    monkeypatch.setattr(quote_timeline_service, "encolar_comentario_interno_cotizacion",
                        lambda **kw: enviados.append(kw))
    previo = {**AUTOR, "id": str(previo_id)}
    quote_timeline_service.add_comment(quote_id, {"body": "Primero"}, user=previo)
    enviados.clear()

    autor = {**AUTOR, "id": str(autor_id), "given_name": "Ana", "family_name": "Soto"}
    quote_timeline_service.add_comment(quote_id, {"body": "Ojo con el despacho"}, user=autor)
    assert len(enviados) == 1
    aviso = enviados[0]
    assert sorted(aviso["staff_emails"]) == ["admin@x.cl", "previo@x.cl", "vendedor@x.cl"]
    assert aviso["company_name"] == "ACME SPA" and aviso["folio"] == "CO-000123"
    assert aviso["message"] == "Ojo con el despacho" and aviso["author_name"] == "Ana Soto"


def test_si_el_aviso_falla_el_comentario_igual_se_guarda(db, monkeypatch):
    get_session, quote_id = db

    def _falla(*a, **kw):
        raise RuntimeError("SQS caído")

    monkeypatch.setattr(quote_timeline_service, "_avisar_comentario", _falla)
    creado = quote_timeline_service.add_comment(quote_id, {"body": "Hola"}, user=AUTOR)
    assert creado["body"] == "Hola"
