"""Pedidos Shopify: sync webhook y API de intervención."""
from __future__ import annotations

import re
import sys
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from aws_lambda_powertools import Logger
from sqlalchemy import and_, desc, select
from sqlalchemy.orm import Session, selectinload

logger = Logger()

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

from database.engine import get_session  # noqa: E402
from database.models.company import Company  # noqa: E402
from database.models.quote_request import QuoteRequest  # noqa: E402
from database.models.shopify import ShopifyAppInstallation  # noqa: E402
from database.models.shopify_order import ShopifyOrder  # noqa: E402
from receipts import current_receipts, panel_receipt  # noqa: E402
from shopify.billing_attributes import atributos_pedido  # noqa: E402
from utils.shopify_graphql import graphql_call  # noqa: E402

_GID_SHOPIFY_COMPANY = re.compile(r"^gid://shopify/Company/(\d+)$")


def _parse_shopify_ts(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _parse_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, (dict, list)):
        return None
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError):
        return None


def internal_status_from_financial(financial_status: str | None) -> str:
    fs = (financial_status or "").strip().lower()
    if fs == "paid":
        return "CLOSED"
    return "PENDING"


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        try:
            return int(float(val))
        except (TypeError, ValueError):
            return default


def _coerce_shopify_order_id(raw: Any) -> str:
    if raw is None:
        raise ValueError("Payload de orden inválido: sin id")
    s = str(raw).strip()
    if not s:
        raise ValueError("id de pedido vacío")
    return s


def _line_items_for_storage(order: dict[str, Any]) -> list[dict[str, Any]]:
    raw = order.get("line_items")
    if raw is None:
        raw = order.get("lineItems")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for li in raw:
        if not isinstance(li, dict):
            continue
        pid = li.get("product_id")
        vid = li.get("variant_id")
        lid = li.get("id")
        out.append(
            {
                "id": str(lid) if lid is not None else "",
                "title": (li.get("title") or "")[:500],
                "name": (li.get("name") or "")[:500],
                "quantity": _safe_int(li.get("quantity"), 0),
                "sku": li.get("sku"),
                "variant_title": li.get("variant_title"),
                "product_id": str(pid) if pid is not None else None,
                "variant_id": str(vid) if vid is not None else None,
                "price": str(li.get("price")) if li.get("price") is not None else None,
                "total_discount": str(li.get("total_discount"))
                if li.get("total_discount") is not None
                else None,
                "vendor": li.get("vendor"),
            }
        )
    return out


_SHIPPING_ADDRESS_FIELDS = (
    "name",
    "company",
    "address1",
    "address2",
    "city",
    "province",
    "province_code",
    "zip",
    "country",
    "country_code",
    "phone",
)


def _shipping_address_for_storage(order: dict[str, Any]) -> dict[str, str]:
    """Dirección de despacho del payload REST, solo con los campos que muestra el panel.

    Devuelve ``{}`` si el pedido no tiene dirección (retiro en tienda, productos
    digitales): así se distingue de ``NULL`` = pedido guardado antes de la
    migración ``033``, que el detalle completa consultando a Shopify.
    """
    raw = order.get("shipping_address")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key in _SHIPPING_ADDRESS_FIELDS:
        value = raw.get(key)
        if value is not None and str(value).strip():
            out[key] = str(value).strip()[:255]
    return out


def _shipping_lines_for_storage(order: dict[str, Any]) -> list[dict[str, Any]]:
    raw = order.get("shipping_lines")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for sl in raw:
        if not isinstance(sl, dict):
            continue
        out.append(
            {
                "title": (sl.get("title") or "")[:255],
                "price": str(sl.get("price")) if sl.get("price") is not None else None,
                "code": (sl.get("code") or None),
                "discounted_price": str(sl.get("discounted_price"))
                if sl.get("discounted_price") is not None
                else None,
            }
        )
    return out


# Atributos que escribe la extensión de checkout `fecha-retiro`
# (aproclick-connector/extensions/fecha-retiro/src/atributos.ts).
PICKUP_DATE_ATTRIBUTE = "fecha_retiro"
PICKUP_LOCATION_ATTRIBUTE = "sucursal_retiro"
PICKUP_TAG = "retiro"

_TAGS_ADD = """
mutation tagsAdd($id: ID!, $tags: [String!]!) {
  tagsAdd(id: $id, tags: $tags) {
    userErrors { field message }
  }
}
"""


def _note_attributes(order: dict[str, Any]) -> dict[str, str]:
    """``note_attributes`` del webhook REST (lista de ``{name, value}``) como dict."""
    raw = order.get("note_attributes")
    if not isinstance(raw, list):
        return {}
    out: dict[str, str] = {}
    for attr in raw:
        if not isinstance(attr, dict):
            continue
        name = attr.get("name")
        value = attr.get("value")
        if isinstance(name, str) and value is not None:
            out[name.strip()] = str(value).strip()
    return out


def _parse_pickup_date(raw: str) -> date | None:
    """Fecha del atributo ``fecha_retiro``.

    La extensión escribe ``DD-MM-AAAA`` (formato chileno) desde el 11-11-2026;
    los pedidos anteriores traen ``AAAA-MM-DD``. Se aceptan ambos.
    """
    value = (raw or "").strip()
    try:
        return datetime.strptime(value, "%d-%m-%Y").date()
    except ValueError:
        pass
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _pickup_from_order(order: dict[str, Any]) -> tuple[date | None, str | None]:
    """Fecha y sucursal de retiro elegidas en el checkout.

    La extensión borra los atributos cuando el cliente cambia a despacho, así
    que su presencia basta para saber que es un retiro. Una fecha mal formada
    se descarta (el pedido sigue sincronizándose).
    """
    attrs = _note_attributes(order)
    pickup_date = _parse_pickup_date(attrs.get(PICKUP_DATE_ATTRIBUTE, ""))
    if pickup_date is None:
        return None, None
    location = (attrs.get(PICKUP_LOCATION_ATTRIBUTE) or "").strip()[:255] or None
    return pickup_date, location


def _order_tags(order: dict[str, Any]) -> set[str]:
    raw = order.get("tags")
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, list):
        items = [str(t) for t in raw]
    else:
        items = []
    return {t.strip().lower() for t in items if t and t.strip()}


def _pickup_tags(pickup_date: date) -> list[str]:
    return [PICKUP_TAG, f"{PICKUP_TAG}-{pickup_date.strftime('%d-%m-%Y')}"]


def _legacy_pickup_tag(pickup_date: date) -> str:
    """Etiqueta ``retiro-AAAA-MM-DD`` de los pedidos etiquetados antes del 11-11-2026."""
    return f"{PICKUP_TAG}-{pickup_date.isoformat()}"


def _tag_pickup_order(
    shop_domain: str,
    access_token: str,
    order: dict[str, Any],
    pickup_date: date,
) -> None:
    """Etiqueta el pedido con ``retiro`` y ``retiro-DD-MM-AAAA``.

    Best-effort: la etiqueta solo sirve para filtrar en el admin de Shopify; si
    falla, el pedido igual queda guardado con su fecha. Solo llama a Shopify si
    falta alguna etiqueta, así el ``orders/updated`` que dispara el propio
    ``tagsAdd`` no vuelve a etiquetar.
    """
    tags = _order_tags(order)
    missing = [t for t in _pickup_tags(pickup_date) if t not in tags]
    # Un pedido que ya tiene la etiqueta con fecha en el formato anterior no se
    # vuelve a etiquetar: quedaría con dos etiquetas para el mismo día.
    if _legacy_pickup_tag(pickup_date) in tags:
        missing = [t for t in missing if t == PICKUP_TAG]
    if not missing:
        return
    order_gid = order.get("admin_graphql_api_id") or (
        f"gid://shopify/Order/{_coerce_shopify_order_id(order['id'])}"
    )
    try:
        data = graphql_call(
            shop_domain,
            access_token,
            _TAGS_ADD,
            {"id": order_gid, "tags": missing},
            timeout=5,
        )
        errs = (data.get("tagsAdd") or {}).get("userErrors") or []
        if errs:
            logger.warning(
                "No se pudo etiquetar el pedido de retiro",
                extra={"order_gid": order_gid, "errors": errs},
            )
    except Exception:  # noqa: BLE001 — etiqueta best-effort
        logger.exception(
            "Error etiquetando el pedido de retiro", extra={"order_gid": order_gid}
        )


#: Pedidos de cotizaciones creadas por integraciones externas. El Draft Order
#: ya nace con la etiqueta y el atributo ``Origen`` (``quotes``,
#: ``draft_order_service.ORIGIN_*``) y el pedido los hereda; esto es el
#: respaldo por si Shopify no copia la etiqueta.
ORIGIN_ATTRIBUTE = "Origen"
ORIGIN_BY_LABEL = {"vambee ia": "VAMBEE_IA"}
ORIGIN_TAGS = {"VAMBEE_IA": "vambee-ia"}


def _origin_from_order(order: dict[str, Any]) -> str | None:
    """``VAMBEE_IA`` si el pedido trae el atributo ``Origen`` o la etiqueta."""
    label = (_note_attributes(order).get(ORIGIN_ATTRIBUTE) or "").strip().lower()
    if label in ORIGIN_BY_LABEL:
        return ORIGIN_BY_LABEL[label]
    tags = _order_tags(order)
    for origin, tag in ORIGIN_TAGS.items():
        if tag in tags:
            return origin
    return None


def _tag_origin_order(
    shop_domain: str, access_token: str, order: dict[str, Any], origin: str
) -> None:
    """Agrega la etiqueta de origen si falta (best-effort, sin bucle con ``orders/updated``)."""
    tag = ORIGIN_TAGS.get(origin)
    if not tag or tag in _order_tags(order):
        return
    order_gid = order.get("admin_graphql_api_id") or (
        f"gid://shopify/Order/{_coerce_shopify_order_id(order['id'])}"
    )
    try:
        data = graphql_call(
            shop_domain, access_token, _TAGS_ADD, {"id": order_gid, "tags": [tag]}, timeout=5
        )
        errs = (data.get("tagsAdd") or {}).get("userErrors") or []
        if errs:
            logger.warning(
                "No se pudo etiquetar el origen del pedido",
                extra={"order_gid": order_gid, "tag": tag, "errors": errs},
            )
        else:
            logger.info(
                "Pedido etiquetado con su origen",
                extra={"order_gid": order_gid, "tag": tag},
            )
    except Exception:  # noqa: BLE001 — etiqueta best-effort
        logger.exception(
            "Error etiquetando el origen del pedido", extra={"order_gid": order_gid}
        )


_ORDER_UPDATE_ATTRIBUTES = """
mutation agregarFacturacion($input: OrderInput!) {
  orderUpdate(input: $input) {
    order { id }
    userErrors { field message }
  }
}
"""

#: Datos de facturación que escribe la extensión ``manejo-factura`` del checkout
#: (``Documento`` no cuenta: la extensión lo fija siempre).
BILLING_ATTRIBUTE_KEYS = ("Rut", "Razon Social", "Giro", "Region", "Dirección", "Vendedor")


def _needs_billing_attributes(order: dict[str, Any]) -> bool:
    """Pedido B2B al que le falta alguno de los datos de facturación.

    No pasan por la extensión los Draft Orders completados desde el admin y los
    que completa la app, y la extensión escribe los datos de a uno: si el
    checkout se cierra a la mitad, el pedido queda con ``Documento`` y ``Rut``
    y nada más (#1180, #1189). Antes solo se revisaba ``Rut`` y esos pedidos
    quedaban incompletos.
    """
    if not _shopify_b2b_company_id_from_order_payload(order):
        return False
    attrs = _note_attributes(order)
    return any(not str(attrs.get(k) or "").strip() for k in BILLING_ATTRIBUTE_KEYS)


def _billing_attributes_missing(
    order: dict[str, Any], billing: list[dict[str, str]]
) -> list[str]:
    """Claves que el CRM puede aportar y que el pedido no trae (o trae vacías).

    Si el CRM no tiene un dato (p. ej. empresa sin vendedor), no se reintenta
    en cada ``orders/updated``.
    """
    attrs = _note_attributes(order)
    return [
        a["key"]
        for a in billing
        if a["key"] in BILLING_ATTRIBUTE_KEYS
        and str(a.get("value") or "").strip()
        and not str(attrs.get(a["key"]) or "").strip()
    ]


def _purchase_order_attribute(order: dict[str, Any]) -> list[dict[str, str]]:
    """Atributo ``OC`` de un pedido con crédito, desde el campo nativo de Shopify.

    El cliente escribe el número en el campo «Número de orden de compra» del
    checkout (``po_number``) y la extensión ``orden-compra`` adjunta el archivo
    como ``OC Archivo``. APRO IA lee ambos como atributos del pedido, así que
    aquí se copia el número. Solo en pedidos con archivo: el resto no cambia.
    """
    attrs = _note_attributes(order)
    numero = str(order.get("po_number") or "").strip()
    if (
        not numero
        or not str(attrs.get("OC Archivo") or "").strip()
        or str(attrs.get("OC") or "").strip()
    ):
        return []
    return [{"key": "OC", "value": numero}]


def _add_billing_attributes(
    shop_domain: str,
    access_token: str,
    order: dict[str, Any],
    billing: list[dict[str, str]],
) -> None:
    """Agrega al pedido los datos de facturación que escribe el checkout.

    ``orderUpdate`` reemplaza la lista completa de atributos, así que se
    conservan los que ya traía el pedido (p. ej. ``fecha_retiro``); un dato
    que ya venía con valor no se pisa. El ``orders/updated`` que dispara ya
    trae los datos y ``_billing_attributes_missing`` lo deja pasar.
    Best-effort: si falla, el pedido igual queda guardado.
    """
    order_gid = order.get("admin_graphql_api_id") or (
        f"gid://shopify/Order/{_coerce_shopify_order_id(order['id'])}"
    )
    existentes = _note_attributes(order)
    nuevos = {a["key"]: a["value"] for a in billing}
    merged = {
        **{k: v for k, v in nuevos.items() if not str(existentes.get(k) or "").strip()},
        **{k: v for k, v in existentes.items() if str(v or "").strip() or k not in nuevos},
    }
    try:
        data = graphql_call(
            shop_domain,
            access_token,
            _ORDER_UPDATE_ATTRIBUTES,
            {
                "input": {
                    "id": order_gid,
                    "customAttributes": [{"key": k, "value": v} for k, v in merged.items()],
                }
            },
            timeout=8,
        )
        errs = (data.get("orderUpdate") or {}).get("userErrors") or []
        if errs:
            logger.warning(
                "No se pudieron agregar los datos de facturación al pedido",
                extra={"order_gid": order_gid, "errors": errs},
            )
        else:
            logger.info(
                "Datos de facturación agregados al pedido",
                extra={
                    "order_gid": order_gid,
                    "order_name": order.get("name"),
                    "agregados": [k for k in nuevos if not str(existentes.get(k) or "").strip()],
                },
            )
    except Exception:  # noqa: BLE001 — best-effort
        logger.exception(
            "Error agregando los datos de facturación al pedido",
            extra={"order_gid": order_gid},
        )


def _payment_gateways_for_storage(order: dict[str, Any]) -> list[str]:
    """Medios de pago del pedido, normalizados a lista de strings.

    Shopify manda ``payment_gateway_names`` en el webhook REST y
    ``paymentGatewayNames`` en GraphQL; un pedido puede tener más de uno
    (ej. Webpay + Mercado Pago). ``["Bank Deposit"]`` es la transferencia.
    """
    raw = order.get("payment_gateway_names")
    if raw is None:
        raw = order.get("paymentGatewayNames")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [str(g).strip() for g in raw if str(g or "").strip()]


_ORDER_TRANSACTIONS = """
query mediosDePago($id: ID!) {
  order(id: $id) { tags transactions(first: 100) { status gateway } }
}
"""

#: Estados de una transacción que nunca llegó a cobrar.
_FAILED_TRANSACTION_STATUSES = {"FAILURE", "ERROR"}


def gateways_sin_fallidos(
    gateways: list[str],
    transactions: list[dict[str, Any]],
    tags: list[str] | set[str],
) -> list[str]:
    """Quita los medios de pago cuyos intentos fallaron todos.

    Shopify deja en ``payment_gateway_names`` también los intentos fallidos
    (#1204: tres Webpay rechazados y luego transferencia). Un medio sin
    transacciones que lo identifiquen se conserva. Con la etiqueta
    ``transferencia``, el pago ``manual`` es una transferencia bancaria.
    """
    estados: dict[str, set[str]] = {}
    for t in transactions:
        nombre = str(t.get("gateway") or "").strip().lower()
        estados.setdefault(nombre, set()).add(str(t.get("status") or "").upper())
    vigentes = [
        g
        for g in gateways
        if not estados.get(g.lower())
        or estados[g.lower()] - _FAILED_TRANSACTION_STATUSES
    ]
    if "transferencia" in {str(t).strip().lower() for t in tags}:
        vigentes = ["Bank Deposit" if g.lower() == "manual" else g for g in vigentes]
    # Si fallaron todos, se conserva lo que informó Shopify.
    return list(dict.fromkeys(vigentes)) or gateways


def _resolve_payment_gateways(shop_domain: str, order: dict[str, Any]) -> list[str]:
    """Medios de pago del webhook, sin los que solo tienen intentos fallidos.

    El payload no trae las transacciones: solo se consultan a Shopify si hay
    más de un medio. Best-effort: si falla, se guarda lo que trajo el webhook.
    """
    gateways = _payment_gateways_for_storage(order)
    if len(gateways) < 2:
        return gateways_sin_fallidos(gateways, [], _order_tags(order))
    try:
        # Sesión propia y ya cerrada al llamar a Shopify (el pool es de una conexión).
        with get_session() as session:
            token = session.scalar(
                select(ShopifyAppInstallation.shopify_access_token).where(
                    ShopifyAppInstallation.shop_domain == shop_domain
                )
            )
        if not (token or "").strip():
            return gateways
        gid = f"gid://shopify/Order/{_coerce_shopify_order_id(order['id'])}"
        data = graphql_call(
            shop_domain, token.strip(), _ORDER_TRANSACTIONS, {"id": gid}, timeout=8
        )
        node = data.get("order") or {}
        return gateways_sin_fallidos(
            gateways, node.get("transactions") or [], node.get("tags") or []
        )
    except Exception:  # noqa: BLE001 — best-effort
        logger.exception(
            "No se pudieron revisar los intentos de pago del pedido",
            extra={"shopify_order_id": str(order.get("id"))},
        )
        return gateways


def _total_from_payload(order: dict[str, Any]) -> Decimal | None:
    v = order.get("current_total_price")
    if v is not None and not isinstance(v, (dict, list)):
        d = _parse_decimal(v)
        if d is not None:
            return d
    v2 = order.get("total_price")
    return _parse_decimal(v2)


def _normalize_b2b_company_id_str(raw: Any) -> str | None:
    """Id numérico B2B de Shopify (Company) alineado con ``companies.shopify_company_id``."""
    if raw is None or isinstance(raw, (dict, list, bool)):
        return None
    if isinstance(raw, int):
        s = str(raw)
        return s if s.isdigit() else None
    s = str(raw).strip()
    if not s:
        return None
    m = _GID_SHOPIFY_COMPANY.match(s)
    if m:
        return m.group(1)
    if s.isdigit():
        return s
    return None


def _shopify_b2b_company_id_from_order_payload(
    order: dict[str, Any]
) -> str | None:
    """
    Intenta leer el id de Company B2B del payload REST/wh (pedido B2B).

    Orden: ``company.id`` (recurso Order), luego ``purchasing_entity`` /
    ``purchasingEntity`` (B2B / GraphQL-embed).
    """
    c = order.get("company")
    if isinstance(c, dict):
        r = _normalize_b2b_company_id_str(c.get("id"))
        if r:
            return r

    for key in ("purchasing_entity", "purchasingEntity"):
        pe = order.get(key)
        if not isinstance(pe, dict):
            continue
        pc = pe.get("PurchasingCompany") or pe.get("purchasing_company")
        if isinstance(pc, dict):
            comp = pc.get("company")
            if isinstance(comp, dict):
                r = _normalize_b2b_company_id_str(comp.get("id"))
                if r:
                    return r
        comp2 = pe.get("company")
        if isinstance(comp2, dict):
            r = _normalize_b2b_company_id_str(comp2.get("id"))
            if r:
                return r
    return None


def _resolve_order_crm_company_id(
    session: Session,
    inst: ShopifyAppInstallation | None,
    order: dict[str, Any],
) -> uuid.UUID | None:
    """
    Prioridad: 1) CRM ``companies`` cuyo ``shopify_company_id`` coincide con el
    B2B del pedido; 2) ``shopify_app_installations.company_id`` de la tienda.
    """
    b2b = _shopify_b2b_company_id_from_order_payload(order)
    if b2b:
        row = session.scalar(
            select(Company).where(Company.shopify_company_id == b2b)
        )
        if row is not None:
            return row.id
    if inst and inst.company_id is not None:
        return inst.company_id
    return None


def _close_quote_for_order(
    session: Any,
    *,
    shopify_order_id: str,
    company_id: uuid.UUID | None,
    order: dict[str, Any],
) -> str | None:
    """Cierra (``ACEPTADA``) la ``QuoteRequest`` asociada al pedido recién creado.

    Devuelve el ``source`` de la cotización enlazada (o ``None``), para marcar
    el origen del pedido.

    Matchea por:
    1. ``order_gid`` ya persistido (camino ``draftOrderComplete`` / net terms).
    2. Referencia al draft en el payload (camino invoice → pago): la order creada
       desde un draft incluye su id; se compara contra ``draft_order_gid``.
    Non-blocking: cualquier error se ignora (no debe romper el upsert del pedido).
    """
    try:
        order_gid = f"gid://shopify/Order/{shopify_order_id}"
        quote = session.scalar(
            select(QuoteRequest).where(QuoteRequest.order_gid == order_gid)
        )
        if quote is None:
            raw_draft = order.get("draft_order_id") or order.get("draftOrderId")
            nested = order.get("draft_order")
            if not raw_draft and isinstance(nested, dict):
                raw_draft = nested.get("id")
            if raw_draft:
                draft_gid = (
                    str(raw_draft)
                    if str(raw_draft).startswith("gid://")
                    else f"gid://shopify/DraftOrder/{raw_draft}"
                )
                quote = session.scalar(
                    select(QuoteRequest).where(
                        QuoteRequest.draft_order_gid == draft_gid
                    )
                )
        if quote is None:
            return None
        quote.order_gid = order_gid
        if quote.status not in ("ACEPTADA",):
            quote.status = "ACEPTADA"
        return getattr(quote, "source", None)
    except Exception:  # noqa: BLE001 — cierre best-effort
        logger.exception(
            "No se pudo cerrar la cotización asociada al pedido",
            extra={"shopify_order_id": shopify_order_id},
        )
        return None


def upsert_from_shopify_payload(
    shop_domain: str, order: dict[str, Any]
) -> dict[str, Any]:
    if not order or "id" not in order:
        raise ValueError("Payload de orden inválido")

    shopify_order_id = _coerce_shopify_order_id(order["id"])
    soid_str = (order.get("name") or "").strip() or f"#{shopify_order_id}"
    lines = _line_items_for_storage(order)
    shipping = _shipping_lines_for_storage(order)
    shipping_address = _shipping_address_for_storage(order)
    fin = order.get("financial_status")
    fin_s = fin if isinstance(fin, str) else None
    internal = internal_status_from_financial(fin_s)
    total = _total_from_payload(order)
    subtotal = _parse_decimal(
        order.get("subtotal_price") or order.get("subtotalPrice")
    )
    email = order.get("email")
    if isinstance(email, str):
        email = email.strip() or None
    else:
        email = None
    fulfill = order.get("fulfillment_status")
    if not isinstance(fulfill, str):
        fulfill = None
    cur = order.get("currency")
    if not isinstance(cur, str):
        cur = None
    updated = _parse_shopify_ts(
        order.get("updated_at") or order.get("updatedAt")
    )
    gateways = _resolve_payment_gateways(shop_domain, order)
    pickup_date, pickup_location = _pickup_from_order(order)
    tag_with: tuple[str, str] | None = None
    billing: list[dict[str, str]] = []
    billing_with: tuple[str, str] | None = None
    origin: str | None = None
    origin_with: tuple[str, str] | None = None
    needs_billing = _needs_billing_attributes(order)

    with get_session() as session:
        inst = session.scalar(
            select(ShopifyAppInstallation).where(
                ShopifyAppInstallation.shop_domain == shop_domain
            )
        )
        company_id = _resolve_order_crm_company_id(session, inst, order)

        row = session.scalar(
            select(ShopifyOrder).where(
                and_(
                    ShopifyOrder.shop_domain == shop_domain,
                    ShopifyOrder.shopify_order_id == shopify_order_id,
                )
            )
        )
        if row is None:
            row = ShopifyOrder(
                id=uuid.uuid4(),
                shopify_order_id=shopify_order_id,
                shop_domain=shop_domain,
                company_id=company_id,
            )
            session.add(row)

        row.order_name = soid_str
        row.email = email
        row.financial_status = fin_s
        row.fulfillment_status = fulfill
        row.currency = cur
        row.subtotal_price = subtotal
        row.total_price = total
        row.internal_status = internal
        row.shopify_updated_at = updated
        # Sincronizar siempre con la instalación: si antes era NULL y ya vinculaste
        # empresa en OAuth, el próximo webhook deja de dejar el pedido fuera del IN (…).
        if company_id:
            row.company_id = company_id
        row.line_items = lines
        row.shipping_lines = shipping if shipping else None
        row.shipping_address = shipping_address
        row.payment_gateway_names = gateways or None
        row.pickup_date = pickup_date
        row.pickup_location = pickup_location
        if pickup_date and inst and (inst.shopify_access_token or "").strip():
            tag_with = (inst.shop_domain, inst.shopify_access_token.strip())
        if needs_billing and inst and (inst.shopify_access_token or "").strip():
            billing = atributos_pedido(
                session, _shopify_b2b_company_id_from_order_payload(order) or ""
            )
            if not _billing_attributes_missing(order, billing):
                billing = []
        # En la misma escritura que la facturación: `orderUpdate` reemplaza la
        # lista completa y dos llamadas seguidas se pisarían.
        billing = billing + _purchase_order_attribute(order)
        if billing and inst and (inst.shopify_access_token or "").strip():
            billing_with = (inst.shop_domain, inst.shopify_access_token.strip())
        # Cierre del ciclo de cotización (best-effort) si el pedido viene de un draft.
        quote_source = _close_quote_for_order(
            session,
            shopify_order_id=shopify_order_id,
            company_id=company_id,
            order=order,
        )
        origin = _origin_from_order(order) or (
            quote_source if quote_source in ORIGIN_TAGS else None
        )
        if origin:
            row.source_tag = origin
            if inst and (inst.shopify_access_token or "").strip():
                origin_with = (inst.shop_domain, inst.shopify_access_token.strip())
        session.flush()
        out = row.to_dict()
        session.commit()
    # Fuera de la transacción: una llamada lenta a Shopify no debe retener la sesión.
    if tag_with and pickup_date:
        _tag_pickup_order(tag_with[0], tag_with[1], order, pickup_date)
    if billing and billing_with:
        _add_billing_attributes(billing_with[0], billing_with[1], order, billing)
    if origin and origin_with:
        _tag_origin_order(origin_with[0], origin_with[1], order, origin)
    return out


def _scoped_where(user: dict[str, Any]):
    """
    Cláusula SQL de alcance para el listado/lectura vía filas ``shopify_orders``.

    - Plataforma (SUPERADMIN, ADMIN): sin restricción por empresa.
    - Resto: ``shopify_orders.company_id`` debe estar en ``user['order_company_ids']``
      (M2M ``user_companies`` + ``users.company_id`` al adjuntar el contexto), sin
      depender de ``?company_id=`` para el alcance base. Filas con ``shopify_orders.company_id``
      nulos no coinciden (convienen backfill vía instalación / webhook).
    """
    from utils.cognito_order_access import (  # noqa: WPS433
        is_platform_admin,
        order_accessible_company_uuids,
    )

    if is_platform_admin(user):
        return sa.true()
    uuids = order_accessible_company_uuids(user)
    if not uuids:
        return sa.false()
    return ShopifyOrder.company_id.in_(uuids)


def list_orders_for_user(
    user: dict[str, Any],
    *,
    limit: int,
    offset: int,
    status: str | None,
    company_id: str | None,
    q_text: str | None = None,
    pickup_date: str | None = None,
    source: str | None = None,
) -> list[dict[str, Any]]:
    """
    Lista pedidos visibles al usuario autenticado (token Cognito → usuario BD).

    Staff no plataforma: siempre restringido a
    ``shopify_orders.company_id IN (order_company_ids)`` derivado de Cognito
    + ``user_companies``. El query ``company_id`` es **opcional** y solo acota
    a una empresa **dentro** de ese conjunto; no hace falta enviarlo para
    recibir el listado de todas las empresas asignadas.
    """
    from utils.cognito_order_access import (  # noqa: WPS433
        is_platform_admin,
        order_accessible_company_uuids,
    )

    with get_session() as session:
        q = select(ShopifyOrder).where(_scoped_where(user))
        if company_id and str(company_id).strip():
            try:
                cf = uuid.UUID(str(company_id).strip())
            except ValueError:
                return []
            if is_platform_admin(user):
                q = q.where(ShopifyOrder.company_id == cf)
            else:
                if cf not in order_accessible_company_uuids(user):
                    return []
                q = q.where(ShopifyOrder.company_id == cf)
        if status in ("PENDING", "CLOSED"):
            q = q.where(ShopifyOrder.internal_status == status)
        if q_text and q_text.strip():
            like = f"%{q_text.strip()}%"
            q = q.where(
                sa.or_(
                    ShopifyOrder.order_name.ilike(like),
                    ShopifyOrder.email.ilike(like),
                )
            )
        if pickup_date and pickup_date.strip():
            if pickup_date.strip().lower() == "any":
                q = q.where(ShopifyOrder.pickup_date.is_not(None))
            else:
                try:
                    dia = date.fromisoformat(pickup_date.strip())
                except ValueError as e:
                    raise ValueError("pickup_date debe ser AAAA-MM-DD o 'any'") from e
                q = q.where(ShopifyOrder.pickup_date == dia)
        if source and source.strip():
            q = q.where(ShopifyOrder.source_tag == source.strip().upper())
        q = q.order_by(
            desc(ShopifyOrder.shopify_updated_at), desc(ShopifyOrder.created_at)
        )
        q = q.offset(offset).limit(min(max(limit, 1), 200))
        # company_name sale de la relación en to_dict(); sin este eager-load
        # serían hasta 200 SELECT extra por request.
        q = q.options(selectinload(ShopifyOrder.company))
        rows = list(session.scalars(q).all())
        comprobantes = current_receipts(session, [r.id for r in rows])
        return [
            {**r.to_dict(), "transfer_receipt": panel_receipt(comprobantes.get(r.id))}
            for r in rows
        ]


def get_order_stats_for_user(user: dict[str, Any]) -> dict[str, Any]:
    """Contadores y montos agregados de pedidos visibles al usuario (dashboard / KPIs de ventas)."""
    with get_session() as session:
        scope = _scoped_where(user)

        def _count(*extra: Any) -> int:
            stmt = select(sa.func.count()).select_from(ShopifyOrder).where(scope, *extra)
            return int(session.scalar(stmt) or 0)

        def _total(*extra: Any) -> str:
            stmt = (
                select(sa.func.coalesce(sa.func.sum(ShopifyOrder.total_price), 0))
                .select_from(ShopifyOrder)
                .where(scope, *extra)
            )
            return str(session.scalar(stmt) or 0)

        today_filter = ShopifyOrder.created_at >= sa.func.date_trunc(
            "day", sa.func.now()
        )
        week_filter = ShopifyOrder.created_at >= sa.func.date_trunc(
            "week", sa.func.now()
        )
        pending_payment_filter = sa.func.lower(ShopifyOrder.financial_status).in_(
            ["pending", "unpaid", "partially_paid"]
        )

        today_count = _count(today_filter)
        week_count = _count(week_filter)
        pending_payment_count = _count(pending_payment_filter)
        today_total = _total(today_filter)
        week_total = _total(week_filter)
    return {
        "today_count": today_count,
        "week_count": week_count,
        "pending_payment_count": pending_payment_count,
        "today_total": today_total,
        "week_total": week_total,
    }


def _company_block(company: Company | None) -> dict[str, Any] | None:
    """Ficha de la empresa CRM para el detalle del pedido.

    Solo se arma en el detalle, no en el listado: resolver el contacto principal
    implica recorrer ``clients`` y serían N consultas extra por página.

    ``contact_email`` es el del **contacto principal de la empresa**
    (``Client.is_main_contact``), distinto de ``ShopifyOrder.email``, que es el
    del comprador que hizo el checkout — pueden no coincidir en B2B.
    """
    if company is None:
        return None

    contacto = None
    for cli in company.clients or []:
        if cli.is_main_contact:
            contacto = cli
            break
    if contacto is None:
        # Sin principal marcado: el primero con email sirve de referencia.
        contacto = next(
            (c for c in (company.clients or []) if (c.email or "").strip()), None
        )

    return {
        "id": str(company.id),
        "name": company.name,
        "billing_razon_social": company.billing_razon_social,
        "billing_rut": company.billing_rut,
        "contact_email": (contacto.email if contacto else None) or None,
        "contact_name": (contacto.name if contacto else None) or None,
        "contact_phone": (contacto.phone if contacto else None) or None,
        "is_main_contact": bool(contacto.is_main_contact) if contacto else False,
    }


def get_order_for_user(user: dict[str, Any], order_id: str) -> dict[str, Any] | None:
    from utils.cognito_order_access import (  # noqa: WPS433
        can_read_order,
        get_order_by_id,
    )

    with get_session() as session:
        row = get_order_by_id(session, order_id)
        if not row or not can_read_order(user, row):
            return None
        data = row.to_dict()
        data["company"] = _company_block(row.company)
        data["transfer_receipt"] = panel_receipt(
            current_receipts(session, [row.id]).get(row.id)
        )
        shop_domain = row.shop_domain
        shopify_oid = row.shopify_order_id
        missing_address = row.shipping_address is None

    if missing_address:
        refreshed = _refresh_shipping_address(shop_domain, shopify_oid)
        if refreshed is not None:
            data["shipping_address"] = refreshed
    return data


def _refresh_shipping_address(shop_domain: str, shopify_order_id: str) -> dict | None:
    """Trae de Shopify la dirección de un pedido guardado antes de la migración ``033``.

    Best-effort: se guarda (``{}`` si no tiene) para no volver a consultar; si
    Shopify falla, el detalle se muestra igual sin dirección. Cada sesión se
    abre y cierra por separado: el pool es de una conexión.
    """
    from services.shopify_order_graphql import fetch_order_rest  # noqa: WPS433

    with get_session() as session:
        inst = session.scalar(
            select(ShopifyAppInstallation).where(
                ShopifyAppInstallation.shop_domain == shop_domain
            )
        )
        token = ((inst.shopify_access_token if inst else None) or "").strip()
    if not token:
        return None
    try:
        fresh = fetch_order_rest(shop_domain, token, shopify_order_id)
    except Exception:  # noqa: BLE001 — la dirección es complementaria
        logger.exception(
            "No se pudo traer la dirección de despacho desde Shopify",
            extra={"shop_domain": shop_domain, "shopify_order_id": shopify_order_id},
        )
        return None
    address = _shipping_address_for_storage(fresh)
    with get_session() as session:
        row = session.scalar(
            select(ShopifyOrder).where(
                and_(
                    ShopifyOrder.shop_domain == shop_domain,
                    ShopifyOrder.shopify_order_id == shopify_order_id,
                )
            )
        )
        if row is not None:
            row.shipping_address = address
            session.commit()
    return address


def apply_order_updates(
    user: dict[str, Any], order_id: str, body: dict[str, Any]
) -> dict[str, Any]:
    """PATCH unificado: notas CRM (solo PENDING) y/o sincronización con Shopify (Order Edit)."""
    from services.shopify_order_graphql import (  # noqa: WPS433
        apply_order_edits_via_shopify,
        fetch_order_rest,
    )
    from utils.cognito_order_access import (  # noqa: WPS433
        can_read_order,
        can_shopify_edit_order,
        can_write_intervention,
        get_order_by_id,
    )

    wants_notes = "intervention_notes" in body
    raw_li = body.get("shopify_line_items")
    wants_shopify_lines = isinstance(raw_li, list) and len(raw_li) > 0
    raw_sh = body.get("shopify_shipping")
    wants_shopify_ship = (
        isinstance(raw_sh, dict)
        and raw_sh
        and (
            str(raw_sh.get("title") or "").strip() != ""
            or raw_sh.get("price") not in (None, "")
        )
    )
    wants_shopify = wants_shopify_lines or wants_shopify_ship

    if not wants_notes and not wants_shopify:
        raise ValueError("No se indicaron cambios (intervention_notes o shopify_*)")

    uid = uuid.UUID(user["id"])
    shop_domain: str
    shopify_oid: str
    order_currency: str

    with get_session() as session:
        row: ShopifyOrder | None = get_order_by_id(session, order_id)
        if not row:
            raise LookupError("Pedido no encontrado")
        if not can_read_order(user, row):
            raise PermissionError("Sin permiso para ver este pedido")
        if wants_shopify:
            if row.internal_status == "CLOSED":
                raise PermissionError(
                    "Los pedidos cerrados no se pueden editar en Shopify"
                )
            if not can_shopify_edit_order(user, row):
                raise PermissionError("Sin permiso para editar el pedido en Shopify")
        if wants_notes:
            if not can_write_intervention(user, row):
                raise PermissionError(
                    "Sin permiso para notas o el pedido no está pendiente"
                )
            notes = body.get("intervention_notes")
            if notes is not None and not isinstance(notes, str):
                raise ValueError("intervention_notes debe ser texto")
            if notes is not None and len(notes) > 16000:
                raise ValueError("intervention_notes demasiado largo")
            row.intervention_notes = notes.strip() or None

        shop_domain = row.shop_domain
        shopify_oid = row.shopify_order_id
        order_currency = (row.currency or "USD").strip()
        session.commit()

    if wants_shopify:
        with get_session() as session:
            inst = session.scalar(
                select(ShopifyAppInstallation).where(
                    ShopifyAppInstallation.shop_domain == shop_domain
                )
            )
            token = (inst.shopify_access_token if inst else None) or ""
        if not str(token).strip():
            raise ValueError(
                "La tienda no tiene token OAuth; conecta Shopify en el admin"
            )

        staff_raw = body.get("shopify_staff_note")
        staff_note: str | None
        if staff_raw is None or staff_raw == "":
            staff_note = None
        elif isinstance(staff_raw, str):
            staff_note = staff_raw.strip() or None
        else:
            raise ValueError("shopify_staff_note debe ser texto")

        restock = body.get("shopify_restock_on_decrease")
        if restock is None:
            restock_on_decrease = True
        elif isinstance(restock, bool):
            restock_on_decrease = restock
        else:
            raise ValueError("shopify_restock_on_decrease debe ser booleano")

        line_payload: list[dict[str, Any]] | None = None
        if wants_shopify_lines:
            line_payload = []
            for item in raw_li:
                if not isinstance(item, dict):
                    raise ValueError("Cada shopify_line_items[] debe ser un objeto")
                line_payload.append(item)

        ship_payload: dict[str, Any] | None = None
        if wants_shopify_ship:
            ship_payload = raw_sh

        tok = str(token).strip()
        apply_order_edits_via_shopify(
            shop_domain,
            tok,
            shopify_oid,
            line_items=line_payload,
            shipping=ship_payload,
            order_currency=order_currency,
            restock_on_decrease=restock_on_decrease,
            staff_note=staff_note,
        )
        fresh = fetch_order_rest(shop_domain, tok, shopify_oid)
        upsert_from_shopify_payload(shop_domain, fresh)

    with get_session() as session:
        row3 = get_order_by_id(session, order_id)
        if row3:
            row3.last_intervened_by_user_id = uid
            session.commit()

    out = get_order_for_user(user, order_id)
    if not out:
        raise LookupError("Pedido no encontrado")
    return out


def send_order_invoice(
    user: dict[str, Any],
    order_id: str,
    *,
    email: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Envía la factura/invoice del pedido al cliente vía ``orderInvoiceSend``.

    Restricciones:
      - Solo roles de intervención (``SUPERADMIN`` / ``ADMIN`` / ``SALES``).
      - Solo pedidos ``PENDING`` (un pedido ``CLOSED`` ya está pagado).
      - Tienda con instalación OAuth válida y scope ``write_orders``.
    """
    from services.shopify_order_graphql import (  # noqa: WPS433
        send_order_invoice_via_shopify,
    )
    from utils.cognito_order_access import (  # noqa: WPS433
        can_write_intervention,
        get_order_by_id,
    )

    uid = uuid.UUID(user["id"])
    shop_domain: str
    shopify_oid: str

    with get_session() as session:
        row: ShopifyOrder | None = get_order_by_id(session, order_id)
        if not row:
            raise LookupError("Pedido no encontrado")
        if not can_write_intervention(user, row):
            raise PermissionError(
                "Sin permiso para enviar la factura o el pedido no está pendiente"
            )
        shop_domain = row.shop_domain
        shopify_oid = row.shopify_order_id

    with get_session() as session:
        inst = session.scalar(
            select(ShopifyAppInstallation).where(
                ShopifyAppInstallation.shop_domain == shop_domain
            )
        )
        token = (inst.shopify_access_token if inst else None) or ""
    if not str(token).strip():
        raise ValueError(
            "La tienda no tiene token OAuth; conecta Shopify en el admin"
        )

    send_order_invoice_via_shopify(
        shop_domain,
        str(token).strip(),
        shopify_oid,
        email=email,
    )

    with get_session() as session:
        row3 = get_order_by_id(session, order_id)
        if row3:
            row3.last_intervened_by_user_id = uid
            session.commit()

    out = get_order_for_user(user, order_id)
    if not out:
        raise LookupError("Pedido no encontrado")
    return out


def fulfill_order(
    user: dict[str, Any],
    order_id: str,
    *,
    notify_customer: bool = False,
) -> dict[str, Any]:
    """Prepara el pedido creando un fulfillment en Shopify para todos los FulfillmentOrders abiertos."""
    from services.shopify_order_graphql import (  # noqa: WPS433
        fetch_order_rest,
        fulfill_all_pending,
    )
    from utils.cognito_order_access import (  # noqa: WPS433
        can_shopify_edit_order,
        get_order_by_id,
    )

    uid = uuid.UUID(user["id"])
    shop_domain: str
    shopify_oid: str

    with get_session() as session:
        row: ShopifyOrder | None = get_order_by_id(session, order_id)
        if not row:
            raise LookupError("Pedido no encontrado")
        if not can_shopify_edit_order(user, row):
            raise PermissionError("Sin permiso para preparar este pedido")
        if row.fulfillment_status == "fulfilled":
            raise ValueError("El pedido ya está completamente preparado")
        _ensure_order_paid(row)
        shop_domain = row.shop_domain
        shopify_oid = row.shopify_order_id

    with get_session() as session:
        inst = session.scalar(
            select(ShopifyAppInstallation).where(
                ShopifyAppInstallation.shop_domain == shop_domain
            )
        )
        token = (inst.shopify_access_token if inst else None) or ""
    if not str(token).strip():
        raise ValueError(
            "La tienda no tiene token OAuth; conecta Shopify en el admin"
        )

    tok = str(token).strip()
    fulfill_all_pending(shop_domain, tok, shopify_oid, notify_customer=notify_customer)
    fresh = fetch_order_rest(shop_domain, tok, shopify_oid)
    upsert_from_shopify_payload(shop_domain, fresh)

    with get_session() as session:
        row3 = get_order_by_id(session, order_id)
        if row3:
            row3.last_intervened_by_user_id = uid
            session.commit()

    out = get_order_for_user(user, order_id)
    if not out:
        raise LookupError("Pedido no encontrado")
    return out


# Estados de pago de Shopify con los que el pedido se puede preparar. Un
# reembolso parcial no deshace el pago del resto del pedido.
PAID_FINANCIAL_STATUSES = frozenset({"paid", "partially_refunded"})


def _ensure_order_paid(row: ShopifyOrder) -> None:
    """Un pedido solo se prepara (o se marca listo/retirado) si está pagado."""
    if (row.financial_status or "").strip().lower() not in PAID_FINANCIAL_STATUSES:
        raise ValueError("El pedido no está pagado; no se puede preparar")


def mark_order_ready_for_pickup(user: dict[str, Any], order_id: str) -> dict[str, Any]:
    """Marca un pedido de retiro en tienda como listo para retirar.

    Llama a ``fulfillmentOrderLineItemsPreparedForPickup``: Shopify le avisa al
    cliente («Tu pedido está listo para retiro»). El pedido sigue abierto; se
    cierra con ``fulfill_order`` cuando el cliente lo retira. Guarda
    ``pickup_ready_at`` para que el panel sepa qué botón mostrar.
    """
    from services.shopify_order_graphql import (  # noqa: WPS433
        fetch_order_rest,
        prepare_pickup_fulfillment_orders,
    )
    from utils.cognito_order_access import (  # noqa: WPS433
        can_shopify_edit_order,
        get_order_by_id,
    )

    uid = uuid.UUID(user["id"])
    with get_session() as session:
        row: ShopifyOrder | None = get_order_by_id(session, order_id)
        if not row:
            raise LookupError("Pedido no encontrado")
        if not can_shopify_edit_order(user, row):
            raise PermissionError("Sin permiso para preparar este pedido")
        if row.fulfillment_status == "fulfilled":
            raise ValueError("El pedido ya fue retirado")
        if row.pickup_ready_at is not None:
            raise ValueError("El pedido ya está marcado como listo para retiro")
        _ensure_order_paid(row)
        shop_domain = row.shop_domain
        shopify_oid = row.shopify_order_id

    # Token antes de abrir otra sesión: el pool es de una conexión.
    with get_session() as session:
        inst = session.scalar(
            select(ShopifyAppInstallation).where(
                ShopifyAppInstallation.shop_domain == shop_domain
            )
        )
        token = ((inst.shopify_access_token if inst else None) or "").strip()
    if not token:
        raise ValueError("La tienda no tiene token OAuth; conecta Shopify en el admin")

    prepare_pickup_fulfillment_orders(shop_domain, token, shopify_oid)
    fresh = fetch_order_rest(shop_domain, token, shopify_oid)
    upsert_from_shopify_payload(shop_domain, fresh)

    with get_session() as session:
        row2 = get_order_by_id(session, order_id)
        if row2:
            row2.pickup_ready_at = datetime.now(timezone.utc)
            row2.last_intervened_by_user_id = uid
            session.commit()

    out = get_order_for_user(user, order_id)
    if not out:
        raise LookupError("Pedido no encontrado")
    return out


_ORDER_PAYMENTS = """
query pagosDelPedido($id: ID!) {
  order(id: $id) {
    transactions(first: 100) {
      id kind status gateway paymentId authorizationCode createdAt
      amountSet { shopMoney { amount currencyCode } }
    }
  }
}
"""

#: Movimientos de dinero; una autorización por sí sola no es un pago.
_PAYMENT_KINDS = {"SALE", "CAPTURE", "REFUND"}


def get_order_payments_for_user(
    user: dict[str, Any], order_id: str
) -> list[dict[str, Any]] | None:
    """Pagos y reembolsos exitosos del pedido, en vivo desde Shopify.

    ``None`` si el pedido no existe o el usuario no puede verlo.
    """
    from utils.cognito_order_access import (  # noqa: WPS433
        can_read_order,
        get_order_by_id,
    )

    # La sesión se cierra antes de llamar a Shopify: el pool es de una conexión.
    with get_session() as session:
        row = get_order_by_id(session, order_id)
        if not row or not can_read_order(user, row):
            return None
        shop_domain, shopify_order_id = row.shop_domain, row.shopify_order_id
        token = session.scalar(
            select(ShopifyAppInstallation.shopify_access_token).where(
                ShopifyAppInstallation.shop_domain == shop_domain
            )
        )
    if not (token or "").strip():
        raise RuntimeError(f"Sin token de Shopify para {shop_domain}")
    data = graphql_call(
        shop_domain,
        token.strip(),
        _ORDER_PAYMENTS,
        {"id": f"gid://shopify/Order/{shopify_order_id}"},
        timeout=8,
    )
    out = []
    for t in (data.get("order") or {}).get("transactions") or []:
        if t.get("status") != "SUCCESS" or t.get("kind") not in _PAYMENT_KINDS:
            continue
        monto = (t.get("amountSet") or {}).get("shopMoney") or {}
        out.append(
            {
                "id": t["id"],
                "kind": t["kind"],
                "gateway": t.get("gateway") or "",
                "amount": monto.get("amount"),
                "currency": monto.get("currencyCode"),
                "payment_id": t.get("paymentId"),
                "authorization_code": t.get("authorizationCode"),
                "created_at": t.get("createdAt"),
            }
        )
    return out


def get_line_item_featured_images_for_order(
    user: dict[str, Any], order_id: str
) -> dict[str, str | None] | None:
    """Mapa product_id (str) -> URL imagen destacada. None si pedido inaccesible."""
    from utils.cognito_order_access import (  # noqa: WPS433
        can_read_order,
        get_order_by_id,
    )

    from services.shopify_product_images import (  # noqa: WPS433
        fetch_product_featured_images_bulk,
    )

    with get_session() as session:
        row = get_order_by_id(session, order_id)
        if not row or not can_read_order(user, row):
            return None
        inst = session.scalar(
            select(ShopifyAppInstallation).where(
                ShopifyAppInstallation.shop_domain == row.shop_domain
            )
        )
        token = (inst.shopify_access_token if inst else None) or ""
        if not token.strip():
            return {}
        pids: list[str] = []
        raw_lines = row.line_items
        if isinstance(raw_lines, list):
            for li in raw_lines:
                if isinstance(li, dict) and li.get("product_id"):
                    pids.append(str(li["product_id"]))
        return fetch_product_featured_images_bulk(row.shop_domain, token, pids)
