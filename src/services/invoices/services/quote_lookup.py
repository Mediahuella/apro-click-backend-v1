"""Resuelve las Órdenes de Compra de una empresa B2B para buscar sus facturas.

El DMS de APRO identifica cada factura por una OC, y hay dos orígenes:

- **Cotizaciones:** cada ``QuoteRequest`` sincronizada con APRO IA tiene un
  ``apro_ia_folio`` (``AC-NNNNNN``). Si el Draft Order ya es pedido
  (``order_gid``), se resuelve además su número (``#1061``) para mostrarlo.
- **Compras directas del checkout** (sin cotización): APRO las factura con la
  OC ``AC-<número de pedido>``, sin ceros a la izquierda (el pedido ``#1155`` →
  ``AC-1155``). Los pedidos que vienen de una cotización no se repiten: se
  buscan por el folio de la cotización.
"""
from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path

service_root = Path(__file__).resolve().parent.parent
if str(service_root) not in sys.path:
    sys.path.insert(0, str(service_root))

lambda_root = "/var/task"
if lambda_root not in sys.path:
    sys.path.insert(0, lambda_root)

possible_shared_paths = [
    Path("/var/task/shared"),
    service_root / "shared",
]
for path in possible_shared_paths:
    if path.exists() and (path / "database").exists():
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
        break

from database.engine import get_session
from database.models.company import Company
from database.models.quote_request import QuoteRequest
from database.models.shopify_order import ShopifyOrder
from sqlalchemy import or_, select

_ORDER_GID_RE = re.compile(r"(\d+)\s*$")
_ORDER_NUMBER_RE = re.compile(r"(\d+)")

#: Pedidos que nunca se facturan: no vale la pena gastar una consulta al DMS.
_SIN_FACTURA = ("voided",)


def _order_numeric_id(order_gid: str | None) -> str | None:
    if not order_gid:
        return None
    m = _ORDER_GID_RE.search(order_gid)
    return m.group(1) if m else None


def oc_de_pedido(order_name: str | None) -> str | None:
    """OC con la que APRO factura una compra del checkout: ``#1155`` → ``AC-1155``."""
    m = _ORDER_NUMBER_RE.search(order_name or "")
    return f"AC-{int(m.group(1))}" if m else None


def combinar_ocs(
    cotizaciones: list[tuple[datetime, dict[str, str | None]]],
    pedidos: list[tuple[datetime, dict[str, str | None]]],
    *,
    limit: int,
) -> list[dict[str, str | None]]:
    """Mezcla las OC de cotizaciones y de pedidos, las más recientes primero.

    Descarta OC repetidas (la primera que aparece manda) y corta en ``limit``.
    """
    todas = sorted(cotizaciones + pedidos, key=lambda par: par[0], reverse=True)
    vistas: set[str] = set()
    out: list[dict[str, str | None]] = []
    for _, oc in todas:
        folio = oc.get("oc_folio")
        if not folio or folio in vistas:
            continue
        vistas.add(folio)
        out.append(oc)
        if len(out) >= limit:
            break
    return out


def list_oc_folios(
    shopify_company_id: str, *, limit: int = 20
) -> list[dict[str, str | None]]:
    """Devuelve las OC más recientes de la empresa.

    ``[{quote_folio, oc_folio, order_name}]``: ``quote_folio`` va ``None`` en las
    compras directas del checkout y ``order_name`` (ej. ``#1061``) va ``None`` si
    la cotización todavía no se convirtió en pedido.
    """
    shopify_company_id = str(shopify_company_id or "").strip()
    if not shopify_company_id:
        return []
    with get_session() as session:
        quotes = session.scalars(
            select(QuoteRequest)
            .where(
                QuoteRequest.shopify_company_id == shopify_company_id,
                QuoteRequest.apro_ia_folio.is_not(None),
            )
            .order_by(QuoteRequest.created_at.desc())
            .limit(limit)
        ).all()
        quotes = [q for q in quotes if q.apro_ia_folio]

        # Pedidos que vienen de cualquier cotización de la empresa (no solo de
        # las `limit` más recientes): esos se buscan por el folio de la
        # cotización, no como compra directa.
        pedidos_de_cotizacion = {
            oid
            for oid in (
                _order_numeric_id(gid)
                for gid in session.scalars(
                    select(QuoteRequest.order_gid).where(
                        QuoteRequest.shopify_company_id == shopify_company_id,
                        QuoteRequest.order_gid.is_not(None),
                    )
                ).all()
            )
            if oid
        }

        orders = session.scalars(
            select(ShopifyOrder)
            .join(Company, Company.id == ShopifyOrder.company_id)
            .where(
                Company.shopify_company_id == shopify_company_id,
                ShopifyOrder.order_name != "",
                or_(
                    ShopifyOrder.financial_status.is_(None),
                    ShopifyOrder.financial_status.not_in(_SIN_FACTURA),
                ),
            )
            .order_by(ShopifyOrder.created_at.desc())
            .limit(limit + len(pedidos_de_cotizacion))
        ).all()
        order_names = {o.shopify_order_id: o.order_name for o in orders}

        faltan = {
            oid
            for oid in (_order_numeric_id(q.order_gid) for q in quotes)
            if oid and oid not in order_names
        }
        if faltan:
            order_names.update(
                {
                    o.shopify_order_id: o.order_name
                    for o in session.scalars(
                        select(ShopifyOrder).where(
                            ShopifyOrder.shopify_order_id.in_(faltan)
                        )
                    ).all()
                }
            )

        de_cotizaciones = [
            (
                q.created_at,
                {
                    "quote_folio": q.folio,
                    "oc_folio": q.apro_ia_folio,
                    "order_name": order_names.get(_order_numeric_id(q.order_gid) or ""),
                },
            )
            for q in quotes
        ]
        directos = [
            (
                o.created_at,
                {"quote_folio": None, "oc_folio": oc_de_pedido(o.order_name), "order_name": o.order_name},
            )
            for o in orders
            if o.shopify_order_id not in pedidos_de_cotizacion
        ]
        return combinar_ocs(de_cotizaciones, directos, limit=limit)
