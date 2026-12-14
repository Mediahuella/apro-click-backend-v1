"""Resumen comercial del dashboard (``dashboard_service.get_dashboard``).

Contra SQLite en memoria: un vendedor con cartera en la Empresa A, la Empresa B
fuera de su cartera. Se verifica el alcance (admin ve todo, SALES solo lo suyo,
admin filtrando por vendedor = lo mismo que ve el vendedor) y las cuentas de
ganadas/perdidas/vigentes, la venta neta y su cruce con las cotizaciones.
"""
from __future__ import annotations

import uuid as uuid_mod
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from database.base import Base
import database.models  # noqa: F401  registra todos los modelos en Base
from database.models.company import Company
from database.models.quote_request import QuoteRequest, QuoteRequestLine
from database.models.quote_timeline import QuoteTimelineEntry
from database.models.shopify_order import ShopifyOrder
from database.models.user import User
from database.models.user_company import UserCompany
from services import dashboard_service


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


AHORA = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
PERIODO = dashboard_service.Period(start=date(2026, 12, 1), end=date(2026, 12, 10))
SHOP = "aproclick.myshopify.com"


def _dt(dia: int, mes: int = 12) -> datetime:
    return datetime(2026, mes, dia, 15, 0, tzinfo=timezone.utc)


@pytest.fixture()
def escenario(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    @contextmanager
    def _get_session():
        session = Session(engine)
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(dashboard_service, "get_session", _get_session)

    with _get_session() as s:
        a = Company(id=uuid_mod.uuid4(), name="Empresa A")
        b = Company(id=uuid_mod.uuid4(), name="Empresa B")
        vendedor = User(
            id=uuid_mod.uuid4(), cognito_sub="sub-v", email="v@apro.cl",
            given_name="Ana", family_name="Pérez", role="SALES", status="ACTIVE",
        )
        s.add_all([a, b, vendedor])
        s.flush()
        s.add(UserCompany(user_id=vendedor.id, company_id=a.id))

        def quote(company, status, precio, *, creada, actualizada=None, order=None, folio=None):
            q = QuoteRequest(
                id=uuid_mod.uuid4(), company_id=company.id, shop_domain=SHOP,
                status=status, folio=folio, order_gid=order, validity_days=14,
                created_at=creada, updated_at=actualizada or creada,
            )
            q.lines.append(QuoteRequestLine(
                line_number=1, variant_gid="gid://shopify/ProductVariant/1",
                quantity=2, requested_unit_price=Decimal(precio),
            ))
            s.add(q)
            return q

        def pedido(company, oid, subtotal, financial, creado):
            s.add(ShopifyOrder(
                id=uuid_mod.uuid4(), shopify_order_id=oid, shop_domain=SHOP,
                company_id=company.id, order_name=f"#{oid}", financial_status=financial,
                subtotal_price=Decimal(subtotal), total_price=Decimal(subtotal) * Decimal("1.19"),
                created_at=creado, updated_at=creado,
            ))

        # Empresa A (cartera del vendedor)
        ganada = quote(a, "ACEPTADA", "1000", creada=_dt(2), order="gid://shopify/Order/1", folio="CO-1")
        pedido(a, "1", "2000", "paid", _dt(3))
        # Ganada en noviembre (hito de la línea de tiempo) y pagada en diciembre:
        # su venta cuenta como «ganada antes del período».
        previa = quote(a, "ACEPTADA", "500", creada=_dt(5, 11), actualizada=_dt(5),
                       order="gid://shopify/Order/2", folio="CO-2")
        pedido(a, "2", "1000", "paid", _dt(5))
        s.flush()
        s.add(QuoteTimelineEntry(
            quote_request_id=previa.id, kind="EVENT", event_type="status_changed",
            metadata_={"from": "INVOICE_SENT", "to": "ACEPTADA"},
            created_at=_dt(20, 11), updated_at=_dt(20, 11),
        ))
        # Venta directa, sin cotización.
        pedido(a, "3", "300", "paid", _dt(4))
        # Ganada en el período con pedido impago → saldo por facturar.
        quote(a, "ACEPTADA", "250", creada=_dt(6), order="gid://shopify/Order/4", folio="CO-4")
        pedido(a, "4", "500", "pending", _dt(7))
        # Perdida en el período, con hito de la línea de tiempo.
        perdida = quote(a, "RECHAZADA", "100", creada=_dt(1, 11), actualizada=_dt(9), folio="CO-5")
        s.flush()
        s.add(QuoteTimelineEntry(
            quote_request_id=perdida.id, kind="EVENT", event_type="status_changed",
            metadata_={"from": "COTIZADA", "to": "RECHAZADA"}, created_at=_dt(8), updated_at=_dt(8),
        ))
        # Vigente que vence pronto (creada el 25-11 + 14 días = 09-12).
        quote(a, "COTIZADA", "400", creada=_dt(25, 11), folio="CO-6")
        # Vigente con margen.
        quote(a, "SOLICITADA", "50", creada=_dt(9))

        # Empresa B (fuera de la cartera)
        quote(b, "ACEPTADA", "9000", creada=_dt(2), order="gid://shopify/Order/9", folio="CO-9")
        pedido(b, "9", "18000", "paid", _dt(2))

        s.commit()
        ids = {"vendedor": str(vendedor.id), "a": str(a.id), "ganada": str(ganada.id)}
    return ids


def _admin():
    return {"id": str(uuid_mod.uuid4()), "role": "ADMIN"}


def _sales(ids):
    return {"id": ids["vendedor"], "role": "SALES", "order_company_ids": [ids["a"]]}


def test_vendedor_ve_solo_su_cartera(escenario):
    data = dashboard_service.get_dashboard(user=_sales(escenario), period=PERIODO, now=AHORA)

    assert data["net_sales"] == {"amount": "3300", "orders": 3}
    assert data["won"] == {"amount": "2500", "count": 2, "unpaid_amount": "500"}
    assert data["lost"] == {"amount": "200", "count": 1}
    assert data["open"]["count"] == 2
    assert data["open"]["amount"] == "900"
    assert data["open"]["expiring_count"] == 1
    assert data["close_rate"] == {"rate": round(2 / 3, 4), "won": 2, "closed": 3}
    assert data["sales_breakdown"] == {
        "won_in_period": "2000",
        "won_before_period": "1000",
        "direct": "300",
        "total": "3300",
    }
    tipos = [(r["folio"], r["kind"]) for r in data["priority_quotes"]]
    assert tipos == [("CO-6", "EXPIRING"), ("CO-4", "UNPAID")]
    assert data["priority_quotes"][0]["alert"] == "Venció el 09-12"


def test_admin_ve_todo(escenario):
    data = dashboard_service.get_dashboard(user=_admin(), period=PERIODO, now=AHORA)
    assert data["scope"]["all_companies"] is True
    assert data["net_sales"]["amount"] == "21300"
    assert data["won"]["count"] == 3


def test_admin_filtrando_por_vendedor_ve_lo_mismo_que_el_vendedor(escenario):
    admin = dashboard_service.get_dashboard(
        user=_admin(), period=PERIODO, seller_id=escenario["vendedor"], now=AHORA
    )
    propio = dashboard_service.get_dashboard(user=_sales(escenario), period=PERIODO, now=AHORA)
    assert admin["scope"]["seller"] == {"id": escenario["vendedor"], "name": "Ana Pérez"}
    for clave in ("net_sales", "won", "lost", "open", "close_rate", "sales_breakdown"):
        assert admin[clave] == propio[clave]


def test_vendedor_no_puede_ampliar_su_alcance_con_seller_id(escenario):
    data = dashboard_service.get_dashboard(
        user=_sales(escenario), period=PERIODO, seller_id=str(uuid_mod.uuid4()), now=AHORA
    )
    assert data["net_sales"]["amount"] == "3300"


def test_parse_period_por_defecto_es_el_mes_en_curso():
    p = dashboard_service.parse_period(None, None, today=date(2026, 12, 14))
    assert (p.start, p.end) == (date(2026, 12, 1), date(2026, 12, 14))
    with pytest.raises(ValueError):
        dashboard_service.parse_period("2026-12-10", "2026-12-01")
    with pytest.raises(ValueError):
        dashboard_service.parse_period("10-12-2026", None)
