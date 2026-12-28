"""Orden de compra (OC) que el cliente adjunta al pagar con crédito.

La sube la extensión de checkout ``orden-compra`` antes de que exista el pedido,
así que no hay nada que registrar en la BD: el archivo queda en S3 y la
extensión escribe el número y el link como atributos del pedido (``OC`` y
``OC Archivo``), que es de donde los toma APRO IA.

El link lleva un token HMAC de la ruta del archivo, sin vencimiento: APRO IA lo
abre después, sin sesión. Cambiar ``QUOTES_PDF_LINK_SECRET`` invalida los
emitidos.
"""
from __future__ import annotations

import os
import re
import uuid
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import select

from database.engine import get_session
from database.models.company import Company
from services import s3_uploads
from utils.quotes_api_key import sign_purchase_order_token, verify_purchase_order_token

#: Solo se reciben PDF. ``jpg``/``png`` siguen en la ruta para que abran los links
#: de pedidos anteriores al 28-12-2026.
_CONTENT_TYPE = "application/pdf"
_KEY_RE = re.compile(r"^oc/(\d+)/[0-9a-f-]{36}\.(pdf|jpg|png)$")


class PurchaseOrderNotFoundError(LookupError):
    """El archivo no existe, o es de otra empresa."""


def _numeric_id(shopify_company_id: str) -> str:
    return str(shopify_company_id).rsplit("/", 1)[-1]


def create_upload(shopify_company_id: str, body: dict[str, Any]) -> dict[str, Any]:
    if str(body.get("content_type") or "").strip().lower() != _CONTENT_TYPE:
        raise ValueError("La orden de compra debe ser un archivo PDF")
    empresa = _numeric_id(shopify_company_id)
    with get_session() as session:
        payment_type = session.scalar(
            select(Company.payment_type).where(Company.shopify_company_id == empresa)
        )
    if payment_type != "CREDIT":
        raise ValueError("La empresa no tiene crédito habilitado")
    key = f"oc/{empresa}/{uuid.uuid4()}.pdf"
    return {
        "key": key,
        "upload": s3_uploads.presigned_form(s3_uploads.bucket(), key, _CONTENT_TYPE),
    }


def confirm_upload(shopify_company_id: str, body: dict[str, Any]) -> dict[str, Any]:
    key = str(body.get("key") or "")
    partes = _KEY_RE.match(key)
    if not partes or partes[1] != _numeric_id(shopify_company_id):
        raise PurchaseOrderNotFoundError("Archivo no encontrado")
    if partes[2] != "pdf":
        raise ValueError("La orden de compra debe ser un archivo PDF")
    s3_uploads.verify_upload(s3_uploads.bucket(), key, _CONTENT_TYPE)
    token = sign_purchase_order_token(key)
    if not token:
        raise RuntimeError("QUOTES_PDF_LINK_SECRET no está configurado en el entorno")
    base = (os.environ.get("QUOTES_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    query = urlencode({"key": key, "token": token})
    return {"file_url": f"{base}/api/v1/quotes/purchase-orders/file?{query}"}


def file_redirect_url(key: str, token: str | None) -> str:
    """URL prefirmada de corta duración para el link estable del pedido."""
    if not _KEY_RE.match(key) or not verify_purchase_order_token(key, token):
        raise PurchaseOrderNotFoundError("Archivo no encontrado")
    return s3_uploads.download_url(s3_uploads.bucket(), key)
