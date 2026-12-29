"""Webhook de Vambee IA: crear y editar cotizaciones desde su chat de la tienda.

Contrato en ``docs/Webhook Vambee IA.md`` y diseño en
``docs/VAMBEE_IA_COTIZACIONES.md``. Resumen:

- Un solo ``POST`` con ``event`` = ``quote.created`` | ``quote.updated``.
- ``external_id`` (id de la cotización en Vambee) es la llave: un
  ``quote.created`` repetido devuelve la existente; ``quote.updated`` la busca.
- El cliente se identifica por el **id del cliente logueado en Shopify**
  (``customer_id``) que manda el chat; la empresa sale de su ``Client``. Con
  ``VAMBEE_SESSION_SECRET`` configurada exige la firma del app embed
  (``utils/vambee_auth.py``).
- Las líneas van por SKU y entran a precio de catálogo: Vambee no fija precios;
  SALES negocia desde el panel. ``quote.updated`` trae la lista **completa** de
  líneas y se traduce al body del ``PATCH`` del panel (``update_quote_lines``),
  así hereda Draft Order, APRO IA, PDF y edición del pedido de Shopify.
"""
from __future__ import annotations

import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from aws_lambda_powertools import Logger
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

service_root = Path(__file__).resolve().parent.parent
if str(service_root) not in sys.path:
    sys.path.insert(0, str(service_root))
for _shared in (Path("/var/task/shared"), service_root / "shared"):
    if _shared.exists() and (_shared / "database").exists():
        if str(_shared) not in sys.path:
            sys.path.insert(0, str(_shared))
        break

from database.engine import get_session  # noqa: E402
from database.models.client import Client  # noqa: E402
from database.models.company import Company  # noqa: E402
from database.models.quote_request import QuoteRequest, QuoteRequestLine  # noqa: E402
from shopify.store import resolve_store_token  # noqa: E402

from services import draft_order_service, quote_service  # noqa: E402
from utils.vambee_auth import (  # noqa: E402
    session_signature_required,
    verify_vambee_session,
)

logger = Logger(child=True)

SOURCE = "VAMBEE_IA"
EVENT_CREATED = "quote.created"
EVENT_UPDATED = "quote.updated"
EVENTS = (EVENT_CREATED, EVENT_UPDATED)

EXTERNAL_ID_MAX_LEN = 64
MAX_LINES = 200
MAX_PRICE_SKUS = 50
MAX_QUANTITY = 100_000
COMMENT_MAX_LEN = 2000
#: Estados en que Vambee ya no puede editar la cotización.
CLOSED_STATUSES = ("RECHAZADA", "EXPIRADA", "ANULADA")

_DIGITS = re.compile(r"^\d+$")


class VambeeError(Exception):
    """Error con código HTTP para el webhook (403, 404, 409, 422…)."""

    def __init__(self, status: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.data = data


# ---------------------------------------------------------------------------
# Normalización del payload
# ---------------------------------------------------------------------------
def _numeric_id(value: Any, field: str, *, required: bool) -> str:
    """Id de Shopify numérico; acepta también el GID (``gid://shopify/X/123``)."""
    raw = str(value or "").strip()
    if not raw:
        if required:
            raise VambeeError(400, f"{field} es obligatorio")
        return ""
    tail = raw.rsplit("/", 1)[-1]
    if not _DIGITS.match(tail):
        raise VambeeError(400, f"{field} inválido")
    return tail


def _external_id(body: dict[str, Any]) -> str:
    value = str(body.get("external_id") or "").strip()
    if not value:
        raise VambeeError(400, "external_id es obligatorio")
    if len(value) > EXTERNAL_ID_MAX_LEN:
        raise VambeeError(400, f"external_id supera {EXTERNAL_ID_MAX_LEN} caracteres")
    return value


def _lines(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Líneas pedidas, agrupadas por SKU (sin distinguir mayúsculas).

    Una cantidad 0 se descarta (en ``quote.updated`` equivale a no mandarla,
    es decir, quitar el producto). Cada item: ``{sku, quantity, comment?}``.
    """
    raw = body.get("lines")
    if not isinstance(raw, list):
        raise VambeeError(400, "lines debe ser una lista")
    if len(raw) > MAX_LINES:
        raise VambeeError(400, f"Máximo {MAX_LINES} líneas por cotización")
    por_sku: dict[str, dict[str, Any]] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise VambeeError(400, "Cada línea debe ser un objeto")
        sku = str(item.get("sku") or "").strip()
        if not sku:
            raise VambeeError(400, "Cada línea necesita sku")
        try:
            qty = int(item.get("quantity"))
        except (TypeError, ValueError) as e:
            raise VambeeError(400, f"quantity inválida para el SKU {sku}") from e
        if qty < 0 or qty > MAX_QUANTITY:
            raise VambeeError(400, f"quantity fuera de rango para el SKU {sku}")
        key = sku.lower()
        actual = por_sku.get(key)
        if actual:
            actual["quantity"] += qty
        else:
            actual = por_sku[key] = {"sku": sku, "quantity": qty}
        if "comment" in item:
            actual["comment"] = quote_service._line_comment(item.get("comment"))
    return [ln for ln in por_sku.values() if ln["quantity"] > 0]


def _shipping(body: dict[str, Any]) -> dict[str, str] | None:
    raw = body.get("shipping")
    if raw is None:
        return None
    if not isinstance(raw, dict) or not str(raw.get("title") or "").strip():
        raise VambeeError(400, "shipping necesita title y price")
    try:
        price = Decimal(str(raw.get("price")))
    except (InvalidOperation, ValueError) as e:
        raise VambeeError(400, "shipping.price inválido") from e
    if price < 0:
        raise VambeeError(400, "shipping.price no puede ser negativo")
    return {"title": str(raw["title"]).strip()[:255], "price": str(price)}


def _comment(body: dict[str, Any]) -> str | None:
    return str(body.get("comment") or "").strip()[:COMMENT_MAX_LEN] or None


# ---------------------------------------------------------------------------
# Cliente logueado → empresa
# ---------------------------------------------------------------------------
def _resolver_cliente(
    session, customer_id: str, company_id: str
) -> tuple[Client, Company]:
    """``Client`` del customer logueado y su empresa B2B.

    ``company_id`` (de la sesión) desambigua cuando el customer es contacto de
    varias empresas; si viene, el customer debe ser contacto de esa.
    """
    stmt = (
        select(Client, Company)
        .join(Company, Company.id == Client.company_id)
        .where(
            or_(
                Client.shopify_customer_id == customer_id,
                Client.shopify_customer_id == f"gid://shopify/Customer/{customer_id}",
            ),
            Company.shopify_company_id.is_not(None),
        )
    )
    if company_id:
        stmt = stmt.where(
            or_(
                Company.shopify_company_id == company_id,
                Company.shopify_company_id == f"gid://shopify/Company/{company_id}",
            )
        )
    filas = list(session.execute(stmt).all())
    if not filas:
        if company_id:
            raise VambeeError(403, "El cliente no es contacto de esa empresa")
        raise VambeeError(
            403, "El cliente no pertenece a una empresa B2B; debe registrar su empresa"
        )
    empresas = {company.id for _, company in filas}
    if len(empresas) > 1:
        raise VambeeError(
            422,
            "El cliente es contacto de varias empresas: envía shopify_company_id",
        )
    client, company = filas[0]
    return client, company


def _find_quote(session, external_id: str) -> QuoteRequest | None:
    return session.scalar(
        select(QuoteRequest).where(
            QuoteRequest.source == SOURCE, QuoteRequest.external_id == external_id
        )
    )


def _resolve_skus(
    shop_domain: str, token: str, company_gid: str, skus: list[str]
) -> tuple[dict[str, dict], list[str]]:
    """``{sku en minúsculas: variante}`` con el precio de la empresa, y los SKU
    que no existen o que la empresa no puede comprar.

    Usa la misma sucursal que el Draft Order: el precio informado es el cotizado.
    """
    location_gid = draft_order_service.first_location_for_company(
        shop_domain, token, company_gid
    )
    if not location_gid:
        raise VambeeError(409, "La empresa no tiene una sucursal B2B para calcular precios")
    variantes = draft_order_service.fetch_location_prices(
        shop_domain, token, location_gid, skus
    )
    return variantes, [s for s in skus if s.lower() not in variantes]


def _rechazadas(skus: list[str]) -> list[dict[str, str]]:
    return [{"sku": s, "reason": "SKU no encontrado en el catálogo"} for s in skus]


# ---------------------------------------------------------------------------
# Respuesta
# ---------------------------------------------------------------------------
def _respuesta(quote_id: str, rejected: list[dict[str, str]]) -> dict[str, Any]:
    """Estado actual de la cotización, para que el bot responda sin otra consulta."""
    data = quote_service.get_quote(quote_id) or {}
    return {
        "id": quote_id,
        "external_id": data.get("external_id"),
        "status": data.get("status"),
        "folio": data.get("folio"),
        "apro_ia_folio": data.get("apro_ia_folio"),
        "pdf_url": data.get("pdf_download_url"),
        "pay_url": data.get("pay_url"),
        "order": data.get("order"),
        "lines": [
            {
                "sku": ln.get("sku"),
                "title": ln.get("title"),
                "quantity": ln.get("quantity"),
                "on_demand": ln.get("on_demand"),
                "comment": ln.get("comment"),
            }
            for ln in (data.get("lines") or [])
        ],
        "shipping": data.get("shipping_line"),
        "comment": data.get("comment"),
        "rejected_lines": rejected,
    }


# ---------------------------------------------------------------------------
# Eventos
# ---------------------------------------------------------------------------
def _crear(
    body: dict[str, Any], external_id: str, customer_id: str, company_id: str
) -> tuple[int, dict[str, Any]]:
    lineas = _lines(body)
    if not lineas:
        raise VambeeError(422, "La cotización debe tener al menos una línea")
    shipping = _shipping(body)

    with get_session() as session:
        existente = _find_quote(session, external_id)
        if existente is not None:
            _, company = _resolver_cliente(session, customer_id, company_id)
            if existente.company_id != company.id:
                raise VambeeError(409, "external_id ya pertenece a otra empresa")
            quote_id = str(existente.id)
            nueva = False
        else:
            nueva = True
            client, company = _resolver_cliente(session, customer_id, company_id)
            shop_domain, token = resolve_store_token(session)
            variantes, sin_catalogo = _resolve_skus(
                shop_domain, token, company.shopify_company_id, [ln["sku"] for ln in lineas]
            )
            rechazadas = _rechazadas(sin_catalogo)
            if not variantes:
                raise VambeeError(
                    422,
                    "Ningún SKU existe en el catálogo",
                    {"rejected_lines": rechazadas},
                )
            quote = QuoteRequest(
                company_id=company.id,
                shopify_company_id=_numeric_tail(company.shopify_company_id),
                shop_domain=shop_domain,
                requested_by_email=(client.email or "").strip() or None,
                requested_by_customer_id=customer_id,
                requested_by_name=(client.name or "").strip() or None,
                comment=_comment(body),
                shipping_line=shipping,
                status="SOLICITADA",
                source=SOURCE,
                external_id=external_id,
            )
            numero = 1
            for ln in lineas:
                variant = variantes.get(ln["sku"].lower())
                if not variant:
                    continue
                quote.lines.append(
                    QuoteRequestLine(
                        line_number=numero,
                        variant_gid=variant["id"],
                        sku=variant.get("sku") or ln["sku"],
                        title=variant.get("displayName") or ln["sku"],
                        quantity=ln["quantity"],
                        # Precio de lista, igual que el carrito: lo usan APRO IA
                        # (rechaza precio 0), el PDF y el dashboard.
                        requested_unit_price=draft_order_service.location_price(variant),
                        on_demand=draft_order_service.is_on_demand(
                            draft_order_service.variant_stock(variant), ln["quantity"]
                        ),
                        comment=ln.get("comment"),
                        currency="CLP",
                    )
                )
                numero += 1
            session.add(quote)
            try:
                session.flush()
            except IntegrityError:
                # Dos reintentos simultáneos: ganó el otro, se devuelve el suyo.
                session.rollback()
                otro = _find_quote(session, external_id)
                if otro is None:
                    raise
                return 200, _respuesta(str(otro.id), [])
            quote_id = str(quote.id)
            procesar = {
                "company_name": company.name or quote.requested_by_name or "",
                "line_count": len(quote.lines),
                "admin_emails": quote_service._admin_emails(session, company),
                "contact_name": quote.requested_by_name,
                "contact_email": quote.requested_by_email,
                "lines_summary": [
                    {"title": x.title, "sku": x.sku, "quantity": x.quantity}
                    for x in quote.lines
                ],
            }
            session.commit()

    if not nueva:
        logger.info(
            "Vambee quote.created repetido: se devuelve la cotización existente",
            extra={"external_id": external_id, "quote_id": quote_id},
        )
        return 200, _respuesta(quote_id, [])

    # Fuera de la sesión: el auto-proceso abre las suyas (pool de una conexión).
    quote_service.procesar_nueva_cotizacion(quote_id, **procesar)
    logger.info(
        "Cotización creada desde Vambee",
        extra={"external_id": external_id, "quote_id": quote_id, "rechazadas": len(rechazadas)},
    )
    return 201, _respuesta(quote_id, rechazadas)


def _numeric_tail(value: str | None) -> str | None:
    if not value:
        return value
    return str(value).rsplit("/", 1)[-1]


def build_patch_body(
    quote: QuoteRequest,
    lineas: list[dict[str, Any]],
    nuevas_validas: dict[str, Decimal | None],
    body: dict[str, Any],
) -> dict[str, Any]:
    """Traduce el estado completo de Vambee al body de ``update_quote_lines``.

    - SKU ya en la cotización con otra cantidad/comentario → ``lines[{id, …}]``.
    - SKU que ya no viene → ``quantity: 0`` (se quita).
    - SKU nuevo (en ``nuevas_validas``, con su precio de lista) → ``new_lines``.
    - ``shipping`` presente → ``shipping_line`` (``null`` = sin envío).
    - ``comment`` presente → ``comment``.
    Los precios no se tocan: si SALES ya negoció una línea, se conserva.
    """
    pedidas = {ln["sku"].lower(): ln for ln in lineas}
    actuales = {(ln.sku or "").strip().lower(): ln for ln in quote.lines}
    patch_lines: list[dict[str, Any]] = []
    for sku, ln in actuales.items():
        pedida = pedidas.get(sku)
        if pedida is None:
            patch_lines.append({"id": str(ln.id), "quantity": 0})
            continue
        cambio: dict[str, Any] = {"id": str(ln.id)}
        if pedida["quantity"] != ln.quantity:
            cambio["quantity"] = pedida["quantity"]
        if "comment" in pedida and pedida["comment"] != ln.comment:
            cambio["comment"] = pedida["comment"]
        if len(cambio) > 1:
            patch_lines.append(cambio)
    new_lines = [
        {
            **{k: v for k, v in pedida.items() if k in ("sku", "quantity", "comment")},
            "requested_unit_price": nuevas_validas[sku],
        }
        for sku, pedida in pedidas.items()
        if sku not in actuales and sku in nuevas_validas
    ]
    patch: dict[str, Any] = {}
    if patch_lines:
        patch["lines"] = patch_lines
    if new_lines:
        patch["new_lines"] = new_lines
    if "shipping" in body:
        nuevo = _shipping(body)
        if nuevo != (quote.shipping_line or None):
            patch["shipping_line"] = nuevo
    if "comment" in body and _comment(body) != quote.comment:
        patch["comment"] = _comment(body) or ""
    return patch


def _actualizar(
    body: dict[str, Any], external_id: str, customer_id: str, company_id: str
) -> tuple[int, dict[str, Any]]:
    lineas = _lines(body)
    if not lineas:
        raise VambeeError(
            422, "La cotización debe quedar con al menos una línea; para cancelarla, avisa a ventas"
        )
    with get_session() as session:
        quote = _find_quote(session, external_id)
        if quote is None:
            raise VambeeError(404, "Cotización no encontrada para ese external_id")
        quote_company = _numeric_tail(quote.shopify_company_id) or ""
        if company_id and company_id != quote_company:
            raise VambeeError(403, "La cotización es de otra empresa")
        _, company = _resolver_cliente(session, customer_id, quote_company)
        if company.id != quote.company_id:
            raise VambeeError(403, "La cotización es de otra empresa")
        if quote.status in CLOSED_STATUSES:
            raise VambeeError(409, f"La cotización está {quote.status} y ya no se puede editar")
        actuales = {(ln.sku or "").strip().lower() for ln in quote.lines}
        nuevas = [ln["sku"] for ln in lineas if ln["sku"].lower() not in actuales]
        rechazadas: list[dict[str, str]] = []
        validas: dict[str, Decimal | None] = {}
        if nuevas:
            shop_domain, token = resolve_store_token(session, quote.shop_domain)
            variantes, sin_catalogo = _resolve_skus(
                shop_domain, token, company.shopify_company_id, nuevas
            )
            rechazadas = _rechazadas(sin_catalogo)
            validas = {
                sku: draft_order_service.location_price(v) for sku, v in variantes.items()
            }
        quedan = [
            ln for ln in lineas
            if ln["sku"].lower() in actuales or ln["sku"].lower() in validas
        ]
        if not quedan:
            raise VambeeError(
                422,
                "Ningún SKU existe en el catálogo",
                {"rejected_lines": rechazadas},
            )
        patch = build_patch_body(quote, lineas, validas, body)
        quote_id = str(quote.id)

    if patch:
        try:
            quote_service.update_quote_lines(quote_id, patch)
        except LookupError as e:
            raise VambeeError(404, str(e)) from e
        except ValueError as e:
            # Shopify no permitió editar el pedido, u otro rechazo de negocio:
            # no se guardó nada.
            raise VambeeError(409, str(e)) from e
        logger.info(
            "Cotización editada desde Vambee",
            extra={"external_id": external_id, "quote_id": quote_id, "cambios": sorted(patch)},
        )
    return 200, _respuesta(quote_id, rechazadas)


def _identidad(body: dict[str, Any], event: str) -> tuple[str, str]:
    """``(customer_id, company_id)`` numéricos; verifica la firma si está activa."""
    customer_id = _numeric_id(body.get("customer_id"), "customer_id", required=True)
    company_id = _numeric_id(
        body.get("shopify_company_id"), "shopify_company_id", required=False
    )
    verify_vambee_session(
        customer_id, company_id, body.get("session_ts"), body.get("session_sig")
    )
    if not session_signature_required():
        logger.warning(
            "Webhook Vambee sin firma de sesión (VAMBEE_SESSION_SECRET vacía): "
            "se confía en el customer_id que manda el chat",
            extra={"external_id": body.get("external_id"), "event": event},
        )
    return customer_id, company_id


def _skus(body: dict[str, Any]) -> list[str]:
    raw = body.get("skus")
    if not isinstance(raw, list) or not raw:
        raise VambeeError(400, "skus debe ser una lista con al menos un SKU")
    por_clave: dict[str, str] = {}
    for item in raw:
        sku = str(item).strip() if isinstance(item, (str, int)) else ""
        if not sku:
            raise VambeeError(400, "Cada SKU debe ser un texto no vacío")
        por_clave.setdefault(sku.lower(), sku)
    if len(por_clave) > MAX_PRICE_SKUS:
        raise VambeeError(400, f"Máximo {MAX_PRICE_SKUS} SKU por consulta")
    return list(por_clave.values())


def consultar_precios(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Precios netos de la lista de la empresa del cliente logueado (solo lectura)."""
    skus = _skus(body)
    customer_id, company_id = _identidad(body, "prices")
    with get_session() as session:
        _, company = _resolver_cliente(session, customer_id, company_id)
        company_name = company.name
        company_gid = company.shopify_company_id
        shop_domain, token = resolve_store_token(session)
    variantes, sin_catalogo = _resolve_skus(shop_domain, token, company_gid, skus)
    precios: list[dict[str, Any]] = []
    for sku in skus:
        node = variantes.get(sku.lower())
        if not node:
            continue
        stock = draft_order_service.variant_stock(node)
        precios.append({
            "sku": node["sku"],
            "title": node.get("displayName"),
            "net_price": str(draft_order_service.location_price(node).quantize(Decimal("1"))),
            "currency": node["contextualPricing"]["price"].get("currencyCode") or "CLP",
            "stock": max(stock or 0, 0),
            "on_demand": draft_order_service.is_on_demand(stock, 1),
        })
    return 200, {
        "company": company_name,
        "tax_included": False,
        "prices": precios,
        "not_found": sin_catalogo,
    }


def handle_vambee_webhook(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Punto de entrada del webhook. Devuelve ``(status_code, data)``.

    Lanza ``VambeeError`` (con su código) o ``PermissionError`` (firma
    inválida → 401).
    """
    event = str(body.get("event") or "").strip()
    if event not in EVENTS:
        raise VambeeError(400, f"event debe ser uno de: {', '.join(EVENTS)}")
    external_id = _external_id(body)
    customer_id, company_id = _identidad(body, event)
    if event == EVENT_CREATED:
        return _crear(body, external_id, customer_id, company_id)
    return _actualizar(body, external_id, customer_id, company_id)


__all__ = ["VambeeError", "consultar_precios", "handle_vambee_webhook", "build_patch_body", "SOURCE"]
