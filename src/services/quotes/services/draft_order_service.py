"""Arma las mutaciones de Draft Order para las cotizaciones negociadas.

Reusa el cliente Admin GraphQL compartido (``shopify/graphql.py``), la
resolución de tienda/token (``shopify/store.py``) y de CompanyLocation
(``shopify/companies.py``). Las mutaciones fueron validadas con el MCP
shopify-dev (``validate_graphql_codeblocks``).

Convención de impuestos: ``negotiated_unit_price`` es **neto**; se pasa como
``priceOverride`` y Shopify aplica el impuesto según la config de la tienda /
CompanyLocation. Verificar la coherencia del ``totalPriceSet`` vs el PDF.
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from pathlib import Path
from urllib.request import Request, urlopen

from aws_lambda_powertools import Logger
from sqlalchemy.orm import Session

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

from database.models.quote_request import QuoteRequest  # noqa: E402
from shopify.companies import (  # noqa: E402
    first_location_for_company,
    main_contact_for_company,
    normalize_company_gid,
)
from shopify.graphql import format_user_errors, graphql_call, shopify_api_version  # noqa: E402
from shopify.billing_attributes import atributos_pedido  # noqa: E402
from shopify.store import resolve_store_token  # noqa: E402

logger = Logger()

_DRAFT_ORDER_CREATE = """
mutation crearCotizacionNegociada($input: DraftOrderInput!) {
  draftOrderCreate(input: $input) {
    draftOrder {
      id
      name
      ready
      status
      totalPriceSet { shopMoney { amount currencyCode } }
      purchasingEntity {
        ... on PurchasingCompany {
          company { id name }
          location { id name }
        }
      }
    }
    userErrors { field message }
  }
}
"""

_DRAFT_ORDER_UPDATE = """
mutation actualizarCotizacion($id: ID!, $input: DraftOrderInput!) {
  draftOrderUpdate(id: $id, input: $input) {
    draftOrder {
      id
      name
      status
      totalPriceSet { shopMoney { amount currencyCode } }
    }
    userErrors { field message }
  }
}
"""

_DRAFT_ORDER_INVOICE_SEND = """
mutation enviarInvoice($id: ID!) {
  draftOrderInvoiceSend(id: $id) {
    draftOrder { id status invoiceUrl }
    userErrors { field message }
  }
}
"""

def fetch_rates_from_shipping_service(
    city: str, auth_header: str, packages: list[dict] | None = None
) -> list[dict]:
    """Llama al servicio shipping propio para obtener la tarifa de despacho a una ciudad.

    Usa el mismo token Bearer del usuario que ya autenticó el request de cotizaciones,
    evitando la necesidad de credenciales adicionales.
    ``packages`` es una lista de dicts con ``weight_kg``; si está vacía el servicio
    asume 1 kg por defecto.
    """
    import os
    shipping_url = (os.environ.get("SHIPPING_API_URL") or "").rstrip("/")
    if not shipping_url or not auth_header or not city:
        return []
    payload = json.dumps({"destination_locality": city, "packages": packages or []}).encode("utf-8")
    req = Request(
        f"{shipping_url}/api/v1/shipping/quote",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": auth_header,
        },
    )
    try:
        with urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        result = (body.get("data") or {})
        # Usar precio neto (sin IVA) para que el modal lo muestre correctamente
        total_neto = result.get("total_neto_clp")
        if total_neto is None:
            return []
        title = "Apro Click — Carga consolidada"
        return [{"title": title, "handle": "shipping-service", "price": str(int(total_neto)), "currency": "CLP"}]
    except Exception as e:
        logger.warning("Llamada al shipping service falló", city=city, error=str(e))
        return []

_DELIVERY_PROFILES = """
query tarifasDespacho {
  deliveryProfiles(first: 20) {
    edges {
      node {
        profileLocationGroups {
          locationGroupZones(first: 20) {
            edges {
              node {
                methodDefinitions(first: 30) {
                  edges {
                    node {
                      name
                      active
                      rateProvider {
                        ... on DeliveryRateDefinition {
                          price { amount currencyCode }
                        }
                      }
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""

_LOCATION_ADDRESS = """
query direccionLocation($id: ID!) {
  companyLocation(id: $id) {
    name
    billingAddress {
      address1
      address2
      city
      zoneCode
      zip
      countryCode
      phone
    }
  }
}
"""

_VARIANT_WEIGHTS = """
query pesoVariantes($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on ProductVariant {
      id
      weight
      weightUnit
    }
  }
}
"""

_VARIANT_BY_SKU = """
query variantePorSKU($query: String!) {
  productVariants(first: 5, query: $query) {
    edges {
      node {
        id
        sku
        displayName
        price
        product { title }
        stock: metafield(namespace: "aproclick", key: "stock") { value }
      }
    }
  }
}
"""

#: Precio de la variante en la lista (catálogo B2B) de una sucursal.
_VARIANT_PRICES = """
query preciosPorSucursal($query: String!, $location: ID!, $context: ContextualPricingContext!) {
  productVariants(first: 250, query: $query) {
    nodes {
      id
      sku
      displayName
      product { status publishedInContext(context: {companyLocationId: $location}) }
      contextualPricing(context: $context) { price { amount currencyCode } }
      stock: metafield(namespace: "aproclick", key: "stock") { value }
    }
  }
}
"""

_VARIANTS_STOCK = """
query stockVariantes($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on ProductVariant {
      id
      stock: metafield(namespace: "aproclick", key: "stock") { value }
    }
  }
}
"""

_DRAFT_ORDER_INVOICE_URL = """
query linkPagoCotizacion($id: ID!) {
  draftOrder(id: $id) {
    id
    status
    invoiceUrl
    order { id name displayFinancialStatus statusPageUrl }
  }
}
"""

_DRAFT_ORDERS_STATE = """
query estadoDraftsCotizaciones($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on DraftOrder {
      id
      status
      order { id name displayFinancialStatus }
    }
  }
}
"""

#: Tope de ids por llamada a ``nodes`` (Shopify admite hasta 250).
_NODES_BATCH = 100

_CAMPOS_DIRECCION = """
  firstName lastName companyName address1 address2 city zoneCode zip countryCode phone
"""

_DRAFT_ORDER_ADDRESSES = f"""
query direccionesDraft($id: ID!) {{
  draftOrder(id: $id) {{
    shippingAddress {{ address1 }}
    billingAddress {{ address1 }}
    purchasingEntity {{
      ... on PurchasingCompany {{
        location {{
          shippingAddress {{ {_CAMPOS_DIRECCION} }}
          billingAddress {{ {_CAMPOS_DIRECCION} }}
        }}
      }}
    }}
  }}
}}
"""

_DRAFT_ORDER_COMPLETE = """
mutation completarDraft($id: ID!, $paymentPending: Boolean, $paymentGatewayId: ID) {
  draftOrderComplete(
    id: $id, paymentPending: $paymentPending, paymentGatewayId: $paymentGatewayId
  ) {
    draftOrder {
      id
      status
      order { id name displayFinancialStatus paymentGatewayNames }
    }
    userErrors { field message }
  }
}
"""

_ORDER_INVOICE_SEND = """
mutation enviarCobroPedido($id: ID!) {
  orderInvoiceSend(id: $id) {
    order { id name email }
    userErrors { field message }
  }
}
"""

_DRAFT_ORDER_DELETE = """
mutation eliminarDraft($input: DraftOrderDeleteInput!) {
  draftOrderDelete(input: $input) {
    deletedId
    userErrors { field message }
  }
}
"""

_ORDER_STATUS = """
query estadoPedido($id: ID!) {
  order(id: $id) {
    id
    name
    canMarkAsPaid
    displayFinancialStatus
    cancelledAt
    tags
    note
  }
}
"""

_ORDER_MARK_AS_PAID = """
mutation marcarPedidoPagado($input: OrderMarkAsPaidInput!) {
  orderMarkAsPaid(input: $input) {
    order { id name canMarkAsPaid displayFinancialStatus }
    userErrors { field message }
  }
}
"""

_ORDER_UPDATE = """
mutation etiquetarPedido($input: OrderInput!) {
  orderUpdate(input: $input) {
    order { id name tags note }
    userErrors { field message }
  }
}
"""

_ORDER_CANCEL = """
mutation anularPedido(
  $orderId: ID!
  $reason: OrderCancelReason!
  $refundMethod: OrderCancelRefundMethodInput!
  $restock: Boolean!
  $staffNote: String
) {
  orderCancel(
    orderId: $orderId
    reason: $reason
    refundMethod: $refundMethod
    restock: $restock
    staffNote: $staffNote
  ) {
    job { id done }
    orderCancelUserErrors { field message code }
    userErrors { field message }
  }
}
"""

#: Tags que dejan rastro en Shopify del medio de pago (``orderMarkAsPaid`` no
#: permite elegir gateway — el tag y la nota son la única marca posible).
TRANSFER_TAG = "transferencia"
CREDIT_TAG = "credito"

#: Tags del pago rechazado por APRO IA. El pedido **no** se anula: queda
#: abierto y pendiente de pago, y el tag es lo que permite filtrarlo en Shopify.
TRANSFER_REJECTED_TAG = "transferencia-rechazada"
CREDIT_REJECTED_TAG = "credito-rechazado"

#: Etiqueta del medio de pago en la nota del pedido, por ``payment_method``.
_PAYMENT_LABELS = {
    TRANSFER_TAG: ("transferencia", "por transferencia"),
    CREDIT_TAG: ("crédito", "con crédito"),
}

#: Tag de rechazo por medio de pago.
_REJECTED_TAGS = {
    TRANSFER_TAG: TRANSFER_REJECTED_TAG,
    CREDIT_TAG: CREDIT_REJECTED_TAG,
}


def _money(value: Decimal | None, currency: str) -> dict | None:
    if value is None:
        return None
    return {"amount": str(value), "currencyCode": currency or "CLP"}


def resolve_variant_by_sku(shop_domain: str, token: str, sku: str) -> dict | None:
    """Devuelve el nodo ProductVariant de Shopify que coincide exactamente con el SKU, o None."""
    if not sku:
        return None
    try:
        data = graphql_call(shop_domain, token, _VARIANT_BY_SKU, {"query": f"sku:{sku}"})
        edges = (data.get("productVariants") or {}).get("edges") or []
        sku_lower = sku.strip().lower()
        for edge in edges:
            node = (edge or {}).get("node") or {}
            if (node.get("sku") or "").strip().lower() == sku_lower:
                return node
        return None
    except Exception as e:
        logger.warning("No se pudo resolver variant por SKU", sku=sku, error=str(e))
        return None


def location_price(node: dict) -> Decimal | None:
    """Precio neto de lista de un nodo de ``fetch_location_prices``."""
    amount = ((node.get("contextualPricing") or {}).get("price") or {}).get("amount")
    return None if amount is None else Decimal(str(amount))


def fetch_location_prices(
    shop_domain: str, token: str, location_gid: str, skus: list[str]
) -> dict[str, dict]:
    """``{sku en minúsculas: nodo ProductVariant}`` con el precio de la sucursal.

    ``contextualPricing`` aplica la lista de precios de la empresa, la misma con
    que se arma el Draft Order. Quedan fuera los productos que la empresa no
    puede comprar (inactivos o no publicados en su catálogo). A diferencia de
    ``resolve_variant_by_sku``, un error de Shopify se propaga: no se debe
    informar como «SKU inexistente».
    """
    pedidos = {s.strip().lower() for s in skus}
    terminos = [s.strip().replace("\\", "\\\\").replace('"', '\\"') for s in skus]
    out: dict[str, dict] = {}
    for i in range(0, len(terminos), 50):
        data = graphql_call(shop_domain, token, _VARIANT_PRICES, {
            "query": " OR ".join(f'sku:"{t}"' for t in terminos[i : i + 50]),
            "location": location_gid,
            "context": {"companyLocationId": location_gid},
        })
        for node in (data.get("productVariants") or {}).get("nodes") or []:
            sku = (node.get("sku") or "").strip().lower()
            product = node.get("product") or {}
            if (
                sku in pedidos
                and product.get("status") == "ACTIVE"
                and product.get("publishedInContext")
                and location_price(node) is not None
            ):
                out.setdefault(sku, node)
    return out


def variant_stock(node: dict | None) -> int | None:
    """Stock del metafield ``aproclick.stock`` de un nodo ProductVariant (None = sin dato)."""
    raw = ((node or {}).get("stock") or {}).get("value")
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def is_on_demand(stock: int | None, quantity: int) -> bool:
    """Misma regla que la tienda (``CartQuoteModal.isOnDemand``): sin dato de
    stock, stock ``<= 0`` o cantidad mayor al stock = a pedido."""
    if stock is None or stock <= 0:
        return True
    return quantity > stock


def fetch_variants_stock(
    shop_domain: str, token: str, variant_gids: list[str]
) -> dict[str, int | None]:
    """Stock (``aproclick.stock``) por GID de variante, en lotes de 100.

    Una variante que Shopify no devuelve (borrada) queda fuera del dict: quien
    llama conserva lo que tenía en vez de marcarla a pedido por error.
    """
    out: dict[str, int | None] = {}
    gids = [g for g in dict.fromkeys(variant_gids) if g]
    for i in range(0, len(gids), 100):
        data = graphql_call(shop_domain, token, _VARIANTS_STOCK, {"ids": gids[i : i + 100]})
        for node in data.get("nodes") or []:
            if isinstance(node, dict) and node.get("id"):
                out[node["id"]] = variant_stock(node)
    return out


def _fetch_location_mailing_address(
    shop_domain: str, token: str, location_gid: str
) -> dict | None:
    """Devuelve un MailingAddressInput con la dirección de la CompanyLocation, o None si falla."""
    try:
        data = graphql_call(shop_domain, token, _LOCATION_ADDRESS, {"id": location_gid})
        loc = (data.get("companyLocation") or {})
        addr = loc.get("billingAddress") or {}
        if not addr.get("address1") and not addr.get("city"):
            return None
        name = loc.get("name") or ""
        mailing: dict = {
            "firstName": name,
            "lastName": "",
            "address1": addr.get("address1") or "",
            "address2": addr.get("address2") or "",
            "city": addr.get("city") or "",
            "province": addr.get("zoneCode") or "",
            "zip": addr.get("zip") or "",
            "country": addr.get("countryCode") or "CL",
            "phone": addr.get("phone") or "",
        }
        return mailing
    except Exception as e:
        logger.warning("No se pudo obtener dirección de location", location=location_gid, error=str(e))
        return None


_WEIGHT_TO_KG: dict[str, float] = {
    "KILOGRAMS": 1.0,
    "GRAMS": 0.001,
    "POUNDS": 0.453592,
    "OUNCES": 0.0283495,
}


def _fetch_variant_weights(
    shop_domain: str, token: str, variant_gids: list[str]
) -> dict[str, float]:
    """Devuelve un mapa variant_gid → peso en kg.  Omite variants con peso 0 o desconocido."""
    if not variant_gids:
        return {}
    try:
        data = graphql_call(shop_domain, token, _VARIANT_WEIGHTS, {"ids": variant_gids})
        result: dict[str, float] = {}
        for node in (data.get("nodes") or []):
            if not node or "weight" not in node:
                continue
            gid = node.get("id")
            raw_weight = node.get("weight") or 0
            unit = (node.get("weightUnit") or "KILOGRAMS").upper()
            kg = float(raw_weight) * _WEIGHT_TO_KG.get(unit, 1.0)
            if gid and kg > 0:
                result[gid] = kg
        return result
    except Exception as e:
        logger.warning("No se pudieron obtener pesos de variants", error=str(e))
        return {}


#: Etiqueta de Shopify y valor del atributo ``Origen`` por origen de la
#: cotización. Solo los orígenes externos se marcan: el carrito y APRO IA son
#: el flujo normal. El pedido hereda tags y atributos del Draft Order; el
#: webhook de pedidos de ``orders`` lo vuelve a revisar como respaldo.
ORIGIN_ATTRIBUTE = "Origen"
ORIGIN_TAGS: dict[str, str] = {"VAMBEE_IA": "vambee-ia"}
ORIGIN_LABELS: dict[str, str] = {"VAMBEE_IA": "Vambee IA"}


def origin_tags(quote: QuoteRequest) -> list[str]:
    tag = ORIGIN_TAGS.get(getattr(quote, "source", None) or "")
    return [tag] if tag else []


def origin_attributes(quote: QuoteRequest) -> list[dict[str, str]]:
    label = ORIGIN_LABELS.get(getattr(quote, "source", None) or "")
    return [{"key": ORIGIN_ATTRIBUTE, "value": label}] if label else []


def _build_draft_input(
    quote: QuoteRequest, location_gid: str, contact_gid: str,
) -> dict:
    company_gid = normalize_company_gid(quote.shopify_company_id or "")
    line_items: list[dict] = []
    for ln in sorted(quote.lines, key=lambda x: x.line_number):
        item: dict = {
            "variantId": ln.variant_gid,
            "quantity": int(ln.quantity or 1),
        }
        price = ln.negotiated_unit_price
        if price is not None:
            item["priceOverride"] = _money(price, ln.currency)
        if isinstance(ln.applied_discount, dict) and ln.applied_discount:
            item["appliedDiscount"] = ln.applied_discount
        line_items.append(item)

    draft_input: dict = {
        "purchasingEntity": {
            "purchasingCompany": {
                "companyId": company_gid,
                "companyContactId": contact_gid,
                "companyLocationId": location_gid,
            }
        },
        "lineItems": line_items,
    }
    if origin_tags(quote):
        draft_input["tags"] = origin_tags(quote)
        draft_input["customAttributes"] = origin_attributes(quote)
    if isinstance(quote.order_applied_discount, dict) and quote.order_applied_discount:
        draft_input["appliedDiscount"] = quote.order_applied_discount
    if isinstance(quote.shipping_line, dict) and quote.shipping_line:
        sl = quote.shipping_line
        price_val = sl.get("price")
        title = sl.get("title")
        if title and price_val is not None:
            try:
                # shippingLine.price es el escalar Money (string decimal), no MoneyInput
                draft_input["shippingLine"] = {
                    "price": str(Decimal(str(price_val))),
                    "title": str(title),
                }
            except Exception:
                pass
    return draft_input


def _build_update_input(quote: QuoteRequest) -> dict:
    """Input para draftOrderUpdate (sin purchasingEntity, que no se puede cambiar)."""
    line_items: list[dict] = []
    for ln in sorted(quote.lines, key=lambda x: x.line_number):
        item: dict = {
            "variantId": ln.variant_gid,
            "quantity": int(ln.quantity or 1),
        }
        price = ln.negotiated_unit_price
        if price is not None:
            item["priceOverride"] = _money(price, ln.currency)
        if isinstance(ln.applied_discount, dict) and ln.applied_discount:
            item["appliedDiscount"] = ln.applied_discount
        line_items.append(item)

    update_input: dict = {"lineItems": line_items}
    if isinstance(quote.order_applied_discount, dict) and quote.order_applied_discount:
        update_input["appliedDiscount"] = quote.order_applied_discount
    if isinstance(quote.shipping_line, dict) and quote.shipping_line:
        sl = quote.shipping_line
        price_val = sl.get("price")
        title = sl.get("title")
        if title and price_val is not None:
            try:
                # shippingLine.price es el escalar Money (string decimal), no MoneyInput
                update_input["shippingLine"] = {
                    "price": str(Decimal(str(price_val))),
                    "title": str(title),
                }
            except Exception:
                pass
    return update_input


def update_quote_draft(session: Session, quote: QuoteRequest) -> dict:
    """Actualiza el Draft Order existente con precios/envío/líneas modificados por SALES."""
    if not quote.draft_order_gid:
        raise ValueError("La cotización no tiene Draft Order asociado")
    shop_domain, token = resolve_store_token(session, quote.shop_domain)
    update_input = _build_update_input(quote)
    data = graphql_call(
        shop_domain, token, _DRAFT_ORDER_UPDATE,
        {"id": quote.draft_order_gid, "input": update_input},
    )
    result = data.get("draftOrderUpdate") or {}
    errs = result.get("userErrors") or []
    if errs:
        raise ValueError(f"draftOrderUpdate: {format_user_errors(errs)}")
    return result.get("draftOrder") or {}


def create_quote_draft(session: Session, quote: QuoteRequest) -> dict:
    """Crea el Draft Order en Shopify a partir de la cotización negociada.

    Devuelve el ``draftOrder`` (dict). Persiste ``draft_order_gid`` en la quote.
    Lanza ``ValueError`` si Shopify devuelve ``userErrors`` o falta la location.
    """
    shop_domain, token = resolve_store_token(session, quote.shop_domain)

    location_gid = (quote.company_location_gid or "").strip()
    if not location_gid:
        location_gid = first_location_for_company(
            shop_domain, token, quote.shopify_company_id or ""
        ) or ""
    if not location_gid:
        raise ValueError(
            "No se pudo resolver la CompanyLocation de la empresa en Shopify"
        )
    quote.company_location_gid = location_gid

    contact_gid = main_contact_for_company(
        shop_domain, token, quote.shopify_company_id or ""
    )
    if not contact_gid:
        raise ValueError(
            "La empresa no tiene un contacto (CompanyContact) en Shopify; "
            "Shopify lo exige para crear el pedido B2B"
        )

    draft_input = _build_draft_input(quote, location_gid, contact_gid)
    data = graphql_call(shop_domain, token, _DRAFT_ORDER_CREATE, {"input": draft_input})
    result = (data.get("draftOrderCreate") or {})
    errs = result.get("userErrors") or []
    if errs:
        raise ValueError(f"draftOrderCreate: {format_user_errors(errs)}")
    draft = result.get("draftOrder") or {}
    gid = draft.get("id")
    if not gid:
        raise ValueError("draftOrderCreate no devolvió draftOrder.id")
    quote.draft_order_gid = gid
    return draft


def send_quote_invoice(session: Session, quote: QuoteRequest) -> dict:
    """Envía la invoice (link de checkout) del Draft Order al cliente."""
    if not quote.draft_order_gid:
        raise ValueError("La cotización no tiene Draft Order asociado")
    shop_domain, token = resolve_store_token(session, quote.shop_domain)
    data = graphql_call(
        shop_domain, token, _DRAFT_ORDER_INVOICE_SEND, {"id": quote.draft_order_gid}
    )
    result = data.get("draftOrderInvoiceSend") or {}
    errs = result.get("userErrors") or []
    if errs:
        raise ValueError(f"draftOrderInvoiceSend: {format_user_errors(errs)}")
    return result.get("draftOrder") or {}


def fetch_invoice_url(session: Session, quote: QuoteRequest) -> dict:
    """Lee ``invoiceUrl``/``status``/``order`` del Draft Order sin enviar el correo."""
    if not quote.draft_order_gid:
        raise ValueError("La cotización no tiene Draft Order asociado")
    shop_domain, token = resolve_store_token(session, quote.shop_domain)
    data = graphql_call(
        shop_domain, token, _DRAFT_ORDER_INVOICE_URL, {"id": quote.draft_order_gid}
    )
    draft = data.get("draftOrder")
    if not draft:
        raise ValueError("El Draft Order de la cotización ya no existe en Shopify")
    return draft


def fetch_drafts_state(session: Session, shop_domain: str, draft_gids: list[str]) -> dict[str, dict]:
    """Estado de varios Draft Orders en lote: ``{draft_gid: {status, order}}``.

    Los drafts borrados en Shopify no aparecen en el resultado.
    """
    if not draft_gids:
        return {}
    shop, token = resolve_store_token(session, shop_domain)
    out: dict[str, dict] = {}
    for i in range(0, len(draft_gids), _NODES_BATCH):
        data = graphql_call(
            shop, token, _DRAFT_ORDERS_STATE, {"ids": draft_gids[i : i + _NODES_BATCH]}
        )
        for node in data.get("nodes") or []:
            if node and node.get("id"):
                out[node["id"]] = node
    return out


def _poner_atributos_facturacion(
    session: Session, shop_domain: str, token: str, quote: QuoteRequest
) -> None:
    """Deja en el Draft Order los datos de facturación que escribe el checkout.

    Completar el draft desde el backend no pasa por el checkout, así que la
    extensión ``manejo-factura`` no corre y el pedido nacería sin ``Rut``,
    ``Razon Social``, etc. (pedidos #1161 y #1162). El pedido hereda los
    ``customAttributes`` del draft. Si la empresa no está en el CRM, no se toca.
    """
    atributos = atributos_pedido(session, quote.shopify_company_id or "")
    if atributos:
        # ``customAttributes`` reemplaza la lista completa del draft: sin esto
        # el pedido perdería el atributo ``Origen`` de las cotizaciones externas.
        atributos = [*atributos, *origin_attributes(quote)]
    if not atributos:
        logger.warning(
            "Pedido desde cotización sin datos de facturación: empresa no encontrada en el CRM",
            extra={"quote_id": str(quote.id), "shopify_company_id": quote.shopify_company_id},
        )
        return
    data = graphql_call(
        shop_domain,
        token,
        _DRAFT_ORDER_UPDATE,
        {"id": quote.draft_order_gid, "input": {"customAttributes": atributos}},
    )
    errs = (data.get("draftOrderUpdate") or {}).get("userErrors") or []
    if errs:
        raise ValueError(f"draftOrderUpdate (datos de facturación): {format_user_errors(errs)}")


def _a_mailing_address(direccion: dict | None) -> dict | None:
    """``CompanyAddress`` de Shopify → ``MailingAddressInput`` (sin campos vacíos)."""
    d = direccion or {}
    if not d.get("address1"):
        return None
    campos = {
        "firstName": d.get("firstName"),
        "lastName": d.get("lastName"),
        "company": d.get("companyName"),
        "address1": d.get("address1"),
        "address2": d.get("address2"),
        "city": d.get("city"),
        "provinceCode": d.get("zoneCode"),
        "zip": d.get("zip"),
        "countryCode": d.get("countryCode") or "CL",
        "phone": d.get("phone"),
    }
    return {k: v for k, v in campos.items() if v}


def _poner_direcciones(shop_domain: str, token: str, quote: QuoteRequest) -> None:
    """Copia al Draft Order las direcciones de la sucursal antes de completarlo.

    Las pone el cliente en el checkout; un draft completado desde el backend no
    pasa por ahí y el pedido nacía sin despacho ni facturación (#1204). La de
    facturación solo se puede fijar aquí: Shopify no la deja editar en el pedido.
    No pisa las que el draft ya tenga. Best-effort: no bloquea el pedido.
    """
    try:
        data = graphql_call(
            shop_domain, token, _DRAFT_ORDER_ADDRESSES, {"id": quote.draft_order_gid}
        )
        draft = data.get("draftOrder") or {}
        sucursal = (draft.get("purchasingEntity") or {}).get("location") or {}
        despacho = _a_mailing_address(sucursal.get("shippingAddress"))
        facturacion = _a_mailing_address(sucursal.get("billingAddress"))
        cambios: dict = {}
        if not draft.get("shippingAddress") and (despacho or facturacion):
            cambios["shippingAddress"] = despacho or facturacion
        if not draft.get("billingAddress") and (facturacion or despacho):
            cambios["billingAddress"] = facturacion or despacho
        if not cambios:
            return
        data = graphql_call(
            shop_domain,
            token,
            _DRAFT_ORDER_UPDATE,
            {"id": quote.draft_order_gid, "input": cambios},
        )
        errs = (data.get("draftOrderUpdate") or {}).get("userErrors") or []
        if errs:
            raise ValueError(f"draftOrderUpdate (direcciones): {format_user_errors(errs)}")
    except Exception:
        logger.exception(
            "No se pudieron poner las direcciones en el Draft Order",
            extra={"quote_id": str(quote.id)},
        )


def _gateway_transferencia(quote: QuoteRequest) -> str | None:
    """ID del medio de pago «Bank Deposit» con que debe nacer el pedido.

    Sin él Shopify deja el pedido como ``manual`` y APRO IA no lo reconoce como
    transferencia (#1215). ``BANK_DEPOSIT_GATEWAY_COMPANIES`` acota las empresas
    (``shopify_company_id`` separados por coma, ``*`` = todas, vacío = ninguna).
    """
    # El webhook de créditos de APRO IA también puede crear el pedido.
    if getattr(quote, "payment_method", None) == "credito":
        return None
    gateway = (os.environ.get("BANK_DEPOSIT_GATEWAY_ID") or "").strip()
    raw = os.environ.get("BANK_DEPOSIT_GATEWAY_COMPANIES") or ""
    empresas = {e.strip() for e in raw.split(",") if e.strip()}
    if not gateway or not empresas:
        return None
    empresa = str(getattr(quote, "shopify_company_id", None) or "").split("/")[-1]
    return gateway if "*" in empresas or empresa in empresas else None


def _completar_draft(
    shop_domain: str, token: str, variables: dict, gateway: str | None
) -> dict:
    """Completa el draft; si Shopify rechaza el medio de pago, lo completa sin él."""
    def _llamar(extra: dict) -> dict:
        data = graphql_call(
            shop_domain, token, _DRAFT_ORDER_COMPLETE, {**variables, **extra}
        )
        result = data.get("draftOrderComplete") or {}
        errs = result.get("userErrors") or []
        if errs:
            raise ValueError(f"draftOrderComplete: {format_user_errors(errs)}")
        return result.get("draftOrder") or {}

    if not gateway:
        return _llamar({})
    try:
        draft = _llamar({"paymentGatewayId": gateway})
    except ValueError as e:
        logger.warning(
            "Shopify no completó el Draft Order con el medio de pago transferencia",
            extra={"draft_order_gid": variables["id"], "error": str(e)},
        )
        # Tras un corte de red el pedido puede existir: no se completa dos veces.
        data = graphql_call(
            shop_domain, token, _DRAFT_ORDER_INVOICE_URL, {"id": variables["id"]}
        )
        actual = data.get("draftOrder") or {}
        return actual if (actual.get("order") or {}).get("id") else _llamar({})
    logger.info(
        "Pedido creado con medio de pago transferencia",
        extra={"draft_order_gid": variables["id"], "order": draft.get("order")},
    )
    return draft


def complete_quote(
    session: Session, quote: QuoteRequest, *, payment_pending: bool = True
) -> dict:
    """Completa el Draft Order → genera la Order en Shopify.

    ``payment_pending=True`` (default) hace que el pedido nazca **impago**: el
    cobro real de estas cotizaciones B2B llega por transferencia bancaria y se
    confirma después, vía el webhook de transferencias de APRO IA
    (``mark_order_paid``). Sin esto Shopify marca el pedido como pagado en el
    mismo momento de completar el draft, que no refleja la realidad.

    ``paymentPending`` está deprecado en el schema (Shopify recomienda payment
    terms en el draft), pero sigue siendo funcional y es la única forma de
    dejar el pedido impago sin configurar plantillas de net terms en la tienda.
    """
    if not quote.draft_order_gid:
        raise ValueError("La cotización no tiene Draft Order asociado")
    shop_domain, token = resolve_store_token(session, quote.shop_domain)
    _poner_atributos_facturacion(session, shop_domain, token, quote)
    _poner_direcciones(shop_domain, token, quote)
    draft = _completar_draft(
        shop_domain,
        token,
        {"id": quote.draft_order_gid, "paymentPending": bool(payment_pending)},
        _gateway_transferencia(quote) if payment_pending else None,
    )
    order = draft.get("order") or {}
    if order.get("id"):
        quote.order_gid = order["id"]
    return draft


def send_order_invoice(session: Session, quote: QuoteRequest) -> dict:
    """Envía al cliente el correo de cobro del pedido (``orderInvoiceSend``).

    Es el aviso de Shopify con el link para pagar el saldo pendiente de un
    pedido ya creado; va al email del pedido (el cliente del Draft Order).
    """
    if not quote.order_gid:
        raise ValueError("La cotización no tiene pedido asociado")
    shop_domain, token = resolve_store_token(session, quote.shop_domain)
    data = graphql_call(shop_domain, token, _ORDER_INVOICE_SEND, {"id": quote.order_gid})
    result = data.get("orderInvoiceSend") or {}
    errs = result.get("userErrors") or []
    if errs:
        raise ValueError(f"orderInvoiceSend: {format_user_errors(errs)}")
    return result.get("order") or {}


def mark_order_paid(
    session: Session,
    order_gid: str,
    *,
    shop_domain: str = "",
    transfer_folio: str = "",
    payment_method: str = TRANSFER_TAG,
) -> dict:
    """Marca como pagado el pedido y lo etiqueta con el medio de pago.

    ``payment_method`` es ``transferencia`` o ``credito`` (``CREDIT_TAG``):
    define el tag y la nota que se dejan en el pedido. El resto del
    procedimiento es idéntico para ambos medios.

    Opera sobre el ``order_gid`` y no sobre la cotización: el pedido puede
    haber nacido del checkout de Shopify (transferencia como medio de pago
    manual, que lo deja impago) sin haber pasado nunca por un Draft Order
    nuestro.

    Idempotente: si el pedido ya está pagado (``canMarkAsPaid == False``) no
    reintenta ``orderMarkAsPaid`` — Shopify devolvería el userError "Order
    cannot be marked as paid" y un reintento del webhook fallaría sin motivo.
    El tag/nota se aplica igual, porque puede ser el dato que falte.

    Devuelve ``{order, already_paid}``.
    """
    if not order_gid:
        raise ValueError("Falta el pedido de Shopify a marcar como pagado")
    shop_domain, token = resolve_store_token(session, shop_domain)

    current = graphql_call(
        shop_domain, token, _ORDER_STATUS, {"id": order_gid}
    ).get("order") or {}
    if not current:
        raise ValueError(f"El pedido {order_gid} no existe en Shopify")
    if current.get("cancelledAt"):
        raise ValueError(
            f"El pedido {current.get('name') or order_gid} está anulado en "
            "Shopify; no se puede marcar como pagado"
        )

    already_paid = current.get("canMarkAsPaid") is False
    order = current
    if not already_paid:
        data = graphql_call(
            shop_domain, token, _ORDER_MARK_AS_PAID, {"input": {"id": order_gid}}
        )
        result = data.get("orderMarkAsPaid") or {}
        errs = result.get("userErrors") or []
        if errs:
            raise ValueError(f"orderMarkAsPaid: {format_user_errors(errs)}")
        order = result.get("order") or current

    _tag_order_as_payment(
        shop_domain,
        token,
        order_gid,
        current,
        transfer_folio=transfer_folio,
        payment_method=payment_method,
    )
    return {"order": order, "already_paid": already_paid}


def _tag_order_as_payment(
    shop_domain: str,
    token: str,
    order_gid: str,
    current: dict,
    *,
    transfer_folio: str = "",
    payment_method: str = TRANSFER_TAG,
) -> None:
    """Agrega el tag del medio de pago y anota el folio de APRO IA en el pedido.

    Best-effort: si falla no se revierte el pago ya registrado, solo se loguea
    — el pedido pagado importa más que su etiqueta.
    """
    tag = CREDIT_TAG if payment_method == CREDIT_TAG else TRANSFER_TAG
    _, complemento = _PAYMENT_LABELS[tag]
    tags = [str(t) for t in (current.get("tags") or [])]
    note = str(current.get("note") or "").strip()
    nota_transfer = (
        f"Pagado {complemento} (APRO IA folio {transfer_folio})"
        if transfer_folio
        else f"Pagado {complemento} (APRO IA)"
    )

    order_input: dict = {"id": order_gid}
    if tag not in [t.lower() for t in tags]:
        order_input["tags"] = tags + [tag]
    if nota_transfer not in note:
        order_input["note"] = f"{note}\n{nota_transfer}".strip() if note else nota_transfer
    if len(order_input) == 1:
        return

    try:
        data = graphql_call(shop_domain, token, _ORDER_UPDATE, {"input": order_input})
        errs = (data.get("orderUpdate") or {}).get("userErrors") or []
        if errs:
            logger.warning(
                "No se pudo etiquetar el pedido con el medio de pago",
                extra={
                    "order_gid": order_gid,
                    "tag": tag,
                    "errors": format_user_errors(errs),
                },
            )
    except Exception:
        logger.exception(
            "No se pudo etiquetar el pedido con el medio de pago",
            extra={"order_gid": order_gid, "tag": tag},
        )


def tag_order_payment_rejected(
    session: Session,
    order_gid: str,
    *,
    shop_domain: str = "",
    transfer_folio: str = "",
    payment_method: str = TRANSFER_TAG,
    raw_status: str = "",
) -> dict:
    """Etiqueta el pedido como pago rechazado, **sin anularlo**.

    Antes un rechazo de APRO IA disparaba ``orderCancel``; hoy no. El pedido
    nació impago (transferencia y crédito son medios manuales) y en Shopify
    sigue figurando como pendiente de pago, que es justo el estado correcto
    cuando el pago no se concretó: anularlo obligaba a rehacer el pedido si el
    cliente volvía a pagar, y en APRO IA "Descartada" no siempre es terminal.

    El tag (``transferencia-rechazada`` / ``credito-rechazado``) es lo que deja
    el pedido filtrable en Shopify; la nota conserva el folio y el estado crudo
    del DMS.

    Caso de borde: si el pedido **ya estaba pagado** (llegó antes un
    ``Aprobada``) el pago no se revierte — ``orderMarkAsPaid`` no tiene inverso
    y un reembolso dejaría el pedido en "Reembolsado", no en "Pendiente". Se
    etiqueta igual y la nota lo advierte para que SALES lo revise a mano.

    A diferencia de ``_tag_order_as_payment``, que es best-effort sobre un pago
    ya registrado, aquí el tag es la **única** marca del rechazo: si Shopify
    falla se propaga el error para que el webhook responda 500 y APRO IA
    reintente.

    Devuelve ``{order, already_tagged, was_paid}``.
    """
    if not order_gid:
        raise ValueError("Falta el pedido de Shopify a etiquetar")
    shop_domain, token = resolve_store_token(session, shop_domain)

    current = graphql_call(
        shop_domain, token, _ORDER_STATUS, {"id": order_gid}
    ).get("order") or {}
    if not current:
        raise ValueError(f"El pedido {order_gid} no existe en Shopify")

    tag = _REJECTED_TAGS.get(payment_method, TRANSFER_REJECTED_TAG)
    medio, _ = _PAYMENT_LABELS.get(payment_method, _PAYMENT_LABELS[TRANSFER_TAG])
    was_paid = current.get("canMarkAsPaid") is False and not current.get("cancelledAt")

    detalle = f" ({raw_status})" if raw_status else ""
    folio_txt = f" folio {transfer_folio}" if transfer_folio else ""
    nota_rechazo = (
        f"Pago con {medio} rechazado en APRO IA{folio_txt}{detalle}. "
        "El pedido queda pendiente de pago."
    )
    if was_paid:
        nota_rechazo += (
            " ATENCIÓN: el pedido ya figuraba pagado; el pago no se revirtió "
            "automáticamente, revisar manualmente."
        )

    tags = [str(t) for t in (current.get("tags") or [])]
    note = str(current.get("note") or "").strip()

    order_input: dict = {"id": order_gid}
    if tag not in [t.lower() for t in tags]:
        order_input["tags"] = tags + [tag]
    if nota_rechazo not in note:
        order_input["note"] = f"{note}\n{nota_rechazo}".strip() if note else nota_rechazo
    if len(order_input) == 1:
        return {"order": current, "already_tagged": True, "was_paid": was_paid}

    data = graphql_call(shop_domain, token, _ORDER_UPDATE, {"input": order_input})
    result = data.get("orderUpdate") or {}
    errs = result.get("userErrors") or []
    if errs:
        raise ValueError(f"orderUpdate: {format_user_errors(errs)}")
    return {
        "order": result.get("order") or current,
        "already_tagged": False,
        "was_paid": was_paid,
    }


def cancel_order(
    session: Session, order_gid: str, *, shop_domain: str = "", staff_note: str = ""
) -> dict:
    """Anula el pedido de Shopify (restock, sin cobro).

    ``refundMethod.originalPaymentMethodsRefund`` es inocuo cuando el pedido
    está impago (no hay transacción que devolver) y cubre el caso de una
    transferencia que se anula después de haber quedado pagada.
    """
    if not order_gid:
        raise ValueError("Falta el pedido de Shopify a anular")
    shop_domain, token = resolve_store_token(session, shop_domain)

    current = graphql_call(
        shop_domain, token, _ORDER_STATUS, {"id": order_gid}
    ).get("order") or {}
    if current.get("cancelledAt"):
        return {"order": current, "already_cancelled": True}

    data = graphql_call(
        shop_domain,
        token,
        _ORDER_CANCEL,
        {
            "orderId": order_gid,
            "reason": "OTHER",
            "refundMethod": {"originalPaymentMethodsRefund": True},
            "restock": True,
            "staffNote": staff_note or "Transferencia anulada en APRO IA",
        },
    )
    result = data.get("orderCancel") or {}
    errs = (result.get("orderCancelUserErrors") or []) + (result.get("userErrors") or [])
    if errs:
        raise ValueError(f"orderCancel: {format_user_errors(errs)}")
    return {"job": result.get("job") or {}, "already_cancelled": False}


def delete_quote_draft(session: Session, quote: QuoteRequest) -> dict:
    """Elimina el Draft Order de la cotización (aún no convertido en pedido)."""
    if not quote.draft_order_gid:
        raise ValueError("La cotización no tiene Draft Order asociado")
    shop_domain, token = resolve_store_token(session, quote.shop_domain)
    data = graphql_call(
        shop_domain,
        token,
        _DRAFT_ORDER_DELETE,
        {"input": {"id": quote.draft_order_gid}},
    )
    result = data.get("draftOrderDelete") or {}
    errs = result.get("userErrors") or []
    if errs:
        raise ValueError(f"draftOrderDelete: {format_user_errors(errs)}")
    quote.draft_order_gid = None
    return result


def _fetch_delivery_profiles(shop_domain: str, token: str) -> list[dict]:
    """Tarifas fijas configuradas en deliveryProfiles (no requiere draft order)."""
    try:
        data = graphql_call(shop_domain, token, _DELIVERY_PROFILES, {})
    except Exception as e:
        logger.warning("No se pudieron obtener deliveryProfiles", error=str(e))
        return []
    rates: list[dict] = []
    seen: set[str] = set()
    for edge in ((data.get("deliveryProfiles") or {}).get("edges")) or []:
        node_profile = (edge or {}).get("node") or {}
        for lg in node_profile.get("profileLocationGroups") or []:
            for zone_edge in ((lg.get("locationGroupZones") or {}).get("edges")) or []:
                zone_node = (zone_edge or {}).get("node") or {}
                for method_edge in ((zone_node.get("methodDefinitions") or {}).get("edges")) or []:
                    m = (method_edge or {}).get("node") or {}
                    if not m.get("active"):
                        continue
                    name = m.get("name") or ""
                    provider = m.get("rateProvider") or {}
                    price_obj = provider.get("price") or {}
                    if not price_obj or name in seen:
                        continue
                    seen.add(name)
                    rates.append({
                        "title": name,
                        "handle": "",
                        "price": str(price_obj.get("amount") or "0"),
                        "currency": price_obj.get("currencyCode") or "CLP",
                    })
    logger.info("deliveryProfiles tarifas encontradas", count=len(rates))
    return rates


def fetch_shipping_rates(
    session: Session, quote: QuoteRequest, auth_header: str = ""
) -> list[dict]:
    """Devuelve las tarifas de envío disponibles para la cotización.

    1. Intenta obtener la tarifa desde el servicio shipping propio (usa los datos
       de la city de la CompanyLocation y el token del usuario).
    2. Si falla, cae a ``deliveryProfiles`` de Shopify (tarifas fijas).
    Nunca lanza excepción: devuelve [] ante cualquier error.
    """
    shop_domain, token = resolve_store_token(session, quote.shop_domain)

    # Obtener ciudad de la company location para calcular tarifa
    location_gid = (quote.company_location_gid or "").strip()
    if location_gid and auth_header:
        addr = _fetch_location_mailing_address(shop_domain, token, location_gid)
        city = (addr or {}).get("city") or ""
        if city:
            # Construir packages con pesos reales de cada variant
            variant_gids = [
                ln.variant_gid for ln in quote.lines if ln.variant_gid
            ]
            weight_map = _fetch_variant_weights(shop_domain, token, variant_gids)
            packages: list[dict] = []
            for ln in quote.lines:
                kg = weight_map.get(ln.variant_gid or "")
                if kg:
                    packages.append({"weight_kg": round(kg * int(ln.quantity or 1), 4)})
            logger.info(
                "Paquetes para cotizar envío",
                city=city,
                packages=packages,
                lines_count=len(quote.lines),
            )
            rates = fetch_rates_from_shipping_service(city, auth_header, packages or None)
            if rates:
                return rates

    return _fetch_delivery_profiles(shop_domain, token)
