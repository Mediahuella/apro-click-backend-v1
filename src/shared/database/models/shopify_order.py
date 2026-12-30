"""Shopify order snapshot — synced via webhooks; intervención en PENDING."""
from __future__ import annotations

import uuid as uuid_mod
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    Text,
    Uuid,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from database.base import Base, DictMixin, TimestampMixin


class _ShopifyOrderIdAsText(TypeDecorator[str]):
    """Shopify envía `id` numérico en JSON; en BD debe persistirse como texto."""

    impl = String(128)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> str | None:
        if value is None:
            return None
        s = str(value).strip()
        if not s:
            raise ValueError("shopify_order_id no puede estar vacío")
        return s

    def process_result_value(self, value: Any, dialect: Any) -> str | None:
        if value is None:
            return None
        return str(value)


#: Nombre con el que Shopify identifica el medio de pago manual de transferencia.
#: El cliente lo ve traducido en el checkout, pero la API siempre reporta este valor.
#: Es el mismo gateway que dispara el webhook de transferencias de APRO IA.
BANK_TRANSFER_GATEWAY = "bank deposit"
#: Pedido que no pasó por el checkout (creado desde una cotización del panel):
#: Shopify no sabe cómo se pagará, y lo habitual es una transferencia.
MANUAL_GATEWAY = "manual"


class ShopifyOrder(Base, TimestampMixin, DictMixin):
    __tablename__ = "shopify_orders"
    __table_args__ = (
        CheckConstraint(
            "internal_status IN ('PENDING', 'CLOSED')",
            name="ck_shopify_orders_internal_status",
        ),
        UniqueConstraint(
            "shop_domain",
            "shopify_order_id",
            name="uq_shopify_orders_shop_order",
        ),
    )

    id: Mapped[uuid_mod.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid_mod.uuid4
    )
    shopify_order_id: Mapped[str] = mapped_column(
        _ShopifyOrderIdAsText(), nullable=False, index=True
    )
    shop_domain: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    company_id: Mapped[uuid_mod.UUID | None] = mapped_column(
        Uuid, ForeignKey("companies.id"), nullable=True, index=True
    )
    order_name: Mapped[str] = mapped_column(
        String(64), nullable=False, default=""
    )
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: ``active_history`` en ``financial_status``/``fulfillment_status``/
    #: ``pickup_ready_at``: alimentan la línea de tiempo de la cotización
    #: (``quote_timeline.ORDER_TRACKED_COLUMNS``).
    financial_status: Mapped[str | None] = mapped_column(
        String(64), nullable=True, active_history=True
    )
    fulfillment_status: Mapped[str | None] = mapped_column(
        String(64), nullable=True, active_history=True
    )
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    subtotal_price: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 4), nullable=True
    )
    total_price: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 4), nullable=True
    )
    internal_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="PENDING"
    )
    shopify_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    intervention_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_intervened_by_user_id: Mapped[uuid_mod.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id"), nullable=True
    )
    line_items: Mapped[list | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Líneas del pedido (título, cantidad, SKU, precios) para listados/UI.",
    )
    shipping_lines: Mapped[list | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Líneas de envío (título, precio, código) sincronizadas desde Shopify.",
    )
    payment_gateway_names: Mapped[list | None] = mapped_column(
        JSONB,
        nullable=True,
        doc=(
            "Medios de pago del pedido tal como los nombra Shopify "
            "(`payment_gateway_names`), ej. ['Bank Deposit'], "
            "['Transbank Webpay']. Un pedido puede tener más de uno."
        ),
    )
    pickup_date: Mapped[date | None] = mapped_column(
        Date,
        nullable=True,
        index=True,
        doc=(
            "Fecha de retiro en tienda elegida en el checkout (atributo "
            "`fecha_retiro` de la extensión `fecha-retiro`). NULL = despacho."
        ),
    )
    pickup_location: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Sucursal de retiro (atributo `sucursal_retiro`).",
    )
    shipping_address: Mapped[dict | None] = mapped_column(
        JSONB,
        nullable=True,
        doc=(
            "Dirección de despacho (nombre, empresa, calle, comuna, región, "
            "teléfono…). `{}` = el pedido no tiene (retiro en tienda); NULL = "
            "pedido anterior a la migración 033, el detalle la completa desde Shopify."
        ),
    )
    pickup_ready_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        active_history=True,
        doc=(
            "Cuándo se marcó «listo para retiro» desde el panel "
            "(Shopify avisa al cliente). NULL = aún no está listo."
        ),
    )
    source_tag: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
        doc=(
            "Origen del pedido cuando viene de una integración externa "
            "(``VAMBEE_IA``). Sale del atributo ``Origen`` que hereda del Draft "
            "Order o de la cotización enlazada. NULL = tienda/panel."
        ),
    )

    company = relationship("Company", back_populates="shopify_orders")
    last_intervened_by_user = relationship(
        "User", foreign_keys=[last_intervened_by_user_id]
    )

    @property
    def is_bank_transfer(self) -> bool:
        """``True`` si el pedido se paga con transferencia bancaria."""
        gateways = self.payment_gateway_names
        return isinstance(gateways, list) and any(
            str(g).strip().lower() == BANK_TRANSFER_GATEWAY for g in gateways if g
        )

    @property
    def admits_transfer_receipt(self) -> bool:
        """El equipo puede subirle un comprobante de transferencia."""
        gateways = self.payment_gateway_names
        manual = isinstance(gateways, list) and any(
            str(g).strip().lower() == MANUAL_GATEWAY for g in gateways if g
        )
        return self.financial_status == "pending" and (self.is_bank_transfer or manual)

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        for k, v in list(data.items()):
            if isinstance(v, Decimal):
                data[k] = str(v) if v is not None else None
        soid = data.get("shopify_order_id")
        if soid is not None:
            data["shopify_order_id"] = str(soid)
        raw_lines = data.get("line_items")
        if raw_lines is None:
            data["line_items"] = []
        elif isinstance(raw_lines, list):
            normalized: list[dict[str, Any]] = []
            for li in raw_lines:
                if not isinstance(li, dict):
                    continue
                item = dict(li)
                for key in ("id", "product_id", "variant_id"):
                    if item.get(key) is not None:
                        item[key] = str(item[key])
                normalized.append(item)
            data["line_items"] = normalized

        gateways = data.get("payment_gateway_names")
        gateways = [str(g) for g in gateways if g] if isinstance(gateways, list) else []
        data["payment_gateway_names"] = gateways
        # La UI no debería tener que conocer el nombre interno del gateway.
        data["is_bank_transfer"] = self.is_bank_transfer
        data["admits_transfer_receipt"] = self.admits_transfer_receipt

        # Nombre de la empresa CRM: sin esto el frontend tiene que cruzar el UUID
        # contra su propio listado de empresas, que viene paginado y deja pedidos
        # mostrando el UUID pelado cuando la empresa cae fuera de la página.
        data["company_name"] = self.company.name if self.company else None
        pickup = data.get("pickup_date")
        data["pickup_date"] = pickup.isoformat() if isinstance(pickup, date) else None
        return data
