"""Comprobante de transferencia de un pedido, para el panel y para APRO IA.

Lo usan ``quotes`` (dueño de la subida y del envío) y ``orders`` (detalle y
listado de pedidos). El link al archivo lo atiende siempre ``quotes``:
``GET /api/v1/quotes/transfer-receipts/{id}/file?token=``.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models.transfer_receipt import RECEIPT_SUBIENDO, TransferReceipt


def sign_receipt_token(receipt_id: str) -> str:
    """Token HMAC-SHA256 del link al comprobante (sin vencimiento)."""
    secret = (os.environ.get("QUOTES_PDF_LINK_SECRET") or "").strip()
    if not secret:
        return ""
    return hmac.new(
        secret.encode("utf-8"), f"comprobante:{receipt_id}".encode("utf-8"), hashlib.sha256
    ).hexdigest()


def verify_receipt_token(receipt_id: str, token: str | None) -> bool:
    """Compara en tiempo constante el token del comprobante."""
    expected = sign_receipt_token(receipt_id)
    if not expected or not token:
        return False
    return hmac.compare_digest(expected.encode(), token.strip().encode())


def receipt_file_url(receipt_id: str) -> str | None:
    """Link al archivo; ``None`` si falta configuración en este stack."""
    token = sign_receipt_token(receipt_id)
    base = (os.environ.get("QUOTES_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not token or not base:
        return None
    return f"{base}/api/v1/quotes/transfer-receipts/{receipt_id}/file?token={token}"


def current_receipts(
    session: Session, order_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, TransferReceipt]:
    """Comprobante vigente (el último subido) de cada pedido, en una consulta."""
    ids = list(order_ids)
    if not ids:
        return {}
    return {
        r.order_id: r
        for r in session.scalars(
            select(TransferReceipt)
            .where(
                TransferReceipt.order_id.in_(ids),
                TransferReceipt.status != RECEIPT_SUBIENDO,
            )
            .order_by(TransferReceipt.uploaded_at)
        )
    }


def panel_receipt(receipt: TransferReceipt | None) -> dict[str, Any] | None:
    """Lo que ve el equipo en el panel. No usar en respuestas al cliente."""
    if receipt is None:
        return None
    return {
        "id": str(receipt.id),
        "status": receipt.status,
        "file_name": receipt.file_name,
        "uploaded_at": receipt.uploaded_at.isoformat() if receipt.uploaded_at else None,
        "apro_ia_sent_at": (
            receipt.apro_ia_sent_at.isoformat() if receipt.apro_ia_sent_at else None
        ),
        "uploaded_by_name": receipt.uploaded_by_name,
        "file_url": receipt_file_url(str(receipt.id)),
    }
