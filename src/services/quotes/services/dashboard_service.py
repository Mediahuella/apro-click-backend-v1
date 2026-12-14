"""Resumen comercial del dashboard del panel (``GET /api/v1/quotes/dashboard``).

Cruza cotizaciones (``quote_requests``) con pedidos (``shopify_orders``) en un
período. El alcance es el mismo que el listado de cotizaciones: SUPERADMIN/ADMIN
ven todo (y pueden acotar a un vendedor con ``seller_id``); SALES y
KPI_VISUALIZERS solo las empresas de su cartera (``user_companies``).

Definiciones (todas en CLP **netos**, sin IVA ni envío):

- **Venta neta**: ``subtotal_price`` de los pedidos **pagados**
  (``paid``/``partially_refunded``) creados en el período. La tienda B2B trabaja
  con precios netos, así que el subtotal de Shopify ya viene sin IVA; si falta,
  se usa ``total_price / 1,19``.
- **Monto de una cotización**: suma de cantidad × precio negociado (o el de
  catálogo si no se negoció) de sus líneas, igual que el subtotal del PDF.
- **Ganada**: ``ACEPTADA`` o ``PAGO_RECHAZADO`` (ya es pedido, solo falta el
  pago). **Perdida**: ``RECHAZADA``, ``EXPIRADA`` o ``ANULADA``. **Vigente**:
  ``SOLICITADA``, ``COTIZADA`` o ``INVOICE_SENT`` (foto al momento, no depende
  del período).
- **Fecha de cierre** de una ganada/perdida: el último hito de cambio de estado
  de la línea de tiempo hacia ese estado; si no hay (cotizaciones anteriores a
  la migración ``037``), la creación del pedido en ``shopify_orders`` y, por
  último, ``updated_at``.
- **Vencimiento** de una vigente: fecha del PDF (o de creación si aún no tiene)
  + ``validity_days``.

No hay meta de venta, costos de producto ni motivos de pérdida en el sistema:
por eso el resumen no trae cumplimiento de meta, margen ni motivos.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from database.engine import get_session
from database.models.quote_request import QuoteRequest
from database.models.quote_timeline import ORDER_GID_PREFIX, QuoteTimelineEntry
from database.models.shopify_order import ShopifyOrder
from database.models.user import User
from database.models.user_company import UserCompany
from utils.cognito_quote_access import accessible_company_uuids, is_platform_admin

#: Zona horaria en que se interpretan las fechas del período.
TZ = ZoneInfo("America/Santiago")

OPEN_STATUSES = ("SOLICITADA", "COTIZADA", "INVOICE_SENT")
WON_STATUSES = ("ACEPTADA", "PAGO_RECHAZADO")
LOST_STATUSES = ("RECHAZADA", "EXPIRADA", "ANULADA")
PAID_FINANCIAL_STATUSES = ("paid", "partially_refunded")

IVA = Decimal("1.19")
#: Días hacia adelante en que una cotización vigente se considera «por vencer».
EXPIRING_DAYS = 7
#: Máximo de filas de «Cotizaciones para priorizar».
PRIORITY_LIMIT = 15
#: Período más largo que se acepta (evita barridos de toda la historia).
MAX_PERIOD_DAYS = 400


@dataclass(frozen=True)
class Period:
    start: date
    end: date  # inclusive

    @property
    def start_dt(self) -> datetime:
        return datetime.combine(self.start, time.min, tzinfo=TZ)

    @property
    def end_dt(self) -> datetime:
        """Límite exclusivo: medianoche del día siguiente a ``end``."""
        return datetime.combine(self.end + timedelta(days=1), time.min, tzinfo=TZ)

    def contains(self, moment: datetime | None) -> bool:
        if moment is None:
            return False
        moment = _aware(moment)
        return self.start_dt <= moment < self.end_dt


def parse_period(raw_from: str | None, raw_to: str | None, *, today: date | None = None) -> Period:
    """Período del query (``AAAA-MM-DD``, ambos inclusive). Por defecto, el mes en curso."""
    hoy = today or datetime.now(TZ).date()
    try:
        start = date.fromisoformat(raw_from.strip()) if raw_from and raw_from.strip() else hoy.replace(day=1)
        end = date.fromisoformat(raw_to.strip()) if raw_to and raw_to.strip() else hoy
    except ValueError as e:
        raise ValueError("from y to deben tener formato AAAA-MM-DD") from e
    if end < start:
        raise ValueError("La fecha de término no puede ser anterior a la de inicio")
    if (end - start).days > MAX_PERIOD_DAYS:
        raise ValueError(f"El período no puede superar {MAX_PERIOD_DAYS} días")
    return Period(start=start, end=end)


def _aware(moment: datetime) -> datetime:
    # SQLite (tests) devuelve fechas sin zona; en PostgreSQL vienen en UTC.
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _money(value: Decimal) -> str:
    return str(value.quantize(Decimal("1")))


def quote_net_amount(quote: QuoteRequest) -> Decimal:
    total = Decimal("0")
    for ln in quote.lines or []:
        unit = ln.negotiated_unit_price
        if unit is None:
            unit = ln.requested_unit_price
        if unit is None:
            continue
        total += Decimal(unit) * Decimal(int(ln.quantity or 0))
    return total


def order_net_amount(order: ShopifyOrder) -> Decimal:
    if order.subtotal_price is not None:
        return Decimal(order.subtotal_price)
    if order.total_price is not None:
        return Decimal(order.total_price) / IVA
    return Decimal("0")


def _order_id(order_gid: str | None) -> str | None:
    if not order_gid:
        return None
    return str(order_gid).rsplit("/", 1)[-1] or None


def _is_paid(order: ShopifyOrder | None) -> bool:
    return order is not None and (order.financial_status or "").lower() in PAID_FINANCIAL_STATUSES


def _expires_at(quote: QuoteRequest) -> datetime:
    base = _aware(quote.pdf_generated_at or quote.created_at)
    return base + timedelta(days=int(quote.validity_days or 0))


def _company_scope(session, user: dict, seller_id: str | None) -> list[uuid.UUID] | None:
    """Empresas visibles. ``None`` = sin restricción (admin sin filtro de vendedor)."""
    if not is_platform_admin(user):
        return list(accessible_company_uuids(user))
    if not seller_id:
        return None
    try:
        sid = uuid.UUID(str(seller_id))
    except ValueError as e:
        raise ValueError("seller_id inválido") from e
    return list(
        session.scalars(select(UserCompany.company_id).where(UserCompany.user_id == sid)).all()
    )


def _closing_dates(session, quote_ids: list[uuid.UUID]) -> dict[uuid.UUID, datetime]:
    """Último cambio de estado hacia un estado de cierre, por cotización."""
    if not quote_ids:
        return {}
    cierres = set(WON_STATUSES) | set(LOST_STATUSES)
    out: dict[uuid.UUID, datetime] = {}
    rows = session.scalars(
        select(QuoteTimelineEntry).where(
            QuoteTimelineEntry.quote_request_id.in_(quote_ids),
            QuoteTimelineEntry.event_type == "status_changed",
        )
    ).all()
    for entry in rows:
        meta = entry.metadata_ or {}
        if meta.get("to") not in cierres:
            continue
        momento = _aware(entry.created_at)
        previo = out.get(entry.quote_request_id)
        if previo is None or momento > previo:
            out[entry.quote_request_id] = momento
    return out


def _next_action(quote: QuoteRequest, order: ShopifyOrder | None) -> str:
    if quote.status in WON_STATUSES:
        if quote.status == "PAGO_RECHAZADO":
            return "Revisar el pago rechazado con el cliente"
        if order is None:
            return "Revisar el pedido en Shopify"
        return "Seguir el pago del pedido"
    apro = (quote.apro_ia_status or "").strip().lower()
    if apro.startswith("pendiente"):
        return "Esperar aprobación en APRO"
    if quote.status == "SOLICITADA":
        return "Preparar y enviar la cotización"
    if quote.status == "COTIZADA":
        return "Confirmar aprobación con el cliente"
    return "Seguir el pago del cliente"


def _alert_label(expires: datetime, now: datetime) -> str:
    dia = expires.astimezone(TZ).date()
    hoy = now.astimezone(TZ).date()
    if dia < hoy:
        return f"Venció el {dia.strftime('%d-%m')}"
    if dia == hoy:
        return "Vence hoy"
    return f"Vence el {dia.strftime('%d-%m')}"


def get_dashboard(
    *,
    user: dict,
    period: Period,
    seller_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    ahora = _aware(now) if now else datetime.now(timezone.utc)
    with get_session() as session:
        companies = _company_scope(session, user, seller_id)

        def _quotes_scope(stmt):
            if companies is None:
                return stmt
            return stmt.where(QuoteRequest.company_id.in_(companies or [uuid.uuid4()]))

        def _orders_scope(stmt):
            if companies is None:
                return stmt
            return stmt.where(ShopifyOrder.company_id.in_(companies or [uuid.uuid4()]))

        # Pedidos pagados del período: la venta neta.
        period_orders = list(
            session.scalars(
                _orders_scope(
                    select(ShopifyOrder).where(
                        ShopifyOrder.created_at >= period.start_dt,
                        ShopifyOrder.created_at < period.end_dt,
                    )
                )
            ).all()
        )
        paid_orders = [o for o in period_orders if _is_paid(o)]
        paid_gids = [f"{ORDER_GID_PREFIX}{o.shopify_order_id}" for o in paid_orders]

        # Cotizaciones relevantes: vigentes, tocadas desde el inicio del período
        # (pueden haberse cerrado en él) o enlazadas a un pedido pagado del período.
        quotes = list(
            session.scalars(
                _quotes_scope(
                    select(QuoteRequest)
                    .options(selectinload(QuoteRequest.lines), selectinload(QuoteRequest.company))
                    .where(
                        or_(
                            QuoteRequest.status.in_(OPEN_STATUSES),
                            QuoteRequest.updated_at >= period.start_dt,
                            QuoteRequest.order_gid.in_(paid_gids or ["-"]),
                        )
                    )
                )
            ).all()
        )

        # Pedidos de las cotizaciones (para fecha de cierre y saldo por facturar).
        order_ids = {oid for q in quotes if (oid := _order_id(q.order_gid))}
        orders_by_id: dict[str, ShopifyOrder] = {}
        if order_ids:
            for o in session.scalars(
                select(ShopifyOrder).where(ShopifyOrder.shopify_order_id.in_(list(order_ids)))
            ).all():
                orders_by_id[str(o.shopify_order_id)] = o

        cerrados = _closing_dates(
            session,
            [q.id for q in quotes if q.status in WON_STATUSES or q.status in LOST_STATUSES],
        )

        def _closed_at(q: QuoteRequest) -> datetime:
            if q.id in cerrados:
                return cerrados[q.id]
            order = orders_by_id.get(_order_id(q.order_gid) or "")
            if q.status in WON_STATUSES and order is not None:
                return _aware(order.created_at)
            return _aware(q.updated_at)

        won_amount = Decimal("0")
        won_count = 0
        won_unpaid_amount = Decimal("0")
        lost_amount = Decimal("0")
        lost_count = 0
        open_amount = Decimal("0")
        open_count = 0
        expiring_count = 0
        won_in_period_gids: set[str] = set()
        priority: list[tuple[int, datetime, dict[str, Any]]] = []
        limite_vencer = ahora + timedelta(days=EXPIRING_DAYS)

        for q in quotes:
            monto = quote_net_amount(q)
            order = orders_by_id.get(_order_id(q.order_gid) or "")
            base_row = {
                "id": str(q.id),
                "folio": q.folio or q.apro_ia_folio,
                "company_id": str(q.company_id) if q.company_id else None,
                "company_name": q.company.name if q.company else q.requested_by_name,
                "status": q.status,
                "apro_ia_status": q.apro_ia_status,
                "net_amount": _money(monto),
            }
            if q.status in OPEN_STATUSES:
                open_count += 1
                open_amount += monto
                vence = _expires_at(q)
                if vence <= limite_vencer:
                    expiring_count += 1
                    priority.append(
                        (
                            0,
                            vence,
                            {
                                **base_row,
                                "kind": "EXPIRING",
                                "alert": _alert_label(vence, ahora),
                                "expires_at": vence.isoformat(),
                                "next_action": _next_action(q, order),
                            },
                        )
                    )
            elif q.status in WON_STATUSES:
                cierre = _closed_at(q)
                if period.contains(cierre):
                    won_count += 1
                    won_amount += monto
                    if q.order_gid:
                        won_in_period_gids.add(q.order_gid)
                    if not _is_paid(order):
                        won_unpaid_amount += monto
                if not _is_paid(order):
                    priority.append(
                        (
                            1,
                            cierre,
                            {
                                **base_row,
                                "kind": "UNPAID",
                                "alert": "Saldo por facturar",
                                "order_name": order.order_name if order else None,
                                "next_action": _next_action(q, order),
                            },
                        )
                    )
            elif q.status in LOST_STATUSES:
                if period.contains(_closed_at(q)):
                    lost_count += 1
                    lost_amount += monto

        # Cruce de la venta neta con su origen.
        quote_gids = {q.order_gid for q in quotes if q.order_gid}
        sales_won_in_period = Decimal("0")
        sales_won_before = Decimal("0")
        sales_direct = Decimal("0")
        for o in paid_orders:
            gid = f"{ORDER_GID_PREFIX}{o.shopify_order_id}"
            monto = order_net_amount(o)
            if gid in won_in_period_gids:
                sales_won_in_period += monto
            elif gid in quote_gids:
                sales_won_before += monto
            else:
                sales_direct += monto
        net_sales = sales_won_in_period + sales_won_before + sales_direct

        cerradas = won_count + lost_count
        priority.sort(key=lambda t: (t[0], t[1]))
        seller = _seller_info(session, seller_id) if is_platform_admin(user) and seller_id else None

    return {
        "period": {"from": period.start.isoformat(), "to": period.end.isoformat()},
        "scope": {
            "all_companies": companies is None,
            "seller": seller,
        },
        "net_sales": {"amount": _money(net_sales), "orders": len(paid_orders)},
        "won": {
            "amount": _money(won_amount),
            "count": won_count,
            "unpaid_amount": _money(won_unpaid_amount),
        },
        "lost": {"amount": _money(lost_amount), "count": lost_count},
        "open": {
            "amount": _money(open_amount),
            "count": open_count,
            "expiring_count": expiring_count,
            "expiring_days": EXPIRING_DAYS,
        },
        "close_rate": {
            "rate": round(won_count / cerradas, 4) if cerradas else None,
            "won": won_count,
            "closed": cerradas,
        },
        "sales_breakdown": {
            "won_in_period": _money(sales_won_in_period),
            "won_before_period": _money(sales_won_before),
            "direct": _money(sales_direct),
            "total": _money(net_sales),
        },
        "priority_quotes": [row for _, _, row in priority[:PRIORITY_LIMIT]],
    }


def _seller_info(session, seller_id: str) -> dict[str, Any] | None:
    try:
        sid = uuid.UUID(str(seller_id))
    except ValueError:
        return None
    row = session.get(User, sid)
    if row is None:
        return None
    nombre = " ".join(p for p in (row.given_name, row.family_name) if p).strip()
    return {"id": str(row.id), "name": nombre or row.email}

