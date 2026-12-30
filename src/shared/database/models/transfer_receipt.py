"""Comprobante de transferencia (``transfer_receipts``).

Lo sube el cliente desde su cuenta o el equipo desde el panel.

Un pedido puede tener varios: el cliente puede reemplazar uno equivocado o
subir otro si APRO IA rechazó el pago. El vigente es el más reciente que se
terminó de subir.
"""
from __future__ import annotations

import uuid as uuid_mod
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database.base import Base, DictMixin, TimestampMixin

#: Se pidió el link de subida, pero el archivo aún no está confirmado.
RECEIPT_SUBIENDO = "SUBIENDO"
#: Archivo guardado y validado; a la espera de que APRO IA confirme el pago.
RECEIPT_RECIBIDO = "RECIBIDO"
#: APRO IA confirmó o rechazó el pago (webhook de transferencias).
RECEIPT_APROBADO = "APROBADO"
RECEIPT_RECHAZADO = "RECHAZADO"


class TransferReceipt(Base, TimestampMixin, DictMixin):
    __tablename__ = "transfer_receipts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('SUBIENDO', 'RECIBIDO', 'APROBADO', 'RECHAZADO')",
            name="ck_transfer_receipts_status",
        ),
    )

    id: Mapped[uuid_mod.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid_mod.uuid4
    )
    order_id: Mapped[uuid_mod.UUID] = mapped_column(
        Uuid,
        ForeignKey("shopify_orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=RECEIPT_SUBIENDO
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    s3_bucket: Mapped[str] = mapped_column(String(255), nullable=False)
    s3_key: Mapped[str] = mapped_column(String(512), nullable=False)
    uploaded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Cuándo se entregó a APRO IA. ``NULL`` = pendiente de envío.
    apro_ia_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Error del último intento de envío a APRO IA.
    apro_ia_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Folio de la transferencia en APRO IA con que se aprobó o rechazó.
    transfer_folio: Mapped[str | None] = mapped_column(String(64), nullable=True)

    #: Usuario del panel que lo subió. ``NULL`` en ambas = lo subió el cliente.
    uploaded_by_user_id: Mapped[uuid_mod.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    uploaded_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    order = relationship("ShopifyOrder")
