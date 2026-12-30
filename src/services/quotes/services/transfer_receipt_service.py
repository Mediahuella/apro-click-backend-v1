"""Comprobantes de transferencia: los sube el cliente o el equipo desde el panel.

Flujo (página «Comprobantes», extensión ``comprobantes-cliente``):

1. ``list_pending_orders``: pedidos de la empresa pagados con transferencia que
   siguen pendientes, cada uno con su comprobante vigente.
2. ``create_upload``: valida el pedido y entrega un formulario prefirmado de S3
   para que el navegador suba el archivo directo (la Lambda no acepta más de
   6 MB por petición).
3. ``confirm_upload``: comprueba que el archivo llegó y es lo que dice ser, lo
   deja ``RECIBIDO``, avisa al equipo por correo y encarga el envío a APRO IA.

A APRO IA se le envía un JSON con el pedido y un link estable al archivo
(``file_redirect_url``), no el archivo. Lo hace otra Lambda en segundo plano
(``handlers/transfer_receipts.py``), porque APRO IA puede tardar más de 30 s en
responder. El envío es best-effort y va al ambiente
``APRO_IA_RECEIPTS_ENV`` (``qa`` por defecto). En QA solo se envían los de las
empresas de ``APRO_IA_QA_ALLOWED_RUTS``: los del resto quedan pendientes
(``apro_ia_sent_at`` nulo) y ``scripts/enviar_comprobantes_pendientes.py`` los
envía cuando se active producción.

Desde el panel (``*_panel``) el flujo es el mismo, pero acotado a las empresas del
usuario y dejando registrado quién lo subió.

El resultado lo trae el webhook de transferencias (``apply_transfer_result``).
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from sqlalchemy import and_, func, select, true
from sqlalchemy.orm import Session, selectinload

from database.engine import get_session
from database.models.company import Company
from database.models.quote_timeline import user_display_name
from database.models.shopify_order import ShopifyOrder
from database.models.transfer_receipt import (
    RECEIPT_APROBADO,
    RECEIPT_RECHAZADO,
    RECEIPT_RECIBIDO,
    RECEIPT_SUBIENDO,
    TransferReceipt,
)
from database.models.user import User
from notifications.sqs_publisher import encolar_comprobante_transferencia
from receipts import (
    current_receipts,
    panel_receipt,
    receipt_file_url,
    verify_receipt_token,
)
from services import apro_ia_client, s3_uploads
from utils.cognito_quote_access import accessible_company_uuids, is_platform_admin

logger = Logger()

#: Tope de subidas por pedido: el endpoint es público (``X-Api-Key``).
MAX_UPLOADS_PER_ORDER = 10


class ReceiptNotFoundError(LookupError):
    """El pedido o el comprobante no existe, o es de otra empresa."""


def _uuid(value: Any) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError as e:
        raise ReceiptNotFoundError("Comprobante o pedido no encontrado") from e


def _receipt_payload(receipt: TransferReceipt | None) -> dict[str, Any] | None:
    """Lo que ve el cliente: nada de S3 ni de errores internos."""
    if receipt is None:
        return None
    return {
        "id": str(receipt.id),
        "status": receipt.status,
        "file_name": receipt.file_name,
        "uploaded_at": receipt.uploaded_at.isoformat() if receipt.uploaded_at else None,
    }


def _orders_query(shopify_company_id: str):
    return (
        select(ShopifyOrder)
        .join(Company, Company.id == ShopifyOrder.company_id)
        .where(
            Company.shopify_company_id == shopify_company_id,
            ShopifyOrder.financial_status == "pending",
        )
    )


def list_pending_orders(shopify_company_id: str) -> dict[str, Any]:
    with get_session() as session:
        orders = [
            o
            for o in session.scalars(
                _orders_query(shopify_company_id).order_by(ShopifyOrder.created_at.desc())
            )
            if o.is_bank_transfer
        ]
        vigentes = current_receipts(session, [o.id for o in orders])
        return {
            "items": [
                {
                    "id": str(o.id),
                    "shopify_order_id": o.shopify_order_id,
                    "order_name": o.order_name,
                    "created_at": o.created_at.isoformat() if o.created_at else None,
                    "total_price": str(o.total_price) if o.total_price is not None else None,
                    "receipt": _receipt_payload(vigentes.get(o.id)),
                }
                for o in orders
            ]
        }


def _alcance_panel(user: dict[str, Any]):
    """Pedidos que el usuario puede gestionar: todos, o los de su cartera."""
    if is_platform_admin(user):
        return true()
    return ShopifyOrder.company_id.in_(accessible_company_uuids(user))


def list_pending_orders_panel(user: dict[str, Any]) -> dict[str, Any]:
    with get_session() as session:
        orders = [
            o
            for o in session.scalars(
                select(ShopifyOrder)
                .where(ShopifyOrder.financial_status == "pending", _alcance_panel(user))
                .options(selectinload(ShopifyOrder.company))
                .order_by(ShopifyOrder.created_at.desc())
            )
            if o.admits_transfer_receipt
        ]
        vigentes = current_receipts(session, [o.id for o in orders])
        return {
            "items": [
                {
                    "id": str(o.id),
                    "order_name": o.order_name,
                    "company_name": o.company.name if o.company else None,
                    "created_at": o.created_at.isoformat() if o.created_at else None,
                    "total_price": str(o.total_price) if o.total_price is not None else None,
                    "currency": o.currency,
                    "transfer_receipt": panel_receipt(vigentes.get(o.id)),
                }
                for o in orders
            ]
        }


def create_upload(shopify_company_id: str, body: dict[str, Any]) -> dict[str, Any]:
    return _create_upload(
        _orders_query(shopify_company_id), body, max_uploads=MAX_UPLOADS_PER_ORDER
    )


def create_upload_panel(user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    pedidos = select(ShopifyOrder).where(
        ShopifyOrder.financial_status == "pending", _alcance_panel(user)
    )
    return _create_upload(pedidos, body, user=user)


def _create_upload(
    pedidos: Any,
    body: dict[str, Any],
    *,
    max_uploads: int | None = None,
    user: dict[str, Any] | None = None,
) -> dict[str, Any]:
    content_type = s3_uploads.content_type_valido(body.get("content_type"))
    bucket = s3_uploads.bucket()

    with get_session() as session:
        order = session.scalar(
            pedidos.where(ShopifyOrder.id == _uuid(body.get("order_id")))
        )
        # El cliente solo ve sus transferencias; el equipo también los «manual».
        if order is None or not (
            order.admits_transfer_receipt if user else order.is_bank_transfer
        ):
            raise ReceiptNotFoundError(
                "El pedido no existe o ya no está pendiente de transferencia"
            )
        subidas = session.scalar(
            select(func.count())
            .select_from(TransferReceipt)
            .where(TransferReceipt.order_id == order.id)
        )
        if max_uploads is not None and (subidas or 0) >= max_uploads:
            raise ValueError(
                "Este pedido alcanzó el máximo de comprobantes. Contacta a tu vendedor."
            )
        receipt = TransferReceipt(
            id=uuid.uuid4(),
            order_id=order.id,
            status=RECEIPT_SUBIENDO,
            file_name=s3_uploads.clean_file_name(body.get("file_name"), "comprobante"),
            content_type=content_type,
            s3_bucket=bucket,
            s3_key="",
            uploaded_by_user_id=uuid.UUID(str(user["id"])) if user else None,
            uploaded_by_name=user_display_name(user)[:255] if user else None,
        )
        receipt.s3_key = f"{order.id}/{receipt.id}.{s3_uploads.TIPOS[content_type][0]}"
        upload = s3_uploads.presigned_form(bucket, receipt.s3_key, content_type)
        session.add(receipt)
        receipt_id = str(receipt.id)
        session.commit()
    return {"id": receipt_id, "upload": upload}


def confirm_upload(shopify_company_id: str, receipt_id: str) -> dict[str, Any]:
    return _confirm_upload(Company.shopify_company_id == shopify_company_id, receipt_id)


def confirm_upload_panel(user: dict[str, Any], receipt_id: str) -> dict[str, Any]:
    """Confirma una subida hecha por el propio usuario."""
    return _confirm_upload(
        and_(
            TransferReceipt.uploaded_by_user_id == uuid.UUID(str(user["id"])),
            _alcance_panel(user),
        ),
        receipt_id,
    )


def _confirm_upload(alcance: Any, receipt_id: str) -> dict[str, Any]:
    with get_session() as session:
        receipt = session.scalar(
            select(TransferReceipt)
            .join(ShopifyOrder, ShopifyOrder.id == TransferReceipt.order_id)
            .outerjoin(Company, Company.id == ShopifyOrder.company_id)
            .where(TransferReceipt.id == _uuid(receipt_id), alcance)
        )
        if receipt is None:
            raise ReceiptNotFoundError("Comprobante no encontrado")
        # Un reintento del navegador no vuelve a enviar el archivo a APRO IA.
        if receipt.status != RECEIPT_SUBIENDO:
            return _receipt_payload(receipt) or {}

        receipt.size_bytes = s3_uploads.verify_upload(
            receipt.s3_bucket, receipt.s3_key, receipt.content_type
        )
        receipt.status = RECEIPT_RECIBIDO
        receipt.uploaded_at = datetime.now(timezone.utc)
        payload = _receipt_payload(receipt) or {}
        session.commit()

    # El comprobante ya está guardado: nada de lo que sigue debe fallarle a quien lo subió.
    try:
        _avisar_equipo(payload["id"])
    except Exception:
        logger.exception(
            "No se pudo avisar el comprobante al equipo",
            extra={"receipt_id": payload["id"]},
        )
    try:
        enqueue_send(payload["id"])
    except Exception:
        logger.exception(
            "No se pudo encargar el envío del comprobante a APRO IA",
            extra={"receipt_id": payload["id"]},
        )
    return payload


def _destinatarios(session: Session, company: Company | None) -> list[str]:
    """Vendedor de la empresa (misma resolución que el panel) + administradores."""
    # Import diferido: quote_service importa este módulo.
    from services import quote_service

    emails = quote_service._admin_emails(session, company)
    if company is not None:
        data: dict[str, Any] = {"company_id": str(company.id)}
        quote_service._attach_seller(session, [data])
        vendedor_id = (data.get("assigned_sales_user") or {}).get("id")
        vendedor = session.get(User, uuid.UUID(str(vendedor_id))) if vendedor_id else None
        if (
            vendedor is not None
            and vendedor.status == "ACTIVE"
            and vendedor.email
            and vendedor.email not in emails
        ):
            emails.insert(0, vendedor.email)
    return emails


def _avisar_equipo(receipt_id: str) -> None:
    with get_session() as session:
        receipt = session.get(TransferReceipt, _uuid(receipt_id))
        if receipt is None:
            return
        order, company = receipt.order, receipt.order.company
        emails = _destinatarios(session, company)
        autor = (
            session.get(User, receipt.uploaded_by_user_id)
            if receipt.uploaded_by_user_id
            else None
        )
        if autor is not None:
            emails = [e for e in emails if e != autor.email]
        aviso = {
            "staff_emails": emails,
            "company_name": (company.name if company else None) or "Sin empresa",
            "order_name": order.order_name or f"#{order.shopify_order_id}",
            "order_id": str(order.id),
            "file_name": receipt.file_name,
            "total": (
                f"${int(order.total_price):,}".replace(",", ".")
                if order.total_price is not None
                else None
            ),
            "uploaded_by": receipt.uploaded_by_name,
        }
    if emails:
        encolar_comprobante_transferencia(**aviso)


def _file_url(receipt_id: str) -> str:
    url = receipt_file_url(receipt_id)
    if not url:
        raise RuntimeError(
            "Faltan QUOTES_PDF_LINK_SECRET o QUOTES_PUBLIC_BASE_URL en el entorno"
        )
    return url


def file_redirect_url(receipt_id: str, token: str | None) -> str:
    """URL prefirmada de corta duración para el link que recibió APRO IA."""
    if not verify_receipt_token(receipt_id, token):
        raise ReceiptNotFoundError("Comprobante no encontrado")
    with get_session() as session:
        receipt = session.get(TransferReceipt, _uuid(receipt_id))
        if receipt is None or receipt.status == RECEIPT_SUBIENDO:
            raise ReceiptNotFoundError("Comprobante no encontrado")
        bucket, key = receipt.s3_bucket, receipt.s3_key
    return s3_uploads.download_url(bucket, key)


def _destino_permitido(order: ShopifyOrder) -> bool:
    """En QA, solo empresas de prueba: un cliente real no debe llegar allá."""
    # Import diferido: quote_service importa este módulo.
    from services.quote_service import _qa_habilita_rut

    if apro_ia_client.comprobantes_env() != apro_ia_client.ENV_QA:
        return True
    return _qa_habilita_rut(order.company.billing_rut if order.company else None)


def _timestamp(fecha: datetime) -> str:
    if fecha.tzinfo is None:
        fecha = fecha.replace(tzinfo=timezone.utc)
    return fecha.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def enqueue_send(receipt_id: str) -> None:
    """Encarga el envío a la Lambda ``sendTransferReceipt`` sin esperar el resultado."""
    boto3.client("lambda").invoke(
        FunctionName=os.environ["TRANSFER_RECEIPT_SENDER_FUNCTION"],
        InvocationType="Event",
        Payload=json.dumps({"receipt_id": receipt_id}).encode(),
    )


def send_to_apro_ia(receipt_id: str) -> bool:
    """Envía el comprobante a APRO IA. ``False`` si no se envió.

    La sesión se cierra antes de llamar a APRO IA: el pool tiene una sola
    conexión y no conviene retenerla durante la red.
    """
    if not apro_ia_client.comprobantes_habilitados():
        logger.info(
            "Comprobante guardado; envío a APRO IA apagado",
            extra={"receipt_id": receipt_id},
        )
        return False

    with get_session() as session:
        receipt = session.get(TransferReceipt, _uuid(receipt_id))
        if (
            receipt is None
            or receipt.status != RECEIPT_RECIBIDO
            or receipt.apro_ia_sent_at is not None
        ):
            return False
        order = receipt.order
        if not _destino_permitido(order):
            logger.info(
                "Comprobante guardado; la empresa no participa del QA de APRO IA",
                extra={"receipt_id": receipt_id},
            )
            return False
        numero = (order.order_name or "").lstrip("#")
        fecha = receipt.uploaded_at or datetime.now(timezone.utc)

    error: str | None = None
    try:
        apro_ia_client.enviar_comprobante(
            order=f"AC#{numero}",
            url_file=_file_url(receipt_id),
            timestamp=_timestamp(fecha),
        )
    except Exception as e:  # noqa: BLE001 — se guarda y se reintenta con el script
        logger.exception(
            "Error enviando comprobante a APRO IA", extra={"receipt_id": receipt_id}
        )
        error = str(e)[:1000]

    with get_session() as session:
        receipt = session.get(TransferReceipt, _uuid(receipt_id))
        if receipt is not None:
            receipt.apro_ia_error = error
            if error is None:
                receipt.apro_ia_sent_at = datetime.now(timezone.utc)
            session.commit()
    return error is None


def pending_receipt_ids(session: Session) -> list[str]:
    """Vigentes por entregar al ambiente activo (los reemplazados no se envían)."""
    vigentes: dict[uuid.UUID, TransferReceipt] = {}
    for receipt in session.scalars(
        select(TransferReceipt)
        .where(TransferReceipt.status != RECEIPT_SUBIENDO)
        .order_by(TransferReceipt.uploaded_at)
    ):
        vigentes[receipt.order_id] = receipt
    return [
        str(r.id)
        for r in vigentes.values()
        if r.status == RECEIPT_RECIBIDO
        and r.apro_ia_sent_at is None
        and _destino_permitido(r.order)
    ]


def apply_transfer_result(
    session: Session, order_gid: str, *, aprobado: bool, transfer_folio: str
) -> None:
    """Refleja en el comprobante el resultado que avisó APRO IA (sin commit).

    Si el folio ya resolvió un comprobante de este pedido, el aviso es un
    reenvío: no debe rechazar el comprobante nuevo que el cliente subió después.
    """
    shopify_order_id = str(order_gid or "").rsplit("/", 1)[-1]
    if not shopify_order_id:
        return
    recibidos = list(
        session.scalars(
            select(TransferReceipt)
            .join(ShopifyOrder, ShopifyOrder.id == TransferReceipt.order_id)
            .where(ShopifyOrder.shopify_order_id == shopify_order_id)
        )
    )
    estado = RECEIPT_APROBADO if aprobado else RECEIPT_RECHAZADO
    if transfer_folio and any(
        r.transfer_folio == transfer_folio and r.status == estado for r in recibidos
    ):
        return
    for receipt in recibidos:
        if receipt.status == RECEIPT_RECIBIDO:
            receipt.status = estado
            receipt.transfer_folio = transfer_folio or None
