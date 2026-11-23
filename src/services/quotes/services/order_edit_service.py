"""Propaga a Shopify los cambios de una cotización que ya es pedido.

Una cotización aceptada ya no tiene Draft Order editable: su pedido vive en
Shopify. Para que «Actualizar cotización» siga sirviendo, cada línea de la
cotización se enlaza con la línea del pedido (``order_line_item_gid``) y los
cambios se aplican con la edición de pedidos de Shopify
(``orderEditBegin`` → cambios → ``orderEditCommit``).

Qué se puede propagar:

- **Cantidad**: ``orderEditSetQuantity`` (0 = quitar la línea, con reposición).
- **Producto nuevo**: ``orderEditAddVariant`` (entra al precio del catálogo).
- **Precio**: Shopify no deja fijar el precio de una línea del pedido, solo
  descontarlo. Bajar el precio = descuento fijo por unidad
  (``orderEditAddLineItemDiscount``). Subirlo = se quita la línea y se vuelve a
  agregar el producto, que entra a precio de catálogo, con el descuento que
  falte. Si el precio pedido supera el de catálogo, no hay forma de cobrarlo y
  la edición se rechaza.
- **Envío**: se quita la línea de envío vigente y se agrega la nueva.

Si Shopify rechaza cualquier paso, la edición no se confirma (la sesión de
edición sin ``orderEditCommit`` se descarta sola) y se lanza ``ValueError``:
el llamador no guarda nada y el pedido queda como estaba. Tras confirmar, el
saldo del pedido lo recalcula Shopify: si ya estaba pagado y el total sube,
queda saldo pendiente; si baja, la devolución se hace desde Shopify.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from aws_lambda_powertools import Logger
from sqlalchemy.orm import Session

service_root = Path(__file__).resolve().parent.parent
if str(service_root) not in sys.path:
    sys.path.insert(0, str(service_root))

for path in (Path("/var/task/shared"), service_root / "shared"):
    if path.exists() and (path / "database").exists():
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
        break

from database.models.quote_request import QuoteRequest, QuoteRequestLine  # noqa: E402
from shopify.graphql import format_user_errors, graphql_call  # noqa: E402
from shopify.store import resolve_store_token  # noqa: E402

logger = Logger()

#: Diferencia de precio que se considera «igual» (CLP no tiene decimales).
_TOLERANCIA = Decimal("0.5")

_ORDER_STATE = """
query pedidoEditable($id: ID!) {
  order(id: $id) {
    id
    name
    merchantEditable
    merchantEditableErrors
    lineItems(first: 250) {
      nodes { id currentQuantity variant { id } }
    }
  }
}
"""

_EDIT_BEGIN = """
mutation iniciarEdicion($id: ID!) {
  orderEditBegin(id: $id) {
    calculatedOrder {
      id
      lineItems(first: 250) {
        nodes {
          id
          quantity
          variant { id }
          originalUnitPriceSet { shopMoney { amount currencyCode } }
          discountedUnitPriceSet { shopMoney { amount currencyCode } }
        }
      }
      shippingLines { id title stagedStatus price { shopMoney { amount currencyCode } } }
    }
    userErrors { field message }
  }
}
"""

_SET_QUANTITY = """
mutation fijarCantidad($id: ID!, $lineItemId: ID!, $quantity: Int!) {
  orderEditSetQuantity(id: $id, lineItemId: $lineItemId, quantity: $quantity, restock: true) {
    calculatedLineItem { id quantity }
    userErrors { field message }
  }
}
"""

_ADD_VARIANT = """
mutation agregarVariante($id: ID!, $variantId: ID!, $quantity: Int!) {
  orderEditAddVariant(id: $id, variantId: $variantId, quantity: $quantity, allowDuplicates: true) {
    calculatedLineItem {
      id
      quantity
      originalUnitPriceSet { shopMoney { amount currencyCode } }
      discountedUnitPriceSet { shopMoney { amount currencyCode } }
    }
    userErrors { field message }
  }
}
"""

_ADD_DISCOUNT = """
mutation descontarLinea($id: ID!, $lineItemId: ID!, $discount: OrderEditAppliedDiscountInput!) {
  orderEditAddLineItemDiscount(id: $id, lineItemId: $lineItemId, discount: $discount) {
    calculatedLineItem {
      id
      discountedUnitPriceSet { shopMoney { amount currencyCode } }
    }
    userErrors { field message }
  }
}
"""

_REMOVE_SHIPPING = """
mutation quitarEnvio($id: ID!, $shippingLineId: ID!) {
  orderEditRemoveShippingLine(id: $id, shippingLineId: $shippingLineId) {
    userErrors { field message }
  }
}
"""

_ADD_SHIPPING = """
mutation agregarEnvio($id: ID!, $shippingLine: OrderEditAddShippingLineInput!) {
  orderEditAddShippingLine(id: $id, shippingLine: $shippingLine) {
    calculatedShippingLine { id }
    userErrors { field message }
  }
}
"""

_COMMIT = """
mutation confirmarEdicion($id: ID!, $staffNote: String) {
  orderEditCommit(id: $id, notifyCustomer: false, staffNote: $staffNote) {
    order { id name totalOutstandingSet { shopMoney { amount currencyCode } } }
    userErrors { field message }
  }
}
"""


@dataclass
class OrderChanges:
    """Cambios de la cotización que hay que llevar al pedido."""

    #: Líneas existentes cuya cantidad cambió.
    quantity: list[QuoteRequestLine] = field(default_factory=list)
    #: Líneas existentes cuyo precio negociado cambió.
    price: list[QuoteRequestLine] = field(default_factory=list)
    #: Líneas nuevas (aún sin línea en el pedido).
    added: list[QuoteRequestLine] = field(default_factory=list)
    #: ``LineItem`` del pedido de las líneas que se borraron de la cotización.
    removed_line_item_gids: list[str] = field(default_factory=list)
    #: Si cambió el envío; el valor nuevo está en ``quote.shipping_line``.
    shipping: bool = False

    def empty(self) -> bool:
        return not (
            self.quantity or self.price or self.added or self.removed_line_item_gids or self.shipping
        )


def _numeric_id(gid: str | None) -> str:
    return str(gid or "").rsplit("/", 1)[-1]


def _amount(money_set: dict | None) -> Decimal | None:
    try:
        return Decimal(str(((money_set or {}).get("shopMoney") or {}).get("amount")))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _currency(money_set: dict | None, default: str) -> str:
    return str(((money_set or {}).get("shopMoney") or {}).get("currencyCode") or default)


def _call(shop: str, token: str, query: str, variables: dict, root: str, accion: str) -> dict:
    data = graphql_call(shop, token, query, variables)
    result = data.get(root) or {}
    errs = result.get("userErrors") or []
    if errs:
        raise ValueError(f"Shopify no aceptó la edición del pedido ({accion}): {format_user_errors(errs)}")
    return result


def fetch_order_state(session: Session, quote: QuoteRequest) -> dict[str, Any]:
    """Estado del pedido: ``{name, editable, errors, line_items}``."""
    if not quote.order_gid:
        raise ValueError("La cotización no tiene pedido asociado")
    shop, token = resolve_store_token(session, quote.shop_domain)
    data = graphql_call(shop, token, _ORDER_STATE, {"id": quote.order_gid})
    order = data.get("order")
    if not order:
        raise ValueError("El pedido de la cotización ya no existe en Shopify")
    return {
        "name": order.get("name"),
        "editable": bool(order.get("merchantEditable")),
        "errors": [str(e) for e in (order.get("merchantEditableErrors") or [])],
        "line_items": (order.get("lineItems") or {}).get("nodes") or [],
    }


def link_lines(quote: QuoteRequest, line_items: list[dict]) -> int:
    """Enlaza por variante las líneas de la cotización sin ``order_line_item_gid``.

    Solo usa líneas del pedido vigentes (cantidad > 0) que no estén ya
    enlazadas; con la misma variante repetida, se asignan en orden. Un enlace
    que apunta a una línea que ya no existe o quedó en 0 se limpia y se vuelve
    a buscar. Devuelve cuántas líneas se enlazaron.
    """
    vigentes = {
        li["id"]: li
        for li in line_items
        if li.get("id") and int(li.get("currentQuantity") or 0) > 0
    }
    for ln in quote.lines:
        if ln.order_line_item_gid and ln.order_line_item_gid not in vigentes:
            ln.order_line_item_gid = None
    usados = {ln.order_line_item_gid for ln in quote.lines if ln.order_line_item_gid}
    enlazadas = 0
    for ln in sorted(quote.lines, key=lambda x: x.line_number):
        if ln.order_line_item_gid:
            continue
        for gid, li in vigentes.items():
            if gid in usados:
                continue
            if ((li.get("variant") or {}).get("id")) == ln.variant_gid:
                ln.order_line_item_gid = gid
                usados.add(gid)
                enlazadas += 1
                break
    return enlazadas


class _Edicion:
    """Una sesión de edición de pedido en curso."""

    def __init__(self, shop: str, token: str, calculated: dict) -> None:
        self.shop = shop
        self.token = token
        self.id = calculated["id"]
        self.lineas = {
            _numeric_id(li.get("id")): li
            for li in ((calculated.get("lineItems") or {}).get("nodes") or [])
        }
        self.envios = calculated.get("shippingLines") or []

    def linea(self, line_item_gid: str | None) -> dict:
        li = self.lineas.get(_numeric_id(line_item_gid))
        if not line_item_gid or not li:
            raise ValueError("No se encontró en el pedido la línea de uno de los productos")
        return li

    def set_quantity(self, li: dict, quantity: int) -> None:
        _call(
            self.shop, self.token, _SET_QUANTITY,
            {"id": self.id, "lineItemId": li["id"], "quantity": int(quantity)},
            "orderEditSetQuantity", "cantidad",
        )
        li["quantity"] = int(quantity)

    def add_variant(self, ln: QuoteRequestLine) -> dict:
        result = _call(
            self.shop, self.token, _ADD_VARIANT,
            {"id": self.id, "variantId": ln.variant_gid, "quantity": int(ln.quantity)},
            "orderEditAddVariant", f"agregar {ln.sku or ln.variant_gid}",
        )
        li = result.get("calculatedLineItem") or {}
        if not li.get("id"):
            raise ValueError("Shopify no devolvió la línea agregada al pedido")
        return li

    def fijar_precio(self, li: dict, ln: QuoteRequestLine, objetivo: Decimal) -> None:
        """Baja el precio unitario de ``li`` a ``objetivo`` con un descuento fijo."""
        actual = _amount(li.get("discountedUnitPriceSet"))
        if actual is None:
            raise ValueError("Shopify no informó el precio de la línea del pedido")
        if objetivo > actual + _TOLERANCIA:
            raise ValueError(
                f"El precio de {ln.sku or ln.title or 'un producto'} ({objetivo}) supera su "
                f"precio de lista en Shopify ({actual}); un pedido ya creado no permite cobrarlo"
            )
        if actual - objetivo <= _TOLERANCIA:
            return
        moneda = _currency(li.get("discountedUnitPriceSet"), ln.currency or "CLP")
        result = _call(
            self.shop, self.token, _ADD_DISCOUNT,
            {
                "id": self.id,
                "lineItemId": li["id"],
                "discount": {
                    "description": "Precio negociado",
                    "fixedValue": {"amount": str(actual - objetivo), "currencyCode": moneda},
                },
            },
            "orderEditAddLineItemDiscount", f"precio {ln.sku or ''}".strip(),
        )
        final = _amount((result.get("calculatedLineItem") or {}).get("discountedUnitPriceSet"))
        # Verificación: si Shopify no dejó el precio pedido, no se confirma nada.
        if final is None or abs(final - objetivo) > _TOLERANCIA:
            raise ValueError(
                f"Shopify dejó {ln.sku or 'un producto'} en {final} en vez de {objetivo}; "
                "no se modificó el pedido"
            )

    def cambiar_envio(self, shipping_line: dict | None) -> None:
        for sl in self.envios:
            if str(sl.get("stagedStatus") or "").upper() == "REMOVED":
                continue
            _call(
                self.shop, self.token, _REMOVE_SHIPPING,
                {"id": self.id, "shippingLineId": sl["id"]},
                "orderEditRemoveShippingLine", "quitar envío",
            )
        if not shipping_line:
            return
        try:
            precio = Decimal(str(shipping_line.get("price")))
        except (InvalidOperation, TypeError, ValueError):
            return
        moneda = "CLP"
        for sl in self.envios:
            moneda = _currency(sl.get("price"), moneda)
        _call(
            self.shop, self.token, _ADD_SHIPPING,
            {
                "id": self.id,
                "shippingLine": {
                    "title": str(shipping_line.get("title") or "Envío"),
                    "price": {"amount": str(precio), "currencyCode": moneda},
                },
            },
            "orderEditAddShippingLine", "agregar envío",
        )


def apply_changes(session: Session, quote: QuoteRequest, changes: OrderChanges) -> dict[str, Any]:
    """Aplica ``changes`` al pedido de la cotización y confirma la edición.

    Devuelve ``{order_name, total_outstanding}``. Lanza ``ValueError`` si
    Shopify rechaza algún paso (sin confirmar nada).
    """
    if changes.empty():
        return {}
    shop, token = resolve_store_token(session, quote.shop_domain)
    begin = _call(shop, token, _EDIT_BEGIN, {"id": quote.order_gid}, "orderEditBegin", "iniciar")
    calculated = begin.get("calculatedOrder") or {}
    if not calculated.get("id"):
        raise ValueError("Shopify no abrió la edición del pedido")
    ed = _Edicion(shop, token, calculated)

    for gid in changes.removed_line_item_gids:
        li = ed.lineas.get(_numeric_id(gid))
        if li and int(li.get("quantity") or 0) > 0:
            ed.set_quantity(li, 0)

    nuevas = list(changes.added)
    for ln in changes.quantity:
        if ln in changes.price:
            continue  # se resuelve junto con el precio
        ed.set_quantity(ed.linea(ln.order_line_item_gid), ln.quantity)

    for ln in changes.price:
        li = ed.linea(ln.order_line_item_gid)
        if ln.quantity != int(li.get("quantity") or 0):
            ed.set_quantity(li, ln.quantity)
        objetivo = ln.negotiated_unit_price
        if objetivo is None:
            continue
        actual = _amount(li.get("discountedUnitPriceSet"))
        if actual is not None and objetivo > actual + _TOLERANCIA:
            # Subir un precio: se quita la línea y el producto entra de nuevo
            # a precio de catálogo, con el descuento que haga falta.
            ed.set_quantity(li, 0)
            ln.order_line_item_gid = None
            nuevas.append(ln)
            continue
        ed.fijar_precio(li, ln, objetivo)

    for ln in nuevas:
        li = ed.add_variant(ln)
        if ln.negotiated_unit_price is not None:
            ed.fijar_precio(li, ln, ln.negotiated_unit_price)
        ln.order_line_item_gid = None  # se enlaza tras confirmar

    if changes.shipping:
        ed.cambiar_envio(quote.shipping_line if isinstance(quote.shipping_line, dict) else None)

    folio = quote.folio or str(quote.id)
    result = _call(
        shop, token, _COMMIT,
        {"id": ed.id, "staffNote": f"Editado desde la cotización {folio} en Apro Click"},
        "orderEditCommit", "confirmar",
    )
    order = result.get("order") or {}
    logger.info(
        "Pedido editado desde la cotización",
        extra={"quote_id": str(quote.id), "order_gid": quote.order_gid, "order": order.get("name")},
    )
    # Las líneas agregadas reciben su LineItem definitivo recién al confirmar.
    try:
        link_lines(quote, fetch_order_state(session, quote)["line_items"])
    except Exception:
        logger.exception(
            "No se pudieron enlazar las líneas nuevas del pedido; se enlazan en la próxima edición",
            extra={"quote_id": str(quote.id)},
        )
    return {
        "order_name": order.get("name"),
        "total_outstanding": str(_amount(order.get("totalOutstandingSet")) or "0"),
    }
