"""Línea de tiempo interna de la cotización: comentarios + hitos.

Los hitos (``EVENT``) los registra solo el listener de
``database.models.quote_timeline``; aquí se leen, se agregan los comentarios
(``COMMENT``) y se editan. Un comentario no se borra: solo su autor lo edita
y queda ``edited_at``.

El alta de la cotización no se guarda como hito: se deriva de
``quote_requests.created_at``, así también aparece en las cotizaciones
anteriores a la migración ``037``. Lo mismo el pago confirmado
(``transfer_paid_at``) cuando no hay un hito registrado que lo cubra, y cada
comprobante de transferencia, del cliente o del equipo (``transfer_receipts``).

El alcance (que el usuario pueda ver la cotización) lo valida el handler
antes de llamar a este módulo.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from aws_lambda_powertools import Logger
from sqlalchemy import or_, select

from database.engine import get_session  # noqa: E402
from database.models.quote_request import QuoteRequest  # noqa: E402
from database.models.shopify_order import ShopifyOrder  # noqa: E402
from database.models.transfer_receipt import (  # noqa: E402
    RECEIPT_SUBIENDO,
    TransferReceipt,
)
from database.models.user import User  # noqa: E402
from database.models.quote_timeline import (  # noqa: E402
    COMMENT_MAX_LENGTH,
    QuoteTimelineEntry,
    user_display_name,
)
from notifications.sqs_publisher import (  # noqa: E402
    encolar_comentario_cotizacion,
    encolar_comentario_interno_cotizacion,
)
from services import quote_service  # noqa: E402

logger = Logger()


def _uuid(valor: str, mensaje: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(valor))
    except ValueError as e:
        raise LookupError(mensaje) from e


def _texto_comentario(body: Any, campo: str = "body") -> str:
    if not isinstance(body, dict):
        raise ValueError("El cuerpo debe ser un objeto JSON")
    texto = body.get(campo)
    if not isinstance(texto, str) or not texto.strip():
        raise ValueError("El comentario no puede estar vacío")
    texto = texto.strip()
    if len(texto) > COMMENT_MAX_LENGTH:
        raise ValueError(
            f"El comentario supera los {COMMENT_MAX_LENGTH} caracteres"
        )
    return texto


def _serializar(entry: QuoteTimelineEntry, user_id: str | None) -> dict[str, Any]:
    data = entry.to_dict()
    autor = data.pop("author_user_id", None)
    nombre = data.pop("author_name", None)
    data["author"] = {"id": autor, "name": nombre} if autor or nombre else None
    data.pop("updated_at", None)
    data["editable"] = bool(
        entry.kind == "COMMENT" and autor and user_id and autor == user_id
    )
    data["derived"] = False
    return data


def _derivada(
    quote: QuoteRequest, event_type: str, cuando: datetime, metadata: dict[str, Any]
) -> dict[str, Any]:
    return {
        "id": f"{quote.id}:{event_type}",
        "quote_request_id": str(quote.id),
        "kind": "EVENT",
        "event_type": event_type,
        "body": None,
        "metadata": metadata,
        "author": None,
        "created_at": cuando.isoformat(),
        "edited_at": None,
        "editable": False,
        "derived": True,
    }


#: Hitos del pedido; si una cotización que ya es pedido no tiene ninguno
#: registrado (se convirtió antes de que existieran), se muestra su estado actual.
_HITOS_PEDIDO = {
    "order_linked",
    "order_payment_changed",
    "order_fulfillment_changed",
    "order_ready_for_pickup",
}


def _hitos_derivados(
    quote: QuoteRequest,
    registradas: list[QuoteTimelineEntry],
    pedido: ShopifyOrder | None = None,
) -> list[dict[str, Any]]:
    out = [
        _derivada(
            quote,
            "quote_created",
            quote.created_at,
            {
                "requested_by_name": quote.requested_by_name,
                "requested_by_email": quote.requested_by_email,
            },
        )
    ]
    pago_registrado = any(
        e.event_type == "payment_status_changed" for e in registradas
    )
    if quote.transfer_paid_at and not pago_registrado:
        out.append(
            _derivada(
                quote,
                "payment_confirmed",
                quote.transfer_paid_at,
                {"payment_method": quote.payment_method},
            )
        )
    hay_hitos_pedido = any(e.event_type in _HITOS_PEDIDO for e in registradas)
    if quote.order_gid and not hay_hitos_pedido:
        metadata: dict[str, Any] = {
            "order_name": None,
            "financial_status": None,
            "fulfillment_status": None,
            "is_pickup": False,
            "pickup_ready_at": None,
        }
        cuando = quote.updated_at
        if pedido is not None:
            metadata.update(
                order_name=pedido.order_name or None,
                financial_status=pedido.financial_status,
                fulfillment_status=pedido.fulfillment_status,
                is_pickup=pedido.pickup_date is not None,
                pickup_ready_at=(
                    pedido.pickup_ready_at.isoformat() if pedido.pickup_ready_at else None
                ),
            )
            cuando = pedido.created_at or cuando
        out.append(_derivada(quote, "order_snapshot", cuando, metadata))
    return out


def _hitos_comprobantes(
    session, quote: QuoteRequest, pedido: ShopifyOrder
) -> list[dict[str, Any]]:
    out = []
    for r in session.scalars(
        select(TransferReceipt).where(
            TransferReceipt.order_id == pedido.id,
            TransferReceipt.status != RECEIPT_SUBIENDO,
            TransferReceipt.uploaded_at.is_not(None),
        )
    ):
        hito = _derivada(
            quote,
            "transfer_receipt_uploaded",
            r.uploaded_at,
            {"order_name": pedido.order_name or None, "file_name": r.file_name},
        )
        # Un pedido puede tener varios: el id de los derivados es por tipo.
        hito["id"] = f"{hito['id']}:{r.id}"
        if r.uploaded_by_name:
            hito["author"] = {
                "id": str(r.uploaded_by_user_id) if r.uploaded_by_user_id else None,
                "name": r.uploaded_by_name,
            }
        out.append(hito)
    return out


def list_timeline(quote_id: str, *, user: dict[str, Any]) -> dict[str, Any]:
    qid = _uuid(quote_id, "Cotización no encontrada")
    user_id = str(user.get("id") or "") or None
    with get_session() as session:
        quote = session.get(QuoteRequest, qid)
        if not quote:
            raise LookupError("Cotización no encontrada")
        registradas = list(
            session.scalars(
                select(QuoteTimelineEntry)
                .where(QuoteTimelineEntry.quote_request_id == qid)
                .order_by(QuoteTimelineEntry.created_at, QuoteTimelineEntry.id)
            ).all()
        )
        pedido = None
        if quote.order_gid:
            pedido = session.scalar(
                select(ShopifyOrder).where(
                    ShopifyOrder.shopify_order_id == quote.order_gid.rsplit("/", 1)[-1]
                )
            )
        items = _hitos_derivados(quote, registradas, pedido) + [
            _serializar(e, user_id) for e in registradas
        ]
        if pedido is not None:
            items += _hitos_comprobantes(session, quote, pedido)
    items.sort(key=lambda i: i["created_at"])
    return {"items": items}


def add_comment(
    quote_id: str, body: Any, *, user: dict[str, Any]
) -> dict[str, Any]:
    texto = _texto_comentario(body)
    qid = _uuid(quote_id, "Cotización no encontrada")
    with get_session() as session:
        if not session.get(QuoteRequest, qid):
            raise LookupError("Cotización no encontrada")
        entry = QuoteTimelineEntry(
            quote_request_id=qid,
            kind="COMMENT",
            body=texto,
            author_user_id=uuid.UUID(str(user["id"])),
            author_name=user_display_name(user),
        )
        session.add(entry)
        session.commit()
        session.refresh(entry)
        resultado = _serializar(entry, str(user["id"]))
        try:
            _avisar_comentario(session, qid, texto, user)
        except Exception:  # el aviso nunca debe impedir guardar el comentario
            logger.exception("No se pudo avisar el comentario al equipo", extra={"quote_id": str(qid)})
        return resultado


def destinatarios_comentario(session, quote: QuoteRequest, author_id: str) -> list[str]:
    """Equipo que recibe el aviso de un comentario: el vendedor de la empresa (misma
    resolución que el listado), quienes ya comentaron la cotización y los
    SUPERADMIN/ADMIN activos. Nunca el autor del comentario."""
    data = {"company_id": str(quote.company_id) if quote.company_id else None}
    quote_service._attach_seller(session, [data])
    ids: set[uuid.UUID] = set()
    vendedor = data.get("assigned_sales_user") or {}
    if vendedor.get("id"):
        ids.add(uuid.UUID(vendedor["id"]))
    ids.update(
        uid
        for uid in session.scalars(
            select(QuoteTimelineEntry.author_user_id).where(
                QuoteTimelineEntry.quote_request_id == quote.id,
                QuoteTimelineEntry.kind == "COMMENT",
                QuoteTimelineEntry.author_user_id.is_not(None),
            )
        ).all()
    )
    condicion = User.role.in_(("SUPERADMIN", "ADMIN"))
    if ids:
        condicion = or_(condicion, User.id.in_(ids))
    usuarios = session.scalars(
        select(User).where(condicion, User.status == "ACTIVE").order_by(User.email)
    ).all()
    autor = str(author_id)
    emails: list[str] = []
    for u in usuarios:
        email = (u.email or "").strip()
        if email and str(u.id) != autor and email.lower() not in {e.lower() for e in emails}:
            emails.append(email)
    return emails


def _avisar_comentario(session, qid: uuid.UUID, texto: str, user: dict[str, Any]) -> None:
    quote = session.get(QuoteRequest, qid)
    if not quote:
        return
    emails = destinatarios_comentario(session, quote, str(user["id"]))
    if not emails:
        return
    encolar_comentario_interno_cotizacion(
        staff_emails=emails,
        company_name=(quote.company.name if quote.company else None) or quote.requested_by_name or "Sin empresa",
        folio=quote.folio,
        quote_id=str(qid),
        message=texto,
        author_name=user_display_name(user),
    )


def edit_comment(
    quote_id: str, comment_id: str, body: Any, *, user: dict[str, Any]
) -> dict[str, Any]:
    """Edita un comentario. Solo su autor; los hitos no se editan."""
    texto = _texto_comentario(body)
    qid = _uuid(quote_id, "Cotización no encontrada")
    cid = _uuid(comment_id, "Comentario no encontrado")
    with get_session() as session:
        entry = session.get(QuoteTimelineEntry, cid)
        if not entry or entry.quote_request_id != qid or entry.kind != "COMMENT":
            raise LookupError("Comentario no encontrado")
        if str(entry.author_user_id or "") != str(user.get("id") or ""):
            raise PermissionError("Solo el autor puede editar el comentario")
        if entry.body != texto:
            entry.body = texto
            entry.edited_at = datetime.now(timezone.utc)
            session.commit()
            session.refresh(entry)
        return _serializar(entry, str(user["id"]))


def send_client_comment(
    quote_id: str, body: Any, *, user: dict[str, Any]
) -> dict[str, Any]:
    """Envía por correo al cliente el comentario (``{message}``) de la cotización.

    No modifica ``quote.comment`` ni el PDF: manda el texto tal cual lo tiene
    el panel. Destinatario: quien pidió la cotización o, si no hay (creada
    desde APRO IA), el contacto de la empresa (``_attach_contact``). Cada envío
    queda como hito ``client_comment_sent`` con destinatario y texto.
    """
    mensaje = _texto_comentario(body, "message")
    qid = _uuid(quote_id, "Cotización no encontrada")
    autor = user_display_name(user)
    with get_session() as session:
        quote = session.get(QuoteRequest, qid)
        if not quote:
            raise LookupError("Cotización no encontrada")
        data = {
            "company_id": str(quote.company_id) if quote.company_id else None,
            "requested_by_email": quote.requested_by_email,
            "requested_by_customer_id": quote.requested_by_customer_id,
        }
        quote_service._attach_contact(session, [data])
        contacto = data.get("contact") or {}
        email = (quote.requested_by_email or contacto.get("email") or "").strip()
        if not email:
            raise ValueError("La cotización no tiene un correo de contacto del cliente")
        nombre = (
            quote.requested_by_name if quote.requested_by_email else contacto.get("name")
        )
        empresa = (
            (quote.company.name if quote.company else None)
            or quote.requested_by_name
            or ""
        )
        folio = quote.folio
        tiene_pdf = bool(quote.pdf_s3_key)
        entry = QuoteTimelineEntry(
            quote_request_id=qid,
            kind="EVENT",
            event_type="client_comment_sent",
            metadata_={"to": email, "message": mensaje},
            author_user_id=uuid.UUID(str(user["id"])),
            author_name=autor,
        )
        session.add(entry)
        session.commit()
        session.refresh(entry)
        resultado = _serializar(entry, str(user["id"]))

    encolar_comentario_cotizacion(
        contact_email=email,
        contact_name=nombre,
        company_name=empresa,
        folio=folio,
        message=mensaje,
        author_name=autor,
        pdf_url=quote_service.pdf_email_url(quote_id) if tiene_pdf else None,
    )
    return {"sent_to": email, "entry": resultado}
