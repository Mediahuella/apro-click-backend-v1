"""Tests de la edición de una cotización que ya es pedido.

«Actualizar cotización» sobre una cotización ``ACEPTADA`` propaga los cambios
al pedido de Shopify (``order_edit_service``). Shopify se simula con un fake
de ``graphql_call`` que registra las mutaciones.

Ejecutar con:
  cd backend-v1 && python3 -m pytest src/services/quotes/tests/test_quote_order_edit.py -v
"""
from __future__ import annotations

import sys
import uuid as uuid_mod
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

SERVICE_ROOT = Path(__file__).resolve().parent.parent
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))
SHARED_ROOT = SERVICE_ROOT / "shared"
if str(SHARED_ROOT) not in sys.path:
    sys.path.insert(0, str(SHARED_ROOT))

from database.base import Base  # noqa: E402
import database.models  # noqa: E402,F401  registra todos los modelos en Base
from database.models.company import Company  # noqa: E402
from database.models.quote_request import QuoteRequest, QuoteRequestLine  # noqa: E402

from services import order_edit_service, quote_service  # noqa: E402

ORDER_GID = "gid://shopify/Order/500"
VAR_A = "gid://shopify/ProductVariant/1"
VAR_B = "gid://shopify/ProductVariant/2"
VAR_C = "gid://shopify/ProductVariant/3"


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


def _money(v: str) -> dict:
    return {"shopMoney": {"amount": v, "currencyCode": "CLP"}}


class FakeShopify:
    """Pedido con dos líneas: A (1000 c/u, 2 un.) y B (500 c/u, 1 un.)."""

    def __init__(self, *, editable: bool = True, catalogo: dict[str, str] | None = None):
        self.editable = editable
        self.catalogo = catalogo or {VAR_C: "800", VAR_A: "1200"}
        self.llamadas: list[tuple[str, dict]] = []
        self.lineas = {
            "11": {"variant": VAR_A, "qty": 2, "precio": Decimal("1000")},
            "22": {"variant": VAR_B, "qty": 1, "precio": Decimal("500")},
        }
        self.envios = [{"id": "gid://shopify/CalculatedShippingLine/9", "title": "Despacho",
                        "stagedStatus": "NONE", "price": _money("3000")}]
        self.agregadas = 0
        self.commit = False

    def __call__(self, shop, token, query, variables=None):
        variables = variables or {}
        op = query.split("(")[0].split()[-1]
        self.llamadas.append((op, variables))
        if op == "pedidoEditable":
            return {"order": {
                "id": ORDER_GID, "name": "#1050",
                "merchantEditable": self.editable,
                "merchantEditableErrors": [] if self.editable else ["El pedido está archivado"],
                "lineItems": {"nodes": [
                    {"id": f"gid://shopify/LineItem/{k}", "currentQuantity": v["qty"],
                     "variant": {"id": v["variant"]}}
                    for k, v in self.lineas.items()
                ]},
            }}
        if op == "iniciarEdicion":
            return {"orderEditBegin": {"userErrors": [], "calculatedOrder": {
                "id": "gid://shopify/CalculatedOrder/1",
                "lineItems": {"nodes": [
                    {"id": f"gid://shopify/CalculatedLineItem/{k}", "quantity": v["qty"],
                     "variant": {"id": v["variant"]},
                     "originalUnitPriceSet": _money(str(v["precio"])),
                     "discountedUnitPriceSet": _money(str(v["precio"]))}
                    for k, v in self.lineas.items()
                ]},
                "shippingLines": self.envios,
            }}}
        if op == "fijarCantidad":
            return {"orderEditSetQuantity": {"userErrors": [], "calculatedLineItem": {}}}
        if op == "agregarVariante":
            self.agregadas += 1
            precio = self.catalogo[variables["variantId"]]
            return {"orderEditAddVariant": {"userErrors": [], "calculatedLineItem": {
                "id": f"gid://shopify/CalculatedLineItem/nueva-{self.agregadas}",
                "quantity": variables["quantity"],
                "originalUnitPriceSet": _money(precio),
                "discountedUnitPriceSet": _money(precio),
            }}}
        if op == "descontarLinea":
            # Descuento fijo por unidad: precio actual - monto.
            lid = variables["lineItemId"].rsplit("/", 1)[-1]
            base = self.lineas[lid]["precio"] if lid in self.lineas else self._precio_nueva
            final = base - Decimal(variables["discount"]["fixedValue"]["amount"])
            return {"orderEditAddLineItemDiscount": {"userErrors": [], "calculatedLineItem": {
                "id": variables["lineItemId"], "discountedUnitPriceSet": _money(str(final))}}}
        if op in ("quitarEnvio",):
            return {"orderEditRemoveShippingLine": {"userErrors": []}}
        if op == "agregarEnvio":
            return {"orderEditAddShippingLine": {"userErrors": [], "calculatedShippingLine": {"id": "x"}}}
        if op == "confirmarEdicion":
            self.commit = True
            return {"orderEditCommit": {"userErrors": [], "order": {
                "id": ORDER_GID, "name": "#1050", "totalOutstandingSet": _money("0")}}}
        raise AssertionError(f"operación inesperada: {op}")

    @property
    def _precio_nueva(self) -> Decimal:
        ultima = [v for op, v in self.llamadas if op == "agregarVariante"][-1]
        return Decimal(self.catalogo[ultima["variantId"]])

    def ops(self) -> list[str]:
        return [op for op, _ in self.llamadas]


@pytest.fixture()
def entorno(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    @contextmanager
    def _get_session():
        session = Session(engine)
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(quote_service, "get_session", _get_session)
    monkeypatch.setattr(quote_service, "_sync_apro_ia_and_pdf", lambda *a, **kw: None)
    monkeypatch.setattr(quote_service, "_refresh_on_demand", lambda *a, **kw: None)
    monkeypatch.setattr(order_edit_service, "resolve_store_token", lambda s, d: ("tienda", "tok"))
    fake = FakeShopify()
    monkeypatch.setattr(order_edit_service, "graphql_call", fake)

    with _get_session() as session:
        company = Company(id=uuid_mod.uuid4(), name="Empresa")
        session.add(company)
        session.flush()
        quote = QuoteRequest(
            id=uuid_mod.uuid4(), company_id=company.id, shopify_company_id="1",
            shop_domain="aproclick.myshopify.com", status="ACEPTADA",
            draft_order_gid="gid://shopify/DraftOrder/1", order_gid=ORDER_GID,
            shipping_line={"title": "Despacho", "price": "3000"},
        )
        session.add(quote)
        session.flush()
        a = QuoteRequestLine(quote_request_id=quote.id, line_number=1, variant_gid=VAR_A,
                             sku="A", quantity=2, negotiated_unit_price=Decimal("1000"))
        b = QuoteRequestLine(quote_request_id=quote.id, line_number=2, variant_gid=VAR_B,
                             sku="B", quantity=1, negotiated_unit_price=Decimal("500"))
        session.add_all([a, b])
        session.commit()
        ids = {"quote": str(quote.id), "a": str(a.id), "b": str(b.id)}

    def _leer() -> QuoteRequest:
        with _get_session() as session:
            q = session.get(QuoteRequest, uuid_mod.UUID(ids["quote"]))
            _ = list(q.lines)
            session.expunge_all()
            return q

    return fake, ids, _leer, monkeypatch


def test_cambio_de_cantidad_edita_el_pedido(entorno):
    fake, ids, leer, _ = entorno
    res = quote_service.update_quote_lines(
        ids["quote"], {"lines": [{"id": ids["a"], "quantity": 5, "negotiated_unit_price": "1000"}]}
    )
    assert ("fijarCantidad", {"id": "gid://shopify/CalculatedOrder/1",
                              "lineItemId": "gid://shopify/CalculatedLineItem/11",
                              "quantity": 5}) in fake.llamadas
    assert fake.commit
    assert res["order_edit"]["order_name"] == "#1050"
    q = leer()
    linea_a = next(ln for ln in q.lines if ln.sku == "A")
    assert linea_a.quantity == 5
    assert linea_a.order_line_item_gid == "gid://shopify/LineItem/11"


def test_bajar_precio_aplica_descuento_por_unidad(entorno):
    fake, ids, _, _ = entorno
    quote_service.update_quote_lines(
        ids["quote"], {"lines": [{"id": ids["a"], "negotiated_unit_price": "900"}]}
    )
    desc = [v for op, v in fake.llamadas if op == "descontarLinea"]
    assert len(desc) == 1
    assert Decimal(desc[0]["discount"]["fixedValue"]["amount"]) == Decimal("100")
    assert fake.commit


def test_subir_precio_reemplaza_la_linea(entorno):
    fake, ids, _, _ = entorno
    # Catálogo de A = 1200: se quita la línea, entra de nuevo y se descuenta a 1100.
    quote_service.update_quote_lines(
        ids["quote"], {"lines": [{"id": ids["a"], "negotiated_unit_price": "1100"}]}
    )
    assert "agregarVariante" in fake.ops()
    quitar = [v for op, v in fake.llamadas if op == "fijarCantidad"]
    assert quitar[0]["quantity"] == 0
    desc = [v for op, v in fake.llamadas if op == "descontarLinea"]
    assert Decimal(desc[0]["discount"]["fixedValue"]["amount"]) == Decimal("100")
    assert fake.commit


def test_precio_sobre_catalogo_se_rechaza_sin_guardar(entorno):
    fake, ids, leer, _ = entorno
    with pytest.raises(ValueError, match="precio de lista"):
        quote_service.update_quote_lines(
            ids["quote"], {"lines": [{"id": ids["a"], "negotiated_unit_price": "5000"}]}
        )
    assert not fake.commit
    linea_a = next(ln for ln in leer().lines if ln.sku == "A")
    assert linea_a.negotiated_unit_price == Decimal("1000")


def test_borrar_linea_la_quita_del_pedido(entorno):
    fake, ids, leer, _ = entorno
    quote_service.update_quote_lines(ids["quote"], {"lines": [{"id": ids["b"], "quantity": 0}]})
    assert ("fijarCantidad", {"id": "gid://shopify/CalculatedOrder/1",
                              "lineItemId": "gid://shopify/CalculatedLineItem/22",
                              "quantity": 0}) in fake.llamadas
    assert fake.commit
    assert [ln.sku for ln in leer().lines] == ["A"]


def test_cambio_de_envio(entorno):
    fake, ids, _, _ = entorno
    quote_service.update_quote_lines(
        ids["quote"], {"shipping_line": {"title": "Despacho", "price": "4500"}}
    )
    assert fake.ops().count("quitarEnvio") == 1
    agregar = [v for op, v in fake.llamadas if op == "agregarEnvio"]
    assert agregar[0]["shippingLine"]["price"]["amount"] == "4500"


def test_mismo_envio_con_otro_formato_no_lo_toca(entorno):
    fake, ids, _, _ = entorno
    quote_service.update_quote_lines(
        ids["quote"], {"shipping_line": {"title": "Despacho", "price": "3000.00"}}
    )
    assert "iniciarEdicion" not in fake.ops()


def test_pedido_no_editable_rechaza_sin_guardar(entorno):
    fake, ids, leer, _ = entorno
    fake.editable = False
    with pytest.raises(ValueError, match="archivado"):
        quote_service.update_quote_lines(
            ids["quote"], {"lines": [{"id": ids["a"], "quantity": 9}]}
        )
    assert "iniciarEdicion" not in fake.ops()
    linea_a = next(ln for ln in leer().lines if ln.sku == "A")
    assert linea_a.quantity == 2


def test_solo_comentarios_no_toca_el_pedido(entorno):
    fake, ids, _, _ = entorno
    quote_service.update_quote_lines(
        ids["quote"], {"lines": [{"id": ids["a"], "comment": "llega el martes"}]}
    )
    assert fake.llamadas == []


def test_link_lines_enlaza_por_variante_y_limpia_enlaces_viejos():
    q = QuoteRequest(id=uuid_mod.uuid4(), shop_domain="x", status="ACEPTADA")
    a = QuoteRequestLine(line_number=1, variant_gid=VAR_A, quantity=1,
                         order_line_item_gid="gid://shopify/LineItem/999")
    b = QuoteRequestLine(line_number=2, variant_gid=VAR_B, quantity=1)
    q.lines = [a, b]
    n = order_edit_service.link_lines(q, [
        {"id": "gid://shopify/LineItem/11", "currentQuantity": 2, "variant": {"id": VAR_A}},
        {"id": "gid://shopify/LineItem/22", "currentQuantity": 0, "variant": {"id": VAR_B}},
    ])
    assert n == 1
    assert a.order_line_item_gid == "gid://shopify/LineItem/11"
    assert b.order_line_item_gid is None
