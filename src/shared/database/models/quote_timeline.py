"""Línea de tiempo interna de una cotización (``quote_timeline_entries``).

Mezcla dos tipos de entrada en un mismo hilo cronológico, visible solo en el
panel:

- ``COMMENT``: comentario interno que escribe SALES/ADMIN. Se puede editar
  (solo su autor; queda ``edited_at``) pero **no** borrar.
- ``EVENT``: hito automático. Lo registra el listener ``before_flush`` de este
  módulo cuando cambia una columna seguida de ``QuoteRequest`` (estado, estado
  APRO IA, estado del pago, Draft Order, pedido) o del ``ShopifyOrder`` en que
  se convirtió (pago, despacho/retiro, listo para retiro), venga el cambio del
  stack que venga (``quotes``, ``orders``, scripts). Así no hay que
  instrumentar cada lugar que cambia el estado.

El autor de un hito es el usuario del panel que hizo la acción, si el handler
lo informó con ``set_timeline_actor``; los que vienen de webhooks o jobs
quedan sin autor (``author_user_id = NULL``).
"""
from __future__ import annotations

import uuid as uuid_mod
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    select,
    DateTime,
    ForeignKey,
    String,
    Text,
    Uuid,
    event,
    inspect as sa_inspect,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column

from database.base import Base, DictMixin, TimestampMixin
from database.models.quote_request import QuoteRequest
from database.models.shopify_order import ShopifyOrder

TIMELINE_KINDS = ("COMMENT", "EVENT")

#: Largo máximo de un comentario interno.
COMMENT_MAX_LENGTH = 2000

#: Columnas de ``QuoteRequest`` que generan un hito al cambiar.
TRACKED_COLUMNS: dict[str, str] = {
    "status": "status_changed",
    "apro_ia_status": "apro_ia_status_changed",
    "transfer_status": "payment_status_changed",
    "draft_order_gid": "draft_order_changed",
    "order_gid": "order_linked",
}

#: Columnas del pedido de Shopify (``ShopifyOrder``) que generan un hito en la
#: cotización de la que salió.
ORDER_TRACKED_COLUMNS: dict[str, str] = {
    "financial_status": "order_payment_changed",
    "fulfillment_status": "order_fulfillment_changed",
    "pickup_ready_at": "order_ready_for_pickup",
}

ORDER_GID_PREFIX = "gid://shopify/Order/"


class QuoteTimelineEntry(Base, TimestampMixin, DictMixin):
    __tablename__ = "quote_timeline_entries"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('COMMENT', 'EVENT')", name="ck_quote_timeline_entries_kind"
        ),
    )

    id: Mapped[uuid_mod.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid_mod.uuid4
    )
    quote_request_id: Mapped[uuid_mod.UUID] = mapped_column(
        Uuid,
        ForeignKey("quote_requests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Tipo de hito (``status_changed``, ``order_linked``…); ``NULL`` en comentarios.
    event_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: Texto del comentario; ``NULL`` en hitos.
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Datos del hito (``{from, to}``, medio de pago…).
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSONB, nullable=True)
    author_user_id: Mapped[uuid_mod.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: Nombre del autor al momento de escribir (sobrevive a cambios o bajas).
    author_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: Última edición del comentario; ``NULL`` = nunca editado.
    edited_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data["metadata"] = data.pop("metadata_", None)
        return data


# ---------------------------------------------------------------------------
# Autor de los hitos
# ---------------------------------------------------------------------------
_actor: ContextVar[tuple[str, str] | None] = ContextVar(
    "quote_timeline_actor", default=None
)


def set_timeline_actor(user: dict[str, Any] | None) -> None:
    """Fija el usuario del panel al que se atribuyen los hitos de esta request.

    ``None`` lo limpia: el handler lo llama al empezar cada invocación porque
    la Lambda reutiliza el proceso entre requests.
    """
    if not user or not user.get("id"):
        _actor.set(None)
        return
    _actor.set((str(user["id"]), user_display_name(user)))


def user_display_name(user: dict[str, Any]) -> str:
    nombre = " ".join(
        p for p in (user.get("given_name"), user.get("family_name")) if p
    ).strip()
    return nombre or str(user.get("email") or "")


# ---------------------------------------------------------------------------
# Registro automático de hitos
# ---------------------------------------------------------------------------
def _cambio(obj: Any, columna: str) -> tuple[Any, Any] | None:
    historia = sa_inspect(obj).attrs[columna].history
    if not historia.added:
        return None
    nuevo = historia.added[0]
    anterior = historia.deleted[0] if historia.deleted else None
    if nuevo == anterior:
        return None
    return anterior, nuevo


def _en_sesion(session: Session, tipo: type) -> list[Any]:
    vistos: dict[int, Any] = {}
    for obj in (*session.new, *session.dirty, *session.identity_map.values()):
        if isinstance(obj, tipo):
            vistos[id(obj)] = obj
    return list(vistos.values())


def _quote_del_pedido(session: Session, pedido: ShopifyOrder) -> uuid_mod.UUID | None:
    """Cotización cuyo ``order_gid`` es este pedido (primero en la sesión)."""
    gid = f"{ORDER_GID_PREFIX}{pedido.shopify_order_id}"
    for quote in _en_sesion(session, QuoteRequest):
        if quote.order_gid == gid:
            return quote.id
    with session.no_autoflush:
        return session.scalar(
            select(QuoteRequest.id).where(QuoteRequest.order_gid == gid)
        )


def _pedido_de(session: Session, order_gid: str) -> ShopifyOrder | None:
    order_id = order_gid.rsplit("/", 1)[-1]
    for pedido in _en_sesion(session, ShopifyOrder):
        if str(pedido.shopify_order_id) == order_id:
            return pedido
    with session.no_autoflush:
        return session.scalar(
            select(ShopifyOrder).where(ShopifyOrder.shopify_order_id == order_id)
        )


def _entrada(
    quote_id: uuid_mod.UUID,
    tipo: str,
    metadata: dict[str, Any],
    actor: tuple[str, str] | None,
) -> QuoteTimelineEntry:
    return QuoteTimelineEntry(
        quote_request_id=quote_id,
        kind="EVENT",
        event_type=tipo,
        metadata_=metadata,
        author_user_id=uuid_mod.UUID(actor[0]) if actor else None,
        author_name=actor[1] if actor else None,
    )


def _hitos_cotizacion(
    session: Session, quote: QuoteRequest, actor: tuple[str, str] | None
) -> None:
    for columna, tipo in TRACKED_COLUMNS.items():
        cambio = _cambio(quote, columna)
        if cambio is None:
            continue
        anterior, nuevo = cambio
        if columna == "order_gid" and not nuevo:
            continue
        metadata: dict[str, Any] = {"from": anterior, "to": nuevo}
        if columna == "transfer_status":
            metadata["payment_method"] = quote.payment_method
        if columna == "order_gid":
            pedido = _pedido_de(session, str(nuevo))
            if pedido is not None:
                metadata["order_name"] = pedido.order_name or None
                # Si el pedido entra en este mismo flush, su estado de pago ya
                # queda como hito propio (``order_payment_changed``).
                if pedido not in session.new:
                    metadata["financial_status"] = pedido.financial_status
        session.add(_entrada(quote.id, tipo, metadata, actor))


def _hitos_pedido(
    session: Session, pedido: ShopifyOrder, actor: tuple[str, str] | None
) -> None:
    cambios = {
        columna: cambio
        for columna in ORDER_TRACKED_COLUMNS
        if (cambio := _cambio(pedido, columna)) is not None and cambio[1] is not None
    }
    if not cambios:
        return
    quote_id = _quote_del_pedido(session, pedido)
    if quote_id is None:
        return
    for columna, (anterior, nuevo) in cambios.items():
        metadata: dict[str, Any] = {
            "order_name": pedido.order_name or None,
            "is_pickup": pedido.pickup_date is not None,
        }
        if columna != "pickup_ready_at":
            metadata.update({"from": anterior, "to": nuevo})
        session.add(_entrada(quote_id, ORDER_TRACKED_COLUMNS[columna], metadata, actor))


def _registrar_hitos(session: Session, _flush_context, _instances) -> None:
    actor = _actor.get()
    for obj in list(session.dirty):
        if isinstance(obj, QuoteRequest) and session.is_modified(obj):
            _hitos_cotizacion(session, obj, actor)
    for obj in [*session.new, *session.dirty]:
        if isinstance(obj, ShopifyOrder) and (
            obj in session.new or session.is_modified(obj)
        ):
            _hitos_pedido(session, obj, actor)


event.listen(Session, "before_flush", _registrar_hitos)
